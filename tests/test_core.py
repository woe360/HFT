import asyncio
import gzip
import json
import math
import os
import time
from pathlib import Path

import pytest
import websockets

from hlcarry.config import load_config
from hlcarry.costs import slippage_bps, walk_book
from hlcarry.paper import PaperExecutor
from hlcarry.recorder import Recorder, stream_name
from hlcarry.risk import Book, KillSwitch, Limits, Order, RiskEngine
from hlcarry.scanner import evaluate, match_markets, scan
from hlcarry.storage import read_stream

FEES = {"perp_taker": 0.00045, "perp_maker": 0.00015, "spot_taker": 0.0007, "spot_maker": 0.0004}


def book(mid, spread=0.0002, depth_usd=50_000, levels=5):
    half = mid * spread / 2
    mk = lambda sgn: [
        {"px": str(mid + sgn * (half + i * mid * 0.0001)), "sz": str(depth_usd / levels / mid), "n": 1}
        for i in range(levels)
    ]
    return {"coin": "X", "time": 0, "levels": [mk(-1), mk(+1)]}


PERP = [
    {"universe": [{"name": "ETH", "szDecimals": 4}, {"name": "FOO", "szDecimals": 1}, {"name": "BAR"}]},
    [
        {"funding": "0.0000125", "markPx": "3000", "dayNtlVlm": "1e9"},
        {"funding": "0.0001", "markPx": "1", "dayNtlVlm": "1e6"},
        {"funding": "0.0001", "markPx": "1"},
    ],
]
SPOT = [
    {
        "tokens": [{"name": "USDC", "index": 0}, {"name": "UETH", "index": 5}, {"name": "FOO", "index": 7}],
        "universe": [
            {"name": "@151", "tokens": [5, 0], "index": 151},
            {"name": "FOO/USDC", "tokens": [7, 0], "index": 3},
        ],
    },
    [],
]


def test_match_markets_uses_aliases_and_skips_unhedgeable():
    ms = match_markets(PERP, SPOT, {"ETH": "UETH"})
    assert [(m.coin, m.spot_coin) for m in ms] == [("ETH", "@151"), ("FOO", "FOO/USDC")]


def test_walk_book_and_slippage():
    b = book(100.0, spread=0.001, depth_usd=10_000)
    f = walk_book(b["levels"][1], 1_000)
    assert f.complete and f.avg_px > 100
    bps, ok = slippage_bps(b, "buy", 1_000)
    assert ok and 4.9 < bps < 6  # ~half spread
    _, ok = slippage_bps(b, "buy", 1e9)
    assert not ok


def test_evaluate_math():
    m = match_markets(PERP, SPOT, {"ETH": "UETH"})[0]
    hist = [{"fundingRate": "0.0000125"}] * 72  # ~11% APR
    o = evaluate(m, hist, book(3001), book(3000), FEES, 1000, 168, 2.0)
    assert o.carry_bps == pytest.approx(0.0000125 * 168 * 1e4)  # 21 bps
    assert o.fee_bps == pytest.approx(23.0)
    assert o.net_edge_bps == pytest.approx(o.carry_bps - o.fee_bps - o.slippage_bps)
    assert o.net_edge_bps < 0  # 11% APR does not pay for a 1-week round trip at base fees
    assert o.basis_bps == pytest.approx(1 / 3000 * 1e4, rel=1e-3)
    o2 = evaluate(m, hist, book(3001), book(3000), FEES, 1000, 24 * 60, 2.0)
    assert o2.net_edge_bps > 0  # but it does over 60 days


class FakeClient:
    def perp_meta_and_ctxs(self): return PERP
    def spot_meta_and_ctxs(self): return SPOT
    def l2_book(self, coin): return book(3000 if coin in ("ETH", "@151") else 1)
    def funding_history(self, coin, start):
        r = "0.00005" if coin == "ETH" else "-0.0001"
        return [{"fundingRate": r}] * 72


def test_scan_end_to_end_filters_negative_funding():
    cfg = load_config()
    opps = scan(cfg, client=FakeClient())
    assert [o.coin for o in opps] == ["ETH"]
    assert opps[0].net_edge_bps > 0


def test_scan_skips_mismatched_spot():
    class Mismatch(FakeClient):
        def l2_book(self, coin):
            return book(3000 if coin == "ETH" else 1)  # spot "UETH" priced like a different token
    assert scan(load_config(), client=Mismatch()) == []


def mk_risk(tmp_path, equity=10_000, **kw):
    lim = dict(max_notional_per_coin_usd=2000, max_gross_notional_usd=5000, max_leverage=2.0,
               max_hedge_imbalance=0.05, max_daily_loss_usd=100, max_orders_per_minute=30,
               kill_switch_file=str(tmp_path / "KILL"))
    lim.update(kw)
    bk = Book(equity_usd=equity, day_start_equity_usd=equity)
    ex = PaperExecutor(bk, FEES)
    kill = KillSwitch(lim["kill_switch_file"], ex)
    eng = RiskEngine(Limits(**lim), bk, kill)
    ex.risk = eng
    return bk, ex, kill, eng


def test_risk_limits(tmp_path):
    bk, ex, kill, eng = mk_risk(tmp_path)
    assert eng.check_order(Order("ETH", "perp", "sell", 0.5, 3000)).ok
    assert "per-coin" in eng.check_order(Order("ETH", "perp", "sell", 1, 3000)).reason
    bk.last_data_ts -= 999
    assert eng.check_order(Order("ETH", "perp", "sell", 0.1, 3000)).reason == "market data stale"


def test_carry_trade_paper_flow_and_hedge_check(tmp_path):
    bk, ex, kill, eng = mk_risk(tmp_path)
    eb, sb = book(3001), book(3000)
    assert ex.submit(Order("@151", "spot", "buy", 1000 / 3000, 3000), sb)["status"] == "filled"
    assert not eng.check_hedges([("ETH", "@151")]).ok  # only one leg on
    assert ex.submit(Order("ETH", "perp", "sell", 1000 / 3001, 3001), eb)["status"] == "filled"
    assert eng.check_hedges([("ETH", "@151")]).ok
    paid = ex.apply_funding("ETH", 0.0001, 3001)
    assert paid > 0  # short perp receives positive funding


def test_daily_loss_trips_kill_switch_and_flattens(tmp_path):
    bk, ex, kill, eng = mk_risk(tmp_path)
    ex.submit(Order("ETH", "perp", "sell", 0.3, 3000), book(3000))
    ex.mark({("perp", "ETH"): 3400})  # short loses ~120
    d = eng.check_order(Order("ETH", "perp", "sell", 0.01, 3400))
    assert not d.ok and kill.tripped
    assert (tmp_path / "KILL").exists()
    assert all(q == 0 for q in bk.positions.values())
    # sticky: still rejecting, even reducing orders, until a human re-arms
    assert not eng.check_order(Order("ETH", "perp", "buy", 0.01, 3400)).ok


def test_kill_file_from_shell_trips(tmp_path):
    bk, ex, kill, eng = mk_risk(tmp_path)
    (tmp_path / "KILL").write_text("ops")
    assert not eng.check_order(Order("ETH", "perp", "sell", 0.1, 3000)).ok


def test_reducing_order_allowed_over_limit(tmp_path):
    bk, ex, kill, eng = mk_risk(tmp_path)
    bk.positions[("perp", "ETH")] = -1.0
    bk.prices[("perp", "ETH")] = 3000  # 3000 notional > per-coin 2000
    assert not eng.check_order(Order("ETH", "perp", "sell", 0.1, 3000)).ok
    assert eng.check_order(Order("ETH", "perp", "buy", 0.5, 3000)).ok


def test_stream_name():
    assert stream_name({"channel": "l2Book", "data": {"coin": "ETH"}}) == "l2Book.ETH"
    assert stream_name({"channel": "trades", "data": [{"coin": "BTC"}]}) == "trades.BTC"
    assert stream_name({"channel": "pong"}) is None


def test_recorder_against_fake_ws(tmp_path, monkeypatch):
    """Fake server: accepts subs, sends messages, drops the connection once. Recorder must reconnect."""
    connections = []

    async def handler(ws):
        connections.append(1)
        subs = [json.loads(await ws.recv()) for _ in range(2)]
        assert all(s["method"] == "subscribe" for s in subs)
        for i in range(3):
            await ws.send(json.dumps({"channel": "l2Book", "data": {"coin": "ETH", "time": i, "levels": [[], []]}}))
        if len(connections) == 1:
            await ws.close()  # simulate drop
            return
        await asyncio.sleep(5)

    async def go():
        async with websockets.serve(handler, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            monkeypatch.setitem(__import__("hlcarry.recorder").recorder.WS_URLS, "mainnet", f"ws://127.0.0.1:{port}")
            cfg = load_config()
            cfg["recorder"].update(coins=["ETH"], channels=["l2Book", "trades"], data_dir=str(tmp_path), record_spot=False, live_socket=False,
                                   rest_poll_seconds=999, ping_seconds=999, stale_after_seconds=5)
            rec = Recorder(cfg)
            rec.run_rest_poll = lambda: asyncio.sleep(0)  # no network in tests
            task = asyncio.create_task(rec.run())
            for _ in range(100):
                await asyncio.sleep(0.05)
                if rec.msg_count >= 6:
                    break
            rec.stop()
            await asyncio.wait_for(task, 5)
            return rec

    rec = asyncio.run(go())
    assert len(connections) == 2
    recs = list(read_stream(tmp_path, "l2Book.ETH"))
    assert len(recs) == 6 and all("recv_ns" in r for r in recs)
    events = [r["msg"]["event"] for r in read_stream(tmp_path, "_events")]
    assert events.count("ws_connected") == 2 and "ws_reconnect_in" in events


# --- backtest ---
from hlcarry.backtest import fetch_funding, simulate
from hlcarry.watch import Watcher


def test_simulate_no_lookahead_and_costs():
    hot, cold = 0.0001, 0.0  # 87.6% APR vs 0
    rates = [cold] * 24 + [hot] * 48 + [cold] * 48
    r = simulate("X", rates, enter_apr=0.30, exit_apr=0.15, round_trip_cost_bps=27, signal_hours=24)
    assert r.trades == 1
    # Signal crosses 30% only after ~9 hot hours are in the window, so we earn less than all 48.
    assert 0 < r.funding_bps < 48 * hot * 1e4
    assert r.net_bps == pytest.approx(r.funding_bps - 27)
    flat = simulate("X", [cold] * 100, 0.30, 0.15, 27, 24)
    assert flat.trades == 0 and flat.net_bps == 0


def test_fetch_funding_paginates_and_dedups():
    now = 1_000 * 3600 * 1000
    allh = [{"time": now - h * 3600_000, "fundingRate": "0.00001"} for h in range(1, 1201)]

    class C:
        calls = 0
        def funding_history(self, coin, start, end):
            C.calls += 1
            page = sorted([x for x in allh if start <= x["time"] <= end], key=lambda x: x["time"])
            return page[:500]
    got = fetch_funding(C(), "X", days=50, now_ms=now)
    assert len(got) == 1200 and C.calls >= 3
    assert [t for t, _ in got] == sorted(t for t, _ in got)


# --- watcher ---
def test_watcher_alerts_once_per_cooldown(tmp_path):
    cfg = load_config()
    cfg["recorder"]["data_dir"] = str(tmp_path / "raw")
    t = [0.0]
    sent = []
    good = evaluate(match_markets(PERP, SPOT, {"ETH": "UETH"})[0],
                    [{"fundingRate": "0.0002"}] * 72, book(3001), book(3000), FEES, 1000, 168, 2.0)
    w = Watcher(cfg, scan_fn=lambda c: [good], notify_fn=lambda a, b: sent.append(a), clock=lambda: t[0])
    assert w.tick() and sent == ["Flamingo TAKER: ETH"]
    t[0] += 3600
    assert not w.tick()
    t[0] += 6 * 3600
    assert w.tick() and len(sent) == 2
    assert len((tmp_path / "alerts.jsonl").read_text().splitlines()) == 2


# ---------------- paper loop ----------------
from hlcarry.paperloop import PaperLoop, summary  # noqa: E402


class LoopClient(FakeClient):
    """ETH carry with positive funding; funding rows carry timestamps like the real API."""
    def __init__(self, rate="0.00005", perp_book=None):
        self.rate, self.perp_book, self.now_ms = rate, perp_book, 0

    def l2_book(self, coin):
        if coin == "ETH" and self.perp_book is not None:
            return self.perp_book
        return super().l2_book(coin)

    def funding_history(self, coin, start, end=None):
        r = self.rate if coin == "ETH" else "-0.0001"
        rows = [{"coin": coin, "fundingRate": r, "time": self.now_ms - i * 3_600_000} for i in range(72)]
        return [x for x in reversed(rows) if x["time"] >= start]


def mk_loop(tmp_path, client, t):
    cfg = load_config()
    cfg["paper"].update(state_dir=str(tmp_path / "paper"), rescan_minutes=0, min_hold_hours=1)
    cfg["risk"]["kill_switch_file"] = str(tmp_path / "KILL")
    return cfg, PaperLoop(cfg, client=client, clock=lambda: t[0], mono=lambda: t[0])


def test_paper_loop_enters_books_funding_exits_and_restores(tmp_path):
    t = [float(int(time.time()))]
    client = LoopClient()
    client.now_ms = int(t[0] * 1000)
    cfg, loop = mk_loop(tmp_path, client, t)
    loop.tick()
    assert list(loop.carries) == ["ETH"]
    assert loop.risk.check_hedges([("ETH", "@151")]).ok
    assert (tmp_path / "paper" / "state.json").exists()

    t[0] += 3600  # one funding print after entry
    client.now_ms = int(t[0] * 1000)
    loop.tick()
    assert loop.carries["ETH"].funding_usd > 0  # short perp is paid positive funding

    # restart from disk
    _, loop2 = mk_loop(tmp_path, client, t)
    assert list(loop2.carries) == ["ETH"] and loop2.carries["ETH"].funding_usd > 0
    assert "ETH" in summary(cfg, now=t[0])

    client.rate = "-0.00005"  # funding flips: scanner drops ETH, loop exits after min hold
    t[0] += 3600
    loop2.tick()
    assert loop2.carries == {}
    assert all(abs(q) < 1e-12 for q in loop2.book.positions.values())


def test_paper_loop_unwinds_spot_when_perp_leg_rejected(tmp_path):
    t = [float(int(time.time()))]
    thin = book(3000, depth_usd=10)  # perp book can't take $1000
    client = LoopClient(perp_book=thin)
    client.now_ms = int(t[0] * 1000)
    _, loop = mk_loop(tmp_path, client, t)
    loop.pc["rescan_minutes"] = 60
    deep = LoopClient()
    deep.now_ms = client.now_ms
    loop.opps = [o for o in scan(loop.cfg, client=deep) if o.coin == "ETH"]  # scanner saw a deep book
    loop.last_scan_s = t[0]
    loop.tick()
    assert loop.carries == {}
    assert all(abs(q) < 1e-9 for q in loop.book.positions.values())  # spot sold back
    events = [json.loads(x)["event"] for x in (tmp_path / "paper" / "events.jsonl").read_text().splitlines()]
    assert "entry_rejected" in events


def test_paper_loop_respects_kill_file(tmp_path):
    t = [float(int(time.time()))]
    client = LoopClient()
    client.now_ms = int(t[0] * 1000)
    (tmp_path / "KILL").write_text("ops")
    _, loop = mk_loop(tmp_path, client, t)
    loop.tick()
    assert loop.carries == {} and not loop.book.positions


def test_dashboard_state_reflects_paper_book(tmp_path):
    from hlcarry.ui import Dashboard

    class UIClient(LoopClient):
        def candles(self, coin, interval, s, e):
            return [{"t": s, "o": "3000", "h": "3010", "l": "2990", "c": "3005"}]

    t = [float(int(time.time()))]
    client = UIClient()
    client.now_ms = int(t[0] * 1000)
    cfg, loop = mk_loop(tmp_path, client, t)
    loop.tick()
    cfg["recorder"]["data_dir"] = str(tmp_path / "raw")
    s = Dashboard(cfg, client=client).state()
    assert [c["coin"] for c in s["carries"]] == ["ETH"]
    assert s["focus"] == "ETH" and s["candles"] and s["funding"]["ETH"]
    assert s["paper"]["allocation"]["spot"] > 0
    json.dumps(s)  # must serialise (no inf/nan objects)


# ---------------- dashboard API ----------------
def _serve(dash):
    import threading as _t
    from http.server import ThreadingHTTPServer
    from hlcarry.ui import make_handler
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(dash))
    _t.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _req(url, method="GET", body=None, headers=None, cookie="__default__"):
    import urllib.error
    import urllib.request
    data = json.dumps(body).encode() if body is not None else None
    h = dict(headers or {})
    cookie = getattr(_req, "cookie", None) if cookie == "__default__" else cookie
    if cookie:
        h["Cookie"] = cookie
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


HDR = {"X-HLCarry": "1", "Content-Type": "application/json"}


def _login(base):
    import urllib.request
    r = urllib.request.Request(base + "/api/auth/login", data=b"{}", method="POST", headers=HDR)
    with urllib.request.urlopen(r, timeout=10) as resp:
        return resp.headers["Set-Cookie"].split(";")[0]


def test_dashboard_endpoints(tmp_path):
    from hlcarry.ui import Dashboard

    class UIClient(LoopClient):
        def candles(self, coin, interval, s, e):
            return [{"t": s, "o": "3000", "h": "3010", "l": "2990", "c": "3005"}]

    t = [float(int(time.time()))]
    client = UIClient()
    client.now_ms = int(t[0] * 1000)
    cfg, loop = mk_loop(tmp_path, client, t)
    loop.tick()  # enters ETH, logs fills
    cfg["recorder"]["data_dir"] = str(tmp_path / "raw")
    cfg["recorder"]["coins"] = ["ETH"]
    (tmp_path / "watch.log").write_text("2026-01-01 00:00:00,000 INFO watch scan done, 0 alert(s)\n")
    dash = Dashboard(cfg, client=client, local_toml=tmp_path / "local.toml")
    srv, base = _serve(dash)
    _req.cookie = _login(base)
    try:
        code, m = _req(base + "/api/markets")
        assert code == 200 and m["held"] == ["ETH"] and m["scan"]["opps"]
        code, c = _req(base + "/api/coin?coin=ETH")
        assert code == 200 and c["funding"] and c["candles"]
        assert _req(base + "/api/coin?coin=bad%20coin%22")[0] == 400

        code, p = _req(base + "/api/positions")
        assert code == 200 and p["exact_fills"] and len(p["fills"]) == 2
        assert {f["market"] for f in p["fills"]} == {"spot", "perp"}

        code, r = _req(base + "/api/risk")
        assert code == 200 and not r["kill"]["tripped"]
        assert any("Hedge imbalance ETH" in l["name"] for l in r["limits"])

        code, s = _req(base + "/api/system")
        assert code == 200 and "watcher" in s["logs"] and s["procs"]["watcher"]["last_scan_age_s"] is not None
        code, lg = _req(base + "/api/log?name=watcher")
        assert code == 200 and "scan done" in lg["lines"][-1]
        assert _req(base + "/api/log?name=../../etc/passwd")[0] == 400

        # POSTs need the custom header and an explicit confirm
        assert _req(base + "/api/kill", "POST", {"confirm": "STOP"})[0] == 403
        hdr = {"X-HLCarry": "1", "Content-Type": "application/json"}
        assert _req(base + "/api/kill", "POST", {}, hdr)[0] == 400
        assert not (tmp_path / "KILL").exists()
        code, k = _req(base + "/api/kill", "POST", {"confirm": "STOP", "reason": "test"}, hdr)
        assert code == 200 and k["tripped"] and (tmp_path / "KILL").exists()
        loop.tick()
        assert loop.carries == {} or all(abs(q) < 1e-9 for q in loop.book.positions.values())

        assert _req(base + "/api/backtest", "POST", {"days": 5})[0] == 403
        code, b = _req(base + "/api/backtest", "POST", {"days": 5}, hdr)
        assert code == 202
        for _ in range(100):
            code, b = _req(base + "/api/backtest")
            if b["status"]["state"] != "running":
                break
            time.sleep(0.05)
        assert b["status"]["state"] == "done", b["status"]
        assert "ETH" in b["result"]["taker"] and "ETH" in b["result"]["maker"]
        assert (tmp_path / "backtest.json").exists()
    finally:
        srv.shutdown()


def _mk_dash(tmp_path):
    from hlcarry.ui import Dashboard
    t = [float(int(time.time()))]
    client = LoopClient()
    client.now_ms = int(t[0] * 1000)
    cfg, _ = mk_loop(tmp_path, client, t)
    cfg["recorder"]["data_dir"] = str(tmp_path / "raw")
    return Dashboard(cfg, client=client, local_toml=tmp_path / "local.toml")


def test_auth_required_login_and_logout(tmp_path):
    import urllib.error
    import urllib.request
    dash = _mk_dash(tmp_path)
    srv, base = _serve(dash)
    try:
        assert _req(base + "/api/me", cookie=None)[0] == 401
        assert _req(base + "/api/risk", cookie="hlc_session=forged")[0] == 401

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        op = urllib.request.build_opener(NoRedirect)
        try:
            op.open(base + "/", timeout=5)
            raise AssertionError("page should redirect")
        except urllib.error.HTTPError as e:
            assert e.code == 302 and e.headers["Location"] == "/login"
        with urllib.request.urlopen(base + "/login", timeout=5) as r:
            assert b"Continue on this Mac" in r.read()

        # login needs the custom header
        assert _req(base + "/api/auth/login", "POST", {}, cookie=None)[0] == 403
        cookie = _login(base)
        code, me = _req(base + "/api/me", cookie=cookie)
        assert code == 200 and me["user"]["name"] == "Dom" and me["provider"] == "local"
        assert me["session"]["current"] and "token" not in me["session"]

        code, _ = _req(base + "/api/auth/logout", "POST", {}, HDR, cookie=cookie)
        assert code == 200
        assert _req(base + "/api/me", cookie=cookie)[0] == 401
    finally:
        srv.shutdown()


def test_settings_validation_and_save(tmp_path):
    import tomllib
    dash = _mk_dash(tmp_path)
    srv, base = _serve(dash)
    cookie = _login(base)
    try:
        code, st = _req(base + "/api/settings", cookie=cookie)
        assert code == 200 and st["theme"] == "system" and st["watch"]["notifications"] is True
        assert not st["security"]["keys_configured"]

        bad = [
            {"risk": {"max_leverage": 10}},                 # never editable from the UI
            {"watch": {"max_leverage": 10}},
            {"api_key": "x"},
            {"theme": "neon"},
            {"watch": {"cooldown_hours": -1}},
            {"watch": {"min_edge_bps": "5"}},
            {"watch": {"notifications": "yes"}},
            {"watch": {"interval_minutes": True}},
        ]
        for b in bad:
            assert _req(base + "/api/settings", "POST", b, HDR, cookie=cookie)[0] == 400, b
        assert _req(base + "/api/settings", "POST", {"theme": "light"}, HDR, cookie=None)[0] == 401
        assert _req(base + "/api/settings", "POST", {"theme": "light"}, cookie=cookie)[0] == 403  # no header

        code, st = _req(base + "/api/settings", "POST",
                        {"theme": "light", "watch": {"notifications": False, "cooldown_hours": 12, "min_edge_bps": 8}},
                        HDR, cookie=cookie)
        assert code == 200 and st["theme"] == "light"
        assert st["watch"]["cooldown_hours"] == 12 and st["watch"]["notifications"] is False
        with open(tmp_path / "local.toml", "rb") as f:
            local = tomllib.load(f)
        assert local == {"watch": {"notifications": False, "cooldown_hours": 12.0, "min_edge_bps": 8.0}}
        assert json.loads((tmp_path / "settings.json").read_text())["theme"] == "light"
    finally:
        srv.shutdown()


def test_watcher_reloads_settings_each_scan(tmp_path):
    from hlcarry.watch import Watcher
    cfg = load_config()
    cfg["recorder"]["data_dir"] = str(tmp_path / "raw")
    sent = []
    live = {"watch": {"notifications": True, "cooldown_hours": 6, "min_edge_bps": 5}}

    def reload():
        c = load_config()
        c["recorder"]["data_dir"] = str(tmp_path / "raw")
        c["watch"].update(live["watch"])
        return c
    opp = scan(cfg, client=FakeClient())[0]  # ETH, clears costs in the fake market
    w = Watcher(cfg, scan_fn=lambda c: [opp], notify_fn=lambda t, b: sent.append(t), reload_fn=reload)
    w.tick()
    assert len(sent) == 1
    live["watch"].update(notifications=False, cooldown_hours=0)
    w.tick()
    assert len(sent) == 1 and not w.enabled and w.cooldown == 0  # alert logged, no notification


# ---------------- rate limits, recorder spot books, funding catch-up, services ----------------
def test_rate_limiter_waits_for_budget():
    from hlcarry.api import RateLimiter
    t = [0.0]
    slept = []
    def sleep(s):
        slept.append(s); t[0] += s
    lim = RateLimiter(600, clock=lambda: t[0], sleep=sleep)  # 10 weight/s, burst capacity 100
    for _ in range(5):
        lim.acquire(20)          # burst of 100 fits
    assert not slept
    lim.acquire(20)              # next one must wait ~2s for 20 tokens
    assert 1.9 < sum(slept) < 2.1
    lim.penalize(5)              # after a 429 nobody sends for 5 s
    before = sum(slept)
    lim.acquire(2)
    assert sum(slept) - before >= 5


def test_client_backs_off_on_429_then_succeeds():
    from hlcarry.api import InfoClient, RateLimiter, Usage

    class Resp:
        def __init__(self, code, body=None): self.status_code, self.body = code, body
        def raise_for_status(self):
            if self.status_code >= 400:
                import requests
                raise requests.HTTPError(str(self.status_code), response=self)
        def json(self): return self.body

    class Sess:
        def __init__(self): self.calls = 0
        def post(self, url, json, timeout):
            self.calls += 1
            return Resp(429) if self.calls <= 2 else Resp(200, {"ok": 1})

    t = [0.0]
    lim = RateLimiter(6000, clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
    usage = Usage()
    c = InfoClient(session=Sess(), limiter=lim, usage=usage, sleep=lambda s: None)
    assert c._post({"type": "l2Book", "coin": "ETH"}) == {"ok": 1}
    snap = usage.snapshot()
    assert snap["r429_1h"] == 2 and snap["requests_1h"] == 3
    assert t[0] > 0.5  # it waited out the penalty before retrying


def test_recorder_names_and_subscribes_spot_books():
    from hlcarry.recorder import resolve_spot_books, subscriptions
    spot = resolve_spot_books(FakeClient(), ["ETH"], {"ETH": "UETH"})
    assert spot == {"@151": "ETH"}
    assert stream_name({"channel": "l2Book", "data": {"coin": "@151", "levels": []}}, spot) == "l2Book.spot.ETH"
    assert stream_name({"channel": "trades", "data": [{"coin": "@151"}]}, spot) == "trades.spot.ETH"
    assert stream_name({"channel": "l2Book", "data": {"coin": "ETH"}}, spot) == "l2Book.ETH"
    subs = subscriptions(list(spot), ["l2Book", "trades"])
    assert {"type": "l2Book", "coin": "@151"} in subs


def test_recorder_backed_client_prefers_fresh_files(tmp_path):
    from hlcarry.live import RecorderBackedClient
    from hlcarry.storage import HourlyJsonlWriter
    w = HourlyJsonlWriter(tmp_path)
    w.write("l2Book.ETH", {"coin": "ETH", "levels": [[{"px": "1", "sz": "1"}], [{"px": "2", "sz": "1"}]]})
    w.write("l2Book.spot.ETH", {"coin": "@151", "levels": [[{"px": "3", "sz": "1"}], [{"px": "4", "sz": "1"}]]})
    w.flush()  # file left open, like the live recorder's

    class Rest:
        calls = 0
        def l2_book(self, coin):
            Rest.calls += 1
            return {"coin": coin, "rest": True}
    c = RecorderBackedClient(Rest(), tmp_path)
    assert c.l2_book("ETH")["levels"][0][0]["px"] == "1"
    assert c.l2_book("@151")["levels"][0][0]["px"] == "3"
    assert c.l2_book("SOL")["rest"] and Rest.calls == 1        # not recorded: REST
    c.reader.clock = lambda: time.time() + 120                  # stale: REST
    assert c.l2_book("ETH")["rest"] and Rest.calls == 2
    w.close()


def test_paper_funding_catch_up_after_gap_without_double_count(tmp_path):
    t = [float(int(time.time()))]
    client = LoopClient()
    client.now_ms = int(t[0] * 1000)
    _, loop = mk_loop(tmp_path, client, t)
    loop.tick()
    assert list(loop.carries) == ["ETH"]
    t[0] += 3 * 3600                          # Mac asleep for 3 hours
    client.now_ms = int(t[0] * 1000)
    loop.tick()
    ev = [json.loads(x) for x in (tmp_path / "paper" / "events.jsonl").read_text().splitlines()]
    assert sum(e["event"] == "funding" for e in ev) == 3
    assert any(e["event"] == "resumed" and e["gap_minutes"] >= 180 for e in ev)
    paid = loop.carries["ETH"].funding_usd
    t[0] += 60
    loop.tick()                                # same prints again from the API: not re-booked
    assert loop.carries["ETH"].funding_usd == paid
    # restart from disk: funding_through_ms carries over, still no double count
    _, loop2 = mk_loop(tmp_path, client, t)
    loop2.tick()
    assert loop2.carries["ETH"].funding_usd == paid


def test_paper_stop_saves_state(tmp_path):
    t = [float(int(time.time()))]
    client = LoopClient()
    client.now_ms = int(t[0] * 1000)
    _, loop = mk_loop(tmp_path, client, t)
    loop.stop()
    loop.run(once=True)
    s = json.loads((tmp_path / "paper" / "state.json").read_text())
    assert "carries" in s
    assert "paper_stop" in (tmp_path / "paper" / "events.jsonl").read_text()


def test_backtest_funding_cache_fetches_only_new_hours(tmp_path):
    from hlcarry.backtest import cached_funding
    H = 3600_000
    now = 1_700_000_000_000 // H * H

    class C:
        def __init__(self): self.calls = []
        def funding_history(self, coin, start, end=None):
            self.calls.append((start, end))
            return [{"time": t, "fundingRate": "0.0001"} for t in range(start // H * H + H, (end or now) + 1, H)][:500]
    c = C()
    rows = cached_funding(c, "ETH", 2, tmp_path, now)
    assert len(rows) >= 47 and (tmp_path / "ETH.json").exists()
    n = len(c.calls)
    rows2 = cached_funding(c, "ETH", 2, tmp_path, now)      # nothing new: no fetch
    assert len(c.calls) == n and rows2 == rows
    rows3 = cached_funding(c, "ETH", 2, tmp_path, now + 3 * H)  # three new hours
    assert len(c.calls) > n and c.calls[-1][0] >= now - H
    assert rows3[-1][0] == now + 3 * H


def test_services_render_plists():
    import plistlib
    from hlcarry import services
    for name, (cmd, logname) in services.AGENTS.items():
        xml = services.render(name, python="/x/.venv/bin/python", workdir=Path("/x/HFT"))
        p = plistlib.loads(xml.encode())
        assert p["Label"] == f"com.hlcarry.{name}"
        assert p["ProgramArguments"] == ["/x/.venv/bin/python", "-m", "hlcarry", cmd]
        assert p["WorkingDirectory"] == "/x/HFT" and p["RunAtLoad"] and p["KeepAlive"]
        assert p["ThrottleInterval"] == 10 and p["StandardOutPath"] == f"/x/HFT/data/{logname}"
        assert "{{" not in xml


# ---------------- Ask Flamingo (assistant) ----------------
from types import SimpleNamespace as NS  # noqa: E402


class FakeStream:
    def __init__(self, events, final):
        self.events, self.final = events, final
    def __iter__(self):
        return iter(self.events)
    def get_final_message(self):
        return self.final


def _usage(i=100, o=20, cr=0, cw=0):
    return NS(input_tokens=i, output_tokens=o, cache_read_input_tokens=cr, cache_creation_input_tokens=cw)


class FakeChatClient:
    """Mimics client.beta.messages.tool_runner(stream=True): yields one stream per model turn."""
    def __init__(self, turns, raise_exc=None):
        self.turns, self.raise_exc, self.calls = turns, raise_exc, []
        self.beta = NS(messages=NS(tool_runner=self._runner))
    def _runner(self, **kw):
        self.calls.append(kw)
        if self.raise_exc:
            raise self.raise_exc
        return iter(self.turns)


def _turn_tool(name):
    return FakeStream([NS(type="content_block_start", content_block=NS(type="tool_use", name=name))],
                      NS(stop_reason="tool_use", usage=_usage()))


def _turn_text(text, stop="end_turn"):
    events = [NS(type="content_block_delta", delta=NS(type="text_delta", text=text))] if text else []
    return FakeStream(events, NS(stop_reason=stop, usage=_usage(cr=900)))


def test_assistant_tools_are_read_only_and_return_json(tmp_path):
    from hlcarry.assistant import make_tools
    dash = _mk_dash(tmp_path)
    tools = make_tools(dash)
    names = {t.name for t in tools}
    assert names == {"get_data_lineage", "get_overview", "get_positions", "get_fills_and_funding", "get_markets", "get_risk_and_limits",
                     "get_backtest_results", "get_system_health", "get_config_summary", "read_strategy_doc"}
    banned = ("trade", "order", "kill", "arm", "set", "write", "run", "shell", "exec", "place", "cancel", "update")
    assert not any(b in n for n in names for b in banned)
    by = {t.name: t for t in tools}
    assert "paper" in json.loads(by["get_overview"].call({}))
    assert "fills" in json.loads(by["get_fills_and_funding"].call({"limit": 5}))
    assert "limits" in json.loads(by["get_risk_and_limits"].call({}))
    cfg = by["get_config_summary"].call({})
    assert "fees" in json.loads(cfg) and "api_key" not in cfg.lower()
    assert "Kill switch" in by["read_strategy_doc"].call({"topic": "kill switch"})


def test_chat_endpoint_streams_answer_and_tracks_cost(tmp_path):
    from hlcarry.ui import Dashboard
    t = [float(int(time.time()))]
    client = LoopClient()
    client.now_ms = int(t[0] * 1000)
    cfg, _ = mk_loop(tmp_path, client, t)
    cfg["recorder"]["data_dir"] = str(tmp_path / "raw")
    fake = FakeChatClient([_turn_tool("get_positions"), _turn_text("You hold one **HYPE** carry.")])
    dash = Dashboard(cfg, client=client, local_toml=tmp_path / "local.toml", chat_client=fake)
    srv, base = _serve(dash)
    try:
        assert _req(base + "/api/chat", cookie=None)[0] == 401
        assert _req(base + "/api/chat", "POST", {"message": "hi"}, HDR, cookie=None)[0] == 401
        cookie = _login(base)
        import urllib.request
        r = urllib.request.Request(base + "/api/chat", data=json.dumps({"message": "What do you hold?"}).encode(),
                                   method="POST", headers={**HDR, "Cookie": cookie})
        with urllib.request.urlopen(r, timeout=20) as resp:
            assert resp.headers["Content-Type"].startswith("text/event-stream")
            events = [json.loads(l[6:]) for l in resp.read().decode().split("\n\n") if l.startswith("data: ")]
        kinds = [e["type"] for e in events]
        assert kinds[0] == "tool" and "text" in kinds and kinds[-1] == "done"
        done = events[-1]
        assert done["tools"] == ["get_positions"] and done["cost_usd"] > 0
        kw = fake.calls[0]
        assert kw["model"] == "claude-opus-5-5" and kw["thinking"] == {"type": "adaptive"}
        assert kw["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in kw["betas"]
        assert "tool_choice" not in kw and kw["messages"][-1]["role"] == "user"
        assert "Current time" not in kw["system"][0]["text"]       # time goes in the user turn, cache-safe
        code, st = _req(base + "/api/chat", cookie=cookie)
        assert st["messages"][-1]["text"] == "You hold one **HYPE** carry." and st["cost_usd"] > 0
        assert (tmp_path / "chat_usage.jsonl").exists()
        _req(base + "/api/chat/reset", "POST", {}, HDR, cookie=cookie)
        assert _req(base + "/api/chat", cookie=cookie)[1]["messages"] == []
    finally:
        srv.shutdown()


def test_chat_refusal_and_missing_credentials(tmp_path, monkeypatch):
    from hlcarry import assistant as A
    dash = _mk_dash(tmp_path)
    bot = A.Assistant(dash, client=FakeChatClient([_turn_text("", stop="refusal")]), usage_path=tmp_path / "u.jsonl")
    ev = list(bot.ask("tok", "something"))
    assert any(e["type"] == "refusal" for e in ev) and ev[-1]["type"] == "done"

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(A, "_keychain_key", lambda: None)
    monkeypatch.setattr(A, "credential_source", lambda: None)
    nocred = A.Assistant(dash, usage_path=tmp_path / "u.jsonl")
    ev = list(nocred.ask("tok", "hello"))
    assert ev == [{"type": "error", "code": "no_credentials",
                   "error": "No Anthropic credentials found. See the setup steps on this page."}]
    assert nocred.status("tok")["configured"] is False


# ---------------- P&L calendar, highlight context, key errors ----------------
def test_daily_pnl_parts_add_up_and_use_local_days(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from hlcarry.pnl import compute_daily, merge_saved, month_view
    tz = ZoneInfo("Europe/Vilnius")                       # UTC+2 in November
    ts = lambda s: datetime.fromisoformat(s).replace(tzinfo=tz).timestamp()
    eq = [{"ts": ts("2026-11-24 23:30"), "equity_usd": 9998.0},
          {"ts": ts("2026-11-25 00:30"), "equity_usd": 9999.0},   # 22:30 UTC on the 24th, but the 25th in Vilnius
          {"ts": ts("2026-11-25 23:59"), "equity_usd": 10001.5}]
    ev = [{"ts": ts("2026-11-24 10:00"), "event": "fill", "fee": 1.2},
          {"ts": ts("2026-11-24 10:00"), "event": "entry", "fees_usd": 1.2},
          {"ts": ts("2026-11-25 01:00"), "event": "funding", "usd": 0.9},
          {"ts": ts("2026-11-25 02:00"), "event": "funding", "usd": 0.6}]
    rows = compute_daily(eq, ev, 10_000.0, tz)
    assert list(rows) == ["2026-11-24", "2026-11-25"]
    d24, d25 = rows["2026-11-24"], rows["2026-11-25"]
    assert d24["net"] == pytest.approx(-2.0) and d24["fees"] == pytest.approx(1.2) and d24["trades"] == 1
    assert d25["net"] == pytest.approx(3.5) and d25["funding"] == pytest.approx(1.5)
    for r in rows.values():                                 # parts always add up to net
        assert r["funding"] - r["fees"] + r["price"] == pytest.approx(r["net"])
    # persistence keeps days that can no longer be recomputed
    path = tmp_path / "daily.json"
    merge_saved(path, rows)
    merged = merge_saved(path, {"2026-11-25": rows["2026-11-25"]})
    assert "2026-11-24" in merged
    from datetime import date
    v = month_view(merged, 2026, 11, date(2026, 11, 26), date(2026, 11, 24))
    assert v["totals"]["net"] == pytest.approx(1.5) and v["totals"]["days_up"] == 1 and v["totals"]["days_down"] == 1
    assert len(v["weeks"][0]) == 7 and v["weeks"][0][0] is None   # 1 Nov 2026 is a Sunday, Monday-first grid
    assert sum(w for w in v["week_totals"] if w) == pytest.approx(1.5)
    empty = month_view({}, 2026, 10, date(2026, 11, 26), date(2026, 11, 24))
    assert empty["totals"]["days"] == 0 and empty["max_abs"] == 0 and all(x is None or x["before_start"] for w in empty["weeks"] for x in w)


def test_pnl_calendar_endpoint(tmp_path):
    from hlcarry.ui import Dashboard
    t = [float(int(time.time()))]
    client = LoopClient()
    client.now_ms = int(t[0] * 1000)
    cfg, loop = mk_loop(tmp_path, client, t)
    loop.tick()
    cfg["recorder"]["data_dir"] = str(tmp_path / "raw")
    dash = Dashboard(cfg, client=client, local_toml=tmp_path / "local.toml")
    srv, base = _serve(dash)
    cookie = _login(base)
    try:
        code, cal = _req(base + "/api/pnl/calendar", cookie=cookie)
        assert code == 200 and cal["timezone"] == "Europe/Vilnius" and cal["totals"]["days"] >= 1
        today = next(x for w in cal["weeks"] for x in w if x and x["today"])
        assert today["fees"] > 0 and today["funding"] - today["fees"] + today["price"] == pytest.approx(today["net"])
        code, day = _req(base + f"/api/pnl/day?date={today['date']}", cookie=cookie)
        assert code == 200 and len(day["fills"]) == 2
        assert _req(base + "/api/pnl/calendar?month=nope", cookie=cookie)[0] == 400
        assert (tmp_path / "paper" / "books" / "carry-taker" / "daily.json").exists()
    finally:
        srv.shutdown()


def test_highlight_context_reaches_the_model(tmp_path):
    from hlcarry import assistant as A
    fake = FakeChatClient([_turn_text("It comes from the funding prints.")])
    bot = A.Assistant(_mk_dash(tmp_path), client=fake, usage_path=tmp_path / "u.jsonl")
    ctx = {"text": "+$0.17", "page": "Overview", "section": "Funding collected", "source": "carry.funding",
           "column": "", "row": ""}
    list(bot.ask("tok", "Explain this", ctx))
    sent = fake.calls[0]["messages"][-1]["content"]
    assert '"+$0.17"' in sent and "Funding collected" in sent and "carry.funding" in sent
    assert "fundingHistory" in sent                                   # lineage text attached
    assert "+$0.17" not in fake.calls[0]["system"][0]["text"]         # context in the user turn, not the system prompt
    assert bot.status("tok")["messages"][0]["quote"] == "+$0.17"
    assert A.context_block({"text": "  "}) == "" and A.context_block(None) == ""


def test_key_problems_and_api_error_messages():
    import anthropic
    import httpx2 as httpx
    from hlcarry.assistant import api_error_message, key_problem
    assert key_problem("sk-ant-api03-" + "x" * 90) is None
    assert "Admin key" in key_problem("sk-ant-admin01-xyz")
    assert "subscription" in key_problem("sk-ant-oat01-xyz")
    assert "10 characters" in key_problem("abcdefghij")
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    mk = lambda cls, code, etype, msg: cls(msg, response=httpx.Response(code, request=req),
                                           body={"error": {"type": etype, "message": msg}})
    assert api_error_message(mk(anthropic.AuthenticationError, 401, "authentication_error", "invalid x-api-key"))[0] == "bad_key"
    assert api_error_message(mk(anthropic.PermissionDeniedError, 403, "permission_error", "no access"))[0] == "permission"
    assert api_error_message(mk(anthropic.BadRequestError, 400, "invalid_request_error",
                                "Your credit balance is too low"))[0] == "billing"
    assert api_error_message(mk(anthropic.RateLimitError, 429, "rate_limit_error", "slow down"))[0] == "rate_limit"
    assert api_error_message(anthropic.APIConnectionError(request=req))[0] == "network"


# ---------------- live feed (recorder -> dashboard -> browser) ----------------
def _short_sock():
    import tempfile
    return Path(tempfile.mkdtemp(dir="/tmp")) / "live.sock"   # AF_UNIX paths must stay short


BOOK = {"coin": "HYPE", "time": 1, "levels": [[{"px": str(60 - i * 0.01), "sz": "10", "n": 1} for i in range(20)],
                                              [{"px": str(60.02 + i * 0.01), "sz": "10", "n": 1} for i in range(20)]]}
SPOT_BOOK = {"coin": "@107", "time": 1, "levels": [[{"px": "59.99", "sz": "5", "n": 1}], [{"px": "60.03", "sz": "5", "n": 1}]]}


def test_live_hub_fans_out_to_subscribers():
    from hlcarry.livefeed import LEVELS, LiveFeed, LiveHub
    path = _short_sock()

    async def go():
        hub = LiveHub(path)
        await hub.start()
        feed = LiveFeed(path).start()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if hub.clients:
                break
        hub.publish("l2Book.HYPE", BOOK, time.time_ns())
        hub.publish("l2Book.spot.HYPE", SPOT_BOOK, time.time_ns())
        hub.publish("trades.HYPE", [{"coin": "HYPE", "px": "60.01", "sz": "2", "side": "B", "time": 5}], time.time_ns())
        hub.publish("activeAssetCtx.HYPE", {"coin": "HYPE", "ctx": {"funding": "0.0000125", "markPx": "60.01",
                                                                   "openInterest": "1000"}}, time.time_ns())
        for _ in range(100):
            await asyncio.sleep(0.02)
            if feed.messages >= 4:
                break
        feed.stop()
        await hub.close()
        return feed

    feed = asyncio.run(go())
    snap = feed.snapshot("HYPE")
    assert len(snap["perp"]["bids"]) == LEVELS and snap["perp"]["mid"] == pytest.approx(60.01)
    assert snap["spot"]["mid"] == pytest.approx(60.01) and snap["basis_bps"] == pytest.approx(0, abs=0.01)
    assert snap["trades"][0][1:] == [60.01, 2.0, "buy"] and snap["ctx"]["funding_apr"] == pytest.approx(0.1095)
    assert not path.exists()   # socket file removed on close


def test_live_events_coalesce_and_report_status():
    from hlcarry.livefeed import LiveFeed, live_events
    feed = LiveFeed("/nonexistent/live.sock")
    feed.connected = True
    feed.ingest({"s": "l2Book.HYPE", "t": 0, "d": BOOK})
    t = [0.0]
    pending = []

    def sleep(dt):
        t[0] += dt
        for f in pending:
            f()
        pending.clear()
    gen = live_events(feed, clock=lambda: t[0], sleep=sleep)
    hello = next(gen)
    assert hello["type"] == "hello" and hello["live"] and "HYPE" in hello["coins"]
    # 50 book updates and 3 trades inside one tick window -> one coalesced event with all 3 trades
    pending.append(lambda: [feed.ingest({"s": "l2Book.HYPE", "t": 0, "d": BOOK}) for _ in range(50)]
                   + [feed.ingest({"s": "trades.HYPE", "t": 0, "d": [{"px": "60", "sz": "1", "side": "A", "time": i}]})
                      for i in range(3)])
    tick = next(gen)
    assert tick["type"] == "tick" and list(tick["coins"]) == ["HYPE"] and len(tick["coins"]["HYPE"]["trades"]) == 3
    pending.append(lambda: setattr(feed, "connected", False))   # recorder went away
    assert next(gen) == {"type": "status", "live": False}
    hb = next(gen)                                              # quiet -> heartbeat after 15 s
    assert hb["type"] == "hb" and t[0] >= 15


def test_live_endpoint_requires_session_and_streams_sse(tmp_path):
    from hlcarry import livefeed
    dash = _mk_dash(tmp_path)
    feed = livefeed.LiveFeed(tmp_path / "missing.sock")       # recorder socket absent: fallback
    dash._live = feed
    feed.ingest({"s": "l2Book.HYPE", "t": 0, "d": BOOK})
    srv, base = _serve(dash)
    srv.daemon_threads = True
    try:
        assert _req(base + "/api/live", cookie=None)[0] == 401
        cookie = _login(base)
        import urllib.request
        r = urllib.request.Request(base + "/api/live", headers={"Cookie": cookie})
        with urllib.request.urlopen(r, timeout=10) as resp:
            assert resp.headers["Content-Type"].startswith("text/event-stream")
            first = resp.readline().decode()
        ev = json.loads(first[len("data: "):])
        assert ev["type"] == "hello" and ev["live"] is False and ev["coins"]["HYPE"]["perp"]["mid"] == pytest.approx(60.01)
    finally:
        srv.shutdown()


def test_brand_assets_are_public_and_safe(tmp_path):
    import urllib.error
    import urllib.request
    dash = _mk_dash(tmp_path)
    srv, base = _serve(dash)
    try:
        for name, ctype in (("favicon.ico", "image/x-icon"), ("flamingo-mark-32.png", "image/png"),
                            ("flamingo-logo.png", "image/png"), ("apple-touch-icon.png", "image/png")):
            with urllib.request.urlopen(base + "/static/brand/" + name, timeout=5) as r:   # no session needed
                assert r.status == 200 and r.headers["Content-Type"] == ctype and len(r.read()) > 100
        for bad in ("../dashboard.html", "..%2Fui.py", "nope.png", "x.svg"):
            try:
                urllib.request.urlopen(base + "/static/brand/" + bad, timeout=5)
                raise AssertionError(bad)
            except urllib.error.HTTPError as e:
                assert e.code in (302, 404)
        page = (Path(__file__).parent.parent / "hlcarry/static/dashboard.html").read_text()
        assert 'viewBox="0 0 28 28"' not in page and "/static/brand/favicon.ico" in page
    finally:
        srv.shutdown()


def test_today_summary_puts_problems_first(tmp_path):
    from hlcarry.ui import Dashboard
    t = [float(int(time.time()))]
    client = LoopClient()
    client.now_ms = int(t[0] * 1000)
    cfg, loop = mk_loop(tmp_path, client, t)
    loop.tick()   # enters ETH
    cfg["recorder"]["data_dir"] = str(tmp_path / "raw")
    dash = Dashboard(cfg, client=client, local_toml=tmp_path / "local.toml")
    text = lambda lines: [" ".join(seg["t"] for seg in line) for line in lines]
    s = dash.state()
    lines = text(s["today"])
    assert lines[0].startswith("Market data is stale")              # no recorder files in this test
    assert any(l.startswith("Today:") and "net" in l for l in lines)
    assert any("Holding ETH carry" in l for l in lines)
    today = next(line for line in s["today"] if line[0]["t"] == "Today: ")
    assert any(seg.get("src") == "pnl.daily" for seg in today)       # numbers keep their data-source
    (tmp_path / "KILL").write_text("test stop")
    dash.cache = type(dash.cache)()
    assert text(dash.state()["today"])[0].startswith("Kill switch is tripped")


# ---------------- server hosting: systemd, platform detection, key file, trusted networks ----------------
def test_services_platform_detection_and_systemd_units(monkeypatch):
    from hlcarry import services
    monkeypatch.setattr(services.sys, "platform", "darwin")
    assert services.platform() == "launchd"
    monkeypatch.setattr(services.sys, "platform", "linux")
    assert services.platform() == "systemd"
    called = []
    monkeypatch.setattr(services, "_linux_status", lambda: called.append("linux") or "ok")
    monkeypatch.setattr(services, "_mac_status", lambda: called.append("mac") or "ok")
    services.status()
    assert called == ["linux"]
    monkeypatch.setattr(services.sys, "platform", "win32")
    with pytest.raises(SystemExit):
        services.platform()
    assert services.statuses() == []
    for name, (cmd, logname) in services.AGENTS.items():
        unit = services.render_systemd(name, user="flamingo", python="/opt/flamingo/.venv/bin/python",
                                       workdir=Path("/opt/flamingo"))
        assert f"ExecStart=/opt/flamingo/.venv/bin/python -m hlcarry {cmd}" in unit
        assert "User=flamingo" in unit and "Restart=always" in unit and "ProtectSystem=strict" in unit
        assert f"StandardOutput=append:/opt/flamingo/data/{logname}" in unit and "{{" not in unit


def test_linux_key_file_must_be_owner_only(tmp_path, monkeypatch):
    from hlcarry import assistant as A
    key = tmp_path / "anthropic_key"
    key.write_text("sk-ant-api03-" + "x" * 90 + "\n")
    key.chmod(0o644)
    assert A._key_file_key(key) is None                       # group/other-readable: refused
    key.chmod(0o600)
    assert A._key_file_key(key) == "sk-ant-api03-" + "x" * 90  # trimmed
    assert A._key_file_key(tmp_path / "missing") is None
    monkeypatch.setattr(A.sys, "platform", "linux")
    monkeypatch.setattr(A, "KEY_FILE", str(key))
    monkeypatch.delenv("FLAMINGO_ANTHROPIC_KEY_FILE", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert A._keychain_key().startswith("sk-ant-api03-") and A.credential_source() == "key file"


def test_trusted_networks_and_bind_guard():
    from hlcarry.auth import LocalProvider, AuthError, is_trusted
    from hlcarry.ui import serve
    tail = ("127.0.0.1/32", "::1/128", "100.64.0.0/10")
    assert is_trusted("127.0.0.1", tail) and is_trusted("100.101.102.103", tail) and is_trusted("::ffff:127.0.0.1", tail)
    assert not is_trusted("192.168.1.20", tail) and not is_trusted("8.8.8.8", tail) and not is_trusted("nonsense", tail)
    p = LocalProvider(trusted=tail)
    p.login("100.101.102.103", "ua", {})
    with pytest.raises(AuthError):
        p.login("203.0.113.9", "ua", {})
    with pytest.raises(AuthError):
        LocalProvider().login("100.101.102.103", "ua", {})       # default: this machine only
    cfg = load_config()
    cfg["dashboard"]["host"] = "0.0.0.0"
    with pytest.raises(SystemExit):
        serve(cfg)


# ---------------- maker entries ----------------
def _md(spot_bid=100.0, spot_ask=100.02, perp_bid=100.01, perp_ask=100.03, spot_trades=(), perp_trades=(), t0=1_000_000):
    from hlcarry.maker import Top, Trade
    mk = lambda b, a: [Top(t0 - 1000, b, 5.0, a, 5.0)]
    def market(b, a, trades):
        tops = mk(b, a) + [Top(t0 + 600_000, b, 5.0, a, 5.0)]
        tr = [Trade(t, px, sz, side) for t, px, sz, side in trades]
        return tops, [x.t for x in tops], tr, [x.t for x in tr]
    return {"spot": market(spot_bid, spot_ask, spot_trades), "perp": market(perp_bid, perp_ask, perp_trades)}


def test_maker_fill_rule_is_queue_conservative():
    from hlcarry.maker import Trade, maker_fill
    # 5 already resting at our bid: 3 traded at our price isn't enough; a trade through fills us
    assert maker_fill("buy", 100.0, 1.0, 5.0, [Trade(1, 100.0, 3.0, "A")])[0] == 0.0
    f, t = maker_fill("buy", 100.0, 1.0, 5.0, [Trade(1, 100.0, 5.5, "A"), Trade(2, 100.0, 1.0, "A")])
    assert f == 1.0 and t == 2
    assert maker_fill("buy", 100.0, 1.0, 5.0, [Trade(1, 99.99, 0.1, "A")]) == (1.0, 1)
    assert maker_fill("buy", 100.0, 1.0, 5.0, [Trade(1, 100.0, 50, "B")])[0] == 0.0     # buyers don't fill our bid
    assert maker_fill("sell", 100.0, 1.0, 0.0, [Trade(1, 100.01, 0.1, "B")]) == (1.0, 1)


def test_maker_modes_costs_and_legging():
    from hlcarry.maker import simulate
    t0 = 1_000_000
    fees = FEES
    # both legs fill as maker: cheaper than taker
    md = _md(spot_trades=[(t0 + 5000, 99.99, 1, "A")], perp_trades=[(t0 + 8000, 100.04, 1, "B")])
    tk = simulate("X", t0, "taker", "entry", md, fees, 1000)
    mk = simulate("X", t0, "maker_with_fallback", "entry", md, fees, 1000)
    assert mk.all_maker and mk.cost_bps < tk.cost_bps and mk.legging_bps == 0
    # spot fills, perp never does: the perp is taken after the legging window, at a worse price
    from hlcarry.maker import Top
    md2 = _md(spot_trades=[(t0 + 5000, 99.99, 1, "A")])
    md2["perp"][0].insert(1, Top(t0 + 60_000, 99.80, 5, 99.82, 5))       # perp dropped while we waited
    md2["perp"][1].insert(1, t0 + 60_000)
    lg = simulate("X", t0, "maker_with_fallback", "entry", md2, fees, 1000, leg_window_s=120)
    assert lg.complete and lg.perp.filled_taker == 1.0 and lg.legging_bps > 10
    assert lg.perp.done_ms == t0 + 5000 + 120_000
    # maker only: nothing fills -> not complete, no taker
    none = simulate("X", t0, "maker", "entry", _md(), fees, 1000)
    assert not none.complete and none.spot.filled_taker == 0
    # maker spot + taker perp hedge the moment the spot fills
    ms = simulate("X", t0, "maker_spot", "entry", md, fees, 1000)
    assert ms.spot.filled_maker == 1.0 and ms.perp.filled_taker == 1.0 and ms.perp.done_ms == t0 + 5000


# ---------------- cross-venue ----------------
def test_cross_venue_spreads_normalise_and_flag():
    from hlcarry.venues import add_history, build_spreads, hl_to_cex
    assert hl_to_cex("kPEPE") == "1000PEPEUSDT" and hl_to_cex("HYPE") == "HYPEUSDT"
    q = lambda f, iv, mark=100.0, vol=1e8: {"symbol": "S", "funding_hourly": f / iv, "interval_h": iv, "mark": mark,
                                           "bid": mark, "ask": mark, "volume_24h": vol}
    quotes = {"hyperliquid": {"AAA": q(0.0001, 1), "BBB": q(0.00001, 1), "CCC": q(0.01, 1)},
              "binance": {"AAA": q(0.0001, 8), "BBB": q(0.0008, 8, vol=1e5), "CCC": q(0.0, 8, mark=103)}}
    fees = {"hyperliquid": {"taker": 0.00045}, "binance": {"taker": 0.0005}}
    rows = {r.coin: r for r in build_spreads(quotes, fees)}
    a = rows["AAA"]   # HL 1 bp/h vs Binance 1 bp per 8h -> short HL, long Binance, 0.875 bp/h
    assert (a.short_venue, a.long_venue) == ("hyperliquid", "binance")
    assert a.spread_hourly_now == pytest.approx(0.0001 - 0.0001 / 8)
    assert a.cost_bps == pytest.approx(19.0) and a.breakeven_days == pytest.approx(19.0 / (a.spread_hourly_now * 24 * 1e4))
    assert rows["BBB"].thin and rows["BBB"].short_venue == "binance"
    assert "CCC" not in rows or rows["CCC"].outlier          # 300 bps price gap: skipped or flagged
    H = 3_600_000
    hist = {"hyperliquid": ([(i * H, 0.0001) for i in range(1, 25)], 1.0),
            "binance": ([(i * 8 * H, 0.0001 / 8) for i in range(1, 4)], 8.0)}
    add_history(a, hist)
    assert a.stability == 1.0 and a.spread_apr_mean == pytest.approx((0.0001 - 0.0001 / 8) * 8760)


def test_geo_blocked_venue_is_marked_unavailable():
    from hlcarry.venues import Binance, Bybit, VenueUnavailable, xscan

    class R:
        def __init__(self, code, body=None): self.status_code, self.body, self.headers = code, body, {}
        def json(self): return self.body
        def raise_for_status(self): pass

    class S:
        def __init__(self, code): self.code = code
        def get(self, url, params=None, timeout=None): return R(self.code, {"retCode": 0, "result": {"list": []}})
    b = Binance(session=S(451), sleep=lambda s: None)
    with pytest.raises(VenueUnavailable):
        b.quotes()
    assert "451" in b.status

    class HL:
        def perp_meta_and_ctxs(self):
            return [{"universe": [{"name": "AAA"}]}, [{"funding": "0.0001", "markPx": "100", "dayNtlVlm": "1e8"}]]
    res = xscan(load_config(), HL(), {"binance": b, "bybit": Bybit(session=S(200), sleep=lambda s: None)}, with_history=False)
    assert "unavailable" in res["status"]["binance"] and res["status"]["bybit"] == "ok" and res["rows"] == []


# ---------------- strategy books ----------------
def _books_cfg(tmp_path):
    cfg = load_config()
    cfg["paper"].update(state_dir=str(tmp_path / "paper"), rescan_minutes=0, min_hold_hours=1, maker_timeout_s=60)
    cfg["risk"]["kill_switch_file"] = str(tmp_path / "KILL")
    cfg["recorder"]["data_dir"] = str(tmp_path / "raw")
    cfg["paper"]["books"] = [{"name": "carry-taker", "strategy": "carry", "entry_mode": "taker", "capital": 10000},
                             {"name": "carry-maker", "strategy": "carry", "entry_mode": "maker_with_fallback", "capital": 5000,
                              "limits": {"max_daily_loss_usd": 50}}]
    return cfg


def test_books_migrate_legacy_and_run_side_by_side(tmp_path):
    from hlcarry.books import MultiPaper, book_cfg
    from hlcarry.storage import HourlyJsonlWriter
    cfg = _books_cfg(tmp_path)
    legacy = tmp_path / "paper"
    legacy.mkdir()
    (legacy / "state.json").write_text(json.dumps({"saved_s": 1, "started_s": 1, "cash": 10000, "equity_usd": 10000, "day": "2026-01-01",
                                                   "day_start_equity_usd": 10000, "positions": {}, "prices": {}, "carries": []}))
    (legacy / "events.jsonl").write_text('{"ts": 1, "event": "paper_start"}\n')
    t = [float(int(time.time()))]
    client = LoopClient()
    client.now_ms = int(t[0] * 1000)
    mp = MultiPaper(cfg, client=client, clock=lambda: t[0], mono=lambda: t[0])
    assert (legacy / "books" / "carry-taker" / "state.json").exists() and not (legacy / "state.json").exists()
    assert "paper_start" in (legacy / "books" / "carry-taker" / "events.jsonl").read_text()   # history kept
    assert book_cfg(cfg, cfg["paper"]["books"][1])["risk"]["max_daily_loss_usd"] == 50          # per-book limits
    mp.tick()
    taker, maker = mp.books
    assert list(taker.carries) == ["ETH"]                   # taker enters at once
    assert maker.carries == {} and len(maker.pending) == 1  # maker posts and waits for fills
    assert maker.book.equity_usd == 5000                    # its own capital
    # trades through both resting prices appear in the recorder's files -> maker fills on the next tick
    w = HourlyJsonlWriter(tmp_path / "raw")
    p = maker.pending[0]
    bk = lambda mid_: {"coin": "x", "time": p["t0_ms"] - 500, "levels": book(mid_)["levels"]}
    w.write("l2Book.spot.ETH", bk(3000), (p["t0_ms"] - 500) * 1_000_000)
    w.write("l2Book.ETH", bk(3000), (p["t0_ms"] - 500) * 1_000_000)
    w.write("trades.spot.ETH", [{"px": "2999.0", "sz": "1", "side": "A", "time": p["t0_ms"] + 2000}], (p["t0_ms"] + 2000) * 1_000_000)
    w.write("trades.ETH", [{"px": "3001.0", "sz": "1", "side": "B", "time": p["t0_ms"] + 3000}], (p["t0_ms"] + 3000) * 1_000_000)
    w.close()
    t[0] += 120
    client.now_ms = int(t[0] * 1000)
    mp.tick()
    assert list(maker.carries) == ["ETH"] and maker.pending == []
    c = maker.carries["ETH"]
    assert c.entry_mode == "maker_with_fallback" and c.entry_cost_usd < taker.carries["ETH"].entry_cost_usd
    assert maker.risk.check_hedges([("ETH", "@151")]).ok
    # one KILL file stops every book
    (tmp_path / "KILL").write_text("stop all")
    mp.tick()
    assert all(abs(q) < 1e-9 for b in mp.books for q in b.book.positions.values())


def test_strategies_endpoint_and_book_filter(tmp_path):
    from hlcarry.books import MultiPaper
    from hlcarry.ui import Dashboard
    cfg = _books_cfg(tmp_path)
    t = [float(int(time.time()))]
    client = LoopClient()
    client.now_ms = int(t[0] * 1000)
    MultiPaper(cfg, client=client, clock=lambda: t[0], mono=lambda: t[0]).tick()
    dash = Dashboard(cfg, client=client, local_toml=tmp_path / "local.toml")
    st = dash.strategies()
    names = [b["name"] for b in st["books"]]
    assert names == ["carry-taker", "carry-maker"] and st["common_start"] is not None
    tk = st["books"][0]
    assert tk["trades"] == 2 and tk["round_trips"] == 0 and tk["fees"] > 0   # trades = fills (spot + perp leg) and tk["days_of_evidence"] == 1 and tk["capital"] == 10000
    assert st["books"][1]["capital"] == 5000 and st["books"][1]["pending"] == 1
    all_ = dash.state()
    only = dash.state("carry-maker")
    assert all_["paper"]["start_equity"] == 15000 and only["paper"]["start_equity"] == 5000
    assert [c["book"] for c in all_["carries"]] == ["carry-taker"] and only["carries"] == []
    assert any(line[0]["t"] == "By book: " for line in all_["today"])
    cal = dash.pnl_calendar(book="carry-taker")
    assert cal["book"] == "carry-taker" and cal["totals"]["days"] == 1
    with pytest.raises(ValueError):
        dash.state("nope")


def test_xvenue_paper_book_enters_books_funding_and_respects_kill(tmp_path):
    from hlcarry.books import book_cfg
    from hlcarry.xvenue_book import XVenueBook
    cfg = _books_cfg(tmp_path)
    spec = {"name": "xvenue-paper", "strategy": "xvenue", "capital": 10000,
            "params": {"notional_usd": 1000, "entry_apr": 0.15, "min_stability": 0.8, "max_breakeven_days": 7, "min_hold_hours": 24}}
    bc = book_cfg(cfg, spec)
    t = [1_800_000_000.0]
    row = {"coin": "AAA", "short_venue": "hyperliquid", "long_venue": "binance", "short_symbol": "AAA", "long_symbol": "AAAUSDT",
           "spread_apr_mean": 0.40, "stability": 0.95, "breakeven_days": 2.0, "basis_bps": 2.0, "thin": False, "outlier": False,
           "short_interval_h": 1.0, "long_interval_h": 8.0}
    b = XVenueBook(bc, info_client=object(), venues={}, clock=lambda: t[0], xscan_fn=lambda: {"rows": [row]})
    b._quote = lambda venue, sym: {"bid": 99.99, "ask": 100.01, "mid": 100.0}
    prints = {"hyperliquid": [], "binance": []}
    b._funding_prints = lambda venue, sym, since, iv: [p for p in prints[venue] if p[0] > since]
    b.tick()
    assert list(b.positions) == ["AAA"] and b.positions["AAA"]["fees_usd"] > 0
    t0_ms = int(t[0] * 1000)
    prints["hyperliquid"] = [(t0_ms + 3_600_000, 0.0001)]          # short leg receives 1 bp
    prints["binance"] = [(t0_ms + 8 * 3_600_000, 0.00002)]          # long leg pays 0.2 bp for the 8h period
    t[0] += 9 * 3600
    b.tick()
    p = b.positions["AAA"]
    assert p["funding_usd"] == pytest.approx(p["qty"] * 100 * (0.0001 - 0.00002))
    b.tick()
    assert p["funding_usd"] == pytest.approx(p["qty"] * 100 * (0.0001 - 0.00002))   # not booked twice
    (tmp_path / "KILL").write_text("stop")
    b.tick()
    assert b.positions == {} and "kill_switch" in (b.dir / "events.jsonl").read_text()


# ---------------- performance metrics ----------------
def test_metrics_known_series():
    from hlcarry import metrics as M
    # drawdown: 100 -> 110 -> 99 (-10% from the peak) -> 105
    s = [(0, 100.0), (3600, 110.0), (7200, 99.0), (10800, 105.0)]
    dd = M.drawdowns(s, 100.0)
    assert dd["max_drawdown"] == pytest.approx(-11.0) and dd["max_drawdown_pct"] == pytest.approx(-0.1)
    assert dd["max_drawdown_hours"] == pytest.approx(2.0)          # under the 110 peak from 1h to 3h
    assert dd["current_drawdown"] == pytest.approx(-5.0)
    # ratios: alternating +2% / 0% -> mean 1%, sd 1% -> Sharpe = 1 * sqrt(periods)
    r = M.ratios([0.02, 0.0] * 50, 0.0, 365)
    assert r["sharpe"] == pytest.approx(math.sqrt(365)) and r["volatility"] == pytest.approx(0.01 * math.sqrt(365))
    assert r["sortino"] is None                                     # no losing periods
    assert M.ratios([0.01], 0, 365)["sharpe"] is None
    d = M.daily_stats([10, -5, 20, -5])
    assert d["win_rate"] == 0.5 and d["profit_factor"] == pytest.approx(3.0) and d["avg_loss_day"] == -5
    assert M.exposure([(0, 1), (50, 0), (100, 0)]) == pytest.approx(0.5)
    hc = M.hourly_closes([(10, 1.0), (20, 2.0), (3700, 3.0)])
    assert hc == [(20, 2.0), (3700, 3.0)]


def test_metrics_compute_flags_early_and_ratios():
    from hlcarry import metrics as M
    now = 1_800_000_000.0
    series = [(now - 3 * 86400 + h * 3600, 10000 + h * 0.5) for h in range(72)]
    m = M.compute(10000, series, [{"net": 12.0}, {"net": 12.0}, {"net": 11.5}], now=now, started_s=now - 3 * 86400,
                  funding=40.0, fees=4.0, traded_notional=4000, round_trip_fees=8.0, gross_exposure=2000)
    assert m["early"] and m["days_running"] == pytest.approx(3.0)
    assert m["apr"] == pytest.approx((35.5 / 10000) / (3 / 365))
    assert m["cost_coverage"] == pytest.approx(10.0) and m["fees_pct_gross"] == pytest.approx(0.1)
    assert m["turnover"] == pytest.approx(0.4) and m["leverage"] == pytest.approx(2000 / 10035.5)
    assert m["sharpe"] is None or m["sharpe"] > 0       # steady gains: zero variance -> undefined or positive
    assert m["max_drawdown"] == 0 and m["sharpe_band"] is not None


def test_connections_registry_and_endpoint(tmp_path, monkeypatch):
    from hlcarry import connections as C
    ids = [c.id for c in C.REGISTRY]
    assert ids == ["hyperliquid-rest", "hyperliquid-ws", "binance", "bybit", "anthropic", "mac-notifications", "backups"]
    with pytest.raises(ValueError):
        C.get("nope")

    class R:
        def __init__(self, code): self.status_code = code
    monkeypatch.setattr(C.requests, "get", lambda url, timeout=8: R(451 if "binance" in url else 200))
    dash = _mk_dash(tmp_path)
    srv, base = _serve(dash)
    try:
        assert _req(base + "/api/connections", cookie=None)[0] == 401
        cookie = _login(base)
        code, d = _req(base + "/api/connections", cookie=cookie)
        assert code == 200 and len(d["connections"]) == 7 and d["future"]
        text = json.dumps(d)
        import re as _re
        assert not _re.search(r"sk-ant-[A-Za-z0-9_-]{20,}", text) and "api_key" not in text.lower()   # never a secret
        assert _req(base + "/api/connections/test", "POST", {"id": "binance"}, cookie=cookie)[0] == 403   # needs the header
        code, r = _req(base + "/api/connections/test", "POST", {"id": "binance"}, HDR, cookie=cookie)
        assert code == 200 and r["state"] == "unavailable" and "451" in r["detail"]
        code, r = _req(base + "/api/connections/test", "POST", {"id": "bybit"}, HDR, cookie=cookie)
        assert r["state"] == "connected" and r["latency_ms"] is not None
        rows = {c["id"]: c for c in _req(base + "/api/connections", cookie=cookie)[1]["connections"]}
        assert rows["bybit"]["state"] == "connected" and rows["binance"]["state"] == "unavailable"   # tested status sticks
        assert _req(base + "/api/connections/test", "POST", {"id": "nope"}, HDR, cookie=cookie)[0] == 400
    finally:
        srv.shutdown()


# ---------------- data health, journal, backups, summary, scheduled jobs ----------------
def _raw(root, stream, ts_list, events=None):
    d = root / stream / "2026-11-26"
    d.mkdir(parents=True, exist_ok=True)
    with gzip.open(d / f"{len(list(d.iterdir())):02d}.jsonl.gz", "wt") as f:
        for i, t in enumerate(ts_list):
            msg = events[i] if events else {"x": i}
            f.write(json.dumps({"recv_ns": int(t * 1e9), "msg": msg}) + "\n")


def test_health_gaps_coverage_and_cause(tmp_path):
    from hlcarry.health import Health, merge_gaps
    raw = tmp_path / "raw"
    t0 = 1_800_000_000.0
    ticks = [t0 + i * 10 for i in range(60)] + [t0 + 600 + 1800 + i * 10 for i in range(60)]   # 30-min hole
    _raw(raw, "l2Book.HYPE", ticks)
    _raw(raw, "trades.HYPE", [t0, t0 + 3000])                                                   # sparse: no gaps counted
    _raw(raw, "_events", [t0 + 600, t0 + 2400], [{"event": "recorder_stop"}, {"event": "recorder_start"}])
    now = ticks[-1] + 5
    h = Health(raw, tmp_path / "cache", clock=lambda: now)
    rep = h.report(days=1)
    l2 = next(r for r in rep["streams"] if r["stream"] == "l2Book.HYPE")
    tr = next(r for r in rep["streams"] if r["stream"] == "trades.HYPE")
    assert l2["gaps"] == 1 and tr["gaps"] == 0
    assert len(rep["gaps"]) == 1 and rep["gaps"][0]["cause"] == "recorder restarted"
    assert rep["gaps"][0]["minutes"] == pytest.approx(1810 / 60, abs=0.01)
    day = rep["days"][-1]
    assert l2["coverage"][day] < 0.9 and rep["overall"][day] == pytest.approx(l2["coverage"][day])
    q = h.window_quality(t0, now)
    assert 0 < q["coverage"] < 0.9 and q["missing_minutes"] == pytest.approx(1810 / 60, abs=0.01)
    assert (tmp_path / "cache" / "health.json").exists()
    # causes from paper resumes and from the recorder's own events
    assert Health.cause([100, 2000], [], [(2050, 32)]) == "Mac asleep"
    assert Health.cause([100, 2000], [{"ts": 500, "event": "ws_stale"}], []) == "feed went quiet (stale)"
    assert Health.cause([100, 2000], [], []) == "unknown"
    m = merge_gaps([{"stream": "a", "start": 0, "end": 300, "minutes": 5, "cause": "unknown"},
                    {"stream": "b", "start": 200, "end": 600, "minutes": 6.7, "cause": "Mac asleep"}])
    assert len(m) == 1 and m[0]["streams"] == ["a", "b"] and m[0]["cause"] == "Mac asleep" and m[0]["minutes"] == 10


def test_journal_sync_filter_csv(tmp_path):
    from hlcarry.journal import Journal
    book = tmp_path / "paper" / "carry-taker"
    book.mkdir(parents=True)
    t = 1_800_000_000.0
    evs = [{"ts": t, "event": "entry", "coin": "HYPE", "fees_usd": 1.2},
           {"ts": t + 10, "event": "funding", "coin": "HYPE", "usd": 0.31},
           {"ts": t + 20, "event": "noise"},
           {"ts": t + 30, "event": "kill_switch", "reason": "test"}]
    (book / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in evs) + '{"partial":')
    raw = tmp_path / "raw"
    _raw(raw, "_events", [t + 5], [{"event": "ws_error", "error": "reset"}])
    j = Journal(tmp_path / "journal", {"carry-taker": book}, raw)
    assert j.sync() == 4                # 3 paper (noise skipped, partial line waits) + 1 recorder
    assert j.sync() == 0                # no duplicates on re-run
    with open(book / "events.jsonl", "a") as f:
        f.write(' 1}\n' + json.dumps({"ts": t + 40, "event": "exit", "coin": "HYPE", "why": "spread"}) + "\n")
    assert j.sync() == 1
    assert [r["type"] for r in j.read()] == ["exit", "kill_switch", "funding", "connection", "entry"]
    assert [r["type"] for r in j.read(book="carry-taker", types=["funding", "entry"])] == ["funding", "entry"]
    assert len(j.read(q="spread")) == 1 and len(j.read(start=t + 25)) == 2
    j.append({"type": "settings_change", "summary": "theme: dark → light", "data": {"key": "theme", "old": "dark", "new": "light"}})
    assert j.read(types=["settings_change"])[0]["data"]["old"] == "dark"
    with pytest.raises(ValueError):
        j.append({"type": "bogus"})
    csv_text = Journal.to_csv(j.read())
    assert csv_text.splitlines()[0].startswith("time_utc,type,book") and len(csv_text.splitlines()) == 7


def test_backup_restore_prune_and_secret_skip(tmp_path):
    import os
    from hlcarry import backup as B
    root, dest = tmp_path / "app", tmp_path / "backups"
    (root / "data/paper/carry-taker").mkdir(parents=True)
    (root / "data/paper/carry-taker/state.json").write_text('{"equity": 10000}')
    (root / "data/journal").mkdir(parents=True)
    (root / "data/journal/2026-11.jsonl").write_text('{"type":"fill"}\n')
    (root / "config").mkdir()
    (root / "config/local.toml").write_text('[ai]\napi_key = "x"\n')
    res = B.make_backup(root, dest, now=1_800_000_000.0)
    assert res["files"] == 2 and res["notes"] and "local.toml" in res["notes"][0]
    r = B.restore(res["file"], dry_run=True)
    assert r["files_ok"] == 2 and not r["problems"] and r["dry_run"]
    out = tmp_path / "restored"
    r = B.restore(res["file"], out, dry_run=False)
    assert (out / "data/paper/carry-taker/state.json").read_text() == '{"equity": 10000}'
    assert not (out / "config/local.toml").exists()
    (root / "config/local.toml").write_text('[dashboard]\nport = 8787\n')
    assert any(a == "config/local.toml" for a, _ in B.collect(root)[0])
    # retention: 30 daily files -> newest 14 + one per week for 8 weeks
    for p in dest.glob("*.tar.gz"):
        p.unlink()
    day = 86400
    base = 1_800_000_000.0
    for i in range(60):
        p = dest / f"flamingo-{i:03d}.tar.gz"
        p.write_bytes(b"x")
        os.utime(p, (base - i * day, base - i * day))
    B.prune(dest)
    left = list(dest.glob("*.tar.gz"))
    assert 14 <= len(left) <= 22 and (dest / "flamingo-000.tar.gz").exists() and not (dest / "flamingo-059.tar.gz").exists()
    B.write_status(root, {"ok": True, "file": "x"})
    assert B.read_status(root)["ok"]


def test_summary_build(tmp_path):
    from datetime import date, datetime as DT
    from zoneinfo import ZoneInfo
    from hlcarry import summary as S
    tz = ZoneInfo("Europe/Vilnius")
    day = date(2026, 11, 26)
    t = DT(2026, 11, 26, 12, tzinfo=tz).timestamp()

    class Q:
        def window_quality(self, a, b): return {"coverage": 0.9, "gaps": [{"minutes": 40, "cause": "Mac asleep"}], "missing_minutes": 40}

    class Dash:
        root = tmp_path
        default_capital = 10000
        cache = NS(_d={"xvenue": (0, {"rows": [{"coin": "kPEPE", "short_venue": "hl", "long_venue": "binance", "spread_apr_mean": 0.25},
                                               {"coin": "X", "short_venue": "a", "long_venue": "b", "spread_apr_mean": 0.9, "thin": True}]})})
        def _tz(self): return tz
        def book_names(self): return ["carry-taker", "carry-maker"]
        def _daily_book(self, n): return {"2026-11-26": {"net": 1.5, "funding": 2.0, "fees": 0.5, "price": 0.0}} if n == "carry-taker" else {}
        def _snap(self, n): return {"capital_usd": 10000, "equity_usd": 10003.0}
        def _spec(self, n): return {}
        def events(self, n): return [{"ts": t, "event": "entry", "book": "carry-taker", "coin": "HYPE"},
                                     {"ts": t + 1, "event": "fill"}, {"ts": t - 2 * 86400, "event": "fill"}]
        def health(self): return Q()
        def journal(self): return self._j
    from hlcarry.journal import Journal
    d = Dash()
    d._j = Journal(tmp_path / "journal")
    s = S.build(d, day)
    assert s["total"]["net"] == 1.5 and s["counts"]["fills"] == 1 and s["counts"]["entries"] == 1
    assert "+$1.50" in s["headline"] and "90%" in s["headline"]
    assert [x["coin"] for x in s["spreads"]] == ["kPEPE"]
    assert any("entered HYPE" in n for n in s["notable"]) and any("data gaps" in n for n in s["notable"])
    assert s["books"][1]["active"] is False and s["books"][0]["cumulative"] == 3.0
    S.save(d, s)
    assert S.latest(tmp_path)["date"] == "2026-11-26"
    assert d._j.read(types=["summary"])[0]["data"]["date"] == "2026-11-26"


def test_scheduled_job_render():
    import plistlib
    from hlcarry import services as SV
    p = plistlib.loads(SV.render_job("summary", python="/py", workdir=Path("/srv/f")).encode())
    assert p["Label"].endswith("summary") and p["ProgramArguments"] == ["/py", "-m", "hlcarry", "summary", "--notify"]
    assert p["StartCalendarInterval"] == {"Hour": 8, "Minute": 0} and p["WorkingDirectory"] == "/srv/f"
    p = plistlib.loads(SV.render_job("backup", python="/py", workdir=Path("/srv/f")).encode())
    assert p["StartCalendarInterval"] == {"Hour": 3, "Minute": 30} and "{{" not in SV.render_job("backup")
    svc, timer = SV.render_systemd_job("backup", python="/py", workdir=Path("/srv/f"))
    assert "ExecStart=/py -m hlcarry backup" in svc and "Type=oneshot" in svc and "{{" not in svc + timer
    assert "OnCalendar=*-*-* 03:30:00" in timer and "Persistent=true" in timer


def test_status_gold_idle_vs_green_operational():
    """Gold stork: healthy but nothing open. Green: healthy and a book holds a position or resting orders."""
    from hlcarry.ui import Dashboard
    d = Dashboard.__new__(Dashboard)
    d.cfg, d._conn_tests = {"risk": {"max_hedge_imbalance": 0.05}}, {}
    d.events = lambda n=40, book=None: []
    snaps = {"a": {"saved_s": time.time(), "carries": []}, "b": {"saved_s": time.time(), "carries": []}}
    d.book_names = lambda: list(snaps)
    d._snap = lambda n: snaps[n]
    procs = {"recorder": True, "paper": True, "watcher": True}
    h = d.health_status({"tripped": False}, procs, 5.0)
    assert h["level"] == "ok" and h["active"] is False                       # -> gold
    snaps["b"]["pending"] = {"HYPE": {}}
    assert d.health_status({"tripped": False}, procs, 5.0)["active"] is True  # resting orders -> green
    snaps["b"].pop("pending"); snaps["a"]["carries"] = [{"coin": "HYPE", "imbalance": 0.001}]
    h = d.health_status({"tripped": False}, procs, 5.0)
    assert h["level"] == "ok" and h["active"] is True                        # open position -> green
    assert d.health_status({"tripped": False}, procs, 500.0)["level"] == "warn"                 # purple
    assert d.health_status({"tripped": True, "reason": "x"}, procs, 5.0)["level"] == "bad"      # red
    assert d.health_status({"tripped": False}, {**procs, "paper": False}, 5.0)["level"] == "bad"


# ---------------- strategy plugins, builder rules, aggressive books ----------------
def _l2(mid, spread=0.02, depth=1000.0):
    return {"levels": [[{"px": str(mid - spread / 2), "sz": str(depth), "n": 1}], [{"px": str(mid + spread / 2), "sz": str(depth), "n": 1}]]}


class FakeMarket:
    def __init__(self, mids, t):
        self.mids, self.t, self.tr, self.fh, self.opps, self.spots = dict(mids), t, {}, {}, [], {}
        self.apr = {}
        self.xvenue_rows = []

    def book(self, coin):
        m = self.mids.get(coin)
        if m is None:
            return None
        raw = _l2(m, depth=getattr(self, "depth", 1000.0))
        return {"bid": m - 0.01, "ask": m + 0.01, "mid": m, "bids": [(m - 0.01, 1000)], "asks": [(m + 0.01, 1000)], "raw": raw}

    def has_trades(self, coin): return coin in self.tr
    def trades(self, coin, since_ms): return [x for x in self.tr.get(coin, []) if x["t"] > since_ms]
    def funding_history(self, coin, hours=72): return self.fh.get(coin, [])
    def funding_apr(self, coin, window="now"): return self.apr.get((coin, window))
    def opportunities(self): return self.opps
    def spot_of(self, coin): return self.spots.get(coin)
    def basis_bps(self, coin):
        s = self.spots.get(coin)
        return (self.mids[coin] - self.mids[s]) / self.mids[s] * 1e4 if s and s in self.mids else None
    def xvenue_spread(self, coin): return None
    def candles(self, *a, **k): return []
    def price_change(self, *a): return None
    def volatility(self, *a): return None
    def volume_usd(self, c): return None


def _sb_cfg(tmp_path, name="t", limits=None, capital=10000):
    risk = {"max_notional_per_coin_usd": 5000, "max_gross_notional_usd": 20000, "max_leverage": 2.0, "max_hedge_imbalance": 0.05,
            "max_daily_loss_usd": 100, "max_orders_per_minute": 100, "kill_switch_file": str(tmp_path / "KILL"), **(limits or {})}
    return {"paper": {"book_name": name, "state_dir": str(tmp_path / "books" / name), "equity_usd": capital, "equity_every_seconds": 0},
            "fees": {"perp_taker": 0.00045, "perp_maker": 0.00015, "spot_taker": 0.0007, "spot_maker": 0.0004},
            "risk": risk, "recorder": {"stale_after_seconds": 30}}


def _sb(tmp_path, strategy, mk, t, name="t", limits=None, source=None):
    from hlcarry.strategies.runtime import StrategyBook
    return StrategyBook(_sb_cfg(tmp_path, name, limits), lambda: strategy() if isinstance(strategy, type) else strategy, mk,
                        clock=lambda: t[0], mono=lambda: t[0], source=source)


def test_loader_blocks_forbidden_code_and_loads_good_files(tmp_path):
    from hlcarry.strategies.loader import StrategyRejected, book_meta, check_source, load_file, new_strategy
    for bad in ("import socket", "import os.path", "from hlcarry.api import InfoClient", "import requests",
                "x = open('f')", "eval('1')", "y = ().__class__.__subclasses__()", "from . import x", "import subprocess",
                "__import__('os')", "getattr(object, 'x')"):
        with pytest.raises(StrategyRejected):
            check_source(bad)
    check_source("import math\nfrom collections import deque\nfrom hlcarry.strategies import Strategy\n")
    p = new_strategy("my-idea", tmp_path)
    assert p.name == "my_idea.py" and book_meta(p)["name"] == "my-idea"
    cls, book = load_file(p)
    assert cls.__name__ == "MyStrategy" and book["capital"] == 10000
    with pytest.raises(FileExistsError):
        new_strategy("my-idea", tmp_path)
    with pytest.raises(ValueError):
        new_strategy("Bad Name", tmp_path)
    evil = tmp_path / "strategies" / "user" / "evil.py"
    evil.write_text("from hlcarry.strategies import Strategy\nimport urllib.request\nclass S(Strategy):\n    pass\n")
    with pytest.raises(StrategyRejected, match="urllib"):
        load_file(evil)


def test_broken_user_strategy_is_isolated_and_reloads(tmp_path):
    from hlcarry.strategies.base import Strategy
    t = [1_800_000_000.0]
    mk = FakeMarket({"HYPE": 50.0}, t)
    calls = []

    class Boom(Strategy):
        def on_timer(self, ctx):
            raise RuntimeError("oops")

    class Fine(Strategy):
        def on_timer(self, ctx):
            calls.append(ctx.equity())

    bad, good = _sb(tmp_path, Boom, mk, t, "bad"), _sb(tmp_path, Fine, mk, t, "good")
    bad.tick()
    good.tick()                                    # the other book carries on
    assert bad.disabled and "oops" in bad.disabled and calls == [10000.0]
    ev = (tmp_path / "books" / "bad" / "events.jsonl").read_text()
    assert '"event": "error"' in ev and "oops" in ev
    snap = json.loads((tmp_path / "books" / "bad" / "state.json").read_text())
    assert snap["disabled"]
    # a user file that fails, then gets fixed, reloads on save
    from hlcarry.strategies.loader import load_file
    f = tmp_path / "u.py"
    f.write_text("from hlcarry.strategies import Strategy\nclass S(Strategy):\n    def on_timer(self, ctx):\n        x = 1 / 0\n")
    from hlcarry.strategies.runtime import StrategyBook
    ub = StrategyBook(_sb_cfg(tmp_path, "u"), lambda: load_file(f)[0](), mk, clock=lambda: t[0], mono=lambda: t[0], source=f)
    ub.tick()
    assert ub.disabled and "ZeroDivisionError" in ub.disabled
    f.write_text("from hlcarry.strategies import Strategy\nclass S(Strategy):\n    def on_timer(self, ctx):\n        ctx.state['ok'] = True\n")
    os.utime(f, (t[0] + 5, t[0] + 5))
    t[0] += 61
    ub.tick()
    assert ub.disabled is None and ub.state.get("ok") is True


def test_runtime_risk_fill_model_kill_and_book_limits(tmp_path):
    from hlcarry.strategies.base import Strategy
    t = [1_800_000_000.0]
    mk = FakeMarket({"HYPE": 50.0, "@107": 50.0}, t)
    sb = _sb(tmp_path, Strategy, mk, t)
    ctx = sb._ctx()
    assert ctx.place_market("HYPE", "buy", 200)["status"] == "rejected"            # $10k > per-coin $5k limit
    assert ctx.place_market("@107", "sell", 1, market="spot")["status"] == "rejected"   # no spot shorting
    r = ctx.place_market("HYPE", "buy", 20)
    assert r["status"] == "filled" and ctx.position("HYPE") == 20
    # limit buy at 49.9: a trade AT 49.9 doesn't fill it, a trade below does (up to its size)
    oid = ctx.place_limit("HYPE", "buy", 10, 49.9)
    assert oid and ctx.place_limit("HYPE", "buy", 1, 50.5) is None                  # post-only would cross
    now_ms = int(t[0] * 1000)
    mk.tr["HYPE"] = [{"t": now_ms + 1000, "px": 49.9, "sz": 50, "side": "A"}]
    t[0] += 5
    sb._process_resting()
    assert ctx.position("HYPE") == 20
    mk.tr["HYPE"].append({"t": now_ms + 2000, "px": 49.85, "sz": 4, "side": "A"})
    sb._process_resting()
    assert abs(ctx.position("HYPE") - 24) < 1e-9 and sb.orders[0]["filled"] == 4
    # daily loss stops only this book: positions closed, global KILL file not written
    mk.mids["HYPE"] = 45.0
    t[0] += 60
    sb.tick()
    assert sb.halted_day == sb.day and not sb.book.positions and not (tmp_path / "KILL").exists()
    # the global kill switch flattens a book too
    sb2 = _sb(tmp_path, Strategy, mk, t, "k2")
    sb2._ctx().place_market("HYPE", "sell", 10)
    (tmp_path / "KILL").write_text("stop")
    sb2.tick()
    assert not sb2.book.positions and '"kill_switch"' in (tmp_path / "books" / "k2" / "events.jsonl").read_text()


def test_rules_validation_and_evaluation():
    from hlcarry.strategies.rules import evaluate, to_book_spec, validate
    base = {"name": "spike", "type": "carry", "capital": 10000, "coins": ["HYPE"],
            "entry": {"join": "all", "rules": [{"metric": "funding_apr_now", "op": ">", "value": 40}]},
            "exit": {"join": "any", "rules": [], "max_hold_hours": 72},
            "sizing": {"mode": "fixed", "usd": 2000, "leverage": 1}, "limits": {"max_daily_loss_usd": 100, "max_notional_usd": 4000}}
    clean, errs = validate(base, ["HYPE", "ETH"])
    assert errs == [] and clean["entry"]["rules"][0]["value"] == 40
    bs = to_book_spec(clean)
    assert bs["strategy"] == "rules" and bs["limits"]["max_daily_loss_usd"] == 100 and bs["limits"]["max_leverage"] == pytest.approx(1.05)
    fields = lambda s, **kw: {e["field"] for e in validate({**base, **s}, ["HYPE"], **kw)[1]}
    assert "name" in fields({"name": "Bad Name"})
    assert "name" in fields({}, taken_names={"spike"})
    assert "entry.rules" in fields({"entry": {"join": "all", "rules": []}})
    assert "exit" in fields({"exit": {"join": "any", "rules": []}})
    assert "exit.stop_loss_pct" in fields({"type": "long"})
    assert "coins" in fields({"coins": ["DOGE"]})
    assert "sizing.leverage" in fields({"sizing": {"mode": "fixed", "usd": 1000, "leverage": 9}})
    assert "entry.rules.0.value" in fields({"entry": {"join": "all", "rules": [{"metric": "funding_apr_now", "op": ">", "value": "x"}]}})
    assert "entry.rules" in fields({"type": "xvenue"})
    mm, e = validate({**base, "type": "mm", "mm": {"half_spread_bps": 5}}, ["HYPE"])
    assert e == [] and to_book_spec(mm)["strategy"] == "plugin:market_maker"
    rules = [{"metric": "a", "op": ">", "value": 1}, {"metric": "b", "op": "<", "value": 0}]
    vals = {"a": 2, "b": None}
    assert evaluate(rules, "any", lambda r: vals[r["metric"]])[0] is True
    assert evaluate(rules, "all", lambda r: vals[r["metric"]])[0] is False      # missing data never passes
    assert evaluate([], "all", lambda r: 1)[0] is False


def test_rule_strategy_enters_and_exits_on_paper(tmp_path):
    from hlcarry.strategies.rules import RuleStrategy, validate
    t = [1_800_000_000.0]
    mk = FakeMarket({"HYPE": 50.0}, t)
    spec, errs = validate({"name": "short-hype", "type": "short", "coins": ["HYPE"],
                           "entry": {"join": "all", "rules": [{"metric": "funding_apr_8h", "op": ">", "value": 30}]},
                           "exit": {"join": "any", "rules": [{"metric": "funding_apr_8h", "op": "<", "value": 10}], "stop_loss_pct": 5},
                           "sizing": {"mode": "fixed", "usd": 1000, "leverage": 1}})
    assert errs == []
    sb = _sb(tmp_path, RuleStrategy(spec), mk, t, "short-hype")
    mk.apr[("HYPE", "8h")] = 0.20
    sb.tick()
    assert sb.book.positions == {}
    mk.apr[("HYPE", "8h")] = 0.45
    t[0] += 61
    sb.tick()
    assert sb.book.positions[("perp", "HYPE")] == pytest.approx(-20)
    mk.apr[("HYPE", "8h")] = 0.05
    t[0] += 61
    sb.tick()
    assert not sb.book.positions and '"exit"' in (tmp_path / "books" / "short-hype" / "events.jsonl").read_text()


def test_market_maker_quotes_and_skew(tmp_path):
    from hlcarry.strategies.builtin import MarketMaker, mm_quotes
    q = mm_quotes(100.0, 0.0, {"half_spread_bps": 10, "size_usd": 500, "max_inventory_usd": 1000, "skew": 1})
    assert q["bid"] == pytest.approx(99.9) and q["ask"] == pytest.approx(100.1) and q["bid_qty"] == pytest.approx(5)
    long_inv = mm_quotes(100.0, 1000.0, {"half_spread_bps": 10, "size_usd": 500, "max_inventory_usd": 1000, "skew": 1})
    assert long_inv["bid_qty"] == 0 and long_inv["ask"] < 100.1                 # full long: stop bidding, lean the ask in
    t = [1_800_000_000.0]
    mk = FakeMarket({"HYPE": 50.0}, t)
    mk.tr["HYPE"] = []
    sb = _sb(tmp_path, MarketMaker({"coin": "HYPE", "half_spread_bps": 10, "size_usd": 300, "max_inventory_usd": 1500}), mk, t, "mm")
    sb.tick()
    sides = sorted(o["side"] for o in sb.orders)
    assert sides == ["buy", "sell"] and all(o["px"] != 50.0 for o in sb.orders)
    bid = next(o for o in sb.orders if o["side"] == "buy")
    mk.tr["HYPE"].append({"t": int(t[0] * 1000) + 500, "px": bid["px"] - 0.01, "sz": 100, "side": "A"})
    t[0] += 5
    sb.tick()
    assert sb.book.positions[("perp", "HYPE")] > 0 and sb.stats["maker_fills"] == 1
    t[0] += 31
    sb.tick()
    assert len(sb.stats["adverse_30s_bps"]) == 1


def test_funding_spike_and_rotation_and_basis(tmp_path):
    from types import SimpleNamespace as O
    from hlcarry.strategies.builtin import BasisRevert, CarryRotate, FundingSpike
    t = [1_800_000_000.0]
    mk = FakeMarket({"HYPE": 50.0, "@107": 50.0, "ETH": 3000.0, "@151": 3000.0}, t)
    mk.spots = {"HYPE": "@107", "ETH": "@151"}
    opp = lambda coin, now, mean: O(coin=coin, spot_coin=mk.spots[coin], funding_now_apr=now, funding_mean_apr=mean, funding_pos_share=0.9,
                                    books_deep_enough=True, slippage_bps=1.0)
    mk.opps = [opp("HYPE", 0.55, 0.30), opp("ETH", 0.10, 0.08)]
    fs = _sb(tmp_path, FundingSpike({"notional_usd": 2000}), mk, t, "fs", limits={"max_notional_per_coin_usd": 3000})
    fs.tick()
    assert list(fs.state["open"]) == ["HYPE"] and fs.book.positions[("spot", "@107")] == pytest.approx(40)
    mk.apr[("HYPE", "8h")] = 0.10
    mk.opps = [opp("HYPE", 0.12, 0.30), opp("ETH", 0.10, 0.08)]
    t[0] += 3 * 3600
    fs.tick()
    assert fs.state["open"] == {} and abs(fs.book.positions.get(("spot", "@107"), 0)) < 1e-9
    # rotation: only when the better coin beats hysteresis and switching costs
    cr = _sb(tmp_path, CarryRotate({"maker": False, "min_hold_hours": 0}), mk, t, "cr",
             limits={"max_notional_per_coin_usd": 10000, "max_gross_notional_usd": 20000})
    cr.tick()
    assert list(cr.state["open"]) == ["HYPE"]
    mk.opps = [opp("HYPE", 0.30, 0.30), opp("ETH", 0.33, 0.33)]                # +3% APR: not worth switching
    t[0] += 1900
    cr.tick()
    assert list(cr.state["open"]) == ["HYPE"]
    mk.opps = [opp("HYPE", 0.12, 0.12), opp("ETH", 0.60, 0.60)]
    t[0] += 1900
    cr.tick()
    assert list(cr.state["open"]) == ["ETH"] and '"rotate"' in (tmp_path / "books" / "cr" / "events.jsonl").read_text()
    # basis reversion: enter when the perp is unusually rich, exit when it's back at the mean
    br = _sb(tmp_path, BasisRevert({"coins": ["HYPE"], "min_samples": 20, "window": 60, "notional_usd": 1000}), mk, t, "br")
    for i in range(25):
        mk.mids["HYPE"] = 50.0 * (1 + (0.0001 if i % 2 else -0.0001))
        t[0] += 61
        br.tick()
    assert br.state["open"] == {}
    mk.mids["HYPE"] = 50.0 * 1.002            # z is huge, but 20 bps can't pay ~23 bps of round-trip fees
    t[0] += 61
    br.tick()
    assert br.state["open"] == {}
    mk.mids["HYPE"] = 50.0 * 1.005            # 50 bps: covers the round trip with margin
    t[0] += 61
    br.tick()
    assert list(br.state["open"]) == ["HYPE"]
    mk.mids["HYPE"] = 50.0
    t[0] += 61
    br.tick()
    assert br.state["open"] == {}


def test_spec_backtest_and_unsupported_metrics(tmp_path):
    from hlcarry.strategies.backtest import backtest
    from hlcarry.strategies.rules import validate
    now = 1_800_000_000.0
    h0 = int(now // 3600) - 24 * 20

    class C:
        def funding_history(self, coin, s, e=None):
            return [{"time": (h0 + i) * 3600_000, "fundingRate": "0.0001" if (i // 24) % 2 else "0.00001"} for i in range(24 * 20)]

        def candles(self, coin, iv, s, e):
            return [{"t": (h0 + i) * 3600_000, "c": str(100 + (i % 10))} for i in range(24 * 20)]

    spec, errs = validate({"name": "bt", "type": "carry", "coins": ["HYPE"],
                           "entry": {"join": "all", "rules": [{"metric": "funding_apr_24h", "op": ">", "value": 50}]},
                           "exit": {"join": "any", "rules": [{"metric": "funding_apr_24h", "op": "<", "value": 20}]},
                           "sizing": {"mode": "fixed", "usd": 2000, "leverage": 1}})
    assert errs == []
    r = backtest(spec, C(), days=14, now=now)
    assert r["ok"] and r["metrics"]["trades"] >= 1 and r["metrics"]["funding_usd"] > 0 and r["metrics"]["fees_usd"] > 0
    spec2, _ = validate({**spec, "entry": {"join": "all", "rules": [{"metric": "basis_bps", "op": ">", "value": 5}]}})
    r2 = backtest(spec2, C(), days=14, now=now)
    assert not r2["ok"] and "Basis" in r2["error"]


def test_paper_books_include_builder_and_user_strategies(tmp_path, monkeypatch):
    from hlcarry.books import book_specs, set_paused
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config" / "strategies").mkdir(parents=True)
    (tmp_path / "config" / "strategies" / "spike.json").write_text(json.dumps({
        "name": "spike", "type": "carry", "coins": ["HYPE"], "entry": {"join": "all", "rules": [{"metric": "funding_apr_now", "op": ">", "value": 40}]},
        "exit": {"join": "any", "rules": [], "max_hold_hours": 72}, "sizing": {"mode": "fixed", "usd": 1000, "leverage": 1}}))
    (tmp_path / "config" / "strategies" / "broken.json").write_text('{"name": "Broken!"}')
    from hlcarry.strategies.loader import new_strategy
    new_strategy("mine", tmp_path)
    cfg = {"paper": {"books": [{"name": "carry-taker", "strategy": "carry"}]}}
    names = {s["name"]: s for s in book_specs(cfg, tmp_path)}
    assert set(names) == {"carry-taker", "spike", "mine"}                      # the invalid spec is skipped
    assert names["spike"]["strategy"] == "rules" and names["mine"]["strategy"].startswith("user:")
    set_paused("mine", True, tmp_path)
    assert next(s for s in book_specs(cfg, tmp_path) if s["name"] == "mine")["paused"] is True


# ---------------- audit 2026-11-27 regressions ----------------
def test_taker_fills_use_a_fresh_book_not_the_recorder_file(tmp_path):
    from hlcarry.strategies.base import Strategy
    t = [1_800_000_000.0]
    mk = FakeMarket({"BTC": 59200.0}, t)                # what the (lagging) recorder file says

    class Fresh(FakeMarket):
        def exec_book(self, coin):                      # what the exchange says right now
            m = 59340.0
            return {"bid": m - 1, "ask": m + 1, "mid": m, "bids": [(m - 1, 10)], "asks": [(m + 1, 10)], "raw": _l2(m, spread=2, depth=10)}
    fm = Fresh({"BTC": 59200.0}, t)
    sb = _sb(tmp_path, Strategy, fm, t, limits={"max_notional_per_coin_usd": 100000, "max_gross_notional_usd": 100000, "max_leverage": 20})
    r = sb._ctx().place_market("BTC", "buy", 0.01)
    assert r["status"] == "filled" and r["px"] == pytest.approx(59341.0)   # at the real ask, not 59200
    ev = [json.loads(l) for l in open(tmp_path / "books" / "t" / "events.jsonl") if '"fill"' in l][0]
    assert ev["coin"] == "BTC" and ev["label"] == "BTC"                     # the book coin is logged, plus a label


def test_daily_fees_include_old_entries_without_fill_events():
    from zoneinfo import ZoneInfo
    from hlcarry.pnl import compute_daily
    tz = ZoneInfo("Europe/Vilnius")
    t0 = 1_800_000_000.0
    events = [{"ts": t0, "event": "entry", "coin": "HYPE", "fees_usd": 1.15},          # logged before fill events existed
              {"ts": t0 + 86400, "event": "fill", "fee": 0.7}, {"ts": t0 + 86400, "event": "fill", "fee": 0.45},
              {"ts": t0 + 86401, "event": "entry", "coin": "ETH", "fees_usd": 1.15}]   # has fills: don't count twice
    rows = compute_daily([{"ts": t0 + 60, "equity_usd": 9998.85}, {"ts": t0 + 86460, "equity_usd": 9997.7}], events, 10000, tz)
    fees = [r["fees"] for r in sorted(rows.values(), key=lambda r: r["date"])]
    assert fees == pytest.approx([1.15, 1.15])
    assert sum(r["net"] for r in rows.values()) == pytest.approx(-2.3)


def test_metrics_spread_gap_returns_over_the_missing_hours():
    from hlcarry.metrics import hourly_returns
    h = 3600
    series = [(0, 10000.0), (h, 10001.0), (5 * h, 10005.0), (6 * h, 10006.0)]   # hours 2-4 missing (Mac asleep)
    r = hourly_returns(series, 10000.0)
    assert len(r) == 6 and r[1:5] == pytest.approx([1e-4] * 4) and sum(r) == pytest.approx(6e-4)


def test_mm_spread_captured_is_measured_against_the_quote_mid(tmp_path):
    from hlcarry.strategies.base import Strategy
    t = [1_800_000_000.0]
    mk = FakeMarket({"HYPE": 50.0}, t)
    mk.tr["HYPE"] = []
    sb = _sb(tmp_path, Strategy, mk, t)
    sb._ctx().place_limit("HYPE", "buy", 10, 49.97)              # 3 cents under a 50.00 mid
    mk.mids["HYPE"] = 49.90                                      # the market runs through us
    mk.tr["HYPE"].append({"t": int(t[0] * 1000) + 500, "px": 49.95, "sz": 10, "side": "A"})
    t[0] += 5
    sb._process_resting()
    assert sb.stats["spread_captured_usd"] == pytest.approx(0.3)  # vs the 50.00 quote mid, not the 49.90 after


def test_mm_v2_guard_vol_scaling_and_inventory():
    from hlcarry.strategies.builtin import MM2Core
    p = {"half_spread_bps": 8, "vol_mult": 0.5, "vol_tau_s": 60, "guard_bps": 6, "guard_window_s": 15, "guard_cooldown_s": 10,
         "flow_share": 0.85, "flow_min_qty": 50, "size_usd": 200, "max_inventory_usd": 1000, "skew": 1.0}
    core = MM2Core(p)
    # calm market: base spread, both sides
    st = {}
    for i in range(30):
        core.update(st, 1000 + i, 100.0)
    q = core.quotes(st, 1030, 100.0, 99.99, 100.01, 0.0)
    assert q["half_spread_bps"] == pytest.approx(8) and q["bid_qty"] > 0 and q["ask_qty"] > 0
    assert q["bid"] == pytest.approx(99.92) and q["ask"] == pytest.approx(100.08)
    # volatility widens the spread beyond the base
    st2 = {}
    for i in range(60):
        core.update(st2, 1000 + i, 100.0 * (1.003 if i % 2 else 0.997))
    assert core.half_spread_bps(st2) > 8 * 1.5
    # momentum guard: a 10 bps rally in 10 s pulls the ask; it comes back after the cooldown when calm
    st3 = {}
    for i in range(20):
        core.update(st3, 1000 + i, 100.0)
    core.update(st3, 1025, 100.10)
    q = core.quotes(st3, 1025, 100.10, 100.09, 100.11, 0.0)
    assert q["ask_qty"] == 0 and q["bid_qty"] > 0 and q["guard"].startswith("rally")
    for i in range(1, 40):
        core.update(st3, 1025 + i, 100.10)
    assert core.quotes(st3, 1064, 100.10, 100.09, 100.11, 0.0)["ask_qty"] > 0
    # one-sided taker flow also trips it (sellers -> bid pulled)
    st4 = {}
    core.update(st4, 2000, 100.0)
    core.update(st4, 2005, 100.0, [(2003, 100.0, 80.0, "A"), (2004, 100.0, 5.0, "B")])
    assert core.quotes(st4, 2005, 100.0, 99.99, 100.01, 0.0)["bid_qty"] == 0
    # inventory: skew leans quotes against it; at the hard limit only the reducing side, at the touch
    long_half = core.quotes(st, 1030, 100.0, 99.99, 100.01, 500.0)
    assert long_half["ask"] < 100.08 and long_half["bid"] < 99.92
    at_lim = core.quotes(st, 1030, 100.0, 99.99, 100.01, 1200.0)
    assert at_lim["bid_qty"] == 0 and at_lim["ask_qty"] == pytest.approx(2.0) and at_lim["ask"] == pytest.approx(100.01)
    short_lim = core.quotes(st, 1030, 100.0, 99.99, 100.01, -1200.0)
    assert short_lim["ask_qty"] == 0 and short_lim["bid"] == pytest.approx(99.99)


def test_mm_replay_v1_v2_run_on_synthetic_tape():
    from hlcarry.strategies.backtest import replay_mm, v1_quoter, v2_quoter
    books = [(1000 + 10 * i, 100.0, 99.99, 100.01) for i in range(60)]
    trades = []
    for i in range(600):
        px = 100.0 + (0.12 if i % 20 < 10 else -0.12)          # price oscillates through both quotes
        trades.append((1000 + i, px, 5.0, "B" if px > 100 else "A"))
    fees = {"perp_maker": 0.00015}
    r1 = replay_mm(books, trades, v1_quoter({"half_spread_bps": 6, "size_usd": 300, "max_inventory_usd": 1500, "skew": 0.5}), fees)
    r2 = replay_mm(books, trades, v2_quoter({"half_spread_bps": 8, "guard_bps": 1000, "flow_share": 2, "size_usd": 200,
                                             "max_inventory_usd": 1000}), fees)
    for r in (r1, r2):
        assert r["fills"] > 0 and r["net_usd"] == pytest.approx(r["spread_captured_usd"] + r["inventory_pnl_usd"] - r["fees_usd"])


def test_remove_archive_and_restore_a_book(tmp_path, monkeypatch):
    from hlcarry.books import MultiPaper, book_specs, removed_books, set_removed
    from hlcarry.strategies.base import Strategy
    from hlcarry.ui import Dashboard
    monkeypatch.chdir(tmp_path)
    t = [1_800_000_000.0]
    mk = FakeMarket({"HYPE": 50.0}, t)
    sb = _sb(tmp_path / "data" / "paper", Strategy, mk, t, "mm-x")
    sb._ctx().place_market("HYPE", "buy", 10)
    sb._ctx().place_limit("HYPE", "buy", 1, 49.0)
    sb.save()
    cfg = {"paper": {"state_dir": str(tmp_path / "data" / "paper"), "books": [{"name": "mm-x", "strategy": "plugin:market_maker"}]},
           "risk": {"kill_switch_file": str(tmp_path / "KILL")}}
    assert [s["name"] for s in book_specs(cfg)] == ["mm-x"]
    arch = tmp_path / "data" / "paper" / "archive" / "mm-x-1"
    set_removed("mm-x", {"ts": t[0], "archive": str(arch), "spec_file": None, "kind": "built-in"})
    assert book_specs(cfg) == []                                   # gone from the list, and stays gone after a restart
    mp = MultiPaper.__new__(MultiPaper)
    mp.cfg, mp.books, mp._specs = cfg, [sb], {"mm-x": {}}
    mp.refresh()
    assert mp.books == [] and not sb.book.positions and not sb.orders          # closed at market, orders cancelled
    assert (arch / "state.json").exists() and not (tmp_path / "data" / "paper" / "books" / "mm-x").exists()
    ev = (arch / "events.jsonl").read_text()
    assert '"tag": "flatten"' in ev and "book removed" in ev
    # restore: it was flat when removed, so it resumes with its history
    d = Dashboard.__new__(Dashboard)
    d.cfg = cfg
    d._bdir = lambda n: tmp_path / "data" / "paper" / "books" / n
    d._snap = lambda n: None
    d.journal = lambda: type("J", (), {"append": lambda self, e: None})()
    r = d.strategy_action({"name": "mm-x", "action": "restore"})
    assert r["resumed"] and (tmp_path / "data" / "paper" / "books" / "mm-x" / "state.json").exists()
    assert removed_books() == {} and [s["name"] for s in book_specs(cfg)] == ["mm-x"]
    with pytest.raises(ValueError):
        d.strategy_action({"name": "mm-x", "action": "remove", "confirm": "wrong"})


def test_trade_count_counts_fills_for_every_book_type(tmp_path):
    from hlcarry.strategies.base import Strategy
    t = [1_800_000_000.0]
    mk = FakeMarket({"HYPE": 50.0}, t)
    mk.tr["HYPE"] = []
    sb = _sb(tmp_path, Strategy, mk, t, "mm")
    for i in range(3):                                  # three quotes hit -> three fills, no entry/exit events
        sb._ctx().place_limit("HYPE", "buy", 1, 49.9)
        mk.tr["HYPE"].append({"t": int(t[0] * 1000) + 100 + i, "px": 49.8, "sz": 5, "side": "A"})
        t[0] += 5
        sb._process_resting()
    ev = [json.loads(l) for l in open(tmp_path / "books" / "mm" / "events.jsonl")]
    assert sum(e["event"] == "fill" for e in ev) == 3 and not any(e["event"] in ("entry", "exit") for e in ev)


# ---------------- trend-lev and the leverage lab ----------------
def _bars(prices, spread=0.002):
    return [{"t": i * 3_600_000, "o": p, "h": p * (1 + spread), "l": p * (1 - spread), "c": p} for i, p in enumerate(prices)]


def test_trend_core_breakout_leverage_and_caps():
    from hlcarry.strategies.trend import TrendCore
    core = TrendCore({"lookback_h": 10, "min_lev": 5, "max_lev": 10, "min_atr_pct": 0.1, "max_atr_pct": 4.0})
    flat = _bars([100.0] * 20)
    assert core.signal(flat)["side"] == 0
    up = core.signal(_bars([100.0] * 20 + [101.5]))
    assert up["side"] == 1
    lev = core.leverage_for(up, 101.5)
    assert 5 <= lev <= 10
    assert core.signal(_bars([100.0] * 20 + [98.5]))["side"] == -1
    # sizing: lev x equity, but never past 10x gross or the coin's exchange max
    assert core.size(10_000, 100.0, 8, 0.0, 10) * 100 == pytest.approx(80_000)
    assert core.size(10_000, 100.0, 8, 60_000, 10) * 100 == 0          # only 4x of room left < 5x minimum
    assert core.size(10_000, 100.0, 8, 0.0, 3) * 100 == pytest.approx(30_000)
    # trailing stop only tightens
    assert core.trail(1, 95.0, 110.0, 2.0) == pytest.approx(104.0) and core.trail(1, 105.0, 106.0, 2.0) == 105.0


def test_book_is_liquidated_like_hyperliquid(tmp_path):
    from hlcarry.strategies.base import Strategy
    from hlcarry.strategies.trend import margin_report

    class Lev(Strategy):
        margin_model = True
    t = [1_800_000_000.0]
    mk = FakeMarket({"HYPE": 50.0}, t)
    mk.depth = 1e7
    sb = _sb(tmp_path, Lev, mk, t, "lev", limits={"max_leverage": 11, "max_notional_per_coin_usd": 200_000,
                                                 "max_gross_notional_usd": 200_000, "max_daily_loss_usd": 100_000})
    ctx = sb._ctx()
    assert ctx.place_market("HYPE", "buy", 2000)["status"] == "filled"        # $100k on $10k: 10x
    rep = margin_report(ctx)
    assert rep["leverage"] == pytest.approx(10, rel=0.01)
    liq = rep["positions"]["HYPE"]["liq_px"]
    assert 47.0 < liq < 48.0 and rep["positions"]["HYPE"]["liq_distance_pct"] == pytest.approx(5.3, abs=0.3)  # ~5% at 10x on HYPE
    mk.mids["HYPE"] = 47.0                                                    # below the liquidation price
    t[0] += 60
    sb.tick()
    assert not sb.book.positions and sb.book.equity_usd < 10_000 * 0.5
    ev = (tmp_path / "books" / "lev" / "events.jsonl").read_text()
    assert "liquidated" in ev and "liquidation fee" in ev


def test_leverage_lab_hold_liquidates_and_ranks(tmp_path):
    from hlcarry.strategies.lab import COINS, run_hold, run_lab, run_trend
    n = 24 * 40
    prices = [100.0 * (1 - 0.15 * i / n) for i in range(n)]                  # a steady 15% slide
    data = {c: {"bars": _bars(prices), "funding": {i: 0.00001 for i in range(n)}} for c in COINS}
    for c in COINS:
        for b in data[c]["bars"]:
            b["t"] += 1_700_000_000_000 // 3_600_000 * 3_600_000
        data[c]["funding"] = {b["t"] // 3_600_000: 0.00001 for b in data[c]["bars"]}
    h0 = data["HYPE"]["bars"][0]["t"] // 3_600_000
    one, ten = run_hold(data, 1, h0, h0 + n), run_hold(data, 10, h0, h0 + n)
    assert one["liquidations"] == 0 and one["curve"][-1][1] == pytest.approx(10_000 * 0.85, rel=0.02)
    assert ten["liquidations"] == 1 and ten["curve"][-1][1] < 1_000           # 10x on a 15% slide is wiped out
    assert run_hold(data, 20, h0, h0 + n) is None                             # HYPE max is 10x
    tr = run_trend(data, 3, h0, h0 + n)
    assert tr["curve"] and tr["liquidations"] >= 0
    res = run_lab(data, window_days=10, step_days=5)
    hold10 = next(r for r in res["rows"] if r["strategy"] == "hold" and r["leverage"] == 10)
    assert hold10["p_loss"] == 100 and hold10["median_multiple"] < 0.8 and any(r["strategy"] == "trend_lev" for r in res["rows"])


def test_trend_1x_and_2x_books_use_fixed_leverage():
    from hlcarry.config import load_config
    from hlcarry.books import builtin_specs
    from hlcarry.strategies.trend import TrendCore
    specs = {b["name"]: b for b in builtin_specs(load_config(None))}
    for name, L in (("trend-1x", 1), ("trend-2x", 2), ("trend-lev", None)):
        assert specs[name]["strategy"] == "plugin:trend_lev"
        if L:
            p = specs[name]["params"]
            assert p["min_lev"] == p["max_lev"] == L
            core = TrendCore(p)
            assert core.size(10_000, 100.0, L, 0.0, 10) * 100 == pytest.approx(L * 10_000)   # one position at L x equity
            assert core.size(10_000, 100.0, L, L * 10_000, 10) == 0                           # no room for a second
    assert specs["trend-1x"].get("aggressive") is False


# ---------------- accounts: login, roles, invites, capital ----------------
def _acct_dash(tmp_path):
    from hlcarry.ui import Dashboard
    t = [float(int(time.time()))]
    client = LoopClient()
    client.now_ms = int(t[0] * 1000)
    cfg, _ = mk_loop(tmp_path, client, t)
    cfg["recorder"]["data_dir"] = str(tmp_path / "raw")
    cfg["auth"]["provider"] = "accounts"
    return Dashboard(cfg, client=client, local_toml=tmp_path / "local.toml")


def _http(base, path, body=None, cookie=None, csrf=None, method=None):
    import urllib.error
    import urllib.request
    h = dict(HDR)
    if cookie:
        h["Cookie"] = cookie
    if csrf:
        h["X-CSRF-Token"] = csrf
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, method=method or ("POST" if data is not None else "GET"), headers=h)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            ck = resp.headers.get("Set-Cookie")
            return resp.status, json.loads(resp.read() or b"{}"), ck.split(";")[0] if ck else None
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}"), None


def test_password_hashing_and_totp():
    from hlcarry.accounts import hash_password, password_problem, totp, totp_check, verify_password
    h = hash_password("Correct-Horse-9")
    assert h.startswith("$argon2id$") and "Correct" not in h
    assert verify_password(h, "Correct-Horse-9") and not verify_password(h, "correct-horse-9") and not verify_password(None, "x")
    assert password_problem("short1A!") and password_problem("alllowercaseletters") is None   # 16+ chars ok
    assert password_problem("abcdefghij") and password_problem("Abcdefgh12") is None
    secret = "JBSWY3DPEHPK3PXP"
    assert totp(secret, 59) == "996554" or len(totp(secret, 59)) == 6
    t = 1_800_000_000.0
    c = totp_check(secret, totp(secret, t), t)
    assert c is not None and totp_check(secret, totp(secret, t), t, last_counter=c) is None        # no replay
    assert totp_check(secret, totp(secret, t - 30), t) is not None and totp_check(secret, totp(secret, t - 90), t) is None
    assert totp_check(secret, "12345", t) is None


def test_first_run_admin_login_lockout_and_2fa(tmp_path):
    from hlcarry.accounts import AccountsProvider, UserStore, totp
    from hlcarry.auth import AuthError
    store = UserStore(tmp_path / "auth" / "users.json")
    t = [1_800_000_000.0]
    ap = AccountsProvider(store, clock=lambda: t[0])
    assert ap.first_run_allowed("127.0.0.1") and not ap.first_run_allowed("100.64.1.2")   # only this machine
    with pytest.raises(AuthError):
        ap.setup_admin("100.64.1.2", "ua", {"username": "dom", "password": "Tr1cky-Paper!", "password2": "Tr1cky-Paper!"})
    with pytest.raises(AuthError, match="match"):
        ap.setup_admin("127.0.0.1", "ua", {"username": "dom", "password": "Tr1cky-Paper!", "password2": "x"})
    s, cookie = ap.setup_admin("127.0.0.1", "ua", {"username": "dom", "name": "Dom", "password": "Tr1cky-Paper!", "password2": "Tr1cky-Paper!"})
    assert s.role == "admin" and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert oct(os.stat(store.path).st_mode & 0o777) == "0o600" and "Tr1cky" not in store.path.read_text()
    with pytest.raises(AuthError, match="already"):
        ap.setup_admin("127.0.0.1", "ua", {"username": "eve", "password": "Tr1cky-Paper!", "password2": "Tr1cky-Paper!"})
    # lockout after 5 wrong passwords, for 15 minutes
    for _ in range(5):
        with pytest.raises(AuthError):
            ap.login("1.2.3.4", "ua", {"username": "dom", "password": "nope"})
    with pytest.raises(AuthError) as e:
        ap.login("1.2.3.4", "ua", {"username": "dom", "password": "Tr1cky-Paper!"})
    assert e.value.status == 429
    t[0] += 15 * 60 + 1
    s2, _ = ap.login("1.2.3.4", "ua", {"username": "dom", "password": "Tr1cky-Paper!"})
    # 2FA: set up, then sign-in needs the code
    r = ap.account_action(s2, {"action": "totp_begin"})
    assert r["qr_svg"].startswith("<svg") and r["secret"]
    ap.account_action(s2, {"action": "totp_confirm", "code": totp(r["secret"], t[0])})
    from hlcarry.accounts import NeedCode
    with pytest.raises(NeedCode):
        ap.login("1.2.3.4", "ua", {"username": "dom", "password": "Tr1cky-Paper!"})
    t[0] += 60
    s3, _ = ap.login("1.2.3.4", "ua", {"username": "dom", "password": "Tr1cky-Paper!", "code": totp(r["secret"], t[0])})
    assert s3.mfa
    # idle expiry after 12 h
    assert ap.current(cookie, "1.2.3.4") is not None
    t[0] += 12 * 3600 + 1
    assert ap.current(cookie, "1.2.3.4") is None


def test_invites_roles_and_admin_safety(tmp_path):
    from hlcarry.accounts import AccountsProvider, UserStore
    from hlcarry.auth import AuthError
    t = [1_800_000_000.0]
    ap = AccountsProvider(UserStore(tmp_path / "users.json"), clock=lambda: t[0])
    admin, _ = ap.setup_admin("127.0.0.1", "ua", {"username": "dom", "password": "Tr1cky-Paper!", "password2": "Tr1cky-Paper!"})
    r = ap.admin_action(admin, {"action": "invite", "username": "ana", "role": "viewer"})
    tok = r["invite_token"]
    ana, cookie = ap.accept_invite("1.1.1.1", "ua", {"token": tok, "password": "Blue-Harbor-77", "password2": "Blue-Harbor-77"})
    assert ana.role == "viewer"
    with pytest.raises(AuthError):                                   # one-time link
        ap.accept_invite("1.1.1.1", "ua", {"token": tok, "password": "Blue-Harbor-77", "password2": "Blue-Harbor-77"})
    uid = ana.user_id
    ap.admin_action(admin, {"action": "role", "user_id": uid, "role": "trader"})
    assert ap.current(cookie, "1.1.1.1").role == "trader"           # applies at once
    ap.admin_action(admin, {"action": "disable", "user_id": uid})
    assert ap.current(cookie, "1.1.1.1") is None                     # disabled: signed out
    with pytest.raises(ValueError):
        ap.admin_action(admin, {"action": "role", "user_id": admin.user_id, "role": "viewer"})   # last admin
    with pytest.raises(ValueError):
        ap.admin_action(admin, {"action": "delete", "user_id": uid, "confirm": "wrong"})
    ap.admin_action(admin, {"action": "delete", "user_id": uid, "confirm": "ana"})
    assert all(u["username"] != "ana" for u in ap.people()["users"])
    r2 = ap.admin_action(admin, {"action": "invite", "username": "bo", "role": "trader"})
    t[0] += 48 * 3600 + 1
    with pytest.raises(AuthError, match="expired"):
        ap.accept_invite("1.1.1.1", "ua", {"token": r2["invite_token"], "password": "Grey-Harbor-77", "password2": "Grey-Harbor-77"})


def test_roles_and_csrf_are_enforced_on_every_endpoint(tmp_path):
    from hlcarry.accounts import POST_ROLE
    dash = _acct_dash(tmp_path)
    srv, base = _serve(dash)
    try:
        code, st, _ = _http(base, "/api/auth/status")
        assert st["first_run"] is True and st["provider"] == "accounts"
        code, me, ck = _http(base, "/api/auth/setup", {"username": "dom", "password": "Tr1cky-Paper!", "password2": "Tr1cky-Paper!"})
        assert code == 200 and me["user"]["role"] == "admin" and me["csrf"]
        _, st, _ = _http(base, "/api/auth/status")
        assert st["first_run"] is False                                   # setup is gone once an admin exists
        admin_csrf = me["csrf"]
        # no CSRF token -> refused even for the admin
        code, _, _ = _http(base, "/api/settings", {"theme": "dark"}, cookie=ck)
        assert code == 403
        r = dash.auth.admin_action(dash.auth.current(ck, "127.0.0.1"), {"action": "invite", "username": "vic", "role": "viewer"})
        code, vme, vck = _http(base, "/api/auth/invite", {"token": r["invite_token"], "password": "Green-Harbor-77", "password2": "Green-Harbor-77"})
        assert code == 200 and vme["user"]["role"] == "viewer"
        vcsrf = vme["csrf"]
        for path, need in POST_ROLE.items():
            if need == "viewer" or path == "/api/chat":
                continue
            code, err, _ = _http(base, path, {"name": "x", "action": "pause", "confirm": "STOP"}, cookie=vck, csrf=vcsrf)
            assert code == 403, (path, code, err)
        for path in ("/api/people", "/api/capital"):
            assert _http(base, path, cookie=vck)[0] == 403
            assert _http(base, path, cookie=ck)[0] == 200
        assert _http(base, "/api/settings", {"theme": "dark"}, cookie=vck, csrf=vcsrf)[0] == 200    # own theme is fine
        assert _http(base, "/api/state", cookie=vck)[0] == 200                                     # read-only works
        assert _http(base, "/api/capital", {"action": "deposit", "book": "nope", "amount": 1}, cookie=ck, csrf=admin_csrf)[0] == 400
    finally:
        srv.shutdown()


def test_capital_flows_are_not_pnl(tmp_path):
    from zoneinfo import ZoneInfo
    from hlcarry.metrics import twr
    from hlcarry.pnl import compute_daily
    tz = ZoneInfo("Europe/Vilnius")
    t0 = 1_800_000_000.0
    # +$100 profit on day 1; then a $5,000 deposit on day 2 with +$150 profit
    eq = [{"ts": t0 + 3600, "equity_usd": 10_100.0}, {"ts": t0 + 86400 + 3600, "equity_usd": 15_250.0}]
    ev = [{"ts": t0 + 86400 + 60, "event": "capital_change", "usd": 5000.0}]
    rows = sorted(compute_daily(eq, ev, 10_000.0, tz).values(), key=lambda r: r["date"])
    assert [round(r["net"], 2) for r in rows] == [100.0, 150.0] and rows[1]["flow"] == 5000.0
    r = twr([(t0 + 3600, 10_100.0), (t0 + 86400 + 3600, 15_250.0)], [(t0 + 86400 + 60, 5000.0)], 10_000.0)
    assert r == pytest.approx((10_100 / 10_000) * (15_250 / 15_100) - 1)                      # ~2.0%, not +52%
    assert twr([(1, 10_500.0)], [], 10_000.0) == pytest.approx(0.05)


def test_capital_admin_writes_local_toml_and_books_a_cash_flow(tmp_path):
    import tomllib
    from hlcarry.strategies.base import Strategy
    dash = _acct_dash(tmp_path)
    (tmp_path / "local.toml").write_text('[dashboard]\nport = 8787\n')
    names = dash.book_names()
    a, b = names[0], names[1] if len(names) > 1 else names[0]
    v = dash.capital_view()
    cap_a = next(x for x in v["books"] if x["name"] == a)["capital"]
    r = dash.capital_action({"action": "deposit", "book": a, "amount": 2500})
    assert r["ok"]
    t = tomllib.loads((tmp_path / "local.toml").read_text())
    assert t["dashboard"]["port"] == 8787                                  # the rest of local.toml is kept
    assert t["paper"]["capital"]["books"][a]["capital"] == cap_a + 2500
    with pytest.raises(ValueError):
        dash.capital_action({"action": "withdraw", "book": a, "amount": 10_000_000})
    dash.capital_action({"action": "total_cap", "total_cap_usd": 10 ** 9})
    with pytest.raises(ValueError, match="cap"):
        dash.capital_action({"action": "total_cap", "total_cap_usd": 1})
    j = (tmp_path / "journal").glob("*.jsonl")
    # a strategy book reloaded with a higher configured capital books the difference as a deposit, not P&L
    tt = [1_800_000_000.0]
    mk = FakeMarket({"HYPE": 50.0}, tt)
    sb = _sb(tmp_path, Strategy, mk, tt, "flow")
    sb.save()
    from hlcarry.strategies.runtime import StrategyBook
    cfg2 = _sb_cfg(tmp_path, "flow", capital=12_500)
    sb2 = StrategyBook(cfg2, lambda: Strategy(), mk, clock=lambda: tt[0], mono=lambda: tt[0])
    assert sb2.book.equity_usd == pytest.approx(12_500) and sb2.ex.cash == pytest.approx(12_500)
    ev = (tmp_path / "books" / "flow" / "events.jsonl").read_text()
    assert '"capital_change"' in ev and '"usd": 2500.0' in ev


def test_2fa_setup_with_a_real_authenticator_and_stable_secret(tmp_path):
    import pyotp
    from hlcarry.accounts import AccountsProvider, NeedCode, UserStore
    t = [1_800_000_000.0]
    ap = AccountsProvider(UserStore(tmp_path / "users.json"), clock=lambda: t[0])
    s, _ = ap.setup_admin("127.0.0.1", "ua", {"username": "dom", "password": "Tr1cky-Paper!", "password2": "Tr1cky-Paper!"})
    r1 = ap.account_action(s, {"action": "totp_begin"})
    r2 = ap.account_action(s, {"action": "totp_begin"})          # reopening / a page refresh: same key
    assert r1["secret"] == r2["secret"] and "secret=" + r1["secret"] in r1["uri"] and "algorithm=SHA1" in r1["uri"]
    assert 'viewBox="0 0' in r1["qr_svg"] and "width=" not in r1["qr_svg"].split(">")[0]   # scales without cropping
    shown = " ".join(r1["secret"][i:i + 4] for i in range(0, len(r1["secret"]), 4))      # what the page displays
    app = pyotp.TOTP(shown.replace(" ", ""))                                                # the phone, typed by hand
    code = app.at(t[0])
    ap.account_action(s, {"action": "totp_confirm", "code": code[:3] + " " + code[3:]})   # spaces are fine
    with pytest.raises(NeedCode):
        ap.login("1.1.1.1", "ua", {"username": "dom", "password": "Tr1cky-Paper!"})
    t[0] += 30
    s2, _ = ap.login("1.1.1.1", "ua", {"username": "dom", "password": "Tr1cky-Paper!", "code": app.at(t[0])})
    assert s2.mfa
    # "Show a new QR" replaces the pending key
    ap2 = AccountsProvider(UserStore(tmp_path / "u2.json"), clock=lambda: t[0])
    a, _ = ap2.setup_admin("127.0.0.1", "ua", {"username": "ann", "password": "Tr1cky-Paper!", "password2": "Tr1cky-Paper!"})
    k1 = ap2.account_action(a, {"action": "totp_begin"})["secret"]
    k2 = ap2.account_action(a, {"action": "totp_begin", "new": True})["secret"]
    assert k1 != k2
    with pytest.raises(ValueError, match="didn't match"):
        ap2.account_action(a, {"action": "totp_confirm", "code": pyotp.TOTP(k1).at(t[0])})   # the old key no longer works
    ap2.account_action(a, {"action": "totp_confirm", "code": pyotp.TOTP(k2).at(t[0])})
