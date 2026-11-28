"""Paper trading loop: scanner -> risk -> paper executor, on live mainnet data.

Every `interval_seconds`:
  1. refresh books for held pairs, mark to market, mark data fresh for the risk layer
  2. book funding actually paid (from fundingHistory) on every open carry
  3. kill switch / daily loss / leverage health check, then hedge check (a broken
     hedge trips the kill switch: fail closed)
  4. every `rescan_minutes`, rerun the scanner
  5. exit carries whose trailing funding fell below `exit_apr` (after `min_hold_hours`)
  6. enter the best new carries whose projected edge over `paper.hold_hours`
     (carry at the lookback-average funding minus taker fees and slippage) clears
     `min_net_edge_bps`, with deep books and stable funding: buy spot first, then short the same qty of perp; if the perp
     leg is rejected the spot leg is sold straight back

All state lives in `<state_dir>/state.json` (rewritten atomically each tick) and
every fill / decision is appended to `<state_dir>/events.jsonl`, so the loop can
be stopped and restarted. It still has no code path that can sign or send a real
order: orders only ever reach PaperExecutor.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .api import InfoClient
from .costs import mid
from .paper import PaperExecutor
from .risk import Book, KillSwitch, Limits, Order, RiskEngine
from .scanner import Opportunity, scan

log = logging.getLogger("paperloop")


@dataclass
class Carry:
    coin: str
    spot_coin: str
    entry_s: float
    funding_through_ms: int   # funding rows at or before this time are already booked
    entry_cost_usd: float     # fees on the entry fills
    funding_usd: float = 0.0
    entry_edge_bps: float = 0.0
    qty: float = 0.0
    entry_spot_px: float = 0.0
    entry_perp_px: float = 0.0
    entry_funding_apr: float = 0.0
    entry_mode: str = "taker"
    fees_saved_usd: float = 0.0   # vs taker fills at the moment the orders were posted


def _key(k: tuple[str, str]) -> str:
    return f"{k[0]}|{k[1]}"


def _unkey(s: str) -> tuple[str, str]:
    a, b = s.split("|", 1)
    return a, b


class PaperLoop:
    def __init__(self, cfg: dict, client=None, clock=time.time, mono=time.monotonic):
        self.cfg = cfg
        self.pc = cfg.get("paper", {})
        self.name = self.pc.get("book_name", "carry-taker")
        self.entry_mode = self.pc.get("entry_mode", "taker")
        self.scan_fn = None          # set by the multi-book runner to share one scan across books
        self.pending: list[dict] = []   # maker entries waiting for fills
        if client is None:
            from .live import RecorderBackedClient
            client = RecorderBackedClient(InfoClient(cfg["network"]["env"]), cfg["recorder"]["data_dir"])
        self.client = client
        self._stop = False
        self._last_tick_s: float | None = None
        self.clock, self.mono = clock, mono
        self.dir = Path(self.pc.get("state_dir", "data/paper"))
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir / "state.json"
        self.events_path = self.dir / "events.jsonl"
        self.equity_path = self.dir / "equity.jsonl"
        self._last_equity_write = 0.0

        self._saved_s: float | None = None
        eq = float(self.pc.get("equity_usd", 10_000))
        self.book = Book(equity_usd=eq, day_start_equity_usd=eq, last_data_ts=mono())
        self.ex = PaperExecutor(self.book, cfg["fees"])
        self._submit = self.ex.submit
        self.ex.submit = self._submit_logged
        self.carries: dict[str, Carry] = {}
        self.day = self._utc_day()
        self.last_scan_s = 0.0
        self.opps: list[Opportunity] = []
        self.started_s = clock()
        self._load()
        # Built after _load so a kill file present at start flattens the restored book.
        self.kill = KillSwitch(cfg["risk"]["kill_switch_file"], self.ex)
        self.risk = RiskEngine(Limits.from_cfg(cfg), self.book, self.kill, clock=mono)
        self.ex.risk = self.risk
        self._kill_logged = False

    def _submit_logged(self, o: Order, l2: dict) -> dict:
        r = self._submit(o, l2)
        if r["status"] == "filled":
            self.event("fill", coin=o.coin, market=o.market, side=o.side, qty=r["qty"], px=r["avg_px"], fee=r["fee"])
        return r

    # ---------------- persistence ----------------
    def _utc_day(self) -> str:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).strftime("%Y-%m-%d")

    def _load(self) -> None:
        if not self.state_path.exists():
            self.event("paper_start", equity_usd=self.book.equity_usd, fresh=True)
            return
        s = json.loads(self.state_path.read_text())
        self.ex.cash = s["cash"]
        self.book.positions = {_unkey(k): v for k, v in s["positions"].items()}
        self.book.prices = {_unkey(k): v for k, v in s["prices"].items()}
        self.book.day_start_equity_usd = s["day_start_equity_usd"]
        self.day = s["day"]
        self.started_s = s.get("started_s", self.started_s)
        self.carries = {c["coin"]: Carry(**c) for c in s["carries"]}
        self.pending = s.get("pending", [])
        self._saved_s = s.get("saved_s")
        self.ex.mark()
        booked, target = s.get("capital_usd"), float(self.pc.get("equity_usd", 10_000))
        if booked is not None and abs(target - float(booked)) > 1e-9:      # paper deposit / withdrawal set in Settings > Capital
            d = target - float(booked)
            self.ex.cash += d
            self.book.day_start_equity_usd += d
            self.ex.mark()
            self.event("capital_change", usd=d, capital_before=float(booked), capital_after=target)
        self.event("paper_start", equity_usd=self.book.equity_usd, fresh=False, carries=list(self.carries))

    def save(self) -> None:
        s = {
            "saved_s": self.clock(),
            "started_s": self.started_s,
            "cash": self.ex.cash,
            "equity_usd": self.book.equity_usd,
            "day": self.day,
            "day_start_equity_usd": self.book.day_start_equity_usd,
            "positions": {_key(k): v for k, v in self.book.positions.items() if v},
            "prices": {_key(k): v for k, v in self.book.prices.items()},
            "carries": [vars(c) for c in self.carries.values()],
            "pending": self.pending,
            "book": self.name, "entry_mode": self.entry_mode,
            "capital_usd": float(self.pc.get("equity_usd", 10_000)),
        }
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, indent=2))
        os.replace(tmp, self.state_path)
        if self.clock() - self._last_equity_write >= float(self.pc.get("equity_every_seconds", 300)):
            self._last_equity_write = self.clock()
            with open(self.equity_path, "a") as f:
                imb = max((self.risk.hedge_imbalance(c.coin, c.spot_coin) for c in self.carries.values()),
                          default=0.0) if hasattr(self, "risk") else 0.0
                f.write(json.dumps({"ts": self.clock(), "equity_usd": self.book.equity_usd,
                                    "open": len(self.carries), "imbalance": imb}) + "\n")

    def round_trip_cost_bps(self, o: Opportunity) -> float:
        """Taker: 4 taker fills + slippage. Maker entry: maker fees in (assumes the spread is
        roughly paid back by legging, per the recorded-data backtest), taker fees + half the slippage out."""
        if self.entry_mode == "taker":
            return o.fee_bps + o.slippage_bps
        f = self.cfg["fees"]
        return (f["spot_maker"] + f["perp_maker"]) * 1e4 + o.fee_bps / 2 + o.slippage_bps / 2

    def projected_edge_bps(self, o: Opportunity) -> float:
        """Net edge if held for paper.hold_hours at the lookback-average funding, after this book's costs."""
        hold = float(self.pc.get("hold_hours", self.cfg["scanner"]["hold_hours"]))
        carry = o.funding_mean_apr / 8760 * hold * 1e4
        return carry - self.round_trip_cost_bps(o)

    def event(self, kind: str, **kw) -> None:
        rec = {"ts": self.clock(), "event": kind, "book": self.name, **kw}
        with open(self.events_path, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        log.info("%s %s", kind, kw)

    # ---------------- one tick ----------------
    def tick(self) -> None:
        now0 = self.clock()
        gap_ref = self._last_tick_s if self._last_tick_s is not None else self._saved_s
        interval = float(self.pc.get("interval_seconds", 60))
        if gap_ref and now0 - gap_ref > max(3 * interval, 180):
            # Mac slept, process was stopped, or the network was down. Funding below
            # catches up from fundingHistory (only prints after each carry's last booked one).
            self.event("resumed", gap_minutes=round((now0 - gap_ref) / 60, 1))
        self._last_tick_s = now0
        if self.kill.tripped:
            if not self._kill_logged:
                self.event("kill_switch", reason=self.kill.reason, positions=self._open_positions())
                self._kill_logged = True
            self.save()
            return

        now = self.clock()
        day = self._utc_day()
        if day != self.day:
            self.day, self.book.day_start_equity_usd = day, self.book.equity_usd
            self.event("day_roll", equity_usd=self.book.equity_usd)

        books = self._refresh_books()
        if books is None:
            self.save()
            return  # no fresh data: the risk layer will reject orders as stale anyway
        self._book_funding()

        h = self.risk.check_health()
        if not h.ok:
            if self.kill.tripped:
                self._kill_logged = True
                self.event("kill_switch", reason=self.kill.reason)
            else:
                self.event("health_fail", reason=h.reason)
            self.save()
            return
        hd = self.risk.check_hedges([(c.coin, c.spot_coin) for c in self.carries.values()])
        if not hd.ok:
            self.kill.trip(hd.reason)
            self.event("kill_switch", reason=hd.reason)
            self._kill_logged = True
            self.save()
            return

        if now - self.last_scan_s >= float(self.pc.get("rescan_minutes", 60)) * 60:
            try:
                self.opps = self.scan_fn() if self.scan_fn else scan(self.cfg, client=self.client)
                self.last_scan_s = now
                self.event("scan", top=[(o.coin, round(o.net_edge_bps, 1)) for o in self.opps[:5]])
            except Exception as e:  # noqa: BLE001
                self.event("scan_error", error=repr(e))

        self._process_pending()
        self._exits(books)
        self._entries()
        self.save()

    def _open_positions(self) -> dict:
        return {_key(k): v for k, v in self.book.positions.items() if v}

    def _refresh_books(self) -> dict | None:
        books = {}
        try:
            for c in self.carries.values():
                books[c.coin] = self.client.l2_book(c.coin)
                books[c.spot_coin] = self.client.l2_book(c.spot_coin)
        except Exception as e:  # noqa: BLE001
            self.event("data_error", error=repr(e))
            return None
        prices = {}
        for c in self.carries.values():
            prices[("perp", c.coin)] = mid(books[c.coin])
            prices[("spot", c.spot_coin)] = mid(books[c.spot_coin])
        self.ex.mark(prices)
        self.book.last_data_ts = self.mono()
        return books

    def _book_funding(self) -> None:
        for c in self.carries.values():
            try:
                rows = self.client.funding_history(c.coin, c.funding_through_ms + 1)
            except Exception as e:  # noqa: BLE001
                self.event("data_error", error=repr(e))
                continue
            for r in rows:
                t = int(r["time"])
                if t <= c.funding_through_ms:
                    continue
                px = self.book.prices.get(("perp", c.coin), 0.0)
                paid = self.ex.apply_funding(c.coin, float(r["fundingRate"]), px)
                c.funding_usd += paid
                c.funding_through_ms = t
                self.event("funding", coin=c.coin, rate=float(r["fundingRate"]), usd=paid)

    # ---------------- decisions ----------------
    def _exits(self, books: dict) -> None:
        exit_apr = float(self.pc.get("exit_apr", 0.02))
        min_hold_s = float(self.pc.get("min_hold_hours", 24)) * 3600
        by_coin = {o.coin: o for o in self.opps}
        for c in list(self.carries.values()):
            if self.clock() - c.entry_s < min_hold_s:
                continue
            o = by_coin.get(c.coin)
            mean_apr = o.funding_mean_apr if o else 0.0  # scanner drops coins with mean <= 0
            if mean_apr < exit_apr:
                self._close(c, books, f"trailing funding {mean_apr:.1%} APR < {exit_apr:.0%}")

    def _entries(self) -> None:
        pc, sc = self.pc, self.cfg["scanner"]
        max_open = int(pc.get("max_open_carries", 2))
        min_pos_share = float(pc.get("min_funding_pos_share", 0.7))
        max_cost = float(pc.get("max_round_trip_cost_bps", 60))
        for o in self.opps:
            if len(self.carries) + len(self.pending) >= max_open:     # resting maker entries count too
                return
            if o.fee_bps + o.slippage_bps > max_cost:
                continue   # thin market: getting out would cost more than the carry pays
            if o.coin in self.carries or any(p["coin"] == o.coin for p in self.pending):
                continue
            if self.projected_edge_bps(o) < sc["min_net_edge_bps"] or not o.books_deep_enough \
                    or o.funding_pos_share < min_pos_share:
                continue
            self._open(o)

    def _open(self, o: Opportunity) -> None:
        notional = float(self.pc.get("notional_usd", self.cfg["scanner"]["notional_usd"]))
        try:
            rest = getattr(self.client, "client", self.client)      # fresh books for fills, not the recorder's files
            pb, sb = rest.l2_book(o.coin), rest.l2_book(o.spot_coin)
        except Exception as e:  # noqa: BLE001
            self.event("data_error", error=repr(e))
            return
        self.book.last_data_ts = self.mono()
        if self.entry_mode != "taker":
            return self._post_maker(o, pb, sb, notional)
        fills_before = len(self.ex.fills)
        spot = self.ex.submit(Order(o.spot_coin, "spot", "buy", notional / mid(sb), mid(sb), hedge_of=o.coin), sb)
        if spot["status"] != "filled":
            self.event("entry_rejected", coin=o.coin, leg="spot", reason=spot["reason"])
            return
        perp = self.ex.submit(Order(o.coin, "perp", "sell", spot["qty"], mid(pb)), pb)
        if perp["status"] != "filled":
            undo = self.ex.submit(Order(o.spot_coin, "spot", "sell", spot["qty"], mid(sb)), sb)
            self.event("entry_rejected", coin=o.coin, leg="perp", reason=perp["reason"],
                       spot_unwound=undo["status"])
            return
        fees = sum(f["fee"] for f in self.ex.fills[fills_before:])
        edge = self.projected_edge_bps(o)
        self.carries[o.coin] = Carry(o.coin, o.spot_coin, self.clock(), int(self.clock() * 1000),
                                     fees, entry_edge_bps=edge, qty=spot["qty"], entry_spot_px=spot["avg_px"],
                                     entry_perp_px=perp["avg_px"], entry_funding_apr=o.funding_mean_apr)
        self.event("entry", coin=o.coin, spot_coin=o.spot_coin, spot_px=spot["avg_px"], perp_px=perp["avg_px"],
                   qty=spot["qty"], fees_usd=fees, projected_edge_bps=edge,
                   funding_mean_apr=o.funding_mean_apr)

    # ---------------- maker entries ----------------
    def _post_maker(self, o: Opportunity, pb: dict, sb: dict, notional: float) -> None:
        """Rest both legs at the touch. Fills are decided from the recorder's trades on later ticks."""
        qty = notional / mid(sb)
        for order in (Order(o.spot_coin, "spot", "buy", qty, mid(sb), hedge_of=o.coin), Order(o.coin, "perp", "sell", qty, mid(pb))):
            d = self.risk.check_order(order)
            if not d.ok:
                self.event("entry_rejected", coin=o.coin, leg=order.market, reason=d.reason, entry_mode=self.entry_mode)
                return
        self.pending.append({"coin": o.coin, "spot_coin": o.spot_coin, "t0_ms": int(self.clock() * 1000), "qty": qty,
                             "spot_mid0": mid(sb), "perp_mid0": mid(pb),
                             "notional": notional, "edge_bps": self.projected_edge_bps(o), "funding_apr": o.funding_mean_apr})
        self.event("maker_posted", coin=o.coin, qty=qty, entry_mode=self.entry_mode,
                   spot_bid=float(sb["levels"][0][0]["px"]), perp_ask=float(pb["levels"][1][0]["px"]))

    def _process_pending(self) -> None:
        if not self.pending:
            return
        from .maker import load_market, simulate
        mp = self.cfg.get("paper", {})
        timeout_s, leg_s = float(mp.get("maker_timeout_s", 600)), float(mp.get("maker_leg_window_s", 120))
        raw = Path(self.cfg["recorder"]["data_dir"])
        now_ms = int(self.clock() * 1000)
        mode = "maker_with_fallback" if self.entry_mode == "maker_with_fallback" else self.entry_mode
        max_cost = float(self.pc.get("max_round_trip_cost_bps", 60))
        costs = {o.coin: o.fee_bps + o.slippage_bps for o in self.opps}
        for p in list(self.pending):
            if costs.get(p["coin"], 0) > max_cost:
                self.pending.remove(p)
                self.event("maker_cancelled", coin=p["coin"], why=f"market too thin (round trip {costs[p['coin']]:.0f} bps > {max_cost:.0f})")
                continue
            md = {m: load_market(raw, p["coin"], m, since_ms=p["t0_ms"] - 120_000) for m in ("spot", "perp")}
            if not all(md[m][0] for m in md):
                if now_ms - p["t0_ms"] > (timeout_s + 600) * 1000:
                    self.pending.remove(p)
                    self.event("maker_cancelled", coin=p["coin"], why="no recorded data for the order window")
                continue
            a = simulate(p["coin"], p["t0_ms"], mode, "entry", md, self.cfg["fees"], p["notional"], timeout_s, leg_s)
            if a is None:
                continue
            done = [a.spot.done_ms, a.perp.done_ms]
            if not a.complete or any(d is None or d > now_ms for d in done):
                if mode == "maker" and now_ms > p["t0_ms"] + timeout_s * 1000:
                    self.pending.remove(p)
                    self.event("maker_cancelled", coin=p["coin"], why="not filled before the timeout")
                continue
            ref = simulate(p["coin"], p["t0_ms"], "taker", "entry", md, self.cfg["fees"], p["notional"])
            self._book_maker(p, a, ref)
            self.pending.remove(p)

    def _book_maker(self, p: dict, a, ref) -> None:
        f = self.cfg["fees"]
        fills, fees = {}, 0.0
        for mkt, coin, side in (("spot", p["spot_coin"], "buy"), ("perp", p["coin"], "sell")):
            leg = getattr(a, mkt)
            fee_bps = (leg.filled_maker * f[f"{mkt}_maker"] + leg.filled_taker * f[f"{mkt}_taker"]) * 1e4
            price_bps = leg.cost_bps - fee_bps          # vs the mid when posted: negative = earned the spread
            mid0 = p[f"{mkt}_mid0"]
            px = mid0 * (1 + price_bps / 1e4) if side == "buy" else mid0 * (1 - price_bps / 1e4)
            fee = p["notional"] * fee_bps / 1e4
            fees += fee
            r = self.ex.book_fill(Order(coin, mkt, side, p["qty"], px), px, fee)
            fills[mkt] = r
            self.event("fill", coin=coin, market=mkt, side=side, qty=p["qty"], px=px, fee=fee,
                       maker_share=leg.filled_maker, entry_mode=self.entry_mode)
        saved = p["notional"] * (ref.cost_bps - a.cost_bps) / 1e4 if ref else 0.0
        self.carries[p["coin"]] = Carry(p["coin"], p["spot_coin"], self.clock(), int(self.clock() * 1000), fees,
                                        entry_edge_bps=p["edge_bps"], qty=p["qty"], entry_spot_px=fills["spot"]["avg_px"],
                                        entry_perp_px=fills["perp"]["avg_px"], entry_funding_apr=p["funding_apr"],
                                        entry_mode=self.entry_mode, fees_saved_usd=saved)
        self.event("entry", coin=p["coin"], spot_coin=p["spot_coin"], spot_px=fills["spot"]["avg_px"],
                   perp_px=fills["perp"]["avg_px"], qty=p["qty"], fees_usd=fees, projected_edge_bps=p["edge_bps"],
                   funding_mean_apr=p["funding_apr"], entry_mode=self.entry_mode, fees_saved_usd=saved,
                   maker_share=(a.spot.filled_maker + a.perp.filled_maker) / 2, legging_bps=a.legging_bps,
                   minutes_to_fill=(max(a.spot.done_ms, a.perp.done_ms) - p["t0_ms"]) / 60000)

    def _close(self, c: Carry, books: dict, why: str) -> None:
        rest = getattr(self.client, "client", self.client)
        try:                                       # fresh books for the exit fills; fall back to the tick's books
            books = {**books, c.spot_coin: rest.l2_book(c.spot_coin), c.coin: rest.l2_book(c.coin)}
        except Exception:  # noqa: BLE001
            pass
        fills_before = len(self.ex.fills)
        sq = self.book.positions.get(("spot", c.spot_coin), 0.0)
        pq = self.book.positions.get(("perp", c.coin), 0.0)
        legs = []
        if sq > 0:
            legs.append(self.ex.submit(Order(c.spot_coin, "spot", "sell", sq, mid(books[c.spot_coin])),
                                       books[c.spot_coin]))
        if pq < 0:
            legs.append(self.ex.submit(Order(c.coin, "perp", "buy", -pq, mid(books[c.coin])), books[c.coin]))
        if any(r["status"] != "filled" for r in legs):
            # Leave the carry in place; the hedge check trips the kill switch if a leg is now naked.
            self.event("exit_failed", coin=c.coin, why=why, legs=[r.get("reason") for r in legs])
            return
        fees = sum(f["fee"] for f in self.ex.fills[fills_before:])
        px = {f["order"].market: f["avg_px"] for f in self.ex.fills[fills_before:]}
        for k in (("spot", c.spot_coin), ("perp", c.coin)):
            if abs(self.book.positions.get(k, 0.0)) < 1e-12:
                self.book.positions.pop(k, None)
        del self.carries[c.coin]
        self.event("exit", coin=c.coin, why=why, held_hours=round((self.clock() - c.entry_s) / 3600, 2),
                   funding_usd=c.funding_usd, fees_usd=c.entry_cost_usd + fees,
                   spot_px=px.get("spot"), perp_px=px.get("perp"))

    # ---------------- run ----------------
    def stop(self, *_):
        """SIGTERM/SIGINT: finish the current tick, save, exit. Never stops between two legs."""
        self._stop = True

    def run(self, interval_s: float | None = None, once: bool = False) -> None:
        import signal
        interval_s = interval_s or float(self.pc.get("interval_seconds", 60))
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, self.stop)
            except ValueError:
                pass  # not the main thread (tests)
        try:
            self._loop(interval_s, once)
        finally:
            self.save()
            self.event("paper_stop", equity_usd=self.book.equity_usd, carries=list(self.carries))

    def _loop(self, interval_s: float, once: bool) -> None:
        while not self._stop:
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - log, keep the loop alive, risk layer stays fail-closed
                log.exception("tick failed")
                self.event("tick_error", error=repr(e))
            if once:
                return
            end = time.monotonic() + interval_s
            while not self._stop and time.monotonic() < end:
                time.sleep(min(1.0, end - time.monotonic()))



def load_snapshot(cfg: dict) -> dict | None:
    """Read the paper state from disk without touching it (for status + UI)."""
    path = Path(cfg.get("paper", {}).get("state_dir", "data/paper")) / "state.json"
    if not path.exists():
        return None
    return json.loads(path.read_text())


def summary(cfg: dict, now: float | None = None) -> str:
    s = load_snapshot(cfg)
    kf = Path(cfg["risk"]["kill_switch_file"])
    lines = [f"kill switch: {'TRIPPED (' + kf.read_text().strip() + ')' if kf.exists() else 'armed'}"]
    if not s:
        return "\n".join(lines + ["no paper state yet: run `python -m hlcarry paper`"])
    now = now or time.time()
    start = float(cfg.get("paper", {}).get("equity_usd", 10_000))
    days = max((now - s["started_s"]) / 86400, 1e-9)
    pnl = s["equity_usd"] - start
    lines += [
        f"equity ${s['equity_usd']:,.2f}  pnl ${pnl:+,.2f} ({pnl / start:+.2%}) over {days:.1f} days"
        f"  today ${s['equity_usd'] - s['day_start_equity_usd']:+,.2f}",
        f"last update {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(s['saved_s']))}",
        f"open carries: {len(s['carries'])}",
    ]
    for c in s["carries"]:
        held = (now - c["entry_s"]) / 3600
        lines.append(f"  {c['coin']:<6} vs {c['spot_coin']:<10} held {held:6.1f}h  qty {c['qty']:.6g}"
                     f"  funding ${c['funding_usd']:+.2f}  entry fees ${c['entry_cost_usd']:.2f}"
                     f"  projected edge {c['entry_edge_bps']:.1f} bps")
    return "\n".join(lines)
