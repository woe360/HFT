"""No-code strategies: a JSON spec of entry/exit rules, validated and run as a paper book.

Specs live in config/strategies/<name>.json and are written by the dashboard's
strategy builder (or by hand). A rule is [metric][operator][value]; rules are
joined with "all" (AND) or "any" (OR).

    {"name": "spike-short", "type": "carry", "capital": 10000, "coins": ["HYPE", "ETH"],
     "entry": {"join": "all", "rules": [{"metric": "funding_apr_now", "op": ">", "value": 40}]},
     "exit":  {"join": "any", "rules": [{"metric": "funding_apr_8h", "op": "<", "value": 15}],
               "take_profit_pct": null, "stop_loss_pct": 5, "max_hold_hours": 72},
     "sizing": {"mode": "fixed", "usd": 2000, "pct": 20, "leverage": 1}, "max_open": 2,
     "entry_mode": "taker", "limits": {"max_daily_loss_usd": 150, "max_notional_usd": 4000}}

Types: carry (long spot + short perp), long / short (perp), xvenue (cross-venue
funding spread, runs the cross-venue book with these thresholds) and mm (a market
maker on one coin; uses the "mm" block instead of rules).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .base import Strategy

METRICS = {
    "funding_apr_now": {"label": "Funding APR, now", "unit": "%", "backtest": True},
    "funding_apr_8h": {"label": "Funding APR, 8h average", "unit": "%", "backtest": True},
    "funding_apr_24h": {"label": "Funding APR, 24h average", "unit": "%", "backtest": True},
    "funding_apr_72h": {"label": "Funding APR, 72h average", "unit": "%", "backtest": True},
    "basis_bps": {"label": "Basis, perp vs spot", "unit": "bps", "backtest": False},
    "xvenue_spread_apr": {"label": "Cross-venue spread APR", "unit": "%", "backtest": False},
    "price_change_pct": {"label": "Price change over X hours", "unit": "%", "hours": True, "backtest": True},
    "volatility_pct": {"label": "Volatility over X hours (annualised)", "unit": "%", "hours": True, "backtest": True},
    "spread_bps": {"label": "Bid/ask spread", "unit": "bps", "backtest": False},
    "volume_usd": {"label": "24h volume", "unit": "$", "backtest": False},
}
OPS = {">": lambda a, b: a > b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b}
TYPES = {"carry": "Carry (long spot, short perp)", "long": "Directional long (perp)",
         "short": "Directional short (perp)", "xvenue": "Cross-venue funding spread", "mm": "Market making"}
NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,39}")
MAX_LEVERAGE = 5.0


def spec_dir(root: str | Path = ".") -> Path:
    return Path(root) / "config" / "strategies"


def load_specs(root: str | Path = ".") -> list[dict]:
    d = spec_dir(root)
    out = []
    for p in sorted(x for x in d.glob("*.json") if not x.name.startswith("_")) if d.exists() else []:
        try:
            out.append(json.loads(p.read_text()))
        except ValueError:
            continue
    return out


def _num(v, field, errors, lo=None, hi=None, allow_none=False):
    if v is None or v == "":
        if allow_none:
            return None
        errors.append({"field": field, "msg": "required"})
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        errors.append({"field": field, "msg": "must be a number"})
        return None
    if lo is not None and x < lo or hi is not None and x > hi:
        errors.append({"field": field, "msg": f"must be between {lo:g} and {hi:g}"})
        return None
    return x


def _rules(block, field, errors, need: bool) -> dict:
    block = block or {}
    join = block.get("join", "all")
    if join not in ("all", "any"):
        errors.append({"field": f"{field}.join", "msg": "must be all (AND) or any (OR)"})
    rules = []
    for i, r in enumerate(block.get("rules") or []):
        f = f"{field}.rules.{i}"
        m = r.get("metric")
        if m not in METRICS:
            errors.append({"field": f + ".metric", "msg": "pick a metric"})
            continue
        if r.get("op") not in OPS:
            errors.append({"field": f + ".op", "msg": "pick >, ≥, < or ≤"})
            continue
        val = _num(r.get("value"), f + ".value", errors)
        rule = {"metric": m, "op": r["op"], "value": val}
        if METRICS[m].get("hours"):
            rule["hours"] = _num(r.get("hours", 24), f + ".hours", errors, 1, 720)
        rules.append(rule)
    if need and not rules and not any(e["field"].startswith(field) for e in errors):
        errors.append({"field": f"{field}.rules", "msg": "add at least one rule"})
    return {"join": join, "rules": rules}


def validate(spec: dict, coins_available: list[str] | None = None, taken_names: set[str] | None = None) -> tuple[dict, list[dict]]:
    """Return (clean spec, errors). Errors are [{"field": "entry.rules.0.value", "msg": "..."}]."""
    e: list[dict] = []
    s = spec or {}
    name = str(s.get("name", "")).strip()
    if not NAME_RE.fullmatch(name):
        e.append({"field": "name", "msg": "2-40 characters: lowercase letters, digits and dashes, starting with a letter"})
    elif taken_names and name in taken_names:
        e.append({"field": "name", "msg": "a book with this name already exists"})
    typ = s.get("type")
    if typ not in TYPES:
        e.append({"field": "type", "msg": "pick a strategy type"})
    capital = _num(s.get("capital", 10000), "capital", e, 100, 1_000_000)
    coins = [c for c in (s.get("coins") or []) if isinstance(c, str)]
    if not coins:
        e.append({"field": "coins", "msg": "pick at least one coin"})
    elif coins_available and (bad := [c for c in coins if c not in coins_available]):
        e.append({"field": "coins", "msg": f"not tradable here: {', '.join(bad)}"})
    if typ == "mm" and len(coins) != 1:
        e.append({"field": "coins", "msg": "market making runs on exactly one coin"})
    clean = {"name": name, "type": typ, "capital": capital, "coins": coins, "paused": bool(s.get("paused", False)),
             "label": str(s.get("label", ""))[:120], "entry_mode": s.get("entry_mode", "taker")}
    if clean["entry_mode"] not in ("taker", "maker"):
        e.append({"field": "entry_mode", "msg": "taker or maker with fallback"})
    sz = s.get("sizing") or {}
    mode = sz.get("mode", "fixed")
    if mode not in ("fixed", "pct"):
        e.append({"field": "sizing.mode", "msg": "fixed $ or % of equity"})
    lev = _num(sz.get("leverage", 1), "sizing.leverage", e, 1, MAX_LEVERAGE)
    clean["sizing"] = {"mode": mode, "leverage": lev,
                       "usd": _num(sz.get("usd", 1000), "sizing.usd", e, 10, 1_000_000) if mode == "fixed" else sz.get("usd"),
                       "pct": _num(sz.get("pct", 10), "sizing.pct", e, 1, 100) if mode == "pct" else sz.get("pct")}
    clean["max_open"] = int(_num(s.get("max_open", 1), "max_open", e, 1, 10) or 1)
    lim = s.get("limits") or {}
    clean["limits"] = {"max_daily_loss_usd": _num(lim.get("max_daily_loss_usd", 100), "limits.max_daily_loss_usd", e, 1,
                                                  (capital or 10000) * 0.5),
                       "max_notional_usd": _num(lim.get("max_notional_usd", 5000), "limits.max_notional_usd", e, 10, 5_000_000)}
    if typ == "mm":
        mm = s.get("mm") or {}
        clean["mm"] = {"half_spread_bps": _num(mm.get("half_spread_bps", 6), "mm.half_spread_bps", e, 0.5, 200),
                       "size_usd": _num(mm.get("size_usd", 300), "mm.size_usd", e, 10, 100_000),
                       "max_inventory_usd": _num(mm.get("max_inventory_usd", 1500), "mm.max_inventory_usd", e, 10, 1_000_000),
                       "skew": _num(mm.get("skew", 0.5), "mm.skew", e, 0, 1),
                       "requote_bps": _num(mm.get("requote_bps", 3), "mm.requote_bps", e, 0.5, 100)}
        clean["entry"] = {"join": "all", "rules": []}
        clean["exit"] = {"join": "any", "rules": [], "take_profit_pct": None, "stop_loss_pct": None, "max_hold_hours": None}
    else:
        clean["entry"] = _rules(s.get("entry"), "entry", e, need=True)
        ex = s.get("exit") or {}
        exit_rules = _rules(ex, "exit", e, need=False)
        exit_rules["take_profit_pct"] = _num(ex.get("take_profit_pct"), "exit.take_profit_pct", e, 0.05, 1000, allow_none=True)
        exit_rules["stop_loss_pct"] = _num(ex.get("stop_loss_pct"), "exit.stop_loss_pct", e, 0.05, 100, allow_none=True)
        exit_rules["max_hold_hours"] = _num(ex.get("max_hold_hours"), "exit.max_hold_hours", e, 1, 24 * 365, allow_none=True)
        clean["exit"] = exit_rules
        if not exit_rules["rules"] and not any(exit_rules[k] for k in ("take_profit_pct", "stop_loss_pct", "max_hold_hours")):
            e.append({"field": "exit", "msg": "add an exit: a rule, take-profit, stop-loss or max holding time"})
        if typ in ("long", "short") and not exit_rules["stop_loss_pct"]:
            e.append({"field": "exit.stop_loss_pct", "msg": "directional books need a stop-loss"})
        if typ == "xvenue" and not any(r["metric"] == "xvenue_spread_apr" and r["op"] in (">", ">=") for r in clean["entry"]["rules"]):
            e.append({"field": "entry.rules", "msg": "cross-venue needs an entry rule: Cross-venue spread APR > value"})
    return clean, e


def to_book_spec(spec: dict) -> dict:
    """Turn a validated builder spec into a [[paper.books]]-style entry."""
    lev = float(spec["sizing"]["leverage"] or 1)
    cap = float(spec["capital"])
    lim = spec["limits"]
    limits = {"max_daily_loss_usd": lim["max_daily_loss_usd"], "max_notional_per_coin_usd": lim["max_notional_usd"],
              "max_leverage": lev + 0.05, "max_gross_notional_usd": cap * lev * 2}
    base = {"name": spec["name"], "capital": cap, "limits": limits, "label": spec.get("label") or TYPES[spec["type"]],
            "paused": spec.get("paused", False), "builder": True, "type": spec["type"]}
    if spec["type"] == "mm":
        return {**base, "strategy": "plugin:market_maker", "params": {"coin": spec["coins"][0], **spec["mm"]}}
    if spec["type"] == "xvenue":
        ent = next(r for r in spec["entry"]["rules"] if r["metric"] == "xvenue_spread_apr" and r["op"] in (">", ">="))
        ext = next((r for r in spec["exit"]["rules"] if r["metric"] == "xvenue_spread_apr" and r["op"] in ("<", "<=")), None)
        notional = spec["sizing"]["usd"] if spec["sizing"]["mode"] == "fixed" else cap * spec["sizing"]["pct"] / 100 * lev
        return {**base, "strategy": "xvenue", "params": {
            "entry_apr": ent["value"] / 100, "exit_apr": (ext["value"] / 100) if ext else 0.05, "notional_usd": notional,
            "max_open": spec["max_open"], "min_hold_hours": 24, "max_daily_loss_usd": lim["max_daily_loss_usd"],
            "max_notional_per_leg_usd": lim["max_notional_usd"]}}
    return {**base, "strategy": "rules", "params": spec}


# ---------------- evaluation ----------------
def metric_value(ctx, coin: str, rule: dict):
    m = rule["metric"]
    if m.startswith("funding_apr_"):
        v = ctx.funding_apr(coin, m.rsplit("_", 1)[1])
        return v * 100 if v is not None else None
    if m == "basis_bps":
        return ctx.basis_bps(coin)
    if m == "xvenue_spread_apr":
        v = ctx.xvenue_spread(coin)
        return v * 100 if v is not None else None
    if m == "price_change_pct":
        return ctx.price_change(coin, rule.get("hours", 24))
    if m == "volatility_pct":
        return ctx.volatility(coin, rule.get("hours", 24))
    if m == "spread_bps":
        return ctx.spread_bps(coin)
    if m == "volume_usd":
        return ctx.volume_usd(coin)
    raise ValueError(f"unknown metric {m}")


def evaluate(rules: list[dict], join: str, value_of) -> tuple[bool, list[tuple[dict, float | None, bool]]]:
    """value_of(rule) -> number or None. A rule with no data counts as not met."""
    detail = []
    for r in rules:
        v = value_of(r)
        ok = v is not None and OPS[r["op"]](v, r["value"])
        detail.append((r, v, ok))
    if not rules:
        return False, detail
    res = all(d[2] for d in detail) if join == "all" else any(d[2] for d in detail)
    return res, detail


def describe(detail) -> str:
    parts = []
    for r, v, ok in detail:
        unit = METRICS[r["metric"]]["unit"]
        parts.append(f"{METRICS[r['metric']]['label']} {'—' if v is None else format(v, '.2f')}{unit if unit != '$' else ''} "
                     f"{r['op']} {r['value']:g}")
    return "; ".join(parts)


class RuleStrategy(Strategy):
    """Runs a builder spec of type carry / long / short."""
    name = "rules"
    timer_s = 60

    def __init__(self, params: dict | None = None):
        super().__init__(params)
        self.spec = self.params
        self.coins = []
        self.label = self.spec.get("label") or TYPES.get(self.spec.get("type"), "")
        self.tick_s = 15 if self.spec.get("entry_mode") == "maker" else 60
        self.timer_s = 15 if self.spec.get("entry_mode") == "maker" else 60

    def _notional(self, ctx) -> float:
        sz = self.spec["sizing"]
        lev = float(sz.get("leverage") or 1)
        if sz["mode"] == "fixed":
            n = float(sz["usd"])
        else:
            n = ctx.equity() * float(sz["pct"]) / 100 * lev
        if self.spec["type"] == "carry":            # spot needs cash; the perp leg needs margin at `lev`
            n = min(n, ctx.equity() / (1 + 1 / lev) * 0.95)
        return min(n, float(self.spec["limits"]["max_notional_usd"]))

    def on_timer(self, ctx) -> None:
        st = ctx.state
        st.setdefault("open", {})
        st.setdefault("pending", {})
        self._pending(ctx)
        for coin in list(st["open"]):
            self._maybe_exit(ctx, coin)
        for coin in self.spec["coins"]:
            if len(st["open"]) + len(st["pending"]) >= self.spec["max_open"]:
                break
            if coin in st["open"] or coin in st["pending"]:
                continue
            ok, detail = evaluate(self.spec["entry"]["rules"], self.spec["entry"]["join"], lambda r: metric_value(ctx, coin, r))
            if ok:
                self._enter(ctx, coin, describe(detail))

    def on_funding(self, ctx, coin, usd) -> None:
        o = ctx.state.get("open", {}).get(coin)
        if o:
            o["funding"] = o.get("funding", 0.0) + usd

    def _enter(self, ctx, coin: str, why: str) -> None:
        mid = ctx.mid(coin)
        if not mid:
            return
        notional = self._notional(ctx)
        qty = notional / mid
        typ = self.spec["type"]
        if typ == "carry":
            spot = ctx.spot_of(coin)
            if not spot or not ctx.mid(spot):
                ctx.log(f"{coin}: no spot market to hedge with; skipped")
                return
            if self.spec.get("entry_mode") == "maker":
                b = ctx.book(coin)
                oid = ctx.place_limit(coin, "sell", qty, b["ask"], tag="entry", ttl_s=120)
                if oid:
                    ctx.state["pending"][coin] = {"oid": oid, "side": "sell", "qty": qty, "since": ctx.now(), "why": why,
                                                  "start_pos": ctx.position(coin)}
                    return
            r = ctx.place_market(spot, "buy", qty, market="spot", tag="entry")
            if r["status"] != "filled":
                return
            r2 = ctx.place_market(coin, "sell", qty, tag="entry")
            if r2["status"] != "filled":
                ctx.place_market(spot, "sell", qty, market="spot", tag="unwind")
                return
            self._opened(ctx, coin, "carry", qty, r2["px"], r["fee"] + r2["fee"], why, spot=spot, spot_px=r["px"])
        else:
            side = "buy" if typ == "long" else "sell"
            if self.spec.get("entry_mode") == "maker":
                b = ctx.book(coin)
                oid = ctx.place_limit(coin, side, qty, b["bid"] if side == "buy" else b["ask"], tag="entry", ttl_s=120)
                if oid:
                    ctx.state["pending"][coin] = {"oid": oid, "side": side, "qty": qty, "since": ctx.now(), "why": why,
                                                  "start_pos": ctx.position(coin)}
                    return
            r = ctx.place_market(coin, side, qty, tag="entry")
            if r["status"] == "filled":
                self._opened(ctx, coin, typ, qty, r["px"], r["fee"], why)

    def _pending(self, ctx) -> None:
        """Maker entries: once the resting order fills, hedge (carry) and mark open; if it expires, go taker."""
        for coin, p in list(ctx.state["pending"].items()):
            filled = abs(ctx.position(coin) - p["start_pos"])
            live = any(o["id"] == p["oid"] for o in ctx.open_orders(coin))
            if filled >= p["qty"] * 0.999 or not live:
                ctx.cancel(p["oid"])
                rest = p["qty"] - filled
                px = None
                if rest > p["qty"] * 0.001:                 # expired or partly filled: finish with a taker order
                    r = ctx.place_market(coin, p["side"], rest, tag="entry-fallback")
                    if r["status"] != "filled":
                        if filled == 0:
                            del ctx.state["pending"][coin]
                            continue
                    else:
                        px = r["px"]
                book_px = ctx.mid(coin)
                del ctx.state["pending"][coin]
                if self.spec["type"] == "carry":
                    spot = ctx.spot_of(coin)
                    r = ctx.place_market(spot, "buy", abs(ctx.position(coin)), market="spot", tag="hedge") if spot else {"status": "rejected"}
                    if r["status"] != "filled":
                        ctx.place_market(coin, "buy", abs(ctx.position(coin)), tag="unwind")
                        continue
                    self._opened(ctx, coin, "carry", abs(ctx.position(coin)), px or book_px, r["fee"], p["why"], spot=spot, spot_px=r["px"])
                else:
                    self._opened(ctx, coin, self.spec["type"], abs(ctx.position(coin)), px or book_px, 0.0, p["why"])

    def _opened(self, ctx, coin, kind, qty, px, fees, why, spot=None, spot_px=None) -> None:
        ctx.state["open"][coin] = {"kind": kind, "qty": qty, "entry_px": px, "entry_s": ctx.now(), "fees": fees,
                                   "notional": qty * px, "spot": spot, "spot_px": spot_px, "funding": 0.0}
        ctx.event("entry", coin=coin, why=why, kind=kind, notional_usd=qty * px)

    def _pnl(self, ctx, coin: str, o: dict) -> float | None:
        mid = ctx.mid(coin)
        if not mid:
            return None
        if o["kind"] == "carry":
            smid = ctx.mid(o["spot"]) if o.get("spot") else None
            price = (o["qty"] * (smid - o["spot_px"]) if smid else 0.0) + o["qty"] * (o["entry_px"] - mid)
        else:
            price = o["qty"] * (mid - o["entry_px"]) * (1 if o["kind"] == "long" else -1)
        return price + o.get("funding", 0.0) - o.get("fees", 0.0)

    def _maybe_exit(self, ctx, coin: str) -> None:
        o = ctx.state["open"][coin]
        ex = self.spec["exit"]
        pnl = self._pnl(ctx, coin, o)
        why = None
        if pnl is not None and o["notional"]:
            pct = pnl / o["notional"] * 100
            if ex.get("take_profit_pct") and pct >= ex["take_profit_pct"]:
                why = f"take-profit {pct:.2f}%"
            elif ex.get("stop_loss_pct") and pct <= -ex["stop_loss_pct"]:
                why = f"stop-loss {pct:.2f}%"
        if not why and ex.get("max_hold_hours") and ctx.now() - o["entry_s"] >= ex["max_hold_hours"] * 3600:
            why = f"held {ex['max_hold_hours']:g}h"
        if not why and ex.get("rules"):
            ok, detail = evaluate(ex["rules"], ex["join"], lambda r: metric_value(ctx, coin, r))
            if ok:
                why = describe([d for d in detail if d[2]])
        if why:
            self._exit(ctx, coin, why)

    def _exit(self, ctx, coin: str, why: str) -> None:
        o = ctx.state["open"][coin]
        pos = ctx.position(coin)
        if pos:
            r = ctx.place_market(coin, "buy" if pos < 0 else "sell", abs(pos), tag="exit")
            if r["status"] != "filled":
                return
        if o["kind"] == "carry" and o.get("spot"):
            held = ctx.position(o["spot"], "spot")
            if held > 0:
                ctx.place_market(o["spot"], "sell", held, market="spot", tag="exit")
        pnl = self._pnl(ctx, coin, o)
        del ctx.state["open"][coin]
        ctx.event("exit", coin=coin, why=why, held_hours=round((ctx.now() - o["entry_s"]) / 3600, 2), pnl_usd=pnl)

    def report(self, ctx) -> dict:
        return {"open": list((ctx.state.get("open") or {}).keys()), "type": self.spec.get("type")}
