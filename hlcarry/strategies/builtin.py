"""Built-in plugin strategies, including the aggressive paper books.

All paper. Each runs as its own book with its own capital and limits; a loss or a
bug in one stops only that book. Defaults are deliberately small and conservative
about fills; they are experiments to compare against the plain carry books, not
recommendations.
"""
from __future__ import annotations

import math

from .base import Strategy


def carry_round_trip_bps(o, fee_spot: float, fee_perp: float) -> float:
    """In + out on both legs, taker, plus the scanner's slippage estimate."""
    return 2 * (fee_spot + fee_perp) * 1e4 + float(getattr(o, "slippage_bps", 0.0)) * 2


class _CarryLegs:
    """Shared open/close for strategies that hold long spot + short perp."""

    def carry_open(self, ctx, coin: str, notional: float, why: str, maker: bool = False) -> bool:
        spot = ctx.spot_of(coin)
        mid, smid = ctx.mid(coin), ctx.mid(spot) if spot else None
        if not spot or not mid or not smid:
            ctx.log(f"{coin}: no spot pair or prices; skipped")
            return False
        qty = notional / smid
        if maker:
            b = ctx.book(coin)
            oid = ctx.place_limit(coin, "sell", qty, b["ask"], tag="entry", ttl_s=float(self.p("maker_ttl_s", 180)))
            if oid:
                ctx.state.setdefault("pending", {})[coin] = {"oid": oid, "qty": qty, "since": ctx.now(), "why": why,
                                                             "start": ctx.position(coin)}
                return True
        r = ctx.place_market(spot, "buy", qty, market="spot", tag="entry")
        if r["status"] != "filled":
            return False
        r2 = ctx.place_market(coin, "sell", qty, tag="entry")
        if r2["status"] != "filled":
            ctx.place_market(spot, "sell", qty, market="spot", tag="unwind")
            return False
        self._mark_open(ctx, coin, spot, qty, r2["px"], r["px"], r["fee"] + r2["fee"], why)
        return True

    def carry_pending(self, ctx) -> None:
        for coin, p in list((ctx.state.get("pending") or {}).items()):
            filled = abs(ctx.position(coin) - p["start"])
            live = any(o["id"] == p["oid"] for o in ctx.open_orders(coin))
            if filled < p["qty"] * 0.999 and live:
                continue
            ctx.cancel(p["oid"])
            rest = p["qty"] - filled
            if rest > p["qty"] * 0.001:
                r = ctx.place_market(coin, "sell", rest, tag="entry-fallback")
                if r["status"] != "filled" and filled == 0:
                    del ctx.state["pending"][coin]
                    continue
            del ctx.state["pending"][coin]
            spot = ctx.spot_of(coin)
            q = abs(ctx.position(coin))
            r = ctx.place_market(spot, "buy", q, market="spot", tag="hedge") if spot else {"status": "rejected", "fee": 0}
            if r["status"] != "filled":
                ctx.place_market(coin, "buy", q, tag="unwind")
                continue
            self._mark_open(ctx, coin, spot, q, ctx.mid(coin), r["px"], r["fee"], p["why"])

    def _mark_open(self, ctx, coin, spot, qty, perp_px, spot_px, fees, why) -> None:
        ctx.state.setdefault("open", {})[coin] = {"spot": spot, "qty": qty, "perp_px": perp_px, "spot_px": spot_px,
                                                  "entry_s": ctx.now(), "fees": fees, "funding": 0.0}
        ctx.event("entry", coin=coin, why=why, notional_usd=qty * spot_px)

    def carry_close(self, ctx, coin: str, why: str) -> bool:
        o = ctx.state["open"][coin]
        pos = ctx.position(coin)
        if pos < 0:
            r = ctx.place_market(coin, "buy", -pos, tag="exit")
            if r["status"] != "filled":
                return False
        held = ctx.position(o["spot"], "spot")
        if held > 0:
            ctx.place_market(o["spot"], "sell", held, market="spot", tag="exit")
        del ctx.state["open"][coin]
        ctx.event("exit", coin=coin, why=why, held_hours=round((ctx.now() - o["entry_s"]) / 3600, 2),
                  funding_usd=o.get("funding", 0.0))
        return True

    def on_fill(self, ctx, fill) -> None:
        # hedge a maker perp fill right away instead of waiting for the next timer
        if fill.get("maker") and fill.get("tag") == "entry" and ctx.state.get("pending"):
            self.carry_pending(ctx)

    def on_funding(self, ctx, coin, usd) -> None:
        o = (ctx.state.get("open") or {}).get(coin)
        if o:
            o["funding"] = o.get("funding", 0.0) + usd


class CarryRotate(_CarryLegs, Strategy):
    """Carry with the perp at up to 3x, rotating to the best net-funding coin when it clearly pays."""
    name = "carry_rotate"
    label = "Carry, perp at 3x, rotates to the best funding (maker entries)"
    aggressive = True
    risk_note = "Uses ~95% of capital in one coin with the perp at 3x: a sharp rally can push the short toward liquidation before funding pays."
    timer_s = 60
    tick_s = 20

    def on_timer(self, ctx) -> None:
        st = ctx.state
        st.setdefault("open", {})
        self.carry_pending(ctx)
        if st.get("pending"):
            return
        if ctx.now() - st.get("last_scan", 0) < float(self.p("rescan_minutes", 30)) * 60:
            return
        st["last_scan"] = ctx.now()
        lev = float(self.p("perp_leverage", 3))
        fee_s, fee_p = ctx.fee("spot"), ctx.fee("perp")
        min_pos = float(self.p("min_funding_pos_share", 0.7))
        max_cost = float(self.p("max_round_trip_cost_bps", 60))
        cands = [o for o in ctx.opportunities() if o.books_deep_enough and o.funding_pos_share >= min_pos
                 and carry_round_trip_bps(o, fee_s, fee_p) <= max_cost and o.funding_mean_apr > 0]
        if not cands:
            return
        best = max(cands, key=lambda o: o.funding_mean_apr)
        hold_days = float(self.p("expected_hold_days", 14))
        notional = ctx.equity() / (1 + 1 / lev) * float(self.p("utilization", 0.95))
        if not st["open"]:
            if best.funding_mean_apr >= float(self.p("min_entry_apr", 0.10)):
                self.carry_open(ctx, best.coin, notional, f"best carry {best.funding_mean_apr:.0%} APR (72h)", maker=bool(self.p("maker", True)))
            return
        cur = next(iter(st["open"]))
        cur_o = next((o for o in ctx.opportunities() if o.coin == cur), None)
        cur_apr = cur_o.funding_mean_apr if cur_o else 0.0
        if cur_apr < float(self.p("exit_apr", 0.03)):
            self.carry_close(ctx, cur, f"funding fell to {cur_apr:.0%} APR")
            return
        if best.coin == cur:
            return
        gain_usd = (best.funding_mean_apr - cur_apr) * notional * hold_days / 365
        switch_usd = (carry_round_trip_bps(best, fee_s, fee_p)) / 1e4 * notional       # out of one + into the other
        hysteresis = float(self.p("hysteresis_apr", 0.10))
        held_h = (ctx.now() - st["open"][cur]["entry_s"]) / 3600
        if best.funding_mean_apr - cur_apr >= hysteresis and gain_usd > switch_usd * float(self.p("switch_margin", 1.5)) \
                and held_h >= float(self.p("min_hold_hours", 24)):
            if self.carry_close(ctx, cur, f"rotate to {best.coin}: {best.funding_mean_apr:.0%} vs {cur_apr:.0%} APR"):
                ctx.event("rotate", coin=best.coin, from_coin=cur, gain_usd=gain_usd, cost_usd=switch_usd)
                self.carry_open(ctx, best.coin, ctx.equity() / (1 + 1 / lev) * float(self.p("utilization", 0.95)),
                                f"rotated from {cur}", maker=bool(self.p("maker", True)))


class FundingSpike(_CarryLegs, Strategy):
    """Jump into carry when funding spikes; get out when it cools or after 72h."""
    name = "funding_spike"
    label = "Carry on funding spikes (> 40% APR), taker entry"
    aggressive = True
    risk_note = "Spikes often revert within hours; taker fees on both legs mean a short spike can lose money."
    timer_s = 60
    tick_s = 60

    def on_timer(self, ctx) -> None:
        st = ctx.state
        st.setdefault("open", {})
        for coin in list(st["open"]):
            o = st["open"][coin]
            apr8 = ctx.funding_apr(coin, "8h")
            held_h = (ctx.now() - o["entry_s"]) / 3600
            if held_h >= float(self.p("max_hold_hours", 72)):
                self.carry_close(ctx, coin, f"held {held_h:.0f}h")
            elif apr8 is not None and apr8 < float(self.p("exit_apr_8h", 0.15)) and held_h >= float(self.p("min_hold_hours", 2)):
                self.carry_close(ctx, coin, f"8h funding {apr8:.0%} APR")
        if len(st["open"]) >= int(self.p("max_open", 2)):
            return
        max_cost = float(self.p("max_round_trip_cost_bps", 50))
        for o in sorted(ctx.opportunities(), key=lambda o: -o.funding_now_apr):
            if len(st["open"]) >= int(self.p("max_open", 2)):
                break
            if o.coin in st["open"] or not o.books_deep_enough:
                continue
            if o.funding_now_apr < float(self.p("entry_apr", 0.40)):
                break
            if carry_round_trip_bps(o, ctx.fee("spot"), ctx.fee("perp")) > max_cost:
                continue
            self.carry_open(ctx, o.coin, float(self.p("notional_usd", 3000)), f"funding spike {o.funding_now_apr:.0%} APR")


def mm_quotes(mid: float, inv_usd: float, p: dict) -> dict:
    """Bid/ask around mid, skewed against inventory. Pure, so the backtest and the live book share it.

    skew in [0, 1]: at full inventory both quotes shift by `skew * half_spread` toward
    unloading, and the side that would add more inventory stops quoting past the limit."""
    hs = float(p.get("half_spread_bps", 6)) / 1e4
    lim = float(p.get("max_inventory_usd", 1500))
    frac = max(-1.0, min(1.0, inv_usd / lim)) if lim else 0.0
    shift = float(p.get("skew", 0.5)) * hs * frac
    size = float(p.get("size_usd", 300))
    bid = mid * (1 - hs - shift)
    ask = mid * (1 + hs - shift)
    return {"bid": bid, "ask": ask, "bid_qty": size / mid if inv_usd < lim else 0.0,
            "ask_qty": size / mid if inv_usd > -lim else 0.0}


class MarketMaker(Strategy):
    """Quotes both sides of one perp, skewed by inventory; cancel/replace when mid moves."""
    name = "market_maker"
    label = "Market maker on one perp (queue-conservative fills)"
    aggressive = True
    risk_note = "Earns the spread only if fills aren't mostly informed; adverse selection and inventory moves can outweigh it."
    timer_s = 5
    tick_s = 5

    def __init__(self, params=None):
        super().__init__(params)
        self.coins = [self.p("coin", "HYPE")]

    def on_timer(self, ctx) -> None:
        coin = self.coins[0]
        b = ctx.book(coin)
        if not b:
            return
        st = ctx.state
        mid = b["mid"]
        inv_usd = ctx.position(coin) * mid
        last = st.get("quoted_mid")
        live = ctx.open_orders(coin)
        if last and live and abs(mid / last - 1) * 1e4 < float(self.p("requote_bps", 3)) \
                and ctx.position(coin) == st.get("quoted_pos", 0.0):
            return
        ctx.cancel_all(coin)
        q = mm_quotes(mid, inv_usd, self.params)
        bid_px, ask_px = min(q["bid"], b["bid"]), max(q["ask"], b["ask"])      # never cross the touch
        if q["bid_qty"] > 0:
            ctx.place_limit(coin, "buy", q["bid_qty"], bid_px, tag="mm-bid")
        if q["ask_qty"] > 0:
            ctx.place_limit(coin, "sell", q["ask_qty"], ask_px, tag="mm-ask")
        st["quoted_mid"], st["quoted_pos"] = mid, ctx.position(coin)

    def on_fill(self, ctx, fill) -> None:
        ctx.state["quoted_mid"] = None              # requote right away after a fill

    def report(self, ctx) -> dict:
        coin = self.coins[0]
        mid = ctx.mid(coin) or 0.0
        return {"coin": coin, "inventory_qty": ctx.position(coin), "inventory_usd": ctx.position(coin) * mid}


class MM2Core:
    """The v2 quoting brain, pure and replayable (the live book and the backtest share it).

    * Base half-spread covers the measured 30 s adverse move (~4.4 bps on HYPE) plus the maker
      fee (1.5 bps) with margin: 8 bps by default.
    * Volatility scaling: half-spread = max(base, vol_mult x 1-minute realised vol), where vol is
      an EWMA of squared mid returns per second (time constant vol_tau_s). Defaults picked on
      a replay of 27 Nov 2026 (one day, in-sample: treat as a starting point, not a fit).
    * Momentum guard: if the mid moved more than guard_bps over the last guard_window_s, or one
      side made up more than flow_share of recent taker volume, stop quoting the side that would
      be run over (rally: no ask; selloff: no bid) until it has been calm for guard_cooldown_s.
    * Inventory: quotes shift against inventory by skew x half-spread at the limit; at the hard
      limit only the reducing side is quoted, passively at the touch (unwind_at_touch).
    State is a plain dict so it can live in ctx.state."""

    def __init__(self, params: dict):
        self.p = params

    def _f(self, k, d):
        return float(self.p.get(k, d))

    def update(self, st: dict, t: float, mid: float, trades: list[tuple[float, float, float, str]] = ()) -> None:
        last_t, last_mid = st.get("t"), st.get("mid")
        if last_t is not None and last_mid and t > last_t:
            dt = t - last_t
            r = math.log(mid / last_mid) * 1e4
            a = 1 - math.exp(-dt / self._f("vol_tau_s", 60))
            st["var_s"] = (1 - a) * st.get("var_s", 0.0) + a * (r * r / dt)
        st["t"], st["mid"] = t, mid
        hist = st.setdefault("mids", [])
        hist.append([t, mid])
        win = self._f("guard_window_s", 15)
        while hist and hist[0][0] < t - max(win, 60):
            hist.pop(0)
        flow = st.setdefault("flow", [])
        flow.extend([[tt, sz, side] for tt, _, sz, side in trades])
        while flow and flow[0][0] < t - win:
            flow.pop(0)
        # guard: which side is being run over?
        ref = next((m for tt, m in hist if tt >= t - win), mid)
        move = math.log(mid / ref) * 1e4 if ref else 0.0
        buy = sum(sz for tt, sz, side in flow if side == "B")
        sell = sum(sz for tt, sz, side in flow if side != "B")
        tot = buy + sell
        up = move > self._f("guard_bps", 6) or (tot > 0 and buy / tot > self._f("flow_share", 0.85) and tot >= self._f("flow_min_qty", 50))
        down = move < -self._f("guard_bps", 6) or (tot > 0 and sell / tot > self._f("flow_share", 0.85) and tot >= self._f("flow_min_qty", 50))
        cool = self._f("guard_cooldown_s", 10)
        if up:
            st["no_ask_until"] = t + cool
        if down:
            st["no_bid_until"] = t + cool

    def vol_1m_bps(self, st: dict) -> float:
        return math.sqrt(max(0.0, st.get("var_s", 0.0)) * 60)

    def half_spread_bps(self, st: dict) -> float:
        return max(self._f("half_spread_bps", 8), self._f("vol_mult", 0.5) * self.vol_1m_bps(st))

    def quotes(self, st: dict, t: float, mid: float, bid: float, ask: float, inv_usd: float) -> dict:
        hs = self.half_spread_bps(st) / 1e4
        lim = self._f("max_inventory_usd", 1000)
        frac = max(-1.0, min(1.0, inv_usd / lim)) if lim else 0.0
        shift = self._f("skew", 1.0) * hs * frac
        size = self._f("size_usd", 200) / mid
        q = {"bid": mid * (1 - hs - shift), "ask": mid * (1 + hs - shift), "bid_qty": size, "ask_qty": size,
             "half_spread_bps": hs * 1e4, "guard": None}
        if t < st.get("no_ask_until", 0):
            q["ask_qty"], q["guard"] = 0.0, "rally: ask pulled"
        if t < st.get("no_bid_until", 0):
            q["bid_qty"], q["guard"] = 0.0, "selloff: bid pulled"
        if inv_usd >= lim:                           # hard limit: stop adding, unwind passively at the touch
            q["bid_qty"], q["ask_qty"] = 0.0, min(abs(inv_usd) / mid, size)
            if self.p.get("unwind_at_touch", True):
                q["ask"] = ask
        elif inv_usd <= -lim:
            q["ask_qty"], q["bid_qty"] = 0.0, min(abs(inv_usd) / mid, size)
            if self.p.get("unwind_at_touch", True):
                q["bid"] = bid
        q["bid"], q["ask"] = min(q["bid"], bid), max(q["ask"], ask)     # never cross the touch
        return q


class MarketMakerV2(Strategy):
    """mm-hype v2: wider, volatility-scaled quotes, a momentum guard and stronger inventory control."""
    name = "market_maker_v2"
    label = "Market maker v2: vol-scaled spread, momentum guard, inventory limits"
    aggressive = True
    risk_note = "Still a market maker: it loses when fills are informed. v2 quotes wider and steps aside in fast markets, so it fills less."
    timer_s = 5
    tick_s = 5

    def __init__(self, params=None):
        super().__init__(params)
        self.coins = [self.p("coin", "HYPE")]
        self.core = MM2Core(self.params)
        self._new_trades = []

    def on_trade(self, ctx, coin, trades) -> None:
        self._new_trades += [(t["t"] / 1000, t["px"], t["sz"], t["side"]) for t in trades]

    def on_timer(self, ctx) -> None:
        coin = self.coins[0]
        b = ctx.fresh_book(coin)        # the recorder stores a book only every ~12 s: quote off a fresh one
        if not b:
            return
        st = ctx.state.setdefault("core", {})
        now = ctx.now()
        self.core.update(st, now, b["mid"], self._new_trades)
        self._new_trades = []
        pos = ctx.position(coin)
        inv_usd = pos * b["mid"]
        q = self.core.quotes(st, now, b["mid"], b["bid"], b["ask"], inv_usd)
        ctx.state["last_quote"] = {"hs_bps": round(q["half_spread_bps"], 2), "vol_1m_bps": round(self.core.vol_1m_bps(st), 2),
                                   "guard": q["guard"]}
        last = ctx.state.get("quoted")
        sig = [round(q["bid"], 6), round(q["ask"], 6), q["bid_qty"] > 0, q["ask_qty"] > 0, round(pos, 9)]
        live = ctx.open_orders(coin)
        if last and live and last["sig"][2:] == sig[2:] and abs(b["mid"] / last["mid"] - 1) * 1e4 < float(self.p("requote_bps", 3)):
            return
        ctx.cancel_all(coin)
        if q["bid_qty"] > 0:
            ctx.place_limit(coin, "buy", q["bid_qty"], q["bid"], tag="mm2-bid")
        if q["ask_qty"] > 0:
            ctx.place_limit(coin, "sell", q["ask_qty"], q["ask"], tag="mm2-ask")
        ctx.state["quoted"] = {"sig": sig, "mid": b["mid"]}
        # optional spot hedge of a short inventory (spot can't be sold short, so only this direction)
        if self.p("hedge_spot", False) and inv_usd < -float(self.p("hedge_threshold_usd", 800)):
            spot = ctx.spot_of(coin)
            held = ctx.position(spot, "spot") if spot else 0.0
            need = -pos - held
            if spot and need * b["mid"] > 50:
                ctx.place_market(spot, "buy", need, market="spot", tag="mm2-hedge")

    def on_fill(self, ctx, fill) -> None:
        ctx.state["quoted"] = None

    def report(self, ctx) -> dict:
        coin = self.coins[0]
        mid = ctx.mid(coin) or 0.0
        return {"coin": coin, "inventory_qty": ctx.position(coin), "inventory_usd": ctx.position(coin) * mid,
                **(ctx.state.get("last_quote") or {})}


class BasisRevert(_CarryLegs, Strategy):
    """When the perp trades unusually rich to spot, long spot + short perp until the basis reverts."""
    name = "basis_revert"
    label = "Basis mean reversion (perp rich vs spot)"
    aggressive = True
    risk_note = "Basis can stay stretched or widen further; the stop exits at a loss. Only the perp-rich side trades (spot can't be shorted)."
    timer_s = 60
    tick_s = 60

    def on_timer(self, ctx) -> None:
        st = ctx.state
        st.setdefault("open", {})
        hist = st.setdefault("basis", {})
        window = int(self.p("window", 240))
        for coin in self.p("coins", ["BTC", "ETH", "SOL", "HYPE"]):
            b = ctx.basis_bps(coin)
            if b is None:
                continue
            h = hist.setdefault(coin, [])
            h.append(round(b, 3))
            del h[:-window]
            if len(h) < int(self.p("min_samples", 60)):
                continue
            prior = h[:-1]
            mu = sum(prior) / len(prior)
            sd = math.sqrt(sum((x - mu) ** 2 for x in prior) / max(1, len(prior) - 1))
            if sd < float(self.p("min_std_bps", 0.5)):
                continue
            z = (b - mu) / sd
            o = st["open"].get(coin)
            if o:
                held_h = (ctx.now() - o["entry_s"]) / 3600
                if z <= float(self.p("exit_z", 0.3)):
                    self.carry_close(ctx, coin, f"basis back to mean (z {z:.1f})")
                elif z >= float(self.p("stop_z", 5.0)):
                    self.carry_close(ctx, coin, f"stop: basis z {z:.1f}")
                elif held_h >= float(self.p("max_hold_hours", 24)):
                    self.carry_close(ctx, coin, f"held {held_h:.0f}h")
            elif z >= float(self.p("entry_z", 2.5)) and len(st["open"]) < int(self.p("max_open", 1)) \
                    and b - mu >= 2 * (ctx.fee("spot") + ctx.fee("perp")) * 1e4 * float(self.p("edge_over_cost", 1.5)):
                # the expected move back to the mean has to cover in + out on both legs (~23 bps) with margin
                self.carry_open(ctx, coin, float(self.p("notional_usd", 2000)), f"basis {b:.1f} bps, z {z:.1f}")


from .trend import TrendLev  # noqa: E402

REGISTRY = {c.name: c for c in (CarryRotate, FundingSpike, MarketMaker, MarketMakerV2, BasisRevert, TrendLev)}
