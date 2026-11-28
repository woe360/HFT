"""Serve fresh market data from the recorder's files instead of calling REST.

The recorder already streams every book we care about. Reading its latest
record costs nothing against Hyperliquid's per-IP rate limit, so the dashboard
and the paper loop wrap their client in `RecorderBackedClient`: it answers
l2Book (perp and spot) and asset contexts from data/raw when the newest record
is fresh, and falls back to the real REST client otherwise.
"""
from __future__ import annotations

import json
import threading
import time
import zlib
from pathlib import Path

BOOK_MAX_AGE_S = 30.0
# The recorder polls REST asset contexts once a minute, so allow a little over that.
CTX_MAX_AGE_S = 90.0


def last_record(path: Path) -> dict | None:
    """Last complete JSON line of a gzip file that may still be being written."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    # Decompress member by member and stop quietly at a truncated tail.
    out, data = [], raw
    while data:
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            out.append(d.decompress(data))
        except zlib.error:
            break
        if not d.eof:
            break
        data = d.unused_data
    text = b"".join(out).decode("utf-8", "replace")
    for line in reversed(text.splitlines()):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return None


class RecorderReader:
    def __init__(self, data_dir: str | Path, clock=time.time):
        self.root = Path(data_dir)
        self.clock = clock
        self._coin_dirs: dict[str, str] = {}
        self._scanned = 0.0
        self._cache: dict[str, tuple[float, float, dict | None]] = {}  # stream -> (mtime, size, record)
        self.lock = threading.Lock()

    def _newest_file(self, stream: str) -> Path | None:
        files = sorted((self.root / stream).glob("*/*.jsonl.gz"))
        return files[-1] if files else None

    def latest(self, stream: str, max_age_s: float) -> dict | None:
        f = self._newest_file(stream)
        if not f:
            return None
        st = f.stat()
        with self.lock:
            hit = self._cache.get(stream)
            if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
                rec = hit[2]
            else:
                rec = last_record(f)
                self._cache[stream] = (st.st_mtime, st.st_size, rec)
        if not rec or self.clock() - rec["recv_ns"] / 1e9 > max_age_s:
            return None
        return rec

    def _book_stream(self, coin: str) -> str | None:
        """Map a book coin ('HYPE', '@107') to its stream dir ('l2Book.HYPE', 'l2Book.spot.HYPE')."""
        if (self.root / f"l2Book.{coin}").is_dir():
            return f"l2Book.{coin}"
        now = self.clock()
        if coin not in self._coin_dirs and now - self._scanned > 60:
            self._scanned = now
            for d in self.root.glob("l2Book.spot.*"):
                f = self._newest_file(d.name)
                rec = last_record(f) if f else None
                if rec and isinstance(rec.get("msg"), dict) and rec["msg"].get("coin"):
                    self._coin_dirs[rec["msg"]["coin"]] = d.name
        return self._coin_dirs.get(coin)

    def book(self, coin: str) -> dict | None:
        stream = self._book_stream(coin)
        rec = self.latest(stream, BOOK_MAX_AGE_S) if stream else None
        return rec["msg"] if rec else None

    def ctxs(self, which: str) -> object | None:
        rec = self.latest(f"rest.{which}", CTX_MAX_AGE_S)
        return rec["msg"] if rec else None


class RecorderBackedClient:
    """Drop-in for InfoClient: recorder files first, REST when they're stale or missing."""

    def __init__(self, client, data_dir: str | Path, reader: RecorderReader | None = None):
        self.client = client
        self.reader = reader or RecorderReader(data_dir)
        self.hits = self.misses = 0

    def _try(self, fn, fallback):
        try:
            v = fn()
        except Exception:  # noqa: BLE001 - a bad file must never break trading logic; use REST
            v = None
        if v is not None:
            self.hits += 1
            return v
        self.misses += 1
        return fallback()

    def l2_book(self, coin: str):
        return self._try(lambda: self.reader.book(coin), lambda: self.client.l2_book(coin))

    def perp_meta_and_ctxs(self):
        return self._try(lambda: self.reader.ctxs("perpCtxs"), self.client.perp_meta_and_ctxs)

    def spot_meta_and_ctxs(self):
        return self._try(lambda: self.reader.ctxs("spotCtxs"), self.client.spot_meta_and_ctxs)

    def __getattr__(self, name):  # funding_history, candles, ...
        return getattr(self.client, name)
