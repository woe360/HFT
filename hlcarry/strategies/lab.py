"""Leverage lab: what the same strategy does at 1x, 3x, 5x, 10x and 20x on 180 days of real data.

Strategies replayed on Hyperliquid 1h candles and hourly funding:
  * buy-and-hold HYPE (perp long, sized at L x starting equity)
  * carry (long spot + short perp on whichever of BTC/ETH/SOL/HYPE has the best trailing 72h
    funding, re-checked daily with a switching hurdle; the perp leg margined at L)
  * trend (the trend_lev rules on all four coins, risk and exposure cap scaled by L)

Margin model (Hyperliquid, cross margin): maintenance margin = 1 / (2 x the coin's max leverage)
of notional (HYPE 5%, SOL 2.5%, ETH 2%, BTC 1.25%). The account is liquidated when equity falls
below total maintenance margin; we then assume the worst case for a backstop liquidation: the
position is closed at the bar's extreme and the remaining maintenance margin is lost as the
liquidation fee. A leverage above a coin's exchange maximum is marked "not allowed" and skipped.
Taker fee 0.045% and 2 bps slippage per side; funding booked every hour.

Outcome distribution: the same rules started on every day of the first 90 days, each run for 90
days. Shares of starts that end above 2x and 10x, and that are wiped out (equity under 10%).
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

from .trend import MAX_LEV, TrendCore

COINS = ["BTC", "ETH", "SOL", "HYPE"]
LEVERAGES = [1, 3, 5, 10, 20]
FEE, SLIP = 0.00045, 0.0002
SPOT_FEE = 0.0007


def mmr(coin: str) -> float:
    return 1 / (2 * MAX_LEV.get(coin, 10))


def load_data(client, days: int = 180, now: float | None = None) -> dict:
    now = now or time.time()
    end = int(now * 1000)
    start = end - (days + 4) * 86400 * 1000
    out = {}
    for coin in COINS:
        cs = client.candles(coin, "1h", start, end)
        bars = [{"t": int(c["t"]), "o": float(c["o"]), "h": float(c["h"]), "l": float(c["l"]), "c": float(c["c"])} for c in cs]
        fr, t = {}, start
        while t < end:
            rows = client.funding_history(coin, t, end)
            if not rows:
                break
            for r in rows:
                fr[int(r["time"]) // 3_600_000] = float(r["fundingRate"])
            t = int(rows[-1]["time"]) + 1
            if len(rows) < 500:
                break
        out[coin] = {"bars": bars, "funding": fr}
    return out


def _aligned(data: dict) -> tuple[list[int], dict]:
    hours = sorted(set.intersection(*[{b["t"] // 3_600_000 for b in data[c]["bars"]} for c in COINS]))
    idx = {c: {b["t"] // 3_600_000: b for b in data[c]["bars"]} for c in COINS}
    return hours, idx


# ---------------- strategies at leverage L ----------------
def run_hold(data, L, h0, h1, start_eq=10_000.0):
    hours, idx = _aligned(data)
    hs = [h for h in hours if h0 <= h < h1]
    coin = "HYPE"
    if L > MAX_LEV[coin]:
        return None
    eq, curve, liq = start_eq, [], 0
    px0 = idx[coin][hs[0]]["o"]
    qty = L * eq / px0
    eq -= qty * px0 * (FEE + SLIP)
    entry = px0
    alive = True
    ruin_h = None
    for h in hs:
        b = idx[coin][h]
        if alive:
            worst = b["l"]
            if eq + qty * (worst - entry) < qty * worst * mmr(coin):             # liquidated inside the bar
                eq = max(0.0, eq + qty * (worst - entry) - qty * worst * mmr(coin))
                alive, liq = False, liq + 1
            else:
                eq += qty * (b["c"] - entry) - qty * b["c"] * data[coin]["funding"].get(h, 0.0)
                entry = b["c"]
        if ruin_h is None and eq < 0.1 * start_eq:
            ruin_h = h - hs[0]
        curve.append((h * 3600, eq))
    return {"curve": curve, "liquidations": liq, "ruin_hours": ruin_h}


def run_carry(data, L, h0, h1, start_eq=10_000.0):
    hours, idx = _aligned(data)
    hs = [h for h in hours if h0 <= h < h1]
    eq, curve, liq, ruin_h = start_eq, [], 0, None
    pos = None            # {"coin", "N" notional per leg, "qty", "entry", "margin"}
    last_check = None
    for h in hs:
        # pick/rotate daily on trailing 72h funding
        if last_check is None or h - last_check >= 24:
            last_check = h
            best, best_apr = None, 0.0
            for c in COINS:
                if L > MAX_LEV[c]:
                    continue
                fr = [data[c]["funding"].get(k, 0.0) for k in range(h - 72, h)]
                apr = sum(fr) / 72 * 8760
                if apr > best_apr:
                    best, best_apr = c, apr
            cur_apr = (sum(data[pos["coin"]]["funding"].get(k, 0.0) for k in range(h - 72, h)) / 72 * 8760) if pos else 0.0
            if pos and (best is None or (best != pos["coin"] and best_apr - cur_apr > 0.10) or cur_apr < 0.02):
                px = idx[pos["coin"]][h]["o"]
                eq -= pos["qty"] * px * (FEE + SPOT_FEE + 2 * SLIP)
                pos = None
            if pos is None and best and best_apr >= 0.05 and eq > 10:
                px = idx[best][h]["o"]
                N = eq / (1 + 1 / L) * 0.95
                qty = N / px
                eq -= N * (FEE + SPOT_FEE + 2 * SLIP)
                pos = {"coin": best, "qty": qty, "entry": px, "margin": N / L}
        if pos:
            c, b = pos["coin"], idx[pos["coin"]][h]
            # perp leg (short) lives on its own margin; spot gains don't count as collateral
            perp_eq = pos["margin"] - pos["qty"] * (b["h"] - pos["entry"])
            if perp_eq < pos["qty"] * b["h"] * mmr(c):
                # liquidated at the bar high: the perp margin is gone; spot keeps its gain; close spot too
                eq += -pos["margin"] + pos["qty"] * (b["h"] - pos["entry"]) - pos["qty"] * b["h"] * (SPOT_FEE + SLIP)
                liq += 1
                pos = None
            else:
                eq += pos["qty"] * b["c"] * data[c]["funding"].get(h, 0.0)       # short receives positive funding
                # mark-to-market: spot and perp cancel; move the perp margin with its P&L
                pos["margin"] -= pos["qty"] * (b["c"] - pos["entry"])
                pos["entry"] = b["c"]
                if pos["margin"] < pos["qty"] * b["c"] / L * 0.5:                 # top up from spot gains (rebalance)
                    pos["margin"] = pos["qty"] * b["c"] / L
        if ruin_h is None and eq < 0.1 * start_eq:
            ruin_h = h - hs[0]
        curve.append((h * 3600, eq))
    return {"curve": curve, "liquidations": liq, "ruin_hours": ruin_h}


def run_trend(data, L, h0, h1, params=None, start_eq=10_000.0, lev_range=None):
    """Trend rules at a fixed leverage L (lev_range=None) or the live trend-lev range, e.g. (5, 10)."""
    lo_l, hi_l = lev_range or (L, L)
    p = {"lookback_h": 48, "stop_atr": 2.5, "trail_atr": 3.0, "min_atr_pct": 0.3, "max_atr_pct": 4.0, **(params or {}),
         "min_lev": lo_l, "max_lev": hi_l}
    core = TrendCore(p)
    hours, idx = _aligned(data)
    hs = [h for h in hours if h0 <= h < h1]
    eq, curve, liq, ruin_h, trades = start_eq, [], 0, None, 0
    pos = {}   # coin -> {"side","qty","entry","stop","extreme","atr"}
    hist = {c: [] for c in COINS}
    for h in hs:
        bars_now = {c: idx[c][h] for c in COINS}
        # 1) stops / liquidation inside the bar
        upnl_worst = sum(s["side"] * s["qty"] * ((bars_now[c]["l"] if s["side"] > 0 else bars_now[c]["h"]) - s["entry"]) for c, s in pos.items())
        mm = sum(s["qty"] * bars_now[c]["c"] * mmr(c) for c, s in pos.items())
        if pos and eq + upnl_worst < mm:
            eq = max(0.0, eq + upnl_worst - mm)
            pos, liq = {}, liq + 1
        for c in list(pos):
            s, b = pos[c], bars_now[c]
            hit = (s["side"] > 0 and b["l"] <= s["stop"]) or (s["side"] < 0 and b["h"] >= s["stop"])
            if hit:
                px = (min(b["o"], s["stop"]) if s["side"] > 0 else max(b["o"], s["stop"]))      # gap through -> the open
                eq += s["side"] * s["qty"] * (px - s["entry"]) - s["qty"] * px * (FEE + SLIP)
                del pos[c]
        # 2) mark, funding, trailing stops
        for c, s in pos.items():
            b = bars_now[c]
            eq += s["side"] * s["qty"] * (b["c"] - s["entry"]) - s["side"] * s["qty"] * b["c"] * data[c]["funding"].get(h, 0.0)
            s["entry"] = b["c"]
            s["extreme"] = max(s["extreme"], b["h"]) if s["side"] > 0 else min(s["extreme"], b["l"])
            s["stop"] = core.trail(s["side"], s["stop"], s["extreme"], s["atr"])
        # 3) signals on the closed bar
        for c in COINS:
            hist[c].append(bars_now[c])
            if len(hist[c]) > 80:
                hist[c].pop(0)
            sig = core.signal(hist[c])
            if not sig or not sig["side"]:
                continue
            if c in pos and pos[c]["side"] != sig["side"]:
                s, px = pos.pop(c), bars_now[c]["c"]
                eq -= s["qty"] * px * (FEE + SLIP)
            if c in pos or lo_l > MAX_LEV[c] or eq <= 10:
                continue
            px = bars_now[c]["c"]
            gross = sum(s["qty"] * bars_now[k]["c"] for k, s in pos.items())
            qty = core.size(eq, px, core.leverage_for(sig, px), gross, float(MAX_LEV[c]))
            if qty * px < 50:
                continue
            eq -= qty * px * (FEE + SLIP)
            trades += 1
            pos[c] = {"side": sig["side"], "qty": qty, "entry": px, "stop": core.initial_stop(sig["side"], px, sig["atr"]),
                      "extreme": px, "atr": sig["atr"]}
        if ruin_h is None and eq < 0.1 * start_eq:
            ruin_h = h - hs[0]
        curve.append((h * 3600, eq))
    return {"curve": curve, "liquidations": liq, "ruin_hours": ruin_h, "trades": trades}


RUNNERS = {"hold": ("Buy and hold HYPE", run_hold), "carry": ("Funding carry (rotating)", run_carry),
           "trend": ("Trend following (4 coins)", run_trend)}
EXTRA = [("trend_lev", "trend-lev live rules (5–10x)", lambda d, h0, h1: run_trend(d, 10, h0, h1, lev_range=(5, 10)))]


def _summary(res: dict, start_eq: float, days: float) -> dict:
    eq = [e for _, e in res["curve"]]
    end = eq[-1] if eq else start_eq
    peak, mdd = start_eq, 0.0
    for e in eq:
        peak = max(peak, e)
        mdd = max(mdd, (peak - e) / peak if peak else 0)
    ret = end / start_eq - 1
    cagr = (end / start_eq) ** (365 / days) - 1 if end > 0 else -1.0
    return {"end_equity": end, "return_pct": ret * 100, "cagr_pct": cagr * 100, "max_drawdown_pct": mdd * 100,
            "liquidations": res["liquidations"], "ruin_days": res["ruin_hours"] / 24 if res["ruin_hours"] is not None else None}


def run_lab(data: dict, window_days: int = 90, step_days: int = 1) -> dict:
    hours, _ = _aligned(data)
    h_start, h_end = hours[0] + 80, hours[-1] + 1        # leave room for the 72h funding / 48h breakout lookbacks
    days = (h_end - h_start) / 24
    out = {"generated": time.time(), "days": days, "window_days": window_days, "rows": [], "curves": {}}
    for key, (label, fn) in RUNNERS.items():
        out["curves"][key] = {}
        for L in LEVERAGES:
            full = fn(data, L, h_start, h_end)
            if full is None:
                out["rows"].append({"strategy": key, "label": label, "leverage": L, "allowed": False,
                                    "note": f"not allowed: HYPE max is {MAX_LEV['HYPE']}x"})
                continue
            row = {"strategy": key, "label": label, "leverage": L, "allowed": True, **_summary(full, 10_000.0, days)}
            if key == "trend":
                row["trades"] = full.get("trades")
            # rolling starts
            ends = []
            for s in range(h_start, h_end - window_days * 24, step_days * 24):
                r = fn(data, L, s, s + window_days * 24)
                if r:
                    ends.append(r["curve"][-1][1] / 10_000.0)
            if ends:
                row["starts"] = len(ends)
                row["p_above_2x"] = sum(e >= 2 for e in ends) / len(ends) * 100
                row["p_above_10x"] = sum(e >= 10 for e in ends) / len(ends) * 100
                row["p_wiped"] = sum(e < 0.1 for e in ends) / len(ends) * 100
                row["p_loss"] = sum(e < 1 for e in ends) / len(ends) * 100
                srt = sorted(ends)
                row["median_multiple"] = srt[len(srt) // 2]
            out["rows"].append(row)
            step = max(1, len(full["curve"]) // 400)
            out["curves"][key][str(L)] = [[t, max(e, 1.0)] for t, e in full["curve"][::step]]
    for key, label, fn in EXTRA:
        full = fn(data, h_start, h_end)
        row = {"strategy": key, "label": label, "leverage": "5–10", "allowed": True, **_summary(full, 10_000.0, days),
               "trades": full.get("trades")}
        ends = [fn(data, s, s + window_days * 24)["curve"][-1][1] / 10_000.0 for s in range(h_start, h_end - window_days * 24, step_days * 24)]
        if ends:
            srt = sorted(ends)
            row.update(starts=len(ends), p_above_2x=sum(e >= 2 for e in ends) / len(ends) * 100,
                       p_above_10x=sum(e >= 10 for e in ends) / len(ends) * 100, p_wiped=sum(e < 0.1 for e in ends) / len(ends) * 100,
                       p_loss=sum(e < 1 for e in ends) / len(ends) * 100, median_multiple=srt[len(srt) // 2])
        out["rows"].append(row)
        step = max(1, len(full["curve"]) // 400)
        out["curves"].setdefault(key, {})["5–10"] = [[t, max(e, 1.0)] for t, e in full["curve"][::step]]
    return out


def run_and_save(cfg: dict, client, path: str | Path = "data/leverage_lab.json", days: int = 180) -> dict:
    data = load_data(client, days)
    res = run_lab(data)
    Path(path).write_text(json.dumps(res, default=str))
    return res
