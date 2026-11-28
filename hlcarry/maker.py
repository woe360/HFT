"""Maker (limit-order) entries for the carry, and a backtest of them on recorded data.

Entering a carry means two orders: buy spot, sell perp. Taker orders pay the taker
fee plus half the spread. Maker orders rest at the touch (spot bid, perp ask), pay
the maker fee and earn the half spread, but may not fill. This module models that
honestly from what the recorder saw:

Fill rule (queue-conservative), for a resting order at price P posted at time t0:
  * a trade *through* P (below our bid / above our ask) fills us completely;
  * trades *at* P on the side that hits us count only after `queue_frac` x the size
    that was already resting at P when we posted (we joined the back of the queue).
Modes:
  taker               both legs taker at t0
  maker               both legs rest until filled or `timeout_s`; unfilled = no trade
  maker_with_fallback rest; if one leg completes and the other doesn't within
                      `leg_window_s`, take the rest of it (legging cost); at
                      `timeout_s`, take whatever is left on both legs
  maker_spot          rest only the spot leg (spot fees are the expensive ones); the
                      moment it fills, hedge with a taker perp order. No naked leg
                      beyond a few seconds; unfilled spot at `timeout_s` is taken.

Costs are in bps of one leg's notional, measured against the mid price at t0, so
price improvement (earning the spread) shows up as a negative cost and adverse drift
while waiting (legging) as a positive one.
"""
from __future__ import annotations

import bisect
import gzip
import json
import statistics
from dataclasses import asdict, dataclass, field
from pathlib import Path

MODES = ("taker", "maker", "maker_with_fallback", "maker_spot")


@dataclass
class Top:
    t: int          # ms
    bid: float
    bid_sz: float
    ask: float
    ask_sz: float

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2


@dataclass
class Trade:
    t: int
    px: float
    sz: float
    side: str       # "B" buyer-initiated (hits asks), "A" seller-initiated (hits bids)


@dataclass
class LegResult:
    filled_maker: float = 0.0      # fraction filled as maker
    filled_taker: float = 0.0      # fraction filled as taker (fallback)
    cost_bps: float = 0.0          # vs mid at t0, fees included
    legging_bps: float = 0.0       # extra cost of the taker fallback vs a taker fill at t0
    done_ms: int | None = None


@dataclass
class Attempt:
    coin: str
    t0: int
    mode: str
    side: str                      # "entry" (buy spot / sell perp) or "exit" (sell spot / buy perp)
    spot: LegResult = field(default_factory=LegResult)
    perp: LegResult = field(default_factory=LegResult)

    @property
    def complete(self) -> bool:
        return self.spot.filled_maker + self.spot.filled_taker >= 0.999 and \
               self.perp.filled_maker + self.perp.filled_taker >= 0.999

    @property
    def all_maker(self) -> bool:
        return self.spot.filled_maker >= 0.999 and self.perp.filled_maker >= 0.999

    @property
    def cost_bps(self) -> float:
        return self.spot.cost_bps + self.perp.cost_bps

    @property
    def legging_bps(self) -> float:
        return self.spot.legging_bps + self.perp.legging_bps


# ------------------------------------------------------------------ fill rule
def maker_fill(order_side: str, px: float, qty: float, queue_ahead: float, trades: list[Trade],
               queue_frac: float = 1.0) -> tuple[float, int | None]:
    """Fraction of `qty` filled as maker by the trades (in time order), and when it completed."""
    need_queue = queue_frac * queue_ahead
    at_px = 0.0
    filled = 0.0
    for tr in trades:
        if order_side == "buy":
            through = tr.px < px - 1e-12
            hits_us = tr.side == "A" and abs(tr.px - px) <= 1e-12
        else:
            through = tr.px > px + 1e-12
            hits_us = tr.side == "B" and abs(tr.px - px) <= 1e-12
        if through:
            return 1.0, tr.t
        if hits_us:
            at_px += tr.sz
            filled = max(0.0, min(1.0, (at_px - need_queue) / qty)) if qty > 0 else 1.0
            if filled >= 1.0:
                return 1.0, tr.t
    return filled, None


def _top_at(tops: list[Top], times: list[int], t: int) -> Top | None:
    i = bisect.bisect_right(times, t) - 1
    return tops[i] if i >= 0 else None


def _window(trades: list[Trade], ttimes: list[int], t0: int, t1: int) -> list[Trade]:
    return trades[bisect.bisect_right(ttimes, t0):bisect.bisect_right(ttimes, t1)]


# ------------------------------------------------------------------ one attempt
def simulate(coin: str, t0: int, mode: str, side: str, md: dict, fees: dict, notional: float,
             timeout_s: float = 600, leg_window_s: float = 120, queue_frac: float = 1.0) -> Attempt | None:
    """md: {"spot": (tops, ttop, trades, ttrade), "perp": (...)}."""
    a = Attempt(coin, t0, mode, side)
    legs = {"spot": "buy" if side == "entry" else "sell", "perp": "sell" if side == "entry" else "buy"}
    tops0 = {}
    for mkt in ("spot", "perp"):
        top = _top_at(md[mkt][0], md[mkt][1], t0)
        if not top or top.bid <= 0 or top.ask <= top.bid:
            return None
        tops0[mkt] = top
    end = t0 + int(timeout_s * 1000)

    def taker_cost(mkt: str, at_t: int) -> float:
        top = _top_at(md[mkt][0], md[mkt][1], at_t) or tops0[mkt]
        mid0 = tops0[mkt].mid
        px = top.ask if legs[mkt] == "buy" else top.bid
        slip = (px - mid0) / mid0 if legs[mkt] == "buy" else (mid0 - px) / mid0
        return (slip + fees[f"{mkt}_taker"]) * 1e4

    if mode == "taker":
        for mkt in ("spot", "perp"):
            leg = getattr(a, mkt)
            leg.filled_taker, leg.cost_bps, leg.done_ms = 1.0, taker_cost(mkt, t0), t0
        return a

    if mode == "maker_spot":
        top, tr, tt = tops0["spot"], md["spot"][2], md["spot"][3]
        px = top.bid if legs["spot"] == "buy" else top.ask
        queue = top.bid_sz if legs["spot"] == "buy" else top.ask_sz
        f, done = maker_fill(legs["spot"], px, notional / px, queue, _window(tr, tt, t0, end), queue_frac)
        mid0 = tops0["spot"].mid
        improve = (px - mid0) / mid0 if legs["spot"] == "buy" else (mid0 - px) / mid0
        a.spot.filled_maker, a.spot.cost_bps = f, f * (improve + fees["spot_maker"]) * 1e4
        hedge_at = done if done is not None else end
        if f < 1:
            tc = taker_cost("spot", end)
            a.spot.filled_taker, a.spot.legging_bps = 1 - f, (1 - f) * (tc - taker_cost("spot", t0))
            a.spot.cost_bps += (1 - f) * tc
        a.spot.done_ms = hedge_at
        tc = taker_cost("perp", hedge_at)
        a.perp.filled_taker, a.perp.cost_bps, a.perp.done_ms = 1.0, tc, hedge_at
        a.perp.legging_bps = tc - taker_cost("perp", t0)     # the perp moved while the spot order rested
        return a

    # maker: rest at the touch
    fills = {}
    for mkt in ("spot", "perp"):
        top, tr, tt = tops0[mkt], md[mkt][2], md[mkt][3]
        px = top.bid if legs[mkt] == "buy" else top.ask
        queue = top.bid_sz if legs[mkt] == "buy" else top.ask_sz
        qty = notional / px
        f, done = maker_fill(legs[mkt], px, qty, queue, _window(tr, tt, t0, end), queue_frac)
        fills[mkt] = (f, done, px)

    for mkt in ("spot", "perp"):
        leg = getattr(a, mkt)
        f, done, px = fills[mkt]
        mid0 = tops0[mkt].mid
        improve = (px - mid0) / mid0 if legs[mkt] == "buy" else (mid0 - px) / mid0   # negative: we earn half spread
        leg.filled_maker, leg.done_ms = f, done
        leg.cost_bps = f * (improve + fees[f"{mkt}_maker"]) * 1e4

    if mode == "maker":
        return a

    # maker_with_fallback: legging window, then timeout
    first_done = [fills[m][1] for m in ("spot", "perp") if fills[m][1] is not None]
    for mkt in ("spot", "perp"):
        leg = getattr(a, mkt)
        rest = 1.0 - leg.filled_maker
        if rest <= 1e-9:
            continue
        other = "perp" if mkt == "spot" else "spot"
        other_done = fills[other][1]
        if other_done is not None and (leg.done_ms is None or leg.done_ms > other_done + leg_window_s * 1000):
            at = min(other_done + int(leg_window_s * 1000), end)      # the other leg is naked: hedge it now
        else:
            at = end
        tc = taker_cost(mkt, at)
        leg.filled_taker = rest
        leg.cost_bps += rest * tc
        leg.legging_bps += rest * (tc - taker_cost(mkt, t0))
        leg.done_ms = at
    del first_done
    return a


# ------------------------------------------------------------------ recorded data
def _read(stream_dir: Path, since_ms: int | None = None):
    from datetime import datetime, timezone
    for path in sorted(stream_dir.glob("*/*.jsonl.gz")):
        if since_ms is not None:
            try:   # files are <date>/<UTC hour>.jsonl.gz: skip hours that end before `since_ms`
                start = datetime.strptime(f"{path.parent.name} {path.stem.split('.')[0]}", "%Y-%m-%d %H").replace(tzinfo=timezone.utc)
                if (start.timestamp() + 3600) * 1000 < since_ms:
                    continue
            except ValueError:
                pass
        try:
            with gzip.open(path, "rt", encoding="utf-8") as f:
                for line in f:
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        break
        except (EOFError, OSError):
            continue


def load_market(raw: Path, coin: str, market: str, since_ms: int | None = None):
    pre = "" if market == "perp" else "spot."
    raw = Path(raw)
    tops: list[Top] = []
    for r in _read(raw / f"l2Book.{pre}{coin}", since_ms):
        lv = (r.get("msg") or {}).get("levels") or [[], []]
        try:
            b, a = lv[0][0], lv[1][0]
            tops.append(Top(int(r["msg"].get("time") or r["recv_ns"] // 1_000_000),
                            float(b["px"]), float(b["sz"]), float(a["px"]), float(a["sz"])))
        except (IndexError, KeyError, TypeError, ValueError):
            continue
    trades: list[Trade] = []
    for r in _read(raw / f"trades.{pre}{coin}", since_ms):
        for t in r.get("msg") or []:
            try:
                trades.append(Trade(int(t["time"]), float(t["px"]), float(t["sz"]), t["side"]))
            except (KeyError, TypeError, ValueError):
                continue
    tops.sort(key=lambda x: x.t)
    trades.sort(key=lambda x: x.t)
    return tops, [x.t for x in tops], trades, [x.t for x in trades]


def backtest(raw: str | Path, coins: list[str], fees: dict, notional: float = 1000, every_s: int = 900,
             timeout_s: float = 600, leg_window_s: float = 120, queue_frac: float = 1.0,
             funding_apr: dict[str, float] | None = None) -> dict:
    raw = Path(raw)
    per_coin = {}
    for coin in coins:
        md = {m: load_market(raw, coin, m) for m in ("spot", "perp")}
        if not all(md[m][0] and md[m][2] for m in md):
            continue
        start = max(md["spot"][1][0], md["perp"][1][0], md["spot"][3][0], md["perp"][3][0])
        stop = min(md["spot"][1][-1], md["perp"][1][-1]) - int(timeout_s * 1000)
        rows = {m: [] for m in MODES}
        t = start
        while t <= stop:
            for mode in MODES:
                e = simulate(coin, t, mode, "entry", md, fees, notional, timeout_s, leg_window_s, queue_frac)
                x = simulate(coin, t, mode, "exit", md, fees, notional, timeout_s, leg_window_s, queue_frac)
                if e and x:
                    rows[mode].append((e, x))
            t += every_s * 1000
        if not rows["taker"]:
            continue
        apr = (funding_apr or {}).get(coin)
        per_coin[coin] = {"hours_of_data": (stop - start) / 3.6e6 + timeout_s / 3600, "attempts": len(rows["taker"]),
                          "modes": {m: summarise(rows[m], apr) for m in MODES}}
    return {"params": {"notional": notional, "every_s": every_s, "timeout_s": timeout_s,
                       "leg_window_s": leg_window_s, "queue_frac": queue_frac}, "coins": per_coin}


def summarise(pairs: list[tuple[Attempt, Attempt]], funding_apr: float | None) -> dict:
    if not pairs:
        return {}
    done = [(e, x) for e, x in pairs if e.complete and x.complete]
    rt = [e.cost_bps + x.cost_bps for e, x in done]
    out = {
        "attempts": len(pairs),
        "completed_share": len(done) / len(pairs),
        "all_maker_share": sum(e.all_maker for e, _ in pairs) / len(pairs),
        "entry_cost_bps": statistics.fmean(e.cost_bps for e, _ in done) if done else None,
        "round_trip_bps": statistics.fmean(rt) if rt else None,
        "legging_bps": statistics.fmean(e.legging_bps + x.legging_bps for e, x in done) if done else None,
        "minutes_to_fill": statistics.fmean(((max(e.spot.done_ms, e.perp.done_ms) - e.t0) / 60000) for e, _ in done)
        if done else None,
    }
    if funding_apr and funding_apr > 0 and out["round_trip_bps"] is not None:
        out["payback_days"] = out["round_trip_bps"] / (funding_apr / 365 * 1e4)
    return out


def summary_table(res: dict) -> str:
    lines = [f"Maker vs taker entries on recorded data (every {res['params']['every_s'] // 60} min, "
             f"timeout {res['params']['timeout_s'] / 60:.0f} min, legging window {res['params']['leg_window_s']:.0f}s, "
             f"${res['params']['notional']:,.0f}/leg)",
             f"{'coin':<6}{'mode':<22}{'tries':>6}{'filled':>8}{'all-maker':>10}{'entry':>8}{'round trip':>11}{'legging':>9}{'min':>6}{'payback':>9}"]
    for coin, c in res["coins"].items():
        for m, s in c["modes"].items():
            if not s:
                continue
            f = lambda v, fmt: "—" if v is None else format(v, fmt)
            lines.append(f"{coin:<6}{m:<22}{s['attempts']:>6}{s['completed_share']:>8.0%}{s['all_maker_share']:>10.0%}"
                         f"{f(s['entry_cost_bps'], '8.1f')}{f(s['round_trip_bps'], '11.1f')}{f(s['legging_bps'], '9.1f')}"
                         f"{f(s['minutes_to_fill'], '6.1f')}{f(s.get('payback_days'), '8.1f')}d")
    lines.append("bps of one leg's notional vs mid at the start, fees included; negative = earned the spread.")
    return "\n".join(lines)
