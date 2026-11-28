"""Activity journal: one append-only record of everything that happened.

Files: data/journal/YYYY-MM.jsonl, one JSON object per line:
  {"ts": unix seconds, "type": <TYPE>, "book": str|null, "source": str, "summary": str, "data": {...}}
TYPES: fill, funding, entry, exit, order_rest, order_cancel, risk_reject, kill_switch, settings_change,
       service, connection, scan, backup, summary, error, strategy

Most entries are copied in from the files each program already writes (each book's
events.jsonl, the recorder's _events), using byte-offset cursors so nothing is copied
twice; the dashboard writes its own (settings changes, kill switch, connection tests)
directly. `sync()` is cheap and idempotent: call it before reading.
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

TYPES = ("fill", "funding", "entry", "exit", "order_rest", "order_cancel", "risk_reject", "kill_switch",
         "settings_change", "service", "connection", "scan", "backup", "summary", "error", "strategy",
         "auth", "capital")

_lock = threading.Lock()


def _money(v) -> str:
    try:
        return ("+" if v >= 0 else "−") + f"${abs(v):,.2f}"
    except TypeError:
        return str(v)


def from_paper_event(e: dict, book: str) -> dict | None:
    k = e.get("event")
    if "ts" not in e or not k:
        return None
    base = {"ts": e["ts"], "book": e.get("book", book), "source": "paper"}
    if k == "fill":
        how = "maker" if (e.get("maker_share") or 0) >= 0.999 else ("partly maker" if e.get("maker_share") else "taker")
        return {**base, "type": "fill", "summary": f"{e.get('side')} {e.get('market')} {e.get('label') or e.get('coin')} · {e.get('qty', 0):.6g} @ {e.get('px', 0):.6g} · fee ${e.get('fee', 0):.4f} ({how})", "data": e}
    if k == "funding":
        return {**base, "type": "funding", "summary": f"funding {e.get('coin')}{' ' + e['venue'] if e.get('venue') else ''} {_money(e.get('usd', 0))}", "data": e}
    if k == "entry":
        return {**base, "type": "entry", "summary": f"entered {e.get('coin')} · fees ${e.get('fees_usd', 0):.2f}" + (f" · saved ${e['fees_saved_usd']:.2f}" if e.get("fees_saved_usd") else ""), "data": e}
    if k == "exit":
        return {**base, "type": "exit", "summary": f"exited {e.get('coin')} · {e.get('why', '')}", "data": e}
    if k == "maker_posted":
        return {**base, "type": "order_rest", "summary": f"limit orders resting for {e.get('coin')} ({e.get('entry_mode')})", "data": e}
    if k == "maker_cancelled":
        return {**base, "type": "order_cancel", "summary": f"cancelled resting orders for {e.get('coin')}: {e.get('why')}", "data": e}
    if k in ("entry_rejected", "health_fail", "exit_failed"):
        return {**base, "type": "risk_reject", "summary": f"{k.replace('_', ' ')} {e.get('coin', '')}: {e.get('reason') or e.get('why', '')}".strip(), "data": e}
    if k == "kill_switch":
        return {**base, "type": "kill_switch", "summary": f"kill switch: {e.get('reason', '')}", "data": e}
    if k in ("paper_start", "paper_stop", "resumed"):
        s = {"paper_start": "paper book started", "paper_stop": "paper book stopped",
             "resumed": f"resumed after {e.get('gap_minutes')} min without updates"}[k]
        return {**base, "type": "service", "summary": s, "data": e}
    if k == "risk_reject":
        return {**base, "type": "risk_reject", "summary": str(e.get("reason", ""))[:200], "data": e}
    if k == "order_cancel":
        return {**base, "type": "order_cancel", "summary": f"cancelled order {e.get('coin', '')}: {e.get('why', '')}", "data": e}
    if k == "strategy_log":
        return {**base, "type": "strategy", "summary": str(e.get("msg", ""))[:200], "data": e}
    if k == "rotate":
        return {**base, "type": "entry", "summary": f"rotating {e.get('from_coin')} → {e.get('coin')}", "data": e}
    if k == "service":
        return {**base, "type": "service", "summary": str(e.get("what", "service")), "data": e}
    if k in ("data_error", "tick_error", "scan_error", "error"):
        return {**base, "type": "error", "summary": f"{k.replace('_', ' ')}: {e.get('error', '')[:140]}", "data": e}
    return None


def from_recorder_event(e: dict) -> dict | None:
    k = e.get("event")
    base = {"ts": e["ts"], "book": None, "source": "recorder"}
    if k in ("recorder_start", "recorder_stop"):
        return {**base, "type": "service", "summary": k.replace("_", " "), "data": e}
    if k in ("ws_connected", "ws_stale", "ws_error"):
        s = {"ws_connected": "Hyperliquid stream connected", "ws_stale": "Hyperliquid stream went quiet",
             "ws_error": f"Hyperliquid stream dropped: {str(e.get('error', ''))[:100]}"}[k]
        return {**base, "type": "connection", "summary": s, "data": e}
    return None


class Journal:
    def __init__(self, root: str | Path, paper_books: dict[str, Path] | None = None, raw_dir: str | Path | None = None):
        self.dir = Path(root)
        self.books = paper_books or {}
        self.raw = Path(raw_dir) if raw_dir else None
        self.cursor_path = self.dir / ".cursors.json"

    # ---------- writing ----------
    def _file(self, ts: float) -> Path:
        return self.dir / f"{datetime.fromtimestamp(ts, tz=timezone.utc):%Y-%m}.jsonl"

    def append(self, entry: dict) -> dict:
        entry = {"ts": entry.get("ts", time.time()), "type": entry["type"], "book": entry.get("book"),
                 "source": entry.get("source", "dashboard"), "summary": entry.get("summary", ""), "data": entry.get("data", {})}
        if entry["type"] not in TYPES:
            raise ValueError(f"unknown journal type {entry['type']!r}")
        self.dir.mkdir(parents=True, exist_ok=True)
        with _lock, open(self._file(entry["ts"]), "a") as f:
            f.write(json.dumps(entry, default=str) + "\n")
        return entry

    def sync(self) -> int:
        """Copy new lines from the books' events and the recorder's _events into the journal."""
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            cur = json.loads(self.cursor_path.read_text())
        except (OSError, ValueError):
            cur = {}
        new = []
        for name, d in self.books.items():
            p = Path(d) / "events.jsonl"
            if not p.exists():
                continue
            off = cur.get(str(p), 0)
            if off > p.stat().st_size:
                off = 0
            with open(p, "rb") as f:
                f.seek(off)
                chunk = f.read()
            done = chunk.rfind(b"\n") + 1     # only whole lines
            for line in chunk[:done].splitlines():
                try:
                    j = from_paper_event(json.loads(line), name)
                except (ValueError, TypeError, AttributeError):
                    continue
                if j:
                    new.append(j)
            cur[str(p)] = off + done
        if self.raw:
            for p in sorted((self.raw / "_events").glob("*/*.jsonl.gz")):
                key = str(p)
                seen = cur.get(key, 0)
                lines = []
                try:
                    with gzip.open(p, "rt", encoding="utf-8") as fh:
                        for line in fh:
                            lines.append(line)
                except (EOFError, OSError):
                    pass
                for line in lines[seen:]:
                    try:
                        r = json.loads(line)
                        j = from_recorder_event({"ts": r["recv_ns"] / 1e9, **r["msg"]})
                    except (ValueError, KeyError):
                        continue
                    if j:
                        new.append(j)
                cur[key] = len(lines)
        for j in sorted(new, key=lambda x: x["ts"]):
            self.append(j)
        tmp = self.cursor_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur))
        tmp.replace(self.cursor_path)
        return len(new)

    # ---------- reading ----------
    def read(self, q: str = "", book: str | None = None, types: list[str] | None = None,
             start: float | None = None, end: float | None = None, limit: int = 500) -> list[dict]:
        out = []
        q = (q or "").lower()
        for p in sorted(self.dir.glob("*.jsonl"), reverse=True):
            with open(p) as f:
                rows = []
                for line in f:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
            for r in reversed(rows):
                if book and book != "all" and r.get("book") != book:
                    continue
                if types and r["type"] not in types:
                    continue
                if start and r["ts"] < start or end and r["ts"] > end:
                    continue
                if q and q not in (r.get("summary", "") + " " + (r.get("book") or "") + " " + r["type"]).lower():
                    continue
                out.append(r)
            if len(out) >= limit:
                break
        out.sort(key=lambda r: r["ts"], reverse=True)
        return out[:limit]

    @staticmethod
    def to_csv(rows: list[dict]) -> str:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time_utc", "type", "book", "source", "summary", "data_json"])
        for r in rows:
            w.writerow([datetime.fromtimestamp(r["ts"], tz=timezone.utc).isoformat(timespec="seconds"), r["type"],
                        r.get("book") or "", r.get("source", ""), r.get("summary", ""), json.dumps(r.get("data", {}), default=str)])
        return buf.getvalue()
