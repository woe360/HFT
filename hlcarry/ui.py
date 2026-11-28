"""Local dashboard: what the paper book is trading, and why.

  python -m hlcarry ui            # http://127.0.0.1:8787

It reads the paper loop's files (data/paper/*), the watcher's alerts and the
recorder's data folder, and makes read-only /info calls to Hyperliquid
(scanner, funding history, candles), cached so the page can poll freely.

Every page and /api route needs a signed-in session (see auth.py); without one
the page redirects to /login and the API answers 401.

The POST endpoints are refused unless the request comes from 127.0.0.1 with an
`X-HLCarry: 1` header (a custom header forces a CORS preflight, which this server
never answers, so other websites can't call them):
  POST /api/auth/login   start a session (local provider: this Mac only)
  POST /api/auth/logout  end it
  POST /api/kill         trips the kill switch (writes the KILL file; the paper loop
                         flattens on its next tick). Re-arming stays manual.
  POST /api/backtest     reruns the 180-day taker + maker backtest in a background
                         thread and caches it to data/backtest.json.
  POST /api/settings     theme (data/settings.json) and watcher alert settings
                         (config/local.toml [watch]). Never risk limits or keys.
"""
from __future__ import annotations

import hmac
import json
import shutil
import logging
import os
import re
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .api import InfoClient
from .auth import AuthError, make_provider
from .config import ROOT, load_config
from .books import book_dir, book_specs, migrate_legacy

log = logging.getLogger("ui")
STATIC = Path(__file__).resolve().parent / "static"


def _tail_jsonl(path: Path, n: int) -> list[dict]:
    if not path.exists():
        return []
    out: deque = deque(maxlen=n)
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass  # half-written last line
    return list(out)


def _finite(x):
    return x if isinstance(x, (int, float)) and x == x and abs(x) != float("inf") else None


class Cache:
    """TTL cache. The first fetch blocks; after that a stale value is served at once
    while one background thread refreshes it, so slow scans never stall the page."""

    def __init__(self):
        self._d: dict[str, tuple[float, object]] = {}
        self._busy: set[str] = set()
        self._g = threading.Lock()

    def _refresh(self, key: str, fn):
        try:
            val = fn()
            with self._g:
                self._d[key] = (time.time(), val)
        except Exception as e:  # noqa: BLE001 - keep serving the stale value
            log.warning("refresh %s failed: %r", key, e)
        finally:
            with self._g:
                self._busy.discard(key)

    def get(self, key: str, ttl: float, fn):
        with self._g:
            hit = self._d.get(key)
            fresh = hit and time.time() - hit[0] < ttl
            start = not fresh and key not in self._busy
            if start:
                self._busy.add(key)
        if fresh:
            return hit[1]
        if hit:
            if start:
                threading.Thread(target=self._refresh, args=(key, fn), daemon=True).start()
            return hit[1]
        if start:
            self._refresh(key, fn)
        else:  # another request is doing the first fetch; wait for it briefly
            for _ in range(300):
                time.sleep(0.05)
                with self._g:
                    if key not in self._busy:
                        break
        with self._g:
            hit = self._d.get(key)
        return hit[1] if hit else None


THEMES = ("system", "light", "dark")
# Editable from the dashboard: (type, min, max). Anything else is refused.
WATCH_FIELDS = {
    "notifications": (bool, None, None),
    "min_edge_bps": (float, 0, 500),
    "cooldown_hours": (float, 0, 168),
    "max_round_trip_cost_bps": (float, 5, 1000),
    "interval_minutes": (float, 1, 1440),
}


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    raise TypeError(f"can't write {type(v).__name__} to TOML")


def to_toml(d: dict, prefix: str = "") -> str:
    """Tiny TOML writer for our config shape: tables of scalars/lists, nested tables."""
    lines, tables = [], []
    for k, v in d.items():
        (tables if isinstance(v, dict) else lines).append((k, v))
    out = [f"{k} = {_toml_value(v)}" for k, v in lines]
    for k, v in tables:
        name = f"{prefix}.{k}" if prefix else k
        out += ["", f"[{name}]", to_toml(v, name)]
    return "\n".join(out).strip("\n") + "\n"


def validate_settings(body: dict) -> dict:
    if not isinstance(body, dict):
        raise ValueError("settings must be an object")
    extra = set(body) - {"theme", "watch"}
    if extra:
        raise ValueError(f"not editable from the dashboard: {', '.join(sorted(extra))}")
    out: dict = {}
    if "theme" in body:
        if body["theme"] not in THEMES:
            raise ValueError(f"theme must be one of {', '.join(THEMES)}")
        out["theme"] = body["theme"]
    if "watch" in body:
        w = body["watch"]
        if not isinstance(w, dict):
            raise ValueError("watch must be an object")
        bad = set(w) - set(WATCH_FIELDS)
        if bad:
            raise ValueError(f"not editable from the dashboard: watch.{', watch.'.join(sorted(bad))}")
        out["watch"] = {}
        for k, v in w.items():
            typ, lo, hi = WATCH_FIELDS[k]
            if typ is bool:
                if not isinstance(v, bool):
                    raise ValueError(f"watch.{k} must be true or false")
            else:
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
                    raise ValueError(f"watch.{k} must be a number")
                if not lo <= v <= hi:
                    raise ValueError(f"watch.{k} must be between {lo} and {hi}")
                v = float(v)
            out["watch"][k] = v
    return out


LOGS = {"recorder": "recorder.log", "watcher": "watch.log", "paper": "paper.log", "dashboard": "ui.log"}
COIN_RE = re.compile(r"^[A-Za-z0-9@/_\-]{1,24}$")
LOG_TS = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")


def _log_ts(line: str) -> float | None:
    m = LOG_TS.match(line)
    return time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) if m else None


def _tail_lines(path: Path, n: int) -> list[str]:
    if not path.exists():
        return []
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 256_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    return lines[-n:]


class Dashboard:
    def __init__(self, cfg: dict, client=None, local_toml: Path | None = None, chat_client=None):
        self.cfg = cfg
        self._chat_client = chat_client
        self._assistant = None
        self._live = None
        self._conn_tests: dict[str, dict] = {}
        if cfg.get("auth", {}).get("provider", "accounts") == "accounts":
            from .accounts import AccountsProvider, UserStore
            self.auth = AccountsProvider(UserStore(Path(cfg["recorder"]["data_dir"]).parent / "auth" / "users.json"),
                                         on_event=self._auth_event)
        else:
            self.auth = make_provider(cfg)             # "local": passwordless, trusted addresses only (tests)
        self.trusted_nets = tuple(cfg.get("auth", {}).get("trusted_networks", ["127.0.0.1/32", "::1/128"]))
        self.local_toml = Path(local_toml) if local_toml else ROOT / "config" / "local.toml"
        self._settings_lock = threading.Lock()
        if client is None:
            from .live import RecorderBackedClient
            client = RecorderBackedClient(InfoClient(cfg["network"]["env"]), cfg["recorder"]["data_dir"])
        self.client = client
        self.cache = Cache()
        pc = cfg.get("paper", {})
        migrate_legacy(cfg)   # the original single book now lives in books/carry-taker
        self.data_dir = Path(cfg["recorder"]["data_dir"])
        self.root = self.data_dir.parent              # data/
        self.default_capital = float(pc.get("equity_usd", 10_000))
        self.started_s = time.time()
        self.bt_path = self.root / "backtest.json"
        self.ui_path = self.root / "settings.json"
        self.bt_status = {"state": "idle", "started_s": None, "error": None}
        self._bt_lock = threading.Lock()

    # ---------- sources ----------
    def _scan(self):
        from .scanner import scan
        out = []
        for o in scan(self.cfg, client=self.client):
            out.append({k: _finite(v) if isinstance(v, float) else v for k, v in o.as_dict().items()})
        return {"ts": time.time(), "opps": out}

    def scan(self) -> dict:
        return self.cache.get("scan", 90, self._scan) or {"ts": None, "opps": []}

    def _funding(self, coin: str, days: int = 7):
        start = int((time.time() - days * 86400) * 1000)
        rows = self.client.funding_history(coin, start)
        return [[int(r["time"]), float(r["fundingRate"]) * 8760] for r in rows]

    def _candles(self, coin: str, hours: int = 48):
        now = int(time.time() * 1000)
        rows = self.client.candles(coin, "1h", now - hours * 3600_000, now)
        return [[r["t"], float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"])] for r in rows]

    def _pids(self, pat: str) -> list[int]:
        try:
            r = subprocess.run(["pgrep", "-f", pat], capture_output=True, text=True, timeout=3)
            return [int(x) for x in r.stdout.split()]
        except Exception:  # noqa: BLE001
            return []

    def _procs(self):
        return {"recorder": bool(self._pids("hlcarry record")), "watcher": bool(self._pids("hlcarry watch")),
                "paper": bool(self._pids("hlcarry paper"))}

    def _streams(self) -> list[dict]:
        out = []
        if self.data_dir.exists():
            for d in sorted(p for p in self.data_dir.iterdir() if p.is_dir()):
                files = list(d.glob("*/*.jsonl.gz"))
                newest = max((f.stat().st_mtime for f in files), default=0)
                out.append({"stream": d.name, "files": len(files),
                            "mb": sum(f.stat().st_size for f in files) / 1e6,
                            "age_s": time.time() - newest if newest else None})
        return out

    def _recorder_age(self):
        ages = [s["age_s"] for s in self._streams() if s["age_s"] is not None and not s["stream"].startswith("_")]
        return min(ages) if ages else None

    def _recorder_events(self) -> list[dict]:
        import gzip
        recs = []
        for path in sorted((self.data_dir / "_events").glob("*/*.jsonl.gz"))[-48:]:
            try:  # the current hour's file is still being written: read what's complete
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    for line in f:
                        try:
                            recs.append(json.loads(line))
                        except json.JSONDecodeError:
                            break
            except (EOFError, OSError):
                pass
        return [{"ts": r["recv_ns"] / 1e9, **r["msg"]} for r in recs]

    # ---------- strategy books ----------
    def book_names(self) -> list[str]:
        return [b["name"] for b in book_specs(self.cfg)]

    def _spec(self, name: str) -> dict:
        return next(b for b in book_specs(self.cfg) if b["name"] == name)

    def _sel(self, book: str | None) -> list[str]:
        names = self.book_names()
        if book in (None, "", "all"):
            return names
        if book not in names:
            raise ValueError(f"unknown book {book!r}")
        return [book]

    def _bdir(self, name: str) -> Path:
        return book_dir(self.cfg, name)

    def _snap(self, name: str) -> dict | None:
        p = self._bdir(name) / "state.json"
        try:
            return json.loads(p.read_text()) if p.exists() else None
        except (OSError, json.JSONDecodeError):
            return None

    def capital(self, book: str | None = None) -> float:
        return sum(float(self._spec(n).get("capital", self.default_capital)) for n in self._sel(book))

    def _combined(self, book: str | None = None) -> dict | None:
        """One snapshot for the selected books: sums of money, earliest start, latest save."""
        snaps = [(n, self._snap(n)) for n in self._sel(book)]
        snaps = [(n, s) for n, s in snaps if s]
        if not snaps:
            return None
        cap = lambda n, s: float(s.get("capital_usd") or self._spec(n).get("capital", self.default_capital))
        missing = [n for n in self._sel(book) if not self._snap(n)]   # not started yet: count their idle capital
        idle = sum(float(self._spec(n).get("capital", self.default_capital)) for n in missing)
        return {"saved_s": max(s["saved_s"] for _, s in snaps), "started_s": min(s["started_s"] for _, s in snaps),
                "cash": sum(s["cash"] for _, s in snaps) + idle, "equity_usd": sum(s["equity_usd"] for _, s in snaps) + idle,
                "day_start_equity_usd": sum(s["day_start_equity_usd"] for _, s in snaps) + idle,
                "capital_usd": sum(cap(n, s) for n, s in snaps) + idle, "books": [n for n, _ in snaps]}

    def events(self, n: int = 2000, book: str | None = None) -> list[dict]:
        out = []
        for name in self._sel(book):
            for e in _tail_jsonl(self._bdir(name) / "events.jsonl", n):
                e.setdefault("book", name)
                out.append(e)
        out.sort(key=lambda e: e["ts"])
        return out[-n:]

    def equity_curve(self, book: str | None = None, bucket_s: int = 300) -> list[list[float]]:
        """Sum of the selected books' equity, sampled on a common 5-minute grid (forward-filled)."""
        series = {}
        for name in self._sel(book):
            rows = _tail_jsonl(self._bdir(name) / "equity.jsonl", 20000)
            if rows:
                series[name] = [(r["ts"] // bucket_s * bucket_s, r["equity_usd"]) for r in rows]
        if not series:
            return []
        if len(series) == 1:
            return [[t, v] for t, v in next(iter(series.values()))]
        grid = sorted({t for rows in series.values() for t, _ in rows})
        out, last = [], {n: float(self._spec(n).get("capital", self.default_capital)) for n in self._sel(book)}
        idx = {n: 0 for n in series}
        for t in grid:
            for n, rows in series.items():
                while idx[n] < len(rows) and rows[idx[n]][0] <= t:
                    last[n] = rows[idx[n]][1]
                    idx[n] += 1
            out.append([t, sum(last.values())])
        return out

    # ---------- shared pieces ----------
    def _carries_sel(self, book: str | None = None) -> tuple[list[dict], float, float]:
        cs, sc, mg = [], 0.0, 0.0
        for name in self._sel(book):
            snap = self._snap(name)
            c, s_, m_ = self._carries(snap)
            for x in c:
                x["book"] = name
            cs += c
            sc += s_
            mg += m_
            for xp in (snap or {}).get("xpositions", {}).values():   # cross-venue legs count as margin on both venues
                sc += 0.0
                mg += 2 * xp["notional"] / float(self.cfg["risk"]["max_leverage"])
        return cs, sc, mg

    def xpositions(self, book: str | None = None) -> list[dict]:
        out = []
        for name in self._sel(book):
            snap = self._snap(name) or {}
            marks = snap.get("marks", {})
            for p in snap.get("xpositions", {}).values():
                sm = marks.get(f"{p['short_venue']}|{p['short_symbol']}", p["entry_short_px"])
                lm = marks.get(f"{p['long_venue']}|{p['long_symbol']}", p["entry_long_px"])
                price = p["qty"] * (p["entry_short_px"] - sm) + p["qty"] * (lm - p["entry_long_px"])
                out.append({**p, "book": name, "short_mark": sm, "long_mark": lm, "price_pnl": price,
                            "net_pnl": price + p.get("funding_usd", 0.0) - p["fees_usd"],
                            "held_h": (time.time() - p["entry_s"]) / 3600})
        return out

    def _carries(self, snap) -> tuple[list[dict], float, float]:
        now, lev = time.time(), float(self.cfg["risk"]["max_leverage"])
        carries, spot_cap, margin = [], 0.0, 0.0
        if not snap:
            return carries, spot_cap, margin
        px, fees = snap.get("prices", {}), self.cfg["fees"]
        pos = snap.get("positions", {})
        for c in snap["carries"]:
            sp = px.get(f"spot|{c['spot_coin']}", c["entry_spot_px"])
            pp = px.get(f"perp|{c['coin']}", c["entry_perp_px"])
            q = c["qty"]
            spot_pnl = q * (sp - c["entry_spot_px"])
            perp_pnl = -q * (pp - c["entry_perp_px"])
            exit_fee = q * (sp * fees["spot_taker"] + pp * fees["perp_taker"])
            sq, pq = pos.get(f"spot|{c['spot_coin']}", 0.0), pos.get(f"perp|{c['coin']}", 0.0)
            carries.append({
                **c, "spot_px": sp, "perp_px": pp, "held_h": (now - c["entry_s"]) / 3600,
                "notional": q * sp, "basis_bps": (pp - sp) / sp * 1e4 if sp else None,
                "entry_basis_bps": (c["entry_perp_px"] - c["entry_spot_px"]) / c["entry_spot_px"] * 1e4
                if c.get("entry_spot_px") else None,
                "price_pnl": spot_pnl + perp_pnl, "est_exit_fee": exit_fee,
                "net_pnl": spot_pnl + perp_pnl + c["funding_usd"] - c["entry_cost_usd"] - exit_fee,
                "spot_qty": sq, "perp_qty": pq,
                "imbalance": abs(sq + pq) / abs(pq) if pq else (0.0 if not sq else None),
            })
            spot_cap += q * sp
            margin += q * pp / lev
        return carries, spot_cap, margin

    def _kill(self) -> dict:
        kf = Path(self.cfg["risk"]["kill_switch_file"])
        return {"tripped": kf.exists(), "reason": kf.read_text().strip() if kf.exists() else "",
                "file": str(kf)}

    # ---------- the "Today" summary on Overview (plain rules, no LLM) ----------
    def _today(self, snap, carries, scan, kill, rec_age, procs, book: str | None = None) -> list[list[dict]]:
        """Lines of segments: {"t": text, "src": data-source id, "c": "pos"|"neg"}. Problems come first."""
        from datetime import datetime
        money = lambda v, d=2: ("+" if v >= 0 else "−") + "$" + f"{abs(v):,.{d}f}"
        T = lambda t, src=None, c=None: {k: v for k, v in (("t", t), ("src", src), ("c", c)) if v is not None}
        lines: list[list[dict]] = []
        lim = self.cfg["risk"]
        if kill["tripped"]:
            lines.append([T("Kill switch is tripped", "risk.limits", "neg"),
                          T(f" ({kill['reason'][:80]}). The paper loop has stopped trading; re-arm by deleting the KILL file.")])
        if rec_age is None or rec_age > 120:
            lines.append([T("Market data is stale", "system.streams", "neg"),
                          T(f": the recorder's last update was {'never' if rec_age is None else str(round(rec_age / 60)) + ' min ago'}.")])
        if snap and time.time() - snap["saved_s"] > 180:
            lines.append([T("The paper loop hasn't saved for " + str(round((time.time() - snap["saved_s"]) / 60)) + " min", "paper.equity", "neg"),
                          T(" (the Mac may have been asleep).")])
        for c in carries:
            if c.get("imbalance") is not None and c["imbalance"] > lim["max_hedge_imbalance"] / 2:
                lines.append([T(f"Hedge on {c['coin']} is off by {c['imbalance']:.1%}", "risk.limits", "neg"),
                              T(f" (limit {lim['max_hedge_imbalance']:.0%}).")])
        problems = len(lines)

        today = datetime.now(self._tz()).date().isoformat()
        row = (self.cache.get(f"daily:{book or 'all'}", 30, lambda: self._daily(book)) or {}).get(today)
        if row:
            lines.append([T("Today: "), T(money(row["net"]) + " net", "pnl.daily", "pos" if row["net"] >= 0 else "neg"),
                          T(" (funding "), T(money(row["funding"]), "carry.funding"),
                          T(", fees "), T("$" + f"{row['fees']:,.2f}", "carry.fees"),
                          T(", price "), T(money(row["price"]), "carry.price_pnl"), T(").")])
        else:
            lines.append([T("Today: no P&L recorded yet.")])

        opps = {o["coin"]: o for o in scan.get("opps", [])}
        if carries:
            for c in carries:
                hedged = c.get("imbalance") is not None and c["imbalance"] <= lim["max_hedge_imbalance"] / 2
                held = c["held_h"] / 24
                lines.append([T(f"Holding {c['coin']} carry"), T(", "), T(f"${c['notional']:,.0f} per leg", "paper.allocation"),
                              T(", " + ("hedged" if hedged else "hedge needs a look")),
                              T(f", for {held:.1f} days." if held >= 1 else f", for {c['held_h']:.0f} hours.")])
                o = opps.get(c["coin"])
                apr = o["funding_mean_apr"] if o else None
                if apr is not None and apr > 0:
                    daily = c["qty"] * c["perp_px"] * apr / 365
                    owed = c["entry_cost_usd"] + c["est_exit_fee"] - c["funding_usd"]
                    tail = (f"; the trading fees are paid back in about {owed / daily:.0f} days." if owed > 0
                            else "; the trading fees are already paid back.")
                    lines.append([T("Funding "), T(f"{apr:.1%} APR", "scanner.funding_avg"), T(f" on {c['coin']} (72h average)"), T(tail)])
                elif apr is not None:
                    lines.append([T(f"Funding on {c['coin']} has turned negative", "scanner.funding_avg", "neg"),
                                  T("; the paper loop exits once the minimum hold has passed.")])
        else:
            best = max(scan.get("opps", []), key=lambda o: o["funding_mean_apr"], default=None)
            lines.append([T("Flat: nothing clears costs right now"),
                          T(f"; the closest is {best['coin']} at " if best else "."),
                          *([T(f"{best['funding_mean_apr']:.1%} APR", "scanner.funding_avg"), T(" average funding.")] if best else [])])
        if book in (None, "", "all") and len(self.book_names()) > 1:
            parts = [T("By book: ")]
            for i, n in enumerate(self.book_names()):
                s_ = self._snap(n)
                cap = float((s_ or {}).get("capital_usd") or self._spec(n).get("capital", self.default_capital))
                net = (s_["equity_usd"] - cap) if s_ else 0.0
                open_n = len((s_ or {}).get("carries", [])) + len((s_ or {}).get("xpositions", {}))
                parts += [T(("; " if i else "") + f"{n} "), T(money(net), "paper.pnl", "pos" if net > 0 else "neg" if net < 0 else None),
                          T(" (flat)" if not open_n else f" ({open_n} open)")]
            lines.append(parts + [T(".")])
        if not problems:
            live = procs.get("recorder") and procs.get("paper")
            lines.append([T("No risk alerts" + (", data live." if live else "."))])
        return lines

    # ---------- /api/state: overview + the navbar ----------
    def state(self, book: str | None = None) -> dict:
        now = time.time()
        snap = self._combined(book)
        carries, spot_cap, margin = self._carries_sel(book)
        start_equity = self.capital(book)
        scan = self.scan()
        focus = [c["coin"] for c in carries] or [o["coin"] for o in scan["opps"][:1]] or ["HYPE"]
        coin = focus[0]
        funding = {c: self.cache.get(f"f:{c}", 900, lambda c=c: self._funding(c)) or []
                   for c in dict.fromkeys(focus[:3] + [o["coin"] for o in scan["opps"][:3]])}
        equity = snap["equity_usd"] if snap else start_equity
        kill = self._kill()
        procs = self.cache.get("procs", 10, self._procs) or {}
        rec_age = self.cache.get("rec_age", 10, self._recorder_age)
        try:
            today = self._today(snap, carries, scan, kill, rec_age, procs, book)
        except Exception:  # noqa: BLE001 - the summary must never break the page
            log.exception("today summary failed")
            today = []
        return {
            "now": now,
            "today": today,
            "book": book or "all",
            "books": self.book_names(),
            "xpositions": self.xpositions(book),
            "paper": {
                "running": bool(snap),
                "saved_s": snap["saved_s"] if snap else None,
                "started_s": snap["started_s"] if snap else None,
                "equity": equity,
                "start_equity": start_equity,
                "pnl": equity - start_equity,
                "today": equity - snap["day_start_equity_usd"] if snap else 0.0,
                "cash": snap["cash"] if snap else equity,
                "allocation": {"spot": spot_cap, "margin": margin, "free": max(equity - spot_cap - margin, 0.0)},
            },
            "carries": carries,
            "equity_curve": self.equity_curve(book)[-3000:],
            "events": self.events(40, book)[::-1],
            "alerts": _tail_jsonl(self.root / "alerts.jsonl", 12)[::-1],
            "scan": scan,
            "focus": coin,
            "candles": self.cache.get(f"c:{coin}", 300, lambda: self._candles(coin)) or [],
            "funding": funding,
            "kill": kill,
            "procs": procs,
            "health": self.health_status(kill, procs, rec_age),
            "recorder_age_s": self.cache.get("rec_age", 10, self._recorder_age),
            "config": {"min_edge_bps": self.cfg["scanner"]["min_net_edge_bps"],
                       "hold_days": self.cfg.get("paper", {}).get("hold_hours", 720) / 24,
                       "notional": self.cfg["scanner"]["notional_usd"]},
        }

    # ---------- overall status (the ring around the navbar logo) ----------
    def health_status(self, kill: dict, procs: dict, rec_age: float | None) -> dict:
        """Each component as ok / warn (still running, something's off) / bad (stopped).
        The live feed is added in the browser, which is the only side that knows it."""
        now, comps = time.time(), []

        def add(cid, name, level, detail, link):
            comps.append({"id": cid, "name": name, "level": level, "detail": detail, "link": link})

        add("kill", "Kill switch", "bad" if kill.get("tripped") else "ok",
            ("Tripped: " + str(kill.get("reason", ""))[:80]) if kill.get("tripped") else "Armed, not tripped", "#risk")
        add("recorder", "Recorder", "ok" if procs.get("recorder") else "bad",
            "Running" if procs.get("recorder") else "Stopped", "#system")
        add("paper", "Paper loop", "ok" if procs.get("paper") else "bad",
            "Running" if procs.get("paper") else "Stopped", "#system")
        add("watcher", "Watcher", "ok" if procs.get("watcher") else "warn",
            "Running" if procs.get("watcher") else "Stopped (alerts paused)", "#system")
        add("data", "Market data", "ok" if rec_age is not None and rec_age <= 120 else "warn",
            "never received" if rec_age is None else f"last update {rec_age:.0f}s ago", "#system?tab=health")
        stale = []
        for n in self.book_names():
            sn = self._snap(n)
            if sn and now - sn.get("saved_s", now) > 180:
                stale.append(f"{n} ({(now - sn['saved_s']) / 60:.0f} min)")
        add("books", "Books saving", "warn" if stale else "ok",
            ("Not saving: " + ", ".join(stale)) if stale else "All books saved recently", "#strategies")
        lim = self.cfg.get("risk", {}).get("max_hedge_imbalance", 0.05)
        off = [c for n in self.book_names() for c in ((self._snap(n) or {}).get("carries") or [])
               if (c.get("imbalance") or 0) > lim / 2]
        add("hedge", "Hedges", "warn" if off else "ok",
            ("Off on " + ", ".join(sorted({c["coin"] for c in off}))) if off else "Balanced", "#risk")
        failing = [cid for cid, t in self._conn_tests.items()   # Hyperliquid is required; the others are optional
                   if t.get("state") == "degraded" or (t.get("state") == "unavailable" and cid.startswith("hyperliquid"))]
        rl = [e for e in self.events(200) if e.get("event") in ("data_error", "tick_error", "scan_error")
              and now - e["ts"] < 900 and "429" in str(e.get("error", ""))]
        level = "warn" if failing or rl else "ok"
        add("conn", "Connections", level,
            "; ".join(filter(None, [("Failing: " + ", ".join(failing)) if failing else "",
                                    f"{len(rl)} rate-limit errors in 15 min" if rl else ""])) or "No problems seen",
            "#settings?s=connections")
        broken = [n for n in self.book_names() if (self._snap(n) or {}).get("disabled")]
        add("strategies", "Strategy books", "warn" if broken else "ok",
            ("Stopped by an error: " + ", ".join(broken)) if broken else "No strategy errors", "#strategies")
        levels = [c["level"] for c in comps]
        overall = "bad" if "bad" in levels else "warn" if "warn" in levels else "ok"
        active = any((self._snap(n) or {}).get("carries") or (self._snap(n) or {}).get("pending") for n in self.book_names())
        return {"level": overall, "components": comps, "active": active}

    # ---------- /api/markets, /api/coin ----------
    def markets(self) -> dict:
        held = sorted({c["coin"] for n in self.book_names() for c in (self._snap(n) or {}).get("carries", [])})
        return {"now": time.time(), "scan": self.scan(), "held": held,
                "min_edge_bps": self.cfg["scanner"]["min_net_edge_bps"],
                "hold_days": self.cfg.get("paper", {}).get("hold_hours", 720) / 24}

    def coin(self, coin: str) -> dict:
        if not COIN_RE.match(coin or ""):
            raise ValueError("bad coin")
        return {"coin": coin,
                "funding": self.cache.get(f"f14:{coin}", 600, lambda: self._funding(coin, 14)) or [],
                "candles": self.cache.get(f"c7:{coin}", 300, lambda: self._candles(coin, 168)) or []}

    # ---------- /api/positions ----------
    def positions(self, book: str | None = None) -> dict:
        carries, _, _ = self._carries_sel(book)
        ev = self.events(book=book)
        fees = self.cfg["fees"]
        fills, funding, closed, opened = [], [], [], {}
        has_fill_events = any(e["event"] == "fill" for e in ev)
        for e in ev:
            k = e["event"]
            if k == "fill":
                fills.append({"ts": e["ts"], "coin": e["coin"], "market": e["market"], "side": e["side"],
                              "qty": e["qty"], "px": e["px"], "fee": e["fee"], "exact": True})
            elif k == "entry":
                opened[e["coin"]] = e
                if not has_fill_events:  # older loop versions logged only the entry summary
                    for mkt, coin, side, px, rate in (("spot", e["spot_coin"], "buy", e["spot_px"], fees["spot_taker"]),
                                                      ("perp", e["coin"], "sell", e["perp_px"], fees["perp_taker"])):
                        fills.append({"ts": e["ts"], "coin": coin, "market": mkt, "side": side, "qty": e["qty"],
                                      "px": px, "fee": e["qty"] * px * rate, "exact": False})
            elif k == "funding":
                funding.append({"ts": e["ts"], "coin": e["coin"], "rate_apr": e["rate"] * 8760, "usd": e["usd"]})
            elif k == "exit":
                o = opened.pop(e["coin"], {})
                basis = None
                if o and e.get("spot_px") and e.get("perp_px"):
                    q = o["qty"]
                    basis = q * (e["spot_px"] - o["spot_px"]) - q * (e["perp_px"] - o["perp_px"])
                closed.append({"coin": e["coin"], "entry_ts": o.get("ts"), "exit_ts": e["ts"],
                               "held_hours": e.get("held_hours"), "why": e.get("why"),
                               "funding_usd": e.get("funding_usd", 0.0), "fees_usd": e.get("fees_usd", 0.0),
                               "basis_usd": basis,
                               "net_usd": e.get("funding_usd", 0.0) - e.get("fees_usd", 0.0) + (basis or 0.0)})
        spos = [{**p, "book": n} for n in self._sel(book) for p in (self._snap(n) or {}).get("spositions", [])]
        return {"now": time.time(), "carries": carries, "xpositions": self.xpositions(book), "spositions": spos, "fills": fills[::-1], "funding": funding[::-1],
                "closed": closed[::-1], "exact_fills": has_fill_events,
                "totals": {"fees": sum(f["fee"] for f in fills), "funding": sum(f["usd"] for f in funding)}}

    # ---------- /api/strategies: books side by side ----------
    def strategies(self) -> dict:
        now = time.time()
        books, curves = [], {}
        starts = []
        for name in self.book_names():
            spec, snap = self._spec(name), self._snap(name)
            cap = float((snap or {}).get("capital_usd") or spec.get("capital", self.default_capital))
            eq_rows = _tail_jsonl(self._bdir(name) / "equity.jsonl", 50_000)
            series = [(r["ts"], r["equity_usd"]) for r in eq_rows]
            if snap:
                series.append((snap["saved_s"], snap["equity_usd"]))
                starts.append(snap["started_s"])
            ev = self.events(100_000, name)
            # paper deposits/withdrawals (Settings > Capital) are cash flows: take them out of the equity
            # series before measuring drawdowns and ratios, and use a time-weighted return
            flows = sorted((e["ts"], float(e.get("usd", 0))) for e in ev if e["event"] == "capital_change")
            cap0 = cap - sum(f for _, f in flows)
            if flows:
                adj, i, cum = [], 0, 0.0
                for t_, v_ in series:
                    while i < len(flows) and flows[i][0] <= t_:
                        cum += flows[i][1]
                        i += 1
                    adj.append((t_, v_ - cum))
                series = adj
            peak, mdd = cap0, 0.0
            for _, v in series:
                peak = max(peak, v)
                mdd = min(mdd, v - peak)
            daily = self._daily_book(name) if snap else {}
            equity = snap["equity_usd"] if snap else cap
            days = (now - snap["started_s"]) / 86400 if snap else 0.0
            from .metrics import compute as compute_metrics, twr
            raw = [(r["ts"], r["equity_usd"]) for r in eq_rows] + ([(snap["saved_s"], snap["equity_usd"])] if snap else [])
            ret = twr(raw, flows, cap0) if flows else (equity - cap) / cap
            closed_holds = [e.get("held_hours") for e in ev if e["event"] == "exit" and e.get("held_hours") is not None]
            traded = sum(abs(e.get("qty", 0) * e.get("px", 0)) for e in ev if e["event"] == "fill")
            gross = sum(abs(q) * (snap or {}).get("prices", {}).get(k, 0.0) for k, q in (snap or {}).get("positions", {}).items())
            gross += sum(2 * p["notional"] for p in (snap or {}).get("xpositions", {}).values())
            f_ = self.cfg["fees"]
            rt_fees = sum(c["entry_cost_usd"] + c["qty"] * (c["entry_spot_px"] * f_["spot_taker"] + c["entry_perp_px"] * f_["perp_taker"])
                          for c in (snap or {}).get("carries", []))
            rt_fees += sum(2 * p["fees_usd"] for p in (snap or {}).get("xpositions", {}).values())
            open_funding = sum(c.get("funding_usd", 0) for c in (snap or {}).get("carries", [])) + \
                sum(p.get("funding_usd", 0) for p in (snap or {}).get("xpositions", {}).values())
            mt = compute_metrics(
                cap0, series, [daily[k] for k in sorted(daily)], now=now, started_s=snap["started_s"] if snap else None,
                funding=sum(r["funding"] for r in daily.values()), fees=sum(r["fees"] for r in daily.values()),
                open_flags=[(r["ts"], r.get("open", 0)) for r in eq_rows], closed_hold_hours=closed_holds,
                traded_notional=traded, imbalances=[r["imbalance"] for r in eq_rows if r.get("open") and "imbalance" in r],
                gross_exposure=gross, round_trip_fees=rt_fees,
                risk_free_rate=float(self.cfg.get("metrics", {}).get("risk_free_rate", 0.0)))
            mt["payback_progress"] = open_funding / rt_fees if rt_fees > 0 else None   # open positions: funding vs in + out fees
            mt["return"] = ret
            mt["net_flows"] = sum(f for _, f in flows)
            # "income" for fees-vs-income: funding for carry-type books, spread captured for market makers,
            # gross P&L before fees for everything else. No positive income yet -> "—".
            strat_name = spec.get("strategy", "carry")
            fees_tot = sum(r["fees"] for r in daily.values())
            funding_tot = sum(r["funding"] for r in daily.values())
            if strat_name in ("carry", "xvenue", "plugin:carry_rotate", "plugin:funding_spike") or spec.get("type") in ("carry", "xvenue"):
                income, income_kind = funding_tot, "funding"
            elif strat_name.startswith("plugin:market_maker"):
                income, income_kind = float(((snap or {}).get("stats_view") or {}).get("spread_captured_usd") or 0.0), "spread captured"
            else:
                income, income_kind = (equity - cap) + fees_tot, "gross P&L before fees"
            mt["income"], mt["income_kind"] = income, income_kind
            mt["fees_pct_gross"] = fees_tot / income if income > 0 else None
            mt["cost_coverage"] = income / fees_tot if income > 0 and fees_tot > 0 else None
            n_fills = sum(e["event"] == "fill" for e in ev)
            fill_ts = sorted(e["ts"] for e in ev if e["event"] == "fill")
            n_fills += 2 * sum(1 for e in ev if e["event"] == "entry" and not any(abs(t - e["ts"]) < 5 for t in fill_ts)
                               and strat_name == "carry")    # entries logged before fill events existed: 2 legs each
            mt["trades"] = n_fills
            books.append({
                "metrics": mt,
                "name": name, "strategy": spec.get("strategy", "carry"), "entry_mode": spec.get("entry_mode"),
                "label": (snap or {}).get("label") or spec.get("label") or "",
                "aggressive": bool((snap or {}).get("aggressive") or spec.get("aggressive")),
                "risk_note": (snap or {}).get("risk_note") or "",
                "kind": "user" if spec.get("user") else "builder" if spec.get("builder") else "built-in",
                "type": spec.get("type"), "paused": bool(spec.get("paused")),
                "disabled": (snap or {}).get("disabled") or spec.get("load_error"),
                "pausable": spec.get("strategy", "carry") not in ("carry", "xvenue") or bool(spec.get("builder")),
                "stats": (snap or {}).get("stats_view") or {}, "report": (snap or {}).get("report") or {},
                "liquidated": bool((snap or {}).get("liquidated")),
                "running": bool(snap), "capital": cap, "equity": equity, "net": equity - cap,
                "funding": sum(r["funding"] for r in daily.values()), "fees": sum(r["fees"] for r in daily.values()),
                "price": sum(r["price"] for r in daily.values()), "return": ret,
                "apr": ret / days * 365 if days >= 1 else None, "max_drawdown": mdd, "max_drawdown_pct": mdd / cap,
                "trades": n_fills, "round_trips": sum(e["event"] == "exit" for e in ev),
                "fees_saved": sum(e.get("fees_saved_usd", 0) or 0 for e in ev if e["event"] == "entry"),
                "open": len((snap or {}).get("carries", [])) + len((snap or {}).get("xpositions", {}))
                        + len({p["coin"].replace(" spot", "") for p in (snap or {}).get("spositions", [])}),
                "pending": len((snap or {}).get("pending", [])) + len((snap or {}).get("orders", [])),
                "days_running": days, "days_of_evidence": len(daily), "started_s": snap["started_s"] if snap else None,
            })
            step = max(1, len(series) // 600)
            curves[name] = [[t, (v - cap0) / cap0] for t, v in series[::step]]
        common = max(starts) if starts else None
        for b in books:   # fair comparison: P&L since every book was running
            pts = [p for p in curves.get(b["name"], []) if common is None or p[0] >= common]
            b["since_common"] = (pts[-1][1] - pts[0][1]) * b["capital"] if len(pts) >= 2 else 0.0
        quality = None
        if common:
            try:
                quality = self.health().window_quality(common, now)
            except Exception:  # noqa: BLE001
                quality = None
        from .books import removed_books
        removed = [{"name": n, **i, "net": (i.get("equity_at_removal") or 0) - (i.get("capital") or 0) if i.get("equity_at_removal") else None}
                   for n, i in sorted(removed_books().items(), key=lambda kv: -kv[1].get("ts", 0))]
        return {"now": now, "books": books, "curves": curves, "common_start": common, "data_quality": quality, "removed": removed,
                "note": "Same live data and the same scan for every book. Fewer than 14 days of evidence is too early to call a winner."}

    # ---------- strategy builder ----------
    def _coins(self) -> list[str]:
        def get():
            meta, _ = self.client.perp_meta_and_ctxs()
            return [u["name"] for u in meta["universe"] if not u.get("isDelisted")]
        try:
            allc = self.cache.get("coins", 600, get) or []
        except Exception:  # noqa: BLE001
            allc = []
        rec = list(self.cfg["recorder"].get("coins", []))
        return rec + sorted(c for c in allc if c not in rec)

    def strategy_catalog(self) -> dict:
        from .strategies.rules import METRICS, OPS, TYPES, load_specs
        from .strategies.loader import discover
        return {"metrics": METRICS, "ops": list(OPS), "types": TYPES, "coins": self._coins(),
                "recorded": list(self.cfg["recorder"].get("coins", [])), "max_leverage": 5,
                "specs": {s.get("name"): s for s in load_specs()},
                "user_files": [str(p) for p in discover()],
                "names": self.book_names()}

    def _strategy_validate(self, body: dict, editing: str | None = None):
        from .strategies.rules import validate
        taken = set(self.book_names()) - ({editing} if editing else set())
        return validate(body.get("spec") or {}, self._coins() or None, taken)

    def strategy_validate(self, body: dict) -> dict:
        spec, errors = self._strategy_validate(body, body.get("editing"))
        return {"ok": not errors, "errors": errors, "spec": spec}

    def strategy_backtest(self, body: dict) -> dict:
        from .strategies.backtest import backtest
        spec, errors = self._strategy_validate(body, body.get("editing"))
        errors = [e for e in errors if e["field"] != "name"]          # a backtest doesn't need a free name yet
        if errors:
            return {"ok": False, "errors": errors}
        days = int(max(7, min(180, float(body.get("days", 30)))))
        return backtest(spec, self.client, days=days, raw_dir=self.data_dir, fees=self.cfg["fees"])

    def strategy_save(self, body: dict, session=None) -> dict:
        from .strategies.rules import spec_dir
        editing = body.get("editing")
        spec, errors = self._strategy_validate(body, editing)
        if errors:
            return {"ok": False, "errors": errors}
        if editing and editing != spec["name"]:
            return {"ok": False, "errors": [{"field": "name", "msg": "a book can't be renamed; duplicate it instead"}]}
        d = spec_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{spec['name']}.json"
        old = json.loads(p.read_text()) if p.exists() else None
        p.write_text(json.dumps(spec, indent=1))
        from .books import _SPEC_CACHE
        _SPEC_CACHE.clear()
        self.journal().append({"type": "settings_change", "source": "dashboard", "book": spec["name"],
                               "summary": f"strategy {spec['name']} {'updated' if old else 'created'} ({spec['type']})"
                               + (f" by {session.name}" if session else ""), "data": {"old": old, "new": spec}})
        return {"ok": True, "spec": spec, "note": "The paper loop starts it within 30 seconds."}

    def strategy_action(self, body: dict, session=None) -> dict:
        from .books import _SPEC_CACHE, set_paused
        from .strategies.rules import spec_dir
        name, action = str(body.get("name", "")), body.get("action")
        specs = {s["name"]: s for s in book_specs(self.cfg)}
        if name not in specs and action != "restore":
            raise ValueError("no such book")
        sp = specs.get(name, {})
        p = spec_dir() / f"{name}.json"
        who = f" by {session.name}" if session else ""
        if action in ("pause", "resume"):
            if sp.get("strategy", "carry") in ("carry", "xvenue") and not sp.get("builder"):
                raise ValueError("the original carry and cross-venue books can't be paused here; use the kill switch")
            if sp.get("builder") and p.exists():
                raw = json.loads(p.read_text())
                raw["paused"] = action == "pause"
                p.write_text(json.dumps(raw, indent=1))
                _SPEC_CACHE.clear()
            else:
                set_paused(name, action == "pause")
            self.journal().append({"type": "settings_change", "source": "dashboard", "book": name,
                                   "summary": f"book {name} {'paused' if action == 'pause' else 'resumed'}{who}", "data": {}})
            return {"ok": True}
        if action == "duplicate":
            if not p.exists():
                raise ValueError("only builder strategies can be duplicated")
            raw = json.loads(p.read_text())
            base, i = f"{name}-copy", 2
            new = base
            while new in specs:
                new, i = f"{base}-{i}", i + 1
            raw.update({"name": new[:40], "paused": True})
            (spec_dir() / f"{raw['name']}.json").write_text(json.dumps(raw, indent=1))
            _SPEC_CACHE.clear()
            return {"ok": True, "name": raw["name"]}
        if action in ("delete", "remove"):
            if body.get("confirm") != name:
                raise ValueError("type the book's name to confirm")
            from .books import paper_root, set_removed
            ts = int(time.time())
            archive = paper_root(self.cfg) / "archive" / f"{name}-{ts}"
            archive.mkdir(parents=True, exist_ok=True)
            spec_file = None
            if p.exists():                                   # builder strategy: its spec goes with the archive
                spec_file = str(p)
                shutil.move(str(p), str(archive / "spec.json"))
            elif sp.get("user") and sp.get("strategy", "").startswith("user:"):
                src = Path(sp["strategy"].split(":", 1)[1])
                if src.exists():
                    spec_file = str(src)
                    shutil.move(str(src), str(archive / src.name))
            snap = self._snap(name) or {}
            set_removed(name, {"ts": ts, "archive": str(archive), "spec_file": spec_file, "kind": "builder" if sp.get("builder") else "user" if sp.get("user") else "built-in", "equity_at_removal": snap.get("equity_usd"),
                               "capital": snap.get("capital_usd")})
            set_paused(name, False)
            self.journal().append({"type": "settings_change", "source": "dashboard", "book": name,
                                   "summary": f"book {name} removed{who}; its paper positions are closed at market and its history archived",
                                   "data": {"archive": str(archive)}})
            return {"ok": True, "archive": str(archive)}
        if action == "restore":
            from .books import removed_books, set_removed
            info = removed_books().get(name)
            if not info:
                raise ValueError("that book isn't in the archive")
            arch = Path(info["archive"])
            if info.get("spec_file") and (arch / "spec.json").exists():
                Path(info["spec_file"]).parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(arch / "spec.json"), info["spec_file"])
            elif info.get("spec_file") and (arch / Path(info["spec_file"]).name).exists():
                shutil.move(str(arch / Path(info["spec_file"]).name), info["spec_file"])
            dest = self._bdir(name)
            resumed = False
            if (arch / "state.json").exists() and not dest.exists():
                st = json.loads((arch / "state.json").read_text())
                flat = not any(abs(v) > 1e-9 for v in (st.get("positions") or {}).values()) and not st.get("xpositions")
                if flat:                                     # it was closed out on removal: carry on with its history
                    dest.mkdir(parents=True, exist_ok=True)
                    for f in arch.iterdir():
                        if f.name not in ("spec.json",) and not f.name.endswith(".py"):
                            shutil.move(str(f), str(dest / f.name))
                    resumed = True
            set_removed(name, None)
            self.journal().append({"type": "settings_change", "source": "dashboard", "book": name,
                                   "summary": f"book {name} restored{who}" + (" with its history" if resumed else ", starting fresh"), "data": {}})
            return {"ok": True, "resumed": resumed}
        raise ValueError("action must be pause, resume, duplicate, remove or restore")

    # ---------- paper capital (admin) ----------
    CAPITAL_BEGIN = "# >>> managed by the dashboard: paper capital (Settings > Capital). Edits here are overwritten."
    CAPITAL_END = "# <<< end of dashboard-managed paper capital"

    def _capital_cfg(self) -> dict:
        try:
            import tomllib
            txt = self.local_toml.read_text() if self.local_toml.exists() else ""
            return (tomllib.loads(txt).get("paper", {}) or {}).get("capital", {}) or {}
        except (OSError, ValueError):
            return {}

    def _write_capital(self, cap: dict) -> None:
        """Rewrite only the managed block of config/local.toml; everything else in the file is kept."""
        import tomllib
        txt = self.local_toml.read_text() if self.local_toml.exists() else ""
        if self.CAPITAL_BEGIN in txt:
            a, rest = txt.split(self.CAPITAL_BEGIN, 1)
            b = rest.split(self.CAPITAL_END, 1)[1] if self.CAPITAL_END in rest else ""
            txt = (a.rstrip() + "\n" + b.lstrip()).strip() + "\n"
        lines = [self.CAPITAL_BEGIN, "[paper.capital]"]
        if cap.get("total_cap_usd") is not None:
            lines.append(f"total_cap_usd = {float(cap['total_cap_usd'])}")
        for name, o in sorted((cap.get("books") or {}).items()):
            lines.append(f'[paper.capital.books."{name}"]')
            for k in ("capital", "max_notional_usd", "max_daily_loss_usd"):
                if o.get(k) is not None:
                    lines.append(f"{k} = {float(o[k])}")
        lines.append(self.CAPITAL_END)
        new = (txt.rstrip() + "\n\n" if txt.strip() else "") + "\n".join(lines) + "\n"
        tomllib.loads(new)                                    # never write a file that wouldn't parse
        self.local_toml.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.local_toml.with_suffix(".tmp")
        tmp.write_text(new)
        os.replace(tmp, self.local_toml)
        self.cfg.setdefault("paper", {})["capital"] = cap
        from .books import _SPEC_CACHE
        _SPEC_CACHE.clear()

    def capital_view(self) -> dict:
        cap = self._capital_cfg()
        self.cfg.setdefault("paper", {})["capital"] = cap
        from .books import _SPEC_CACHE
        _SPEC_CACHE.clear()
        rows = []
        for name in self.book_names():
            sp, snap = self._spec(name), self._snap(name) or {}
            lim = {**self.cfg["risk"], **(sp.get("limits") or {})}
            gross = sum(abs(q) * snap.get("prices", {}).get(k, 0.0) for k, q in snap.get("positions", {}).items())
            gross += sum(2 * p["notional"] for p in snap.get("xpositions", {}).values())
            eq = snap.get("equity_usd", float(sp.get("capital", self.default_capital)))
            rows.append({"name": name, "capital": float(sp.get("capital", self.default_capital)), "equity": eq,
                         "booked_capital": snap.get("capital_usd"), "gross": gross,
                         "max_leverage": float(lim.get("max_leverage", 2)),
                         "max_notional_usd": float(lim.get("max_notional_per_coin_usd", 0)),
                         "max_daily_loss_usd": float(lim.get("max_daily_loss_usd", 0)),
                         "withdrawable": max(0.0, min(float(sp.get("capital", 0)) - 100, eq - gross / max(1.0, float(lim.get("max_leverage", 2)))))})
        total = sum(r["capital"] for r in rows)
        return {"paper": True, "total_capital": total, "total_equity": sum(r["equity"] for r in rows),
                "total_cap_usd": cap.get("total_cap_usd"), "books": rows}

    def capital_action(self, body: dict, session=None) -> dict:
        who = getattr(session, "username", "") or getattr(session, "name", "")
        view = self.capital_view()
        books = {r["name"]: r for r in view["books"]}
        cap = self._capital_cfg()
        cap.setdefault("books", {})
        action = body.get("action")

        def amount():
            try:
                a = float(body.get("amount"))
            except (TypeError, ValueError):
                raise ValueError("amount must be a number")
            if not (0 < a <= 10_000_000):
                raise ValueError("amount must be between $0 and $10,000,000")
            return round(a, 2)

        def book(key="book"):
            n = body.get(key)
            if n not in books:
                raise ValueError("pick a book")
            return n

        def set_cap(n, value):
            cap["books"].setdefault(n, {})["capital"] = round(value, 2)

        changes = []
        if action in ("deposit", "withdraw", "move"):
            a = amount()
            src = book()
            if action in ("withdraw", "move") and a > books[src]["withdrawable"] + 1e-6:
                raise ValueError(f"at most ${books[src]['withdrawable']:,.2f} can come out of {src} now (open positions need margin, "
                                 "and a book keeps at least $100)")
            if action == "deposit":
                total_after = view["total_capital"] + a
                if cap.get("total_cap_usd") is not None and total_after > float(cap["total_cap_usd"]) + 1e-6:
                    raise ValueError(f"that would take total paper capital to ${total_after:,.0f}, over the ${float(cap['total_cap_usd']):,.0f} cap")
                set_cap(src, books[src]["capital"] + a)
                changes.append(f"{src} capital ${books[src]['capital']:,.2f} → ${books[src]['capital'] + a:,.2f} (+${a:,.2f} paper deposit)")
            elif action == "withdraw":
                set_cap(src, books[src]["capital"] - a)
                changes.append(f"{src} capital ${books[src]['capital']:,.2f} → ${books[src]['capital'] - a:,.2f} (−${a:,.2f} paper withdrawal)")
            else:
                dst = book("to")
                if dst == src:
                    raise ValueError("pick two different books")
                set_cap(src, books[src]["capital"] - a)
                set_cap(dst, books[dst]["capital"] + a)
                changes.append(f"moved ${a:,.2f}: {src} ${books[src]['capital']:,.2f} → ${books[src]['capital'] - a:,.2f}, "
                               f"{dst} ${books[dst]['capital']:,.2f} → ${books[dst]['capital'] + a:,.2f}")
        elif action == "total_cap":
            v = body.get("total_cap_usd")
            old = cap.get("total_cap_usd")
            if v in (None, ""):
                cap.pop("total_cap_usd", None)
            else:
                v = float(v)
                if v < view["total_capital"] - 1e-6:
                    raise ValueError(f"the cap can't be below the ${view['total_capital']:,.0f} already allocated")
                cap["total_cap_usd"] = v
            fmt = lambda x: "none" if x is None else f"${float(x):,.0f}"
            changes.append(f"total paper capital cap {fmt(old)} → {fmt(cap.get('total_cap_usd'))}")
        elif action == "limits":
            n = book()
            o = cap["books"].setdefault(n, {})
            for k, lo, hi in (("max_notional_usd", 10, 10_000_000), ("max_daily_loss_usd", 1, 10_000_000)):
                if body.get(k) not in (None, ""):
                    v = float(body[k])
                    if not lo <= v <= hi:
                        raise ValueError(f"{k.replace('_', ' ')} must be between {lo:,} and {hi:,}")
                    changes.append(f"{n} {k.replace('_usd', '').replace('_', ' ')} ${books[n][k]:,.0f} → ${v:,.0f}")
                    o[k] = v
        else:
            raise ValueError("action must be deposit, withdraw, move, total_cap or limits")
        self._write_capital(cap)
        for c in changes:
            self.journal().append({"type": "capital", "source": "dashboard", "book": body.get("book"),
                                   "summary": f"{c} by {who} (paper)", "data": {"action": action, "by": who}})
        return {"ok": True, "changes": changes, "note": "The paper loop applies it within 30 seconds, as a cash flow (not P&L)."}

    # ---------- leverage lab ----------
    def lab(self) -> dict:
        p = self.root / "leverage_lab.json"
        try:
            res = json.loads(p.read_text())
        except (OSError, ValueError):
            res = None
        return {"result": res, "running": bool(getattr(self, "_lab_thread", None) and self._lab_thread.is_alive()),
                "error": getattr(self, "_lab_error", None)}

    def lab_run(self) -> dict:
        if getattr(self, "_lab_thread", None) and self._lab_thread.is_alive():
            return {"ok": True, "running": True}
        def job():
            from .strategies.lab import run_and_save
            self._lab_error = None
            try:
                run_and_save(self.cfg, self.client.client if hasattr(self.client, "client") else self.client, self.root / "leverage_lab.json")
            except Exception as e:  # noqa: BLE001
                self._lab_error = repr(e)
        self._lab_thread = threading.Thread(target=job, daemon=True, name="leverage-lab")
        self._lab_thread.start()
        return {"ok": True, "running": True}

    # ---------- data health, journal, summaries, backups ----------
    def health(self):
        from .health import Health
        if getattr(self, "_health", None) is None:
            self._health = Health(self.data_dir)
        return self._health

    def _resumes(self) -> list[tuple[float, float]]:
        return [(e["ts"], e["gap_minutes"]) for e in self.events(100_000) if e["event"] == "resumed" and e.get("gap_minutes")]

    def health_report(self, days: int = 7) -> dict:
        days = max(1, min(int(days or 7), 31))
        return self.cache.get(f"health:{days}", 60, lambda: self.health().report(days, self._resumes())) or {}

    def journal(self):
        from .journal import Journal
        if getattr(self, "_journal", None) is None:
            self._journal = Journal(self.root / "journal", {n: self._bdir(n) for n in self.book_names()}, self.data_dir)
        return self._journal

    def journal_rows(self, q: dict) -> list[dict]:
        j = self.journal()
        j.sync()
        types = [t for t in (q.get("type") or "").split(",") if t]
        parse = lambda v: datetime.fromisoformat(v).timestamp() if v else None
        from datetime import datetime
        return j.read(q.get("q", ""), q.get("book"), types or None, parse(q.get("from")),
                      (parse(q.get("to")) + 86400) if q.get("to") else None, min(int(q.get("limit", 500)), 5000))

    def journal_api(self, q: dict) -> dict:
        from .journal import TYPES
        rows = self.journal_rows(q)
        return {"now": time.time(), "rows": rows, "types": TYPES, "books": self.book_names(), "count": len(rows)}

    def latest_summary(self) -> dict:
        from .summary import latest
        return {"summary": latest(self.root)}

    def backup_status(self) -> dict | None:
        from .backup import read_status
        return read_status(self.root.parent if self.root.name == "data" else self.root)

    # ---------- /api/connections ----------
    def connections(self) -> dict:
        from . import connections as C
        rows = []
        for c in C.REGISTRY:
            try:
                st = c.status(self)
            except Exception as e:  # noqa: BLE001
                st = {"state": "degraded", "detail": f"status check failed: {e!r}"[:160]}
            last = self._conn_tests.get(c.id)
            if st.get("state") == "not checked" and last:
                st = {**last, "last_ok_s": last["ts"] if last.get("state") == "connected" else None}
            rows.append(C.describe(c, {**st, "last_test": last}))
        return {"now": time.time(), "connections": rows, "future": C.FUTURE,
                "note": "Trading keys, when they come, must be trade-only (no withdrawals) and live outside the repo."}

    def test_connection(self, conn_id: str) -> dict:
        from . import connections as C
        c = C.get(conn_id)
        try:
            res = c.test(self)
        except Exception as e:  # noqa: BLE001
            res = {"state": "unavailable", "detail": repr(e)[:160]}
        res["ts"] = time.time()
        prev = self._conn_tests.get(c.id, {}).get("state")
        self._conn_tests[c.id] = res
        if prev != res.get("state"):
            try:
                self.journal().append({"type": "connection", "source": "dashboard", "summary": f"{c.name}: {res.get('state')} ({res.get('detail', '')[:100]})"})
            except Exception:  # noqa: BLE001
                pass
        return C.describe(c, res)

    def xvenue(self) -> dict:
        from .venues import xscan
        res = self.cache.get("xvenue", 300, lambda: xscan(self.cfg, self.client.client if hasattr(self.client, "client") else self.client))
        return res or {"ts": None, "status": {}, "rows": []}

    # ---------- /api/risk ----------
    def _book_limits(self, name: str) -> list[dict]:
        snap = self._snap(name)
        spec = self._spec(name)
        r = {**self.cfg["risk"], **spec.get("limits", {})}
        carries, _, _ = self._carries(snap)
        prices, pos = (snap or {}).get("prices", {}), (snap or {}).get("positions", {})
        per = {k: abs(q * prices.get(k, 0.0)) for k, q in pos.items()}
        for p in (snap or {}).get("xpositions", {}).values():
            per[f"{p['short_venue']}|{p['short_symbol']}"] = p["notional"]
            per[f"{p['long_venue']}|{p['long_symbol']}"] = p["notional"]
        gross = sum(per.values())
        equity = snap["equity_usd"] if snap else float(spec.get("capital", self.default_capital))
        daily = equity - snap["day_start_equity_usd"] if snap else 0.0
        pre = f"{name} · " if len(self.book_names()) > 1 else ""
        return [
            {"name": pre + "Largest single leg", "used": max(per.values(), default=0.0), "limit": r["max_notional_per_coin_usd"],
             "unit": "usd", "detail": max(per, key=per.get).replace("|", " ") if per else "none", "book": name},
            {"name": pre + "Gross notional", "used": gross, "limit": r["max_gross_notional_usd"], "unit": "usd", "book": name},
            {"name": pre + "Leverage", "used": gross / equity if equity > 0 else 0.0, "limit": r["max_leverage"], "unit": "x", "book": name},
            {"name": pre + "Daily loss", "used": max(-daily, 0.0), "limit": r["max_daily_loss_usd"], "unit": "usd",
             "detail": "trips the kill switch", "book": name},
        ] + [{"name": f"{pre}Hedge imbalance {c['coin']}", "used": c["imbalance"] if c["imbalance"] is not None else 1.0,
              "limit": r["max_hedge_imbalance"], "unit": "pct", "detail": "trips the kill switch", "book": name} for c in carries]

    def risk(self, book: str | None = None) -> dict:
        r = self.cfg["risk"]
        limits = [l for n in self._sel(book) for l in self._book_limits(n)]
        risky = {"kill_switch", "health_fail", "entry_rejected", "exit_failed", "data_error", "tick_error", "scan_error", "maker_cancelled"}
        hist = []
        for n in self._sel(book):
            hist += [{"ts": e["ts"], "imbalance": e["imbalance"], "book": n}
                     for e in _tail_jsonl(self._bdir(n) / "equity.jsonl", 3000) if "imbalance" in e]
        hist.sort(key=lambda x: x["ts"])
        return {"now": time.time(), "kill": self._kill(), "limits": limits,
                "events": [e for e in self.events(book=book) if e["event"] in risky][::-1][:100],
                "imbalance_history": hist, "orders_per_minute": r["max_orders_per_minute"]}

    def trip_kill(self, reason: str) -> dict:
        from .risk import KillSwitch
        ks = KillSwitch(self.cfg["risk"]["kill_switch_file"])
        if not ks.path.exists():
            ks.trip(reason[:200] or "dashboard")
            try:
                self.journal().append({"type": "kill_switch", "source": "dashboard", "summary": f"kill switch tripped: {reason[:200]}"})
            except Exception:  # noqa: BLE001
                log.exception("journal write failed")
        return self._kill()

    # ---------- /api/backtest ----------
    def backtest(self) -> dict:
        cached = json.loads(self.bt_path.read_text()) if self.bt_path.exists() else None
        return {"now": time.time(), "status": dict(self.bt_status), "result": cached}

    def start_backtest(self, days: float = 180) -> dict:
        with self._bt_lock:
            if self.bt_status["state"] == "running":
                return self.backtest()
            self.bt_status = {"state": "running", "started_s": time.time(), "error": None}
        threading.Thread(target=self._run_backtest, args=(days,), daemon=True).start()
        return self.backtest()

    def _run_backtest(self, days: float) -> None:
        from dataclasses import asdict

        from .backtest import run
        try:
            coins = self.cfg["recorder"]["coins"]
            res = {}
            for mode in ("taker", "maker"):
                for attempt in range(3):
                    try:
                        out = run(self.cfg, coins, days, maker=(mode == "maker"), client=self.client)
                        break
                    except RuntimeError:  # info client gave up (usually HTTP 429); back off and retry
                        if attempt == 2:
                            raise
                        time.sleep(15 * (attempt + 1))
                res[mode] = {c: [asdict(r) | {"time_in_market": r.time_in_market} for r in rows]
                             for c, rows in out.items()}
            try:
                from .maker import backtest as maker_bt
                apr = {o["coin"]: o["funding_mean_apr"] for o in self.scan().get("opps", [])}
                res["maker_entry"] = maker_bt(self.data_dir, coins, self.cfg["fees"], self.cfg["scanner"]["notional_usd"],
                                              every_s=600, funding_apr=apr)
            except Exception as e:  # noqa: BLE001
                log.warning("maker-entry backtest failed: %r", e)
            payload = {"ts": time.time(), "days": days, "coins": coins, **res}
            tmp = self.bt_path.with_suffix(".tmp")
            self.bt_path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload))
            tmp.replace(self.bt_path)
            self.bt_status = {"state": "done", "started_s": self.bt_status["started_s"], "error": None}
        except Exception as e:  # noqa: BLE001
            log.exception("backtest failed")
            self.bt_status = {"state": "error", "started_s": self.bt_status["started_s"], "error": repr(e)}

    # ---------- /api/system, /api/log ----------
    def system(self) -> dict:
        now = time.time()
        snap = self._combined()
        rec_ev = self._recorder_events()
        day_ago = now - 86400
        watch_scan = None
        for line in reversed(_tail_lines(self.root / "watch.log", 400)):
            if "scan done" in line:
                watch_scan = _log_ts(line)
                break
        streams = self._streams()
        rec_age = min((s["age_s"] for s in streams if s["age_s"] is not None and not s["stream"].startswith("_")),
                      default=None)
        procs = {
            "recorder": {"pids": self._pids("hlcarry record"), "last_data_age_s": rec_age,
                         "reconnects_24h": sum(1 for e in rec_ev if e.get("event") == "ws_connected" and e["ts"] > day_ago),
                         "stale_24h": sum(1 for e in rec_ev if e.get("event") == "ws_stale" and e["ts"] > day_ago)},
            "watcher": {"pids": self._pids("hlcarry watch"), "last_scan_age_s": now - watch_scan if watch_scan else None},
            "paper": {"pids": self._pids("hlcarry paper"), "state_age_s": now - snap["saved_s"] if snap else None},
            "dashboard": {"pids": [os.getpid()], "uptime_s": now - self.started_s},
        }
        usage = []
        for f in sorted((self.root / "api_usage").glob("*.json")):
            try:
                u = json.loads(f.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            u["age_s"] = now - u.get("ts", 0)
            usage.append(u)
        c = self.cfg
        return {
            "now": now, "procs": procs, "streams": streams, "api_usage": usage, "backup": self.backup_status(),
            "services": self.cache.get("svc", 10, self._services) or [],
            # Always-on programs only; CLI runs are occasional.
            "api_budget_total": sum(float(c.get("api", {}).get(k, 0)) for k in ("recorder", "paper", "watcher", "dashboard")),
            "recorder_events": rec_ev[-30:][::-1],
            "logs": [k for k, f in LOGS.items() if (self.root / f).exists()],
            "config": {"network": c["network"]["env"], "fees": c["fees"], "risk": c["risk"],
                       "scanner": {k: v for k, v in c["scanner"].items() if k != "spot_aliases"},
                       "spot_aliases": c["scanner"].get("spot_aliases", {}),
                       "paper": c.get("paper", {}), "watch": c.get("watch", {}),
                       "recorder": {"coins": c["recorder"]["coins"], "channels": c["recorder"]["channels"]}},
        }

    # ---------- /api/me, /api/settings ----------
    def _auth_event(self, kind: str, summary: str = "", **data) -> None:
        try:
            self.journal().append({"type": "auth" if kind == "auth" else "settings_change", "source": "auth",
                                   "summary": summary, "data": {k: v for k, v in data.items() if k in ("user", "ip")}})
        except Exception:  # noqa: BLE001 - logging must never block a sign-in
            log.exception("could not log auth event")

    def me(self, session) -> dict:
        initials = "".join(w[0] for w in session.name.split()[:2]).upper() or "?"
        return {"user": {"id": session.user_id, "name": session.name, "initials": initials,
                         "username": getattr(session, "username", ""), "role": getattr(session, "role", "admin")},
                "csrf": getattr(session, "csrf", None), "must_setup_2fa": getattr(session, "must_setup_2fa", False),
                "provider": self.auth.name, "requires_mfa": self.auth.requires_mfa,
                "session": session.public(session.token),
                "sessions": [s.public(session.token) for s in
                             (self.auth.sessions(session.user_id) if self.auth.name == "accounts" else self.auth.sessions())],
                "theme": self._ui().get("theme", "system")}

    def _ui(self) -> dict:
        try:
            return json.loads(self.ui_path.read_text()) if self.ui_path.exists() else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def settings(self, session=None) -> dict:
        cfg = load_config(self.local_toml)
        w, p, sc = cfg.get("watch", {}), cfg.get("paper", {}), cfg["scanner"]
        return {
            "theme": self._ui().get("theme", "system"),
            "watch": {
                "notifications": bool(w.get("notifications", True)),
                "min_edge_bps": w.get("min_edge_bps", sc["min_net_edge_bps"]),
                "cooldown_hours": w.get("cooldown_hours", 6),
                "max_round_trip_cost_bps": w.get("max_round_trip_cost_bps", 60),
                "interval_minutes": w.get("interval_minutes", 15),
            },
            "watch_limits": {k: [lo, hi] for k, (_, lo, hi) in WATCH_FIELDS.items() if lo is not None},
            "paper": {"coins": "any scanner market", "notional_usd": sc["notional_usd"],
                      "equity_usd": p.get("equity_usd"), "hold_hours": p.get("hold_hours"),
                      "min_hold_hours": p.get("min_hold_hours"), "exit_apr": p.get("exit_apr"),
                      "max_open_carries": p.get("max_open_carries"), "min_net_edge_bps": sc["min_net_edge_bps"]},
            "risk": cfg["risk"],
            "security": {
                "provider": self.auth.name, "mfa": self.auth.requires_mfa,
                "keys_configured": False,
                "keys_note": "No exchange keys configured. Trading keys will be trade-only API wallets that cannot withdraw.",
            },
            "sessions": [s.public(session.token if session else None) for s in
                         (self.auth.sessions(session.user_id) if session and self.auth.name == "accounts" else self.auth.sessions())],
            "local_toml": str(self.local_toml),
        }

    def save_settings(self, body: dict, session=None) -> dict:
        upd = validate_settings(body)
        before = self.settings(session)
        changes = []
        if "theme" in upd and upd["theme"] != before["theme"]:
            changes.append(f"theme {before['theme']} → {upd['theme']}")
        for k, v in (upd.get("watch") or {}).items():
            if before["watch"].get(k) != v:
                changes.append(f"watch.{k} {before['watch'].get(k)} → {v}")
        if changes:
            try:
                self.journal().append({"type": "settings_change", "source": "dashboard",
                                       "summary": f"{getattr(session, 'name', 'someone')} changed " + "; ".join(changes),
                                       "data": {"by": getattr(session, "name", None), "changes": changes}})
            except Exception:  # noqa: BLE001
                log.exception("journal write failed")
        with self._settings_lock:
            if "theme" in upd:
                ui = self._ui()
                ui["theme"] = upd["theme"]
                self.ui_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.ui_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(ui, indent=2))
                tmp.replace(self.ui_path)
            if upd.get("watch"):
                import tomllib
                local = {}
                if self.local_toml.exists():
                    with open(self.local_toml, "rb") as f:
                        local = tomllib.load(f)
                local.setdefault("watch", {}).update(upd["watch"])
                header = "# Local overrides (git-ignored). The dashboard rewrites the [watch] table.\n\n"
                tmp = self.local_toml.with_suffix(".tmp")
                tmp.write_text(header + to_toml(local))
                tmp.replace(self.local_toml)
        return self.settings(session)

    def _services(self) -> list[dict]:
        try:
            from .services import statuses
            return statuses()
        except Exception:  # noqa: BLE001
            return []

    # ---------- /api/pnl/calendar, /api/pnl/day ----------
    def _tz(self):
        from zoneinfo import ZoneInfo
        return ZoneInfo(self.cfg.get("account", {}).get("timezone", "Europe/Vilnius"))

    def _daily_book(self, name: str) -> dict:
        from .pnl import compute_daily, merge_saved
        d = self._bdir(name)
        snap = self._snap(name)
        cap = float((snap or {}).get("capital_usd") or self._spec(name).get("capital", self.default_capital))
        fresh = compute_daily(_tail_jsonl(d / "equity.jsonl", 10_000_000), self.events(10_000_000, name), cap, self._tz(),
                              latest=(snap["saved_s"], snap["equity_usd"]) if snap else None)
        d.mkdir(parents=True, exist_ok=True)
        return merge_saved(d / "daily.json", fresh)

    def _daily(self, book: str | None = None) -> dict:
        """Daily rows for the selected books; several books are summed day by day."""
        rows: dict[str, dict] = {}
        if book in (None, "", "all"):                 # removed books keep their days up to removal in the totals
            from .books import removed_books
            from .pnl import compute_daily, local_day
            from datetime import datetime as _dt
            for name, info in removed_books().items():
                arch = Path(info.get("archive", ""))
                if not (arch / "state.json").exists():
                    continue
                try:
                    st = json.loads((arch / "state.json").read_text())
                    evs = _tail_jsonl(arch / "events.jsonl", 10_000_000)
                    dr = compute_daily(_tail_jsonl(arch / "equity.jsonl", 10_000_000), evs,
                                       float(st.get("capital_usd") or 10_000), self._tz(), latest=(st["saved_s"], st["equity_usd"]))
                except (OSError, ValueError, KeyError):
                    continue
                cut = local_day(info.get("ts", time.time()), self._tz()).isoformat()
                for day, r in dr.items():
                    if day > cut:
                        continue
                    acc = rows.setdefault(day, {"date": day, "equity": 0.0, "net": 0.0, "funding": 0.0, "fees": 0.0,
                                                "price": 0.0, "trades": 0, "books": {}})
                    for k in ("equity", "net", "funding", "fees", "price", "trades"):
                        acc[k] += r.get(k, 0) or 0
                    acc["books"][name + " (removed)"] = r["net"]
        for name in self._sel(book):
            for day, r in self._daily_book(name).items():
                acc = rows.setdefault(day, {"date": day, "equity": 0.0, "net": 0.0, "funding": 0.0, "fees": 0.0,
                                            "price": 0.0, "trades": 0, "books": {}})
                for k in ("equity", "net", "funding", "fees", "price", "trades"):
                    acc[k] += r.get(k, 0) or 0
                acc["books"][name] = r["net"]
        return rows

    def pnl_calendar(self, month: str | None = None, book: str | None = None) -> dict:
        from datetime import date, datetime
        from .pnl import month_view
        tz = self._tz()
        today = datetime.now(tz).date()
        if month:
            try:
                y, m = (int(x) for x in month.split("-"))
                date(y, m, 1)
            except (ValueError, TypeError):
                raise ValueError("month must look like 2026-11")
        else:
            y, m = today.year, today.month
        snap = self._combined(book)
        started = datetime.fromtimestamp(snap["started_s"], tz).date() if snap else None
        rows = self.cache.get(f"daily:{book or 'all'}", 30, lambda: self._daily(book)) or {}
        return {"timezone": str(tz), "book": book or "all", "books": self.book_names(),
                **month_view(rows, y, m, today, started)}

    def pnl_day(self, day: str, book: str | None = None) -> dict:
        from datetime import date, datetime
        try:
            d = date.fromisoformat(day)
        except (TypeError, ValueError):
            raise ValueError("date must look like 2026-11-26")
        tz = self._tz()
        on_day = lambda e: datetime.fromtimestamp(e["ts"], tz).date() == d
        ev = [e for e in self.events(10_000_000, book) if on_day(e)]
        row = (self.cache.get(f"daily:{book or 'all'}", 30, lambda: self._daily(book)) or {}).get(d.isoformat())
        return {"date": d.isoformat(), "row": row,
                "fills": [e for e in ev if e["event"] == "fill"],
                "entries": [e for e in ev if e["event"] in ("entry", "exit")],
                "funding": [{"ts": e["ts"], "coin": e["coin"], "rate_apr": e["rate"] * 8760, "usd": e["usd"]}
                            for e in ev if e["event"] == "funding"]}

    @property
    def live(self):
        """Subscriber to the recorder's local feed (data/live.sock); reconnects by itself."""
        if self._live is None:
            from .livefeed import LiveFeed
            self._live = LiveFeed(self.root / "live.sock").start()
        return self._live

    def live_events(self):
        from .livefeed import live_events
        return live_events(self.live)

    @property
    def assistant(self):
        if self._assistant is None:
            from .assistant import Assistant
            self._assistant = Assistant(self, client=self._chat_client)
        return self._assistant

    def log_tail(self, name: str, n: int = 50) -> dict:
        if name not in LOGS:
            raise ValueError("unknown log")
        return {"name": name, "file": str(self.root / LOGS[name]), "lines": _tail_lines(self.root / LOGS[name], n)}


PUBLIC = {("GET", "/login"), ("POST", "/api/auth/login")}


def make_handler(dash: Dashboard):
    from urllib.parse import parse_qs, urlsplit

    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

        def _send(self, code: int, body: bytes, ctype: str, headers: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _err(self, code: int, msg: str, headers: dict | None = None):
            self._send(code, json.dumps({"error": msg}).encode(), "application/json", headers)

        def _json(self, fn, code: int = 200, headers: dict | None = None):
            try:
                self._send(code, json.dumps(fn(), default=str).encode(), "application/json", headers)
            except AuthError as e:
                self._err(e.status, str(e))
            except ValueError as e:
                self._err(400, str(e))
            except Exception as e:  # noqa: BLE001
                log.exception("api failed")
                self._err(500, repr(e))

        def _stream(self, events):
            """Server-sent events: one `data: {json}` line per event, then close."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for ev in events:
                    self.wfile.write(f"data: {json.dumps(ev, default=str)}\n\n".encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                log.info("chat client went away mid-answer")
            self.close_connection = True

        def _ip(self) -> str:
            return self.client_address[0]

        def _session(self):
            return dash.auth.current(self.headers.get("Cookie"), self._ip())

        def _redirect(self, where: str):
            self._send(302, b"", "text/plain", {"Location": where})

        def _brand(self, name: str):
            """Logo and icons: public (the login page and the browser tab need them before sign-in)."""
            path = STATIC / "brand" / name
            if not re.fullmatch(r"[a-z0-9-]+\.(png|ico)", name) or not path.is_file():
                return self._send(404, b"not found", "text/plain")
            ctype = "image/png" if name.endswith(".png") else "image/x-icon"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("X-Content-Type-Options", "nosniff")
            body = path.read_bytes()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _page(self, name: str):
            self._send(200, (STATIC / name).read_bytes(), "text/html; charset=utf-8")

        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            sess = self._session()
            if u.path.startswith("/static/brand/"):
                return self._brand(u.path.rsplit("/", 1)[-1])
            if u.path in ("/login", "/invite"):
                return self._redirect("/") if sess and u.path == "/login" else self._page("login.html")
            if u.path == "/api/auth/status":
                fr = getattr(dash.auth, "first_run_allowed", None)
                return self._json(lambda: {"provider": dash.auth.name, "first_run": bool(fr and fr(self._ip())),
                                           "local": dash.auth.name == "local"})
            if not sess:
                return self._redirect("/login") if not u.path.startswith("/api/") else self._err(401, "sign in required")
            from .accounts import ADMIN_GETS, allowed
            if u.path in ADMIN_GETS and not allowed(getattr(sess, "role", "admin"), "admin"):
                return self._err(403, "admins only")
            routes = {
                "/api/state": lambda: dash.state(q.get("book")),
                "/api/strategies": dash.strategies,
                "/api/xvenue": dash.xvenue,
                "/api/connections": dash.connections,
                "/api/strategy/catalog": dash.strategy_catalog,
                "/api/people": lambda: dash.auth.people(),
                "/api/account": lambda: dash.auth.account(sess) if hasattr(dash.auth, "account") else {"user": None, "sessions": []},
                "/api/capital": dash.capital_view,
                "/api/lab": dash.lab,
                "/api/health": lambda: dash.health_report(q.get("days", 7)),
                "/api/journal": lambda: dash.journal_api(q),
                "/api/summary/latest": dash.latest_summary,
                "/api/markets": dash.markets,
                "/api/coin": lambda: dash.coin(q.get("coin", "")),
                "/api/positions": lambda: dash.positions(q.get("book")),
                "/api/risk": lambda: dash.risk(q.get("book")),
                "/api/backtest": dash.backtest,
                "/api/system": dash.system,
                "/api/log": lambda: dash.log_tail(q.get("name", ""), min(int(q.get("n", 50)), 500)),
                "/api/me": lambda: dash.me(sess),
                "/api/settings": lambda: dash.settings(sess),
                "/api/chat": lambda: dash.assistant.status(sess.token),
                "/api/pnl/calendar": lambda: dash.pnl_calendar(q.get("month"), q.get("book")),
                "/api/pnl/day": lambda: dash.pnl_day(q.get("date", ""), q.get("book")),
            }
            if u.path == "/api/live":
                return self._stream(dash.live_events())
            if u.path == "/api/journal.csv":
                from .journal import Journal
                body = Journal.to_csv(dash.journal_rows({**q, "limit": q.get("limit", 100000)})).encode()
                return self._send(200, body, "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="flamingo-activity-{time.strftime("%Y%m%d")}.csv"'})
            if u.path in ("/", "/index.html"):
                self._page("dashboard.html")
            elif u.path in routes:
                self._json(routes[u.path])
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):  # noqa: N802
            # Local only, and only with our custom header (blocks cross-site form/fetch posts).
            from .auth import is_trusted
            if not is_trusted(self._ip(), dash.trusted_nets) or self.headers.get("X-HLCarry") != "1":
                return self._err(403, "forbidden")
            n = min(int(self.headers.get("Content-Length") or 0), 10_000)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return self._err(400, "body must be JSON")
            path = urlsplit(self.path).path
            if path in ("/api/auth/login", "/api/auth/setup", "/api/auth/invite"):
                from .accounts import NeedCode
                fn = {"/api/auth/login": dash.auth.login, "/api/auth/setup": getattr(dash.auth, "setup_admin", None),
                      "/api/auth/invite": getattr(dash.auth, "accept_invite", None)}[path]
                if fn is None:
                    return self._err(404, "not available with this sign-in method")
                try:
                    s, cookie = fn(self._ip(), self.headers.get("User-Agent", ""), body)
                except NeedCode as e:
                    return self._send(401, json.dumps({"error": str(e), "need_code": True}).encode(), "application/json")
                except AuthError as e:
                    return self._err(e.status, str(e))
                return self._json(lambda: dash.me(s), headers={"Set-Cookie": cookie})
            if path == "/api/auth/logout":
                cookie = dash.auth.logout(self.headers.get("Cookie"))
                return self._json(lambda: {"ok": True}, headers={"Set-Cookie": cookie})
            sess = self._session()
            if not sess:
                return self._err(401, "sign in required")
            from .accounts import POST_ROLE, allowed
            if getattr(sess, "csrf", None) and not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), sess.csrf):
                return self._err(403, "missing or wrong CSRF token; reload the page")
            if getattr(sess, "must_setup_2fa", False) and path != "/api/account":
                return self._err(403, "an admin requires 2FA: set it up under Account & security first")
            need = POST_ROLE.get(path, "admin")
            if path == "/api/settings" and set(body) <= {"theme"}:
                need = "viewer"                                  # everyone may pick their own theme
            if not allowed(getattr(sess, "role", "admin"), need):
                return self._err(403, f"your role ({sess.role}) can't do this; it needs {need}")
            if path == "/api/kill":
                if body.get("confirm") != "STOP":
                    return self._err(400, "confirm must be STOP")
                self._json(lambda: dash.trip_kill(f"{body.get('reason') or 'dashboard: stop everything'} ({sess.name})"))
            elif path == "/api/backtest":
                self._json(lambda: dash.start_backtest(float(body.get("days", 180))), 202)
            elif path == "/api/settings":
                self._json(lambda: dash.save_settings(body, sess))
            elif path == "/api/people":
                self._json(lambda: dash.auth.admin_action(sess, body))
            elif path == "/api/account":
                self._json(lambda: dash.auth.account_action(sess, body))
            elif path == "/api/capital":
                self._json(lambda: dash.capital_action(body, sess))
            elif path == "/api/lab/run":
                self._json(lambda: dash.lab_run(), 202)
            elif path == "/api/strategy/validate":
                self._json(lambda: dash.strategy_validate(body))
            elif path == "/api/strategy/backtest":
                self._json(lambda: dash.strategy_backtest(body))
            elif path == "/api/strategy/save":
                self._json(lambda: dash.strategy_save(body, sess))
            elif path == "/api/strategy/action":
                self._json(lambda: dash.strategy_action(body, sess))
            elif path == "/api/connections/test":
                self._json(lambda: dash.test_connection(str(body.get("id", ""))))
            elif path == "/api/chat/reset":
                self._json(lambda: dash.assistant.reset(sess.token))
            elif path == "/api/chat":
                ctx = body.get("context") if isinstance(body.get("context"), dict) else None
                self._stream(dash.assistant.ask(sess.token, str(body.get("message", "")), ctx))
            else:
                self._send(404, b"not found", "text/plain")

    return H


def serve(cfg: dict, host: str | None = None, port: int | None = None) -> None:
    d = cfg.get("dashboard", {})
    host = host or d.get("host", "127.0.0.1")
    port = port or int(d.get("port", 8787))
    if host in ("0.0.0.0", "::", ""):
        raise SystemExit("refusing to listen on every interface; set [dashboard] host to 127.0.0.1 or a Tailscale IP")
    dash = Dashboard(cfg)
    srv = ThreadingHTTPServer((host, port), make_handler(dash))
    srv.daemon_threads = True   # long-lived /api/live streams must not block shutdown
    dash.live  # connect to the recorder's feed at startup
    log.info("dashboard on http://%s:%d", host, port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
