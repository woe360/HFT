"""Everything Flamingo connects to, in one registry.

Each entry says what the connection is, its mode (public read-only data, or a key
stored outside the repo), which programs and books use it, how to judge its status
passively, and a harmless read-only test. Adding a venue later means adding one
entry here (and its client); the Settings page renders whatever is registered.

No entry ever returns a secret: keys are reported as "key saved" / "no key".
"""
from __future__ import annotations

import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Callable

import requests


@dataclass
class Connection:
    id: str
    name: str
    kind: str                     # "market data", "AI", "notifications"
    mode: str
    used_by: list[str]
    status: Callable              # (dash) -> dict(state, detail, last_ok_s?, latency_ms?, usage?)
    test: Callable                # (dash) -> dict(state, detail, latency_ms?)
    docs: str = ""


def _timed(fn):
    t = time.perf_counter()
    out = fn()
    return out, round((time.perf_counter() - t) * 1000)


def _http_ok(url: str, timeout: float = 8):
    r, ms = _timed(lambda: requests.get(url, timeout=timeout))
    if r.status_code in (451, 403):
        return {"state": "unavailable", "detail": f"refused from this location (HTTP {r.status_code})", "latency_ms": ms}
    if r.status_code != 200:
        return {"state": "degraded", "detail": f"HTTP {r.status_code}", "latency_ms": ms}
    return {"state": "connected", "detail": "answered a read-only request", "latency_ms": ms}


# ---------------------------------------------------------------- Hyperliquid
def _hl_rest_status(dash):
    usage = []
    for f in sorted((dash.root / "api_usage").glob("*.json")):
        try:
            import json
            u = json.loads(f.read_text())
            if time.time() - u.get("ts", 0) < 600:
                usage.append(u)
        except Exception:  # noqa: BLE001
            continue
    w = sum(u["weight_per_min"] for u in usage)
    r429 = sum(u["r429_1h"] for u in usage)
    last = max((u["ts"] for u in usage if u.get("requests_1h")), default=None)
    state = "connected" if usage else "not configured"
    if r429:
        state = "degraded"
    return {"state": state, "last_ok_s": last,
            "detail": f"{w} of ~1,200 weight/min in use across {len(usage)} programs" + (f"; {r429} rate-limit errors in the last hour" if r429 else ""),
            "usage": {"weight_per_min": w, "limit": 1200, "r429_1h": r429}}


def _hl_rest_test(dash):
    client = getattr(dash.client, "client", dash.client)
    try:
        _, ms = _timed(lambda: client.l2_book("BTC"))
        return {"state": "connected", "detail": "fetched the BTC order book", "latency_ms": ms}
    except Exception as e:  # noqa: BLE001
        return {"state": "unavailable", "detail": repr(e)[:160]}


def _hl_ws_status(dash):
    age = dash._recorder_age()
    pids = dash._pids("hlcarry record")
    live = dash._live.connected if dash._live is not None else None
    if not pids:
        return {"state": "unavailable", "detail": "recorder is not running"}
    if age is None or age > 120:
        return {"state": "degraded", "detail": f"recorder running but no fresh data ({'none' if age is None else round(age)}s old)"}
    return {"state": "connected", "last_ok_s": time.time() - age,
            "detail": f"recorder streaming, newest data {round(age)}s old; live feed to the dashboard {'on' if live else 'off'}"}


def _hl_ws_test(dash):
    s = _hl_ws_status(dash)
    if dash._live is not None and dash._live.connected:
        s["detail"] += f"; {dash._live.messages} live messages received by the dashboard"
    return s


# ---------------------------------------------------------------- other venues
def _venue_status(name):
    def status(dash):
        res = dash.cache._d.get("xvenue")
        if not res or not res[1]:
            return {"state": "not checked", "detail": "used by the cross-venue scanner; press Test or open Markets › Cross-venue"}
        st = (res[1].get("status") or {}).get(name, "unknown")
        state = "connected" if st == "ok" else "unavailable" if "unavailable" in st else "degraded"
        return {"state": state, "last_ok_s": res[0] if st == "ok" else None, "detail": f"last scan: {st}"}
    return status


# ---------------------------------------------------------------- Anthropic
def _anthropic_status(dash):
    from .assistant import _keychain_key, credential_source, key_problem
    src = credential_source()
    if not src:
        return {"state": "not configured", "detail": "no key"}
    k = _keychain_key() if src in ("keychain", "key file") else None
    prob = key_problem(k) if k else None
    if prob:
        return {"state": "degraded", "detail": f"key saved, but {prob}"}
    return {"state": "connected", "detail": f"key saved ({src})"}


def _anthropic_test(dash):
    from .assistant import NoCredentials, BadKey
    try:
        client = dash.assistant.client()
    except (NoCredentials, BadKey) as e:
        return {"state": "not configured", "detail": str(e)[:160]}
    try:
        _, ms = _timed(lambda: client.models.list(limit=1))     # free, read-only
        return {"state": "connected", "detail": "the key works (listed models)", "latency_ms": ms}
    except Exception as e:  # noqa: BLE001
        status = getattr(e, "status_code", None)
        return {"state": "unavailable", "detail": f"Anthropic refused the key (HTTP {status})" if status else repr(e)[:160]}


# ---------------------------------------------------------------- notifications
def _notify_status(dash):
    w = dash.settings().get("watch", {})
    running = bool(dash._pids("hlcarry watch"))
    if not running:
        return {"state": "unavailable", "detail": "watcher is not running"}
    if not w.get("notifications", True):
        return {"state": "not configured", "detail": "watcher running, Mac notifications turned off in Settings"}
    return {"state": "connected", "detail": "watcher running, Mac notifications on"}


def _notify_test(dash):
    import subprocess
    import sys
    if sys.platform != "darwin":
        return {"state": "unavailable", "detail": "macOS notifications only work on a Mac"}
    r = subprocess.run(["osascript", "-e", 'display notification "Test from Settings › Connections" with title "Flamingo"'],
                       capture_output=True, text=True, timeout=5)
    return {"state": "connected" if r.returncode == 0 else "degraded",
            "detail": "sent a test notification" if r.returncode == 0 else (r.stderr or "osascript failed")[:160]}


def _backup_status(dash):
    st = dash.backup_status()
    if not st:
        return {"state": "not configured", "detail": "no backup yet (runs nightly at 03:30, or `python -m hlcarry backup`)"}
    age = time.time() - st.get("ts", 0)
    if not st.get("ok"):
        return {"state": "unavailable", "detail": f"last backup failed: {st.get('error', '')[:120]}"}
    state = "connected" if age < 36 * 3600 else "degraded"
    return {"state": state, "last_ok_s": st["ts"],
            "detail": f"{Path(st['file']).name}, {st['files']} files, {st['bytes'] / 1e6:.1f} MB" + ("; " + "; ".join(st["notes"]) if st.get("notes") else "")}


def _backup_test(dash):
    st = dash.backup_status()
    if not st or not st.get("file"):
        return {"state": "not configured", "detail": "no backup to check yet"}
    from .backup import restore
    try:
        r = restore(st["file"], dry_run=True)
    except Exception as e:  # noqa: BLE001
        return {"state": "unavailable", "detail": f"couldn't read the backup: {e!r}"[:160]}
    return {"state": "connected" if not r["problems"] else "degraded",
            "detail": f"restore check: {r['files_ok']} files verified" + (f", {len(r['problems'])} problems" if r["problems"] else "")}


REGISTRY: list[Connection] = [
    Connection("hyperliquid-rest", "Hyperliquid REST", "market data", "read-only, public data, no keys",
               ["recorder", "paper loop", "watcher", "dashboard", "carry books"], _hl_rest_status, _hl_rest_test),
    Connection("hyperliquid-ws", "Hyperliquid WebSocket", "market data", "read-only, public data, no keys",
               ["recorder → paper loop, dashboard live feed"], _hl_ws_status, _hl_ws_test),
    Connection("binance", "Binance USD-M futures", "market data", "read-only, public data, no keys",
               ["cross-venue scanner", "xvenue-paper book"], _venue_status("binance"),
               lambda dash: _http_ok("https://fapi.binance.com/fapi/v1/ping")),
    Connection("bybit", "Bybit linear futures", "market data", "read-only, public data, no keys",
               ["cross-venue scanner", "xvenue-paper book"], _venue_status("bybit"),
               lambda dash: _http_ok("https://api.bybit.com/v5/market/time")),
    Connection("anthropic", "Anthropic (Ask)", "AI", "key in Keychain (or environment), never in the repo",
               ["Ask page"], _anthropic_status, _anthropic_test),
    Connection("mac-notifications", "macOS notifications", "notifications", "local, no account",
               ["watcher alerts"], _notify_status, _notify_test),
    Connection("backups", "Nightly backups", "storage", "local folder (~/FlamingoBackups by default)",
               ["paper books", "journal", "summaries", "local config"], _backup_status, _backup_test),
]

FUTURE = [
    {"name": "Hyperliquid testnet", "why": "Real order flow with fake money, through a trade-only agent wallet that can't withdraw."},
    {"name": "OKX", "why": "Another large perp venue for cross-venue funding spreads."},
    {"name": "Deribit", "why": "Options and futures; a basis/term-structure strategy later."},
]


def get(conn_id: str) -> Connection:
    for c in REGISTRY:
        if c.id == conn_id:
            return c
    raise ValueError(f"unknown connection {conn_id!r}")


def describe(c: Connection, result: dict) -> dict:
    return {"id": c.id, "name": c.name, "kind": c.kind, "mode": c.mode, "used_by": c.used_by, **result}
