"""StrategyBook: runs one Strategy as a paper book.

Same files and events as the other books (data/paper/books/<name>/state.json,
events.jsonl, equity.jsonl), so the dashboard, the P&L calendar, the Activity log
and the kill switch treat it like any other book.

Safety:
  * Orders go through PaperExecutor + RiskEngine (per-coin and gross notional,
    leverage, order rate). Nothing here can reach an exchange.
  * The global KILL file cancels resting orders and flattens the book.
  * Book-level limits (daily loss, way-over leverage) stop only this book for the
    rest of the (UTC) day; they don't trip the global switch.
  * A strategy that raises is disabled (its book keeps marking, booking funding
    and enforcing limits); fix the file and it reloads.

Limit orders use a queue-conservative fill model: a resting buy fills only when a
recorded public trade prints *below* its price (a sell: above), up to the traded
size. Being at the touch is not enough. Coins without recorded trades fill only
when the opposite side of the book moves through the order.
"""
from __future__ import annotations

import json
import logging
import os
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from ..paper import PaperExecutor
from ..risk import Book, KillSwitch, Limits, Order, RiskEngine

log = logging.getLogger("strategy")


def _k(market: str, coin: str) -> str:
    return f"{market}|{coin}"


def _uk(s: str) -> tuple[str, str]:
    m, c = s.split("|", 1)
    return m, c


class BookKill(KillSwitch):
    """Reads the global KILL file, but a trip from this book's own limits stays in this book."""

    def __init__(self, path, on_trip):
        super().__init__(path)
        self.on_trip = on_trip

    @property
    def tripped(self) -> bool:
        return self._tripped or self.path.exists()

    def trip(self, reason: str) -> None:
        if not self._tripped:
            self._tripped, self.reason = True, reason
            self.on_trip(reason)


class StrategyBook:
    def __init__(self, cfg: dict, strategy_factory, market, clock=time.time, mono=time.monotonic,
                 source: str | Path | None = None, meta: dict | None = None):
        self.cfg = cfg
        self.pc = cfg.get("paper", {})
        self.name = self.pc.get("book_name", "strategy")
        self.factory = strategy_factory
        self.market = market
        self.clock, self.mono = clock, mono
        self.source = Path(source) if source else None
        self._mtime = self.source.stat().st_mtime if self.source and self.source.exists() else None
        self.meta = meta or {}
        self.dir = Path(self.pc.get("state_dir", f"data/paper/books/{self.name}"))
        self.dir.mkdir(parents=True, exist_ok=True)
        self.capital = float(self.pc.get("equity_usd", 10_000))
        self.fees = cfg["fees"]
        self.kill_file = Path(cfg["risk"]["kill_switch_file"])
        self.book = Book(equity_usd=self.capital, day_start_equity_usd=self.capital, last_data_ts=mono())
        self.ex = PaperExecutor(self.book, self.fees)
        self.halted_day: str | None = None
        self.kill = BookKill(self.kill_file, self._book_trip)
        self.ex.risk = RiskEngine(Limits.from_cfg(cfg), self.book, self.kill, clock=mono)
        self.orders: list[dict] = []
        self.state: dict = {}
        self.stats = {"maker_fills": 0, "taker_fills": 0, "spread_captured_usd": 0.0, "fees_usd": 0.0,
                      "funding_usd": 0.0, "adverse_5s_bps": [], "adverse_30s_bps": []}
        self.labels: dict[str, str] = {}
        self.funding_through: dict[str, int] = {}
        self.trades_seen: dict[str, int] = {}
        self.pending_as: list[dict] = []
        self.started_s = clock()
        self.day = self._day()
        self.disabled: str | None = None
        self.paused = bool(self.meta.get("paused"))
        self._last_timer = 0.0
        self._last_equity_write = 0.0
        self._kill_logged = False
        self._started = False
        self.tick_s = 60.0
        self.strategy = None
        self._load()
        self._make_strategy()

    # ---------------- setup / persistence ----------------
    def _day(self) -> str:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).strftime("%Y-%m-%d")

    def _make_strategy(self) -> None:
        try:
            self.strategy = self.factory()
            self.tick_s = float(getattr(self.strategy, "tick_s", 60) or 60)
        except Exception as e:  # noqa: BLE001
            self.strategy = None
            self._disable("load", e)

    def event(self, kind: str, /, **kw) -> None:
        with open(self.dir / "events.jsonl", "a") as f:
            f.write(json.dumps({"ts": self.clock(), "event": kind, "book": self.name, **kw}, default=str) + "\n")

    def _load(self) -> None:
        p = self.dir / "state.json"
        if not p.exists():
            self.event("paper_start", equity_usd=self.capital, fresh=True)
            return
        s = json.loads(p.read_text())
        self.ex.cash = s["cash"]
        self.book.positions = {_uk(k): v for k, v in s.get("positions", {}).items() if v}
        self.book.prices = {_uk(k): v for k, v in s.get("prices", {}).items()}
        self.started_s, self.day = s.get("started_s", self.started_s), s.get("day", self.day)
        self.book.day_start_equity_usd = s.get("day_start_equity_usd", self.capital)
        self.orders, self.state = s.get("orders", []), s.get("strategy_state", {})
        self.stats.update(s.get("stats", {}))
        self.labels, self.funding_through = s.get("labels", {}), s.get("funding_through", {})
        self.halted_day = s.get("halted_day")
        booked = s.get("capital_usd")
        if booked is not None and abs(self.capital - float(booked)) > 1e-9:   # paper deposit / withdrawal
            d = self.capital - float(booked)
            self.ex.cash += d
            self.book.day_start_equity_usd += d
            self.event("capital_change", usd=d, capital_before=float(booked), capital_after=self.capital)
        if self.stats.get("maker_fills") and self.stats.get("spread_v") != 2:
            self._recompute_spread_captured()
        self.ex.mark()
        self.event("paper_start", equity_usd=self.book.equity_usd, fresh=False,
                   positions=[k for k, v in s.get("positions", {}).items() if v])

    def _recompute_spread_captured(self) -> None:
        """One-off (audit 2026-11-27): spread captured used to be measured against the mid after the fill,
        which mixed in the adverse move. Rebuild it from the fill log: each fill vs the mid when quoted
        (`mid0`), or for older fills without it, the recorded book mid 5 s before the fill."""
        import bisect
        import json as _json
        from .market import _read_gz_lines
        try:
            fills = [_json.loads(l) for l in open(self.dir / "events.jsonl") if '"fill"' in l]
        except OSError:
            return
        fills = [f for f in fills if f.get("event") == "fill" and (f.get("maker_share") or 0) >= 0.999]
        mids: dict[str, tuple[list, list]] = {}
        raw = Path(self.cfg.get("recorder", {}).get("data_dir", "data/raw"))
        total = 0.0
        for f in fills:
            mid = f.get("mid0")
            if mid is None:
                coin = f["coin"]
                if coin not in mids:
                    ts, ms = [], []
                    for path in sorted((raw / f"l2Book.{coin}").glob("*/*.jsonl.gz")):
                        for line in _read_gz_lines(path):
                            try:
                                r = _json.loads(line)
                                lv = r["msg"]["levels"]
                                ts.append(r["recv_ns"] / 1e9)
                                ms.append((float(lv[0][0]["px"]) + float(lv[1][0]["px"])) / 2)
                            except (ValueError, KeyError, IndexError, TypeError):
                                continue
                    mids[coin] = (ts, ms)
                ts, ms = mids[coin]
                i = bisect.bisect_right(ts, f["ts"] - 5) - 1
                mid = ms[i] if i >= 0 else f["px"]
            total += (mid - f["px"]) * f["qty"] if f["side"] == "buy" else (f["px"] - mid) * f["qty"]
        old = self.stats.get("spread_captured_usd")
        self.stats["spread_captured_usd"], self.stats["spread_v"] = total, 2
        self.event("service", what=f"spread captured recomputed with the corrected definition: {old:.2f} -> {total:.2f}"
                   if isinstance(old, (int, float)) else "spread captured recomputed")

    def save(self) -> None:
        eq = self.book.equity_usd
        spos = []
        for (m, c), q in self.book.positions.items():
            if not q:
                continue
            px = self.book.prices.get((m, c), 0.0)
            spos.append({"coin": self.labels.get(c, c), "book_coin": c, "market": m, "qty": q, "mark": px, "notional": q * px})
        report = {}
        if self.strategy:
            try:
                report = self.strategy.report(self._ctx()) or {}
            except Exception:  # noqa: BLE001
                report = {}
        st = dict(self.stats)
        for k in ("adverse_5s_bps", "adverse_30s_bps"):
            v = st.pop(k, [])
            st[k.replace("_bps", "_avg_bps")] = sum(v) / len(v) if v else None
        s = {"saved_s": self.clock(), "started_s": self.started_s, "book": self.name,
             "strategy": "plugin", "plugin": getattr(self.strategy, "name", self.meta.get("plugin")),
             "label": self.meta.get("label") or getattr(self.strategy, "label", ""),
             "aggressive": bool(self.meta.get("aggressive") if self.meta.get("aggressive") is not None
                                else getattr(self.strategy, "aggressive", False)),
             "risk_note": self.meta.get("risk_note") or getattr(self.strategy, "risk_note", ""),
             "capital_usd": self.capital, "cash": self.ex.cash, "equity_usd": eq, "day": self.day,
             "day_start_equity_usd": self.book.day_start_equity_usd,
             "positions": {_k(m, c): q for (m, c), q in self.book.positions.items() if q},
             "prices": {_k(m, c): p for (m, c), p in self.book.prices.items()},
             "carries": [], "xpositions": {}, "spositions": spos, "orders": self.orders,
             "strategy_state": self.state, "stats": {**self.stats}, "stats_view": st, "report": report,
             "labels": self.labels, "funding_through": self.funding_through, "halted_day": self.halted_day,
             "disabled": self.disabled, "paused": self.paused, "source": str(self.source) if self.source else None,
             "liquidated": bool(self.state.get("liquidated"))}
        tmp = self.dir / "state.tmp"
        tmp.write_text(json.dumps(s, indent=1, default=str))
        os.replace(tmp, self.dir / "state.json")
        if self.clock() - self._last_equity_write >= float(self.pc.get("equity_every_seconds", 300)):
            self._last_equity_write = self.clock()
            with open(self.dir / "equity.jsonl", "a") as f:
                f.write(json.dumps({"ts": self.clock(), "equity_usd": eq, "open": len(spos)}) + "\n")

    # ---------------- safety ----------------
    def _book_trip(self, reason: str) -> None:
        self.halted_day = self.day
        self.event("risk_reject", reason=f"book stopped for today: {reason}")
        self.cancel_all()
        self.flatten(f"book limit: {reason}")

    def _disable(self, where: str, e: Exception) -> None:
        msg = f"{type(e).__name__}: {e}"
        self.disabled = f"{where}: {msg}"[:300]
        self.event("error", error=f"strategy disabled in {where}: {msg}"[:400],
                   trace="".join(traceback.format_exception(e))[-1500:])
        log.error("book %s: strategy disabled in %s: %s", self.name, where, msg)
        self.cancel_all()

    def _call(self, hook: str, *args) -> None:
        if self.disabled or not self.strategy:
            return
        try:
            getattr(self.strategy, hook)(self._ctx(), *args)
        except Exception as e:  # noqa: BLE001 - a strategy bug must never stop the paper loop
            self._disable(hook, e)

    def _maybe_reload(self) -> None:
        if not self.source:
            return
        try:
            m = self.source.stat().st_mtime
        except OSError:
            return
        if m != self._mtime:
            self._mtime = m
            was = self.disabled
            self.disabled = None
            self._make_strategy()
            if not self.disabled:
                self._started = False
                self.event("service", what="strategy reloaded", was_disabled=bool(was))

    # ---------------- market plumbing ----------------
    def _ctx(self) -> "BookCtx":
        return BookCtx(self)

    def _quote(self, coin: str) -> dict | None:
        b = self.market.book(coin)
        if b:
            self.book.last_data_ts = self.mono()
        return b

    def _exec_quote(self, coin: str) -> dict | None:
        """Fresh book for a taker fill (see MarketData.exec_book)."""
        fn = getattr(self.market, "exec_book", None)
        b = fn(coin) if fn else self.market.book(coin)
        if b:
            self.book.last_data_ts = self.mono()
        return b

    def _mark(self) -> None:
        prices = {}
        for (m, c), q in self.book.positions.items():
            b = self._quote(c)
            if b:
                prices[(m, c)] = b["mid"]
        self.ex.mark(prices)

    def _book_funding(self) -> None:
        for (m, c), q in list(self.book.positions.items()):
            if m != "perp" or not q:
                continue
            since = self.funding_through.get(c)
            if since is None:
                self.funding_through[c] = int(self.clock() * 1000)
                continue
            for t, rate in self.market.funding_history(c, 4):
                if t <= since:
                    continue
                mark = self.book.prices.get((m, c)) or 0.0
                usd = self.ex.apply_funding(c, rate, mark)
                self.funding_through[c] = since = t
                self.stats["funding_usd"] += usd
                self.event("funding", coin=self.labels.get(c, c), rate=rate, usd=usd)
                self._call("on_funding", c, usd)

    def _record_fill(self, o: Order, px: float, fee: float, maker: bool, tag: str = "", mid0: float | None = None) -> dict:
        self.book.positions = {k: v for k, v in self.book.positions.items() if abs(v) > 1e-12}
        self.stats["fees_usd"] += fee
        self.stats["maker_fills" if maker else "taker_fills"] += 1
        fill = {"ts": self.clock(), "coin": o.coin, "market": o.market, "side": o.side, "qty": o.qty, "px": px, "fee": fee,
                "maker": maker, "tag": tag}
        self.event("fill", coin=o.coin, label=self.labels.get(o.coin, o.coin), market=o.market, side=o.side, qty=o.qty,
                   px=px, fee=fee, maker_share=1.0 if maker else 0.0, tag=tag, **({"mid0": mid0} if mid0 else {}))
        return fill

    def _process_resting(self) -> None:
        if not self.orders:
            return
        now_ms = int(self.clock() * 1000)
        keep = []
        for od in self.orders:
            if od.get("expire_s") and self.clock() >= od["expire_s"]:
                self.event("order_cancel", coin=self.labels.get(od["coin"], od["coin"]), why="expired", tag=od.get("tag", ""))
                continue
            remaining = od["qty"] - od.get("filled", 0.0)
            filled_now = 0.0
            if self.market.has_trades(od["coin"]):
                for t in self.market.trades(od["coin"], od.get("checked_ms", od["placed_ms"])):
                    through = t["px"] < od["px"] if od["side"] == "buy" else t["px"] > od["px"]
                    if through:
                        filled_now += t["sz"]
                    od["checked_ms"] = max(od.get("checked_ms", 0), t["t"])
            else:
                b = self._quote(od["coin"])
                if b and ((od["side"] == "buy" and b["ask"] < od["px"]) or (od["side"] == "sell" and b["bid"] > od["px"])):
                    filled_now = remaining
                od["checked_ms"] = now_ms
            q = min(remaining, filled_now)
            if q > 0:
                o = Order(od["coin"], od["market"], od["side"], q, od["px"])
                fee = q * od["px"] * self.fees[f"{od['market']}_maker"]
                self.ex.book_fill(o, od["px"], fee)
                # spread captured = distance from the mid when the quote was placed. (Measuring against the mid
                # after the fill mixed in the adverse move, which is tracked separately below.)
                mid = od.get("mid0") or od["px"]
                edge = (mid - od["px"]) * q if od["side"] == "buy" else (od["px"] - mid) * q
                self.stats["spread_captured_usd"] += edge
                fill = self._record_fill(o, od["px"], fee, True, od.get("tag", ""), mid0=od.get("mid0"))
                fill["order_id"] = od["id"]
                self.pending_as.append({"t": self.clock(), "side": od["side"], "px": od["px"], "coin": od["coin"], "done": []})
                od["filled"] = od.get("filled", 0.0) + q
                self._call("on_fill", fill)
            if od["qty"] - od.get("filled", 0.0) > 1e-12:
                keep.append(od)
        self.orders = keep

    def _measure_adverse(self) -> None:
        """Mid move 5s and 30s after each maker fill, in bps against us (positive = picked off)."""
        keep = []
        for a in self.pending_as:
            age = self.clock() - a["t"]
            for horizon in (5, 30):
                if horizon not in a["done"] and age >= horizon:
                    b = self._quote(a["coin"])
                    if b:
                        move = (b["mid"] - a["px"]) / a["px"] * 1e4
                        self.stats[f"adverse_{horizon}s_bps"].append(-move if a["side"] == "buy" else move)
                        self.stats[f"adverse_{horizon}s_bps"] = self.stats[f"adverse_{horizon}s_bps"][-500:]
                    a["done"].append(horizon)
            if len(a["done"]) < 2:
                keep.append(a)
        self.pending_as = keep

    def _liquidation_check(self) -> bool:
        """For strategies with margin_model: liquidate like Hyperliquid's cross margin when equity drops
        below maintenance margin (1 / (2 x the coin's max leverage) of notional). Assumed worst case
        (a backstop liquidation): positions close at the touch and the maintenance margin is lost as
        the liquidation fee. Below $10 left, the book is marked liquidated and stops trading."""
        if not getattr(self.strategy, "margin_model", False) and not self.state.get("liquidated"):
            return False
        if self.state.get("liquidated"):
            return True
        from .trend import MAX_LEV
        perps = {c: q for (m, c), q in self.book.positions.items() if m == "perp" and abs(q) > 1e-12}
        if not perps:
            return False
        mm = sum(abs(q) * self.book.prices.get(("perp", c), 0.0) / (2 * MAX_LEV.get(c, 10)) for c, q in perps.items())
        if self.book.equity_usd >= mm:
            return False
        eq_before = self.book.equity_usd
        self.cancel_all()
        self.flatten("liquidated: equity below maintenance margin")
        fee = min(mm, max(0.0, self.book.equity_usd))
        self.ex.cash -= fee
        self.ex.mark()
        self.stats["fees_usd"] += fee
        self.event("fill", coin="liquidation", label="liquidation fee", market="perp", side="sell", qty=0, px=0, fee=fee, tag="liquidation")
        self.event("risk_reject", reason=f"liquidated: equity ${eq_before:,.2f} fell below maintenance margin ${mm:,.2f}; "
                   f"positions closed and ${fee:,.2f} lost as the liquidation fee")
        self.state.pop("pos", None)
        if self.book.equity_usd < 10:
            self.state["liquidated"] = True
        return True

    # ---------------- orders (called through BookCtx) ----------------
    def place_market(self, coin: str, side: str, qty: float, market: str = "perp", tag: str = "") -> dict:
        if side not in ("buy", "sell") or market not in ("perp", "spot"):
            return {"status": "rejected", "reason": "side must be buy/sell and market perp/spot"}
        if market == "spot" and side == "sell" and qty > self.book.positions.get(("spot", coin), 0.0) + 1e-9:
            return {"status": "rejected", "reason": "can't sell spot you don't hold (no spot shorting)"}
        b = self._exec_quote(coin)
        if not b:
            return {"status": "rejected", "reason": "no fresh market data"}
        rec = self.ex.submit(Order(coin, market, side, qty, b["mid"]), b["raw"])
        if rec["status"] != "filled":
            self.event("entry_rejected", coin=self.labels.get(coin, coin), reason=rec["reason"], tag=tag)
            return {"status": "rejected", "reason": rec["reason"]}
        fill = self._record_fill(rec["order"], rec["avg_px"], rec["fee"], False, tag)
        self._call("on_fill", fill)
        return {"status": "filled", **fill}

    def place_limit(self, coin: str, side: str, qty: float, px: float, market: str = "perp", post_only: bool = True,
                    tag: str = "", ttl_s: float | None = None) -> str | None:
        if market == "spot" and side == "sell" and qty > self.book.positions.get(("spot", coin), 0.0) + 1e-9:
            self.event("entry_rejected", coin=self.labels.get(coin, coin), reason="no spot shorting", tag=tag)
            return None
        b = self._quote(coin)
        if not b:
            return None
        crosses = (side == "buy" and px >= b["ask"]) or (side == "sell" and px <= b["bid"])
        if crosses:
            if post_only:
                return None
            r = self.place_market(coin, side, qty, market, tag)
            return "filled" if r["status"] == "filled" else None
        d = self.ex.risk.check_order(Order(coin, market, side, qty, px))
        if not d.ok:
            self.event("entry_rejected", coin=self.labels.get(coin, coin), reason=d.reason, tag=tag)
            return None
        oid = f"{self.name}-{int(self.clock() * 1000)}-{len(self.orders)}"
        self.orders.append({"id": oid, "coin": coin, "market": market, "side": side, "qty": qty, "px": px, "tag": tag, "mid0": b["mid"],
                            "placed_ms": int(self.clock() * 1000), "expire_s": self.clock() + ttl_s if ttl_s else None})
        return oid

    def cancel(self, oid: str) -> bool:
        n = len(self.orders)
        self.orders = [o for o in self.orders if o["id"] != oid]
        return len(self.orders) < n

    def cancel_all(self, coin: str | None = None) -> None:
        self.orders = [o for o in self.orders if coin is not None and o["coin"] != coin]

    def flatten(self, why: str) -> None:
        """Close everything at the touch with taker fees (always allowed, even with the switch tripped)."""
        for (m, c), q in list(self.book.positions.items()):
            if abs(q) < 1e-12:
                continue
            b = self._exec_quote(c)
            px = (b["bid"] if q > 0 else b["ask"]) if b else self.book.prices.get((m, c), 0.0)
            if not px:
                continue
            o = Order(c, m, "sell" if q > 0 else "buy", abs(q), px)
            fee = abs(q) * px * self.fees[f"{m}_taker"]
            self.ex.book_fill(o, px, fee)
            self._record_fill(o, px, fee, False, "flatten")
            self.book.positions[(m, c)] = 0.0
        self.book.positions = {k: v for k, v in self.book.positions.items() if abs(v) > 1e-12}
        self.event("exit", coin="all", why=why)

    # ---------------- one tick ----------------
    def tick(self) -> None:
        if self.kill_file.exists():
            self.cancel_all()
            if any(abs(q) > 1e-12 for q in self.book.positions.values()):
                self.flatten("kill switch")
            if not self._kill_logged:
                self.event("kill_switch", reason=self.kill_file.read_text().strip()[:200])
                self._kill_logged = True
            self.save()
            return
        self._kill_logged = False
        last = getattr(self, "_last_tick_s", None)
        self._last_tick_s = self.clock()
        if last and self.orders and self.tick_s <= 10 and self.clock() - last > max(30.0, 6 * self.tick_s):
            # The loop was busy or asleep: a real quoter would have had its orders pulled by a dead-man
            # switch (Hyperliquid's scheduleCancel), so stale quotes don't get filled in the gap.
            for od in self.orders:
                self.event("order_cancel", coin=self.labels.get(od["coin"], od["coin"]), why="gap: quotes pulled", tag=od.get("tag", ""))
            self.orders = []
        day = self._day()
        if day != self.day:
            self.day, self.book.day_start_equity_usd = day, self.book.equity_usd
            if self.kill._tripped:
                self.kill._tripped = False
        self._maybe_reload()
        self._mark()
        self._book_funding()
        if self.halted_day == self.day:
            self.save()
            return
        if self._liquidation_check():
            self.save()
            return
        h = self.ex.risk.check_health()       # daily loss / way-over leverage -> this book only
        if not h.ok:
            self.save()
            return
        self._process_resting()
        self._measure_adverse()
        if self.paused or self.disabled or not self.strategy:
            self.save()
            return
        if not self._started:
            self._started = True
            self._call("on_start")
        for coin in list(getattr(self.strategy, "coins", []) or []):
            b = self._quote(coin)
            if b:
                self._call("on_book", coin, b)
            if self.market.has_trades(coin):
                since = self.trades_seen.get(coin, int(self.clock() * 1000) - 60_000)
                tr = self.market.trades(coin, since)
                if tr:
                    self.trades_seen[coin] = tr[-1]["t"]
                    self._call("on_trade", coin, tr)
        if self.clock() - self._last_timer >= float(getattr(self.strategy, "timer_s", 60) or 60):
            self._last_timer = self.clock()
            self._call("on_timer")
        self._mark()
        self.save()


class BookCtx:
    """What a strategy gets. See base.Ctx for the documented list."""

    def __init__(self, sb: StrategyBook):
        self._sb = sb
        self.state = sb.state

    # time and data
    def now(self) -> float: return self._sb.clock()
    def book(self, coin: str, market: str = "perp"): return self._sb._quote(coin)
    def fresh_book(self, coin: str):
        """A book straight from the exchange (costs API weight; use for quoting, not for every check)."""
        return self._sb._exec_quote(coin)
    def mid(self, coin: str, market: str = "perp"):
        b = self._sb._quote(coin)
        return b["mid"] if b else None
    def spread_bps(self, coin: str, market: str = "perp"):
        b = self._sb._quote(coin)
        return (b["ask"] - b["bid"]) / b["mid"] * 1e4 if b else None
    def funding_apr(self, coin: str, window: str = "now"): return self._sb.market.funding_apr(coin, window)
    def basis_bps(self, coin: str): return self._sb.market.basis_bps(coin)
    def xvenue_spread(self, coin: str): return self._sb.market.xvenue_spread(coin)
    def candles(self, coin: str, interval: str = "1h", n: int = 48): return self._sb.market.candles(coin, interval, n)
    def price_change(self, coin: str, hours: float): return self._sb.market.price_change(coin, hours)
    def volatility(self, coin: str, hours: float = 24): return self._sb.market.volatility(coin, hours)
    def volume_usd(self, coin: str): return self._sb.market.volume_usd(coin)
    def opportunities(self): return self._sb.market.opportunities()
    def spot_of(self, coin: str):
        s = self._sb.market.spot_of(coin)
        if s:
            self._sb.labels[s] = f"{coin} spot"
        return s
    # portfolio
    def equity(self) -> float: return self._sb.book.equity_usd
    def cash(self) -> float: return self._sb.ex.cash
    def capital(self) -> float: return self._sb.capital
    def position(self, coin: str, market: str = "perp") -> float: return self._sb.book.positions.get((market, coin), 0.0)
    def positions(self) -> dict: return {_k(m, c): q for (m, c), q in self._sb.book.positions.items() if abs(q) > 1e-12}
    def open_orders(self, coin: str | None = None) -> list[dict]:
        return [dict(o) for o in self._sb.orders if coin is None or o["coin"] == coin]
    def max_leverage(self) -> float: return float(self._sb.cfg["risk"]["max_leverage"])
    # orders
    def place_market(self, coin, side, qty, market="perp", tag=""): return self._sb.place_market(coin, side, qty, market, tag)
    def place_limit(self, coin, side, qty, px, market="perp", post_only=True, tag="", ttl_s=None):
        return self._sb.place_limit(coin, side, qty, px, market, post_only, tag, ttl_s)
    def cancel(self, oid): return self._sb.cancel(oid)
    def cancel_all(self, coin=None): return self._sb.cancel_all(coin)
    def flatten(self, why="strategy"): return self._sb.flatten(why)
    # records
    def log(self, msg: str, /, **data) -> None: self._sb.event("strategy_log", msg=str(msg)[:300], **data)
    def event(self, kind: str, /, **data) -> None:
        if kind in ("entry", "exit", "strategy_log", "rotate"):
            self._sb.event(kind, **data)
        else:
            self._sb.event("strategy_log", msg=kind, **data)
    def fee(self, market: str = "perp", maker: bool = False) -> float:
        return float(self._sb.fees[f"{market}_{'maker' if maker else 'taker'}"])
