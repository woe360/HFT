"""Trend following on perps: N-hour breakout, ATR stop and trailing stop, risk-based sizing.

Pure core (TrendCore) shared by the paper book (TrendLev) and the leverage lab's replay.

Rules, on closed hourly bars:
  * Entry: close above the highest high of the previous `lookback_h` bars -> long; below the lowest
    low -> short. Only when ATR% (14 bars) is between min_atr_pct and max_atr_pct (skip dead and
    chaotic markets).
  * Stop: entry -/+ stop_atr x ATR. Trailing stop: the most favourable price since entry -/+
    trail_atr x ATR; the stop only ever tightens. An opposite breakout also exits (and can reverse).
  * Size (trend-lev): leverage between min_lev and max_lev (5x-10x by default), higher for a
    stronger breakout (close beyond the channel, in ATRs) in a calmer market (lower ATR%). Total
    gross exposure never exceeds max_lev x equity, and each coin stays under its exchange maximum.
    If less than min_lev of room is left, no new position.
"""
from __future__ import annotations

from .base import Strategy


def atr(bars: list[dict], n: int = 14) -> float | None:
    if len(bars) < n + 1:
        return None
    trs = []
    for a, b in zip(bars[-n - 1:-1], bars[-n:]):
        trs.append(max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"])))
    return sum(trs) / len(trs)


class TrendCore:
    def __init__(self, params: dict):
        self.p = params

    def f(self, k, d):
        return float(self.p.get(k, d))

    def signal(self, bars: list[dict]) -> dict | None:
        """bars: closed hourly bars, oldest first. Returns {"side", "atr", "hi", "lo"} or None."""
        n = int(self.f("lookback_h", 48))
        if len(bars) < n + 2:
            return None
        a = atr(bars, 14)
        if not a:
            return None
        last = bars[-1]
        prev = bars[-n - 1:-1]
        hi, lo = max(b["h"] for b in prev), min(b["l"] for b in prev)
        atr_pct = a / last["c"] * 100
        ok = self.f("min_atr_pct", 0.3) <= atr_pct <= self.f("max_atr_pct", 4.0)
        side = 0
        if ok and last["c"] > hi:
            side = 1
        elif ok and last["c"] < lo and self.p.get("allow_short", True):
            side = -1
        return {"side": side, "atr": a, "hi": hi, "lo": lo, "atr_pct": atr_pct}

    def leverage_for(self, sig: dict, last_close: float) -> float:
        """min_lev..max_lev from breakout strength (0-1 ATR beyond the channel) and calm (low ATR%)."""
        lo_l, hi_l = self.f("min_lev", 5), self.f("max_lev", 10)
        edge = (last_close - sig["hi"]) if sig["side"] > 0 else (sig["lo"] - last_close)
        strength = max(0.0, min(1.0, edge / sig["atr"])) if sig["atr"] else 0.0
        mn, mx = self.f("min_atr_pct", 0.3), self.f("max_atr_pct", 4.0)
        calm = max(0.0, min(1.0, 1 - (sig["atr_pct"] - mn) / (mx - mn))) if mx > mn else 0.5
        return lo_l + (hi_l - lo_l) * (0.5 * strength + 0.5 * calm)

    def size(self, equity: float, px: float, lev: float, gross_now: float, coin_max_lev: float) -> float:
        """Quantity for `lev` x equity, within the book's max_lev gross cap and the coin's exchange max."""
        room = self.f("max_lev", 10) * equity - gross_now
        if room < self.f("min_lev", 5) * equity * 0.999:
            return 0.0
        notional = min(lev * equity, room, coin_max_lev * equity)
        return max(0.0, notional / px)

    def initial_stop(self, side: int, px: float, a: float) -> float:
        return px - side * self.f("stop_atr", 2.5) * a

    def trail(self, side: int, stop: float, extreme: float, a: float) -> float:
        t = extreme - side * self.f("trail_atr", 3.0) * a
        return max(stop, t) if side > 0 else min(stop, t)


MAX_LEV = {"BTC": 40, "ETH": 25, "SOL": 20, "HYPE": 10}     # Hyperliquid maxLeverage (meta, 28 Nov 2026)


class TrendLev(Strategy):
    """Paper book: breakout trend following on HYPE/BTC/ETH/SOL perps with leverage up to 5x."""
    name = "trend_lev"
    label = "High-leverage trend (5–10x)"
    aggressive = True
    margin_model = True        # the runtime liquidates the book when equity < maintenance margin, as Hyperliquid would
    risk_note = ("5–10x leveraged directional bets. A 10% move against a 10x position wipes it out; at 10x on HYPE "
                 "liquidation is only ~5% away. Stops usually exit first, but gaps go straight through them.")
    timer_s = 60
    tick_s = 60

    def __init__(self, params=None):
        super().__init__(params)
        self.core = TrendCore(self.params)

    def _bars(self, ctx, coin):
        cs = ctx.candles(coin, "1h", int(self.p("lookback_h", 48)) + 20)
        now_h = int(ctx.now() // 3600)
        return [c for c in cs if c["t"] // 3_600_000 < now_h]          # closed bars only

    def on_timer(self, ctx) -> None:
        st = ctx.state.setdefault("pos", {})
        coins = self.p("coins", ["HYPE", "BTC", "ETH", "SOL"])
        # stops: checked every minute on the live mid
        for coin, s in list(st.items()):
            mid = ctx.mid(coin)
            if mid is None:
                continue
            s["extreme"] = max(s["extreme"], mid) if s["side"] > 0 else min(s["extreme"], mid)
            s["stop"] = self.core.trail(s["side"], s["stop"], s["extreme"], s["atr"])
            if (s["side"] > 0 and mid <= s["stop"]) or (s["side"] < 0 and mid >= s["stop"]):
                self._close(ctx, coin, f"stop at {s['stop']:.4g}")
        # entries/reversals: once per closed hour
        hour = int(ctx.now() // 3600)
        if ctx.state.get("last_hour") == hour:
            return
        ctx.state["last_hour"] = hour
        for coin in coins:
            bars = self._bars(ctx, coin)
            sig = self.core.signal(bars)
            if not sig:
                continue
            cur = st.get(coin)
            if cur and sig["side"] and sig["side"] != cur["side"]:
                self._close(ctx, coin, "opposite breakout")
                cur = None
            if cur or not sig["side"]:
                continue
            mid = ctx.mid(coin)
            if not mid:
                continue
            gross = sum(abs(ctx.position(c)) * (ctx.mid(c) or 0) for c in st)
            lev = self.core.leverage_for(sig, bars[-1]["c"])
            qty = self.core.size(ctx.equity(), mid, lev, gross, float(MAX_LEV.get(coin, 5)))
            if qty * mid < float(self.p("min_notional_usd", 50)):
                continue
            r = ctx.place_market(coin, "buy" if sig["side"] > 0 else "sell", qty, tag="entry")
            if r["status"] == "filled":
                st[coin] = {"side": sig["side"], "entry": r["px"], "stop": self.core.initial_stop(sig["side"], r["px"], sig["atr"]),
                            "extreme": r["px"], "atr": sig["atr"], "since": ctx.now()}
                ctx.event("entry", coin=coin, why=f"{'long' if sig['side'] > 0 else 'short'} breakout of the {self.p('lookback_h', 48)}h "
                          f"{'high' if sig['side'] > 0 else 'low'} at {qty * r['px'] / ctx.equity():.1f}x", notional_usd=qty * r["px"])

    def _close(self, ctx, coin, why):
        pos = ctx.position(coin)
        if pos:
            r = ctx.place_market(coin, "sell" if pos > 0 else "buy", abs(pos), tag="exit")
            if r["status"] != "filled":
                return
        s = ctx.state["pos"].pop(coin, None)
        ctx.event("exit", coin=coin, why=why, held_hours=round((ctx.now() - s["since"]) / 3600, 1) if s else None)

    def report(self, ctx) -> dict:
        return {"open": {c: ("long" if s["side"] > 0 else "short") for c, s in (ctx.state.get("pos") or {}).items()},
                **margin_report(ctx), "stops": {c: s["stop"] for c, s in (ctx.state.get("pos") or {}).items()}}


def margin_report(ctx) -> dict:
    """Leverage now, and each perp position's liquidation price (cross margin, other positions held fixed)."""
    eq = ctx.equity()
    pos = {k.split("|", 1)[1]: q for k, q in ctx.positions().items() if k.startswith("perp|")}
    marks = {c: ctx.mid(c) for c in pos}
    gross = sum(abs(q) * (marks[c] or 0) for c, q in pos.items())
    mm = {c: abs(q) * (marks[c] or 0) / (2 * MAX_LEV.get(c, 10)) for c, q in pos.items()}
    out = {}
    for c, q in pos.items():
        m, r = marks[c], 1 / (2 * MAX_LEV.get(c, 10))
        if not m or not q:
            continue
        others = sum(v for k, v in mm.items() if k != c)
        # eq + q (p - m) = |q| p r + others  ->  p = (others - eq + q m) / (q - |q| r)
        den = q - abs(q) * r
        liq = (others - eq + q * m) / den if den else None
        if liq is not None and liq <= 0:
            liq = None
        out[c] = {"qty": q, "mark": m, "notional": abs(q) * m, "liq_px": liq,
                  "liq_distance_pct": (abs(liq - m) / m * 100) if liq else None}
    return {"leverage": gross / eq if eq > 0 else None, "equity": eq, "positions": out}
