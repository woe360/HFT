"""Shared, cached market data for strategy books (read-only).

One instance per paper process. Books read from it; nothing here can trade.
Sources: the recorder's files first (RecorderBackedClient), REST otherwise,
with small caches so several books don't multiply API weight.
"""
from __future__ import annotations

import json
import math
import time
import zlib
from pathlib import Path

YEAR_H = 24 * 365


def _levels(raw: dict) -> tuple[list, list]:
    bids, asks = raw["levels"]
    return [(float(l["px"]), float(l["sz"])) for l in bids], [(float(l["px"]), float(l["sz"])) for l in asks]


def _read_gz_lines(path: Path) -> list[str]:
    """All complete lines of a gzip file that may still be being written."""
    try:
        data = path.read_bytes()
    except OSError:
        return []
    out = []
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
    lines = text.split("\n")
    return lines[:-1] if lines and not text.endswith("\n") else [l for l in lines if l]


class MarketData:
    def __init__(self, client, raw_dir: str | Path = "data/raw", clock=time.time, scan_fn=None, peek_fn=None,
                 scan_ttl_s: float = 1800):
        self.client = client
        self.raw = Path(raw_dir)
        self.clock = clock
        self.scan_fn = scan_fn or (lambda: [])
        self.peek_fn = peek_fn or (lambda: None)     # the carry books' latest scan, if any: (ts, opps)
        self.scan_ttl_s = scan_ttl_s
        self.xvenue_rows: list[dict] = []
        self._c: dict[str, tuple[float, object]] = {}
        self._trade_files: dict[str, tuple[int, list[dict]]] = {}

    def _cached(self, key: str, ttl: float, fn):
        hit = self._c.get(key)
        now = self.clock()
        if hit and now - hit[0] < ttl:
            return hit[1]
        v = fn()
        self._c[key] = (now, v)
        return v

    # ---------- books ----------
    def book(self, coin: str) -> dict | None:
        def get():
            raw = self.client.l2_book(coin)
            bids, asks = _levels(raw)
            if not bids or not asks:
                return None
            return {"bid": bids[0][0], "ask": asks[0][0], "mid": (bids[0][0] + asks[0][0]) / 2, "bids": bids, "asks": asks,
                    "raw": raw}
        try:
            return self._cached(f"book:{coin}", 2.0, get)
        except Exception:  # noqa: BLE001
            return None

    def exec_book(self, coin: str) -> dict | None:
        """A fresh book to price a taker fill against. The recorder's files can lag by up to ~30 s
        (they are flushed in batches), which let paper fills print better than the real touch,
        so execution always asks the exchange directly."""
        rest = getattr(self.client, "client", self.client)
        try:
            raw = rest.l2_book(coin)
            bids, asks = _levels(raw)
        except Exception:  # noqa: BLE001
            return None
        if not bids or not asks:
            return None
        b = {"bid": bids[0][0], "ask": asks[0][0], "mid": (bids[0][0] + asks[0][0]) / 2, "bids": bids, "asks": asks, "raw": raw}
        self._c[f"book:{coin}"] = (self.clock(), b)
        return b

    # ---------- the shared carry scan ----------
    def opportunities(self) -> list:
        """The full-market carry scan is slow (funding history for every perp), so reuse the carry
        books' latest scan and only run our own when there is none fresher than scan_ttl_s."""
        hit = self.peek_fn()
        if hit and self.clock() - hit[0] < self.scan_ttl_s + 120:
            return hit[1]
        try:
            return self._cached("scan", self.scan_ttl_s, self.scan_fn) or []
        except Exception:  # noqa: BLE001
            return []

    def opp(self, coin: str):
        return next((o for o in self.opportunities() if o.coin == coin), None)

    def spot_of(self, coin: str) -> str | None:
        o = self.opp(coin)
        return o.spot_coin if o else None

    # ---------- contexts ----------
    def _ctxs(self) -> dict:
        def get():
            meta, ctxs = self.client.perp_meta_and_ctxs()
            return {u["name"]: c for u, c in zip(meta["universe"], ctxs)}
        try:
            return self._cached("ctxs", 30, get)
        except Exception:  # noqa: BLE001
            return {}

    def volume_usd(self, coin: str) -> float | None:
        c = self._ctxs().get(coin)
        return float(c.get("dayNtlVlm", 0)) if c else None

    # ---------- funding ----------
    def funding_history(self, coin: str, hours: float = 72) -> list[tuple[int, float]]:
        def get():
            start = int((self.clock() - 80 * 3600) * 1000)
            return [(int(h["time"]), float(h["fundingRate"])) for h in self.client.funding_history(coin, start)]
        try:
            rows = self._cached(f"fh:{coin}", 600, get)
        except Exception:  # noqa: BLE001
            return []
        cut = (self.clock() - hours * 3600) * 1000
        return [r for r in rows if r[0] >= cut]

    def funding_apr(self, coin: str, window: str = "now") -> float | None:
        if window == "now":
            c = self._ctxs().get(coin)
            return float(c["funding"]) * YEAR_H if c and c.get("funding") is not None else None
        hours = {"8h": 8, "24h": 24, "72h": 72}.get(window)
        if hours is None:
            raise ValueError(f"funding window must be now/8h/24h/72h, not {window!r}")
        rows = self.funding_history(coin, hours)
        return sum(r for _, r in rows) / len(rows) * YEAR_H if rows else None

    # ---------- candles ----------
    def candles(self, coin: str, interval: str = "1h", n: int = 48) -> list[dict]:
        sec = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}[interval]
        def get():
            end = int(self.clock() * 1000)
            raw = self.client.candles(coin, interval, end - (n + 2) * sec * 1000, end)
            return [{"t": int(c["t"]), "o": float(c["o"]), "h": float(c["h"]), "l": float(c["l"]), "c": float(c["c"]),
                     "v": float(c["v"])} for c in raw]
        try:
            return self._cached(f"c:{coin}:{interval}:{n}", min(300, sec), get)[-n:]
        except Exception:  # noqa: BLE001
            return []

    def price_change(self, coin: str, hours: float) -> float | None:
        cs = self.candles(coin, "1h", int(max(2, hours + 1)))
        if len(cs) < 2:
            return None
        ref = cs[max(0, len(cs) - 1 - int(hours))]["o"]
        m = self.book(coin)
        last = m["mid"] if m else cs[-1]["c"]
        return (last / ref - 1) * 100 if ref else None

    def volatility(self, coin: str, hours: float = 24) -> float | None:
        cs = self.candles(coin, "1h", int(max(3, hours)))
        rets = [math.log(b["c"] / a["c"]) for a, b in zip(cs, cs[1:]) if a["c"] > 0 and b["c"] > 0]
        if len(rets) < 2:
            return None
        mu = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / (len(rets) - 1))
        return sd * math.sqrt(YEAR_H) * 100

    # ---------- derived ----------
    def basis_bps(self, coin: str) -> float | None:
        spot = self.spot_of(coin)
        p, s = self.book(coin), self.book(spot) if spot else None
        if not p or not s:
            return None
        return (p["mid"] - s["mid"]) / s["mid"] * 1e4

    def xvenue_spread(self, coin: str) -> float | None:
        r = next((r for r in self.xvenue_rows if r.get("coin") == coin), None)
        return r.get("spread_apr_mean") if r else None

    # ---------- recorded public trades (for the limit-order fill model) ----------
    def _trade_stream(self, coin: str) -> str | None:
        if (self.raw / f"trades.{coin}").is_dir():
            return f"trades.{coin}"
        for d in self.raw.glob("l2Book.spot.*"):           # spot books are recorded under their token name
            files = sorted(d.glob("*/*.jsonl.gz"))
            if files:
                lines = _read_gz_lines(files[-1])
                for line in reversed(lines[-3:]):
                    try:
                        if json.loads(line)["msg"].get("coin") == coin:
                            return "trades." + d.name.split(".", 1)[1]
                    except (ValueError, KeyError, AttributeError):
                        continue
        return None

    def has_trades(self, coin: str) -> bool:
        return self._cached(f"ts:{coin}", 600, lambda: self._trade_stream(coin)) is not None

    def trades(self, coin: str, since_ms: int) -> list[dict]:
        """Public trades with time > since_ms: [{"t", "px", "sz", "side"}] (side "B" = buyer took the ask)."""
        stream = self._cached(f"ts:{coin}", 600, lambda: self._trade_stream(coin))
        if not stream:
            return []
        files = sorted((self.raw / stream).glob("*/*.jsonl.gz"))[-2:]
        out = []
        for f in files:
            try:
                size = f.stat().st_size
            except OSError:
                continue
            hit = self._trade_files.get(str(f))
            if not hit or hit[0] != size:
                rows = []
                for line in _read_gz_lines(f):
                    try:
                        msg = json.loads(line)["msg"]
                    except (ValueError, KeyError):
                        continue
                    for t in msg if isinstance(msg, list) else []:
                        rows.append({"t": int(t["time"]), "px": float(t["px"]), "sz": float(t["sz"]), "side": t["side"]})
                hit = (size, rows)
                self._trade_files[str(f)] = hit
                for k in [k for k in self._trade_files if k not in {str(x) for x in files}]:
                    del self._trade_files[k]
            out += [t for t in hit[1] if t["t"] > since_ms]
        return out
