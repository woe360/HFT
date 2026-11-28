"""Backtest a builder spec before saving it.

carry / long / short: hourly bars over the last N days from Hyperliquid's funding
history and 1h candles (read-only REST). Fills at the hourly close with taker fees
plus a flat slippage per leg, so it is optimistic about timing; funding is booked
every hour. Rules on basis, bid/ask spread, volume or the cross-venue spread have
no history and are refused with a clear message.

mm: replays the recorded order book and public trades for the coin (whatever is
in data/raw, usually the last day or two) through the same quoting function and
the same queue-conservative fill model the live book uses.
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

from .rules import METRICS, OPS, evaluate
from .market import _read_gz_lines

YEAR_H = 24 * 365


def _stats(capital: float, curve: list[tuple[float, float]], trades: list[dict], fees: float, funding: float,
           hours: float) -> dict:
    eq = [e for _, e in curve]
    net = eq[-1] - capital if eq else 0.0
    peak, mdd = capital, 0.0
    for e in eq:
        peak = max(peak, e)
        mdd = max(mdd, (peak - e) / peak if peak else 0.0)
    rets = [(b / a - 1) for a, b in zip(eq, eq[1:]) if a]
    sharpe = None
    if len(rets) > 24:
        mu = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / (len(rets) - 1))
        steps_per_year = YEAR_H * (len(rets) / max(1.0, hours))
        sharpe = mu / sd * math.sqrt(steps_per_year) if sd > 0 else None
    wins = [t for t in trades if t.get("pnl", 0) > 0]
    return {"net_usd": net, "return_pct": net / capital * 100, "apr_pct": net / capital * 100 * (YEAR_H / hours) if hours else None,
            "max_drawdown_pct": mdd * 100, "sharpe": sharpe, "trades": len(trades),
            "win_rate_pct": len(wins) / len(trades) * 100 if trades else None, "fees_usd": fees, "funding_usd": funding,
            "hours": hours}


def backtest(spec: dict, client, days: int = 30, now: float | None = None, raw_dir: str | Path = "data/raw",
             fees: dict | None = None, slippage_bps: float = 3.0) -> dict:
    fees = fees or {"perp_taker": 0.00045, "spot_taker": 0.0007, "perp_maker": 0.00015, "spot_maker": 0.0004}
    if spec["type"] == "xvenue":
        return {"ok": False, "error": "Backtest isn't available for cross-venue yet; the cross-venue scan has no stored history."}
    if spec["type"] == "mm":
        return backtest_mm(spec, raw_dir, fees)
    rules = spec["entry"]["rules"] + spec["exit"]["rules"]
    bad = sorted({METRICS[r["metric"]]["label"] for r in rules if not METRICS[r["metric"]]["backtest"]})
    if bad:
        return {"ok": False, "error": "These rules have no history to backtest against: " + ", ".join(bad)
                + ". Remove them to backtest, or save the strategy and watch it on paper."}
    now = now or time.time()
    end_ms = int(now * 1000)
    start_ms = end_ms - (days * 24 + 80) * 3600 * 1000
    data = {}
    for coin in spec["coins"]:
        try:
            fr = {int(h["time"]) // 3600000: float(h["fundingRate"]) for h in client.funding_history(coin, start_ms, end_ms)}
            cs = {int(c["t"]) // 3600000: float(c["c"]) for c in client.candles(coin, "1h", start_ms, end_ms)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"Couldn't load history for {coin}: {e}"}
        hours = sorted(set(fr) & set(cs))
        if len(hours) < 100:
            return {"ok": False, "error": f"Not enough history for {coin} ({len(hours)} hours)."}
        data[coin] = (hours, fr, cs)
    cap = float(spec["capital"])
    cash, opens, trades, curve = cap, {}, [], []
    tot_fees = tot_funding = 0.0
    sz, ex = spec["sizing"], spec["exit"]
    lev = float(sz.get("leverage") or 1)
    first = min(h for hs, _, _ in data.values() for h in hs if h >= hs[0] + 72)
    last = max(hs[-1] for hs, _, _ in data.values())
    sim_hours = range(first, last + 1)

    def val(coin, h, rule):
        hs, fr, cs = data[coin]
        m = rule["metric"]
        if m.startswith("funding_apr_"):
            w = {"now": 1, "8h": 8, "24h": 24, "72h": 72}[m.rsplit("_", 1)[1]]
            xs = [fr[k] for k in range(h - w + 1, h + 1) if k in fr]
            return sum(xs) / len(xs) * YEAR_H * 100 if xs else None
        if m == "price_change_pct":
            k = h - int(rule.get("hours", 24))
            return (cs[h] / cs[k] - 1) * 100 if h in cs and k in cs and cs[k] else None
        if m == "volatility_pct":
            n = int(rule.get("hours", 24))
            px = [cs[k] for k in range(h - n, h + 1) if k in cs]
            r = [math.log(b / a) for a, b in zip(px, px[1:]) if a > 0 and b > 0]
            if len(r) < 3:
                return None
            mu = sum(r) / len(r)
            return math.sqrt(sum((x - mu) ** 2 for x in r) / (len(r) - 1)) * math.sqrt(YEAR_H) * 100
        return None

    def cost(notional, legs):
        nonlocal tot_fees
        c = notional * ((fees["spot_taker"] + fees["perp_taker"]) if legs == 2 else fees["perp_taker"]) + notional * slippage_bps / 1e4 * legs
        tot_fees += c
        return c

    for h in sim_hours:
        # funding and marks
        upnl = 0.0
        for coin, o in opens.items():
            hs, fr, cs = data[coin]
            px = cs.get(h, o["last_px"])
            o["last_px"] = px
            r = fr.get(h, 0.0)
            q = o["qty"]
            f = q * px * r * (1 if o["kind"] in ("carry", "short") else -1)
            o["funding"] += f
            tot_funding += f
            cash += f
            if o["kind"] == "long":
                upnl += q * (px - o["px"])
            elif o["kind"] == "short":
                upnl += q * (o["px"] - px)
        equity = cash + upnl
        # exits
        for coin in list(opens):
            o = opens[coin]
            px = o["last_px"]
            price = (q := o["qty"]) * (px - o["px"]) * (1 if o["kind"] == "long" else -1 if o["kind"] == "short" else 0)
            pnl = price + o["funding"] - o["fees"]
            pct = pnl / o["notional"] * 100
            why = None
            if ex.get("take_profit_pct") and pct >= ex["take_profit_pct"]:
                why = "take-profit"
            elif ex.get("stop_loss_pct") and pct <= -ex["stop_loss_pct"]:
                why = "stop-loss"
            elif ex.get("max_hold_hours") and h - o["h"] >= ex["max_hold_hours"]:
                why = "max hold"
            elif ex.get("rules") and evaluate(ex["rules"], ex["join"], lambda r: val(coin, h, r))[0]:
                why = "exit rule"
            if why:
                c = cost(o["notional"], 2 if o["kind"] == "carry" else 1)
                cash += price - c
                trades.append({"coin": coin, "entry_h": o["h"], "exit_h": h, "pnl": pnl - c, "why": why})
                del opens[coin]
        # entries
        for coin in spec["coins"]:
            if coin in opens or len(opens) >= spec["max_open"]:
                continue
            if h not in data[coin][2]:
                continue
            if evaluate(spec["entry"]["rules"], spec["entry"]["join"], lambda r: val(coin, h, r))[0]:
                notional = float(sz["usd"]) if sz["mode"] == "fixed" else equity * float(sz["pct"]) / 100 * lev
                if spec["type"] == "carry":
                    notional = min(notional, equity / (1 + 1 / lev) * 0.95)
                notional = min(notional, float(spec["limits"]["max_notional_usd"]))
                px = data[coin][2][h]
                c = cost(notional, 2 if spec["type"] == "carry" else 1)
                cash -= c
                opens[coin] = {"kind": spec["type"], "qty": notional / px, "px": px, "last_px": px, "notional": notional,
                               "h": h, "fees": c, "funding": 0.0}
        upnl = sum(o["qty"] * (o["last_px"] - o["px"]) * (1 if o["kind"] == "long" else -1)
                   for o in opens.values() if o["kind"] != "carry")
        curve.append((h * 3600, cash + upnl))
    m = _stats(cap, curve, trades, tot_fees, tot_funding, len(sim_hours))
    m["open_at_end"] = len(opens)
    step = max(1, len(curve) // 400)
    return {"ok": True, "metrics": m, "curve": curve[::step], "trades": trades[-50:],
            "notes": ["Hourly bars; fills at the hourly close with taker fees and "
                      f"{slippage_bps:g} bps slippage per leg. Optimistic about timing."]}


def backtest_mm(spec: dict, raw_dir: str | Path, fees: dict) -> dict:
    from .builtin import mm_quotes
    coin = spec["coins"][0]
    p = spec["mm"]
    raw = Path(raw_dir)
    books, trades = [], []
    for f in sorted((raw / f"l2Book.{coin}").glob("*/*.jsonl.gz")):
        for line in _read_gz_lines(f):
            try:
                r = json.loads(line)
                lv = r["msg"]["levels"]
                books.append((r["recv_ns"] / 1e9, (float(lv[0][0]["px"]) + float(lv[1][0]["px"])) / 2,
                              float(lv[0][0]["px"]), float(lv[1][0]["px"])))
            except (ValueError, KeyError, IndexError, TypeError):
                continue
    for f in sorted((raw / f"trades.{coin}").glob("*/*.jsonl.gz")):
        for line in _read_gz_lines(f):
            try:
                for t in json.loads(line)["msg"]:
                    trades.append((int(t["time"]) / 1000, float(t["px"]), float(t["sz"])))
            except (ValueError, KeyError, TypeError):
                continue
    if len(books) < 50 or len(trades) < 50:
        return {"ok": False, "error": f"Not enough recorded data for {coin} (record it first: it needs to be in recorder.coins)."}
    trades.sort()
    cap = float(spec["capital"])
    cash, pos = cap, 0.0
    captured = fee_tot = 0.0
    adverse: list[float] = []
    fills, curve = [], []
    q, qmid, ti = None, None, 0
    pending_as = []
    for i, (t, mid, bid, ask) in enumerate(books):
        # fills from trades between the previous book and this one
        while ti < len(trades) and trades[ti][0] <= t:
            tt, px, sz = trades[ti]
            ti += 1
            if not q:
                continue
            if q["bid_qty"] > 0 and px < q["bid"]:
                n = min(q["bid_qty"], sz)
                q["bid_qty"] -= n
                fee = n * q["bid"] * fees["perp_maker"]
                cash -= n * q["bid"] + fee
                pos += n
                captured += (qmid - q["bid"]) * n
                fee_tot += fee
                fills.append(tt)
                pending_as.append((tt, "buy", q["bid"]))
            elif q["ask_qty"] > 0 and px > q["ask"]:
                n = min(q["ask_qty"], sz)
                q["ask_qty"] -= n
                fee = n * q["ask"] * fees["perp_maker"]
                cash += n * q["ask"] - fee
                pos -= n
                captured += (q["ask"] - qmid) * n
                fee_tot += fee
                fills.append(tt)
                pending_as.append((tt, "sell", q["ask"]))
        keep = []
        for (ft, side, fpx) in pending_as:
            if t - ft >= 30:
                move = (mid - fpx) / fpx * 1e4
                adverse.append(-move if side == "buy" else move)
            else:
                keep.append((ft, side, fpx))
        pending_as = keep
        inv_usd = pos * mid
        if q is None or abs(mid / qmid - 1) * 1e4 >= float(p["requote_bps"]) or (q["bid_qty"] == 0 or q["ask_qty"] == 0):
            q = mm_quotes(mid, inv_usd, p)
            q["bid"], q["ask"] = min(q["bid"], bid), max(q["ask"], ask)
            qmid = mid
        curve.append((t, cash + pos * mid))
    hours = (books[-1][0] - books[0][0]) / 3600
    m = _stats(cap, curve, [], fee_tot, 0.0, max(hours, 1e-6))
    eq_end = curve[-1][1]
    m.update({"fills": len(fills), "spread_captured_usd": captured, "inventory_pnl_usd": eq_end - cap - captured + fee_tot,
              "adverse_30s_avg_bps": sum(adverse) / len(adverse) if adverse else None, "end_inventory_qty": pos})
    step = max(1, len(curve) // 400)
    return {"ok": True, "metrics": m, "curve": curve[::step], "trades": [],
            "notes": [f"Replayed {hours:.1f}h of recorded {coin} books and trades. A quote fills only when a trade prints through "
                      "its price (being at the touch isn't enough). Maker fees; no rebates."]}


# ---------------- market-maker replay: v1 vs v2 on the same recorded data ----------------
def _load_book_and_trades(coin: str, raw_dir, since_s: float = 0.0):
    raw = Path(raw_dir)
    books, trades = [], []
    for f in sorted((raw / f"l2Book.{coin}").glob("*/*.jsonl.gz")):
        for line in _read_gz_lines(f):
            try:
                r = json.loads(line)
                t = r["recv_ns"] / 1e9
                if t < since_s:
                    continue
                lv = r["msg"]["levels"]
                bid, ask = float(lv[0][0]["px"]), float(lv[1][0]["px"])
                books.append((t, (bid + ask) / 2, bid, ask))
            except (ValueError, KeyError, IndexError, TypeError):
                continue
    for f in sorted((raw / f"trades.{coin}").glob("*/*.jsonl.gz")):
        for line in _read_gz_lines(f):
            try:
                for x in json.loads(line)["msg"]:
                    tt = int(x["time"]) / 1000
                    if tt >= since_s:
                        trades.append((tt, float(x["px"]), float(x["sz"]), x["side"]))
            except (ValueError, KeyError, TypeError):
                continue
    books.sort()
    trades.sort()
    return books, trades


def replay_mm(books, trades, quoter, fees: dict, capital: float = 10_000.0, tick_s: float = 5.0) -> dict:
    """Run a quoter over recorded books/trades with the live book's rules.

    The recorder only stores a HYPE book every ~12 s, so between snapshots the book is moved by the
    trade prints (mid = snapshot mid + last trade - trade at snapshot), which is what a live quoter
    reading a fresh book every few seconds would see. Requote every tick_s (or right after a fill);
    a quote fills only when a trade prints through it; maker fees.
    quoter(t, mid, bid, ask, inv_usd, new_trades) -> {"bid","ask","bid_qty","ask_qty"} or None (keep quotes)."""
    cash, pos = capital, 0.0
    captured = fee_tot = 0.0
    adverse = {5: [], 30: []}
    pending, fills = [], 0
    q, qmid, next_tick = None, None, 0.0
    max_inv = quoted_s = 0.0
    curve, new_trades = [], []
    bi, rec, ref_px, last_px, last_t = 0, None, None, None, None
    for tt, px, sz, side in trades:
        while bi < len(books) and books[bi][0] <= tt:
            rec, ref_px = books[bi], (last_px if last_px is not None else books[bi][1])
            bi += 1
        if rec is None:
            last_px = px
            continue
        if q:                                        # fills: the print went through our price
            for s_, cond in (("bid", px < q["bid"]), ("ask", px > q["ask"])):
                if q[f"{s_}_qty"] > 0 and cond:
                    n = min(q[f"{s_}_qty"], sz)
                    q[f"{s_}_qty"] -= n
                    p_ = q[s_]
                    fee = n * p_ * fees["perp_maker"]
                    sign = 1 if s_ == "bid" else -1
                    cash -= sign * n * p_ + fee
                    pos += sign * n
                    captured += sign * (qmid - p_) * n
                    fee_tot += fee
                    fills += 1
                    pending.append([tt, sign, p_, set()])
                    next_tick = 0.0
        last_px = px
        drift = last_px - ref_px
        mid, bid, ask = rec[1] + drift, rec[2] + drift, rec[3] + drift
        new_trades.append((tt, px, sz, side))
        keep = []
        for a in pending:                            # mid move 5 s and 30 s after each fill, + = against us
            for h in (5, 30):
                if h not in a[3] and tt - a[0] >= h:
                    adverse[h].append(-a[1] * (mid - a[2]) / a[2] * 1e4)
                    a[3].add(h)
            if len(a[3]) < 2:
                keep.append(a)
        pending = keep
        if q and (q["bid_qty"] > 0 or q["ask_qty"] > 0) and last_t is not None:
            quoted_s += tt - last_t
        last_t = tt
        if tt >= next_tick:
            next_tick = tt + tick_s
            nq = quoter(tt, mid, bid, ask, pos * mid, new_trades)
            new_trades = []
            if nq is not None:
                q, qmid = dict(nq), mid
            curve.append((tt, cash + pos * mid))
        max_inv = max(max_inv, abs(pos * mid))
    span = (trades[-1][0] - trades[0][0]) / 3600 if trades else 0.0
    eq = cash + pos * (mid if rec else 0.0)
    return {"hours": span, "fills": fills, "net_usd": eq - capital, "fees_usd": fee_tot, "spread_captured_usd": captured,
            "inventory_pnl_usd": eq - capital - captured + fee_tot,
            "adverse_5s_avg_bps": sum(adverse[5]) / len(adverse[5]) if adverse[5] else None,
            "adverse_30s_avg_bps": sum(adverse[30]) / len(adverse[30]) if adverse[30] else None,
            "max_inventory_usd": max_inv, "end_inventory_qty": pos, "quoted_share": quoted_s / (span * 3600) if span else None,
            "curve": curve[:: max(1, len(curve) // 300)]}


def v1_quoter(params: dict):
    from .builtin import mm_quotes
    st = {}

    def q(t, mid, bid, ask, inv_usd, new_trades):
        if st.get("mid") and abs(mid / st["mid"] - 1) * 1e4 < float(params.get("requote_bps", 3)) and st.get("inv") == round(inv_usd / mid, 9) and not st.get("filled"):
            return None
        x = mm_quotes(mid, inv_usd, params)
        x["bid"], x["ask"] = min(x["bid"], bid), max(x["ask"], ask)
        st.update(mid=mid, inv=round(inv_usd / mid, 9))
        return x
    return q


def v2_quoter(params: dict):
    from .builtin import MM2Core
    core, st = MM2Core(params), {}

    def q(t, mid, bid, ask, inv_usd, new_trades):
        core.update(st, t, mid, new_trades)
        return core.quotes(st, t, mid, bid, ask, inv_usd)
    return q
