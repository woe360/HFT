"""Paper book for the cross-venue funding spread.

Short the perp on the venue paying higher funding, long the perp on the venue paying
lower funding, same quantity. Paper only: prices are each venue's best bid/ask from
its public API, fees are each venue's taker fee (config [venues], unverified), and
funding is booked from each venue's own funding history as it settles.

Same files and events as the carry books (state.json, events.jsonl, equity.jsonl),
so the dashboard, the P&L calendar and the kill switch treat it like any other book.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from .api import InfoClient
from .venues import Binance, Bybit, VenueUnavailable, xscan

log = logging.getLogger("xvenue")


class XVenueBook:
    def __init__(self, cfg: dict, info_client=None, venues: dict | None = None, clock=time.time, xscan_fn=None):
        self.cfg = cfg
        self.pc = cfg.get("paper", {})
        self.name = self.pc.get("book_name", "xvenue-paper")
        self.clock = clock
        self.info = info_client or InfoClient(cfg["network"]["env"])
        vc = cfg.get("venues", {})
        self.venues = venues or {"binance": Binance(weight_per_min=vc.get("binance", {}).get("weight_per_min", 600)),
                                 "bybit": Bybit(weight_per_min=vc.get("bybit", {}).get("weight_per_min", 120))}
        self.xscan_fn = xscan_fn or (lambda: xscan(cfg, self.info, self.venues))
        self.fees = {"hyperliquid": cfg["fees"]["perp_taker"]}
        for v in ("binance", "bybit"):
            self.fees[v] = vc.get(v, {}).get("taker", 0.0005)
        self.dir = Path(self.pc.get("state_dir", "data/paper/books/xvenue-paper"))
        self.dir.mkdir(parents=True, exist_ok=True)
        self.capital = float(self.pc.get("equity_usd", 10_000))
        self.cash = self.capital
        self.positions: dict[str, dict] = {}
        self.marks: dict[str, float] = {}       # "venue|symbol" -> mid
        self.started_s = clock()
        self.day_start_equity = self.capital
        self.day = self._day()
        self.last_scan_s = 0.0
        self.rows: list[dict] = []
        self.equity = self.capital
        self._last_equity_write = 0.0
        self._kill_logged = False
        self._load()

    # ---------------- persistence ----------------
    def _day(self) -> str:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).strftime("%Y-%m-%d")

    def event(self, kind: str, **kw) -> None:
        with open(self.dir / "events.jsonl", "a") as f:
            f.write(json.dumps({"ts": self.clock(), "event": kind, "book": self.name, **kw}, default=str) + "\n")
        log.info("%s %s %s", self.name, kind, kw)

    def _load(self) -> None:
        p = self.dir / "state.json"
        if not p.exists():
            self.event("paper_start", equity_usd=self.capital, fresh=True)
            return
        s = json.loads(p.read_text())
        self.cash, self.positions, self.marks = s["cash"], s.get("xpositions", {}), s.get("marks", {})
        self.started_s, self.day_start_equity, self.day = s.get("started_s", self.started_s), s["day_start_equity_usd"], s["day"]
        self.equity = s.get("equity_usd", self.cash)
        booked = s.get("capital_usd")
        if booked is not None and abs(self.capital - float(booked)) > 1e-9:   # paper deposit / withdrawal
            d = self.capital - float(booked)
            self.cash += d
            self.equity += d
            self.day_start_equity += d
            self.event("capital_change", usd=d, capital_before=float(booked), capital_after=self.capital)
        self.event("paper_start", equity_usd=self.equity, fresh=False, positions=list(self.positions))

    def save(self) -> None:
        s = {"saved_s": self.clock(), "started_s": self.started_s, "book": self.name, "strategy": "xvenue",
             "capital_usd": self.capital, "cash": self.cash, "equity_usd": self.equity, "day": self.day,
             "day_start_equity_usd": self.day_start_equity, "positions": {}, "prices": {}, "carries": [],
             "xpositions": self.positions, "marks": self.marks}
        tmp = self.dir / "state.tmp"
        tmp.write_text(json.dumps(s, indent=2))
        os.replace(tmp, self.dir / "state.json")
        if self.clock() - self._last_equity_write >= float(self.pc.get("equity_every_seconds", 300)):
            self._last_equity_write = self.clock()
            with open(self.dir / "equity.jsonl", "a") as f:
                f.write(json.dumps({"ts": self.clock(), "equity_usd": self.equity, "open": len(self.positions)}) + "\n")

    # ---------------- market data ----------------
    def _quote(self, venue: str, symbol: str) -> dict:
        if venue == "hyperliquid":
            b = self.info.l2_book(symbol)
            bid, ask = float(b["levels"][0][0]["px"]), float(b["levels"][1][0]["px"])
            return {"bid": bid, "ask": ask, "mid": (bid + ask) / 2}
        if venue == "binance":
            t = self.venues["binance"].get("/fapi/v1/ticker/bookTicker", {"symbol": symbol}, weight=2)
            bid, ask = float(t["bidPrice"]), float(t["askPrice"])
        else:
            d = self.venues["bybit"].get("/v5/market/tickers", {"category": "linear", "symbol": symbol})
            t = d["result"]["list"][0]
            bid, ask = float(t["bid1Price"]), float(t["ask1Price"])
        return {"bid": bid, "ask": ask, "mid": (bid + ask) / 2}

    def _funding_prints(self, venue: str, symbol: str, since_ms: int, interval_h: float) -> list[tuple[int, float]]:
        """(settlement time, rate for that whole period) after `since_ms`."""
        if venue == "hyperliquid":
            return [(int(h["time"]), float(h["fundingRate"])) for h in self.info.funding_history(symbol, since_ms + 1)]
        hourly = self.venues[venue].history(symbol, since_ms + 1, interval_h)
        return [(t, r * interval_h) for t, r in hourly if t > since_ms]

    # ---------------- one tick ----------------
    def tick(self) -> None:
        kf = Path(self.cfg["risk"]["kill_switch_file"])
        if kf.exists():
            if self.positions:
                for coin in list(self.positions):
                    self._close(coin, "kill switch")
            if not self._kill_logged:
                self.event("kill_switch", reason=kf.read_text().strip()[:200])
                self._kill_logged = True
            self.save()
            return
        day = self._day()
        if day != self.day:
            self.day, self.day_start_equity = day, self.equity
        self._mark()
        self._book_funding()
        if self.equity - self.day_start_equity <= -float(self.pc.get("max_daily_loss_usd", self.cfg["risk"]["max_daily_loss_usd"])):
            for coin in list(self.positions):
                self._close(coin, "daily loss limit")
        now = self.clock()
        if now - self.last_scan_s >= float(self.pc.get("rescan_minutes", 30)) * 60:
            try:
                self.rows = self.xscan_fn()["rows"]
                self.last_scan_s = now
            except Exception as e:  # noqa: BLE001
                self.event("scan_error", error=repr(e))
        self._exits()
        self._entries()
        self.save()

    def _mark(self) -> None:
        upnl = 0.0
        for coin, p in self.positions.items():
            try:
                s = self._quote(p["short_venue"], p["short_symbol"])
                l = self._quote(p["long_venue"], p["long_symbol"])
            except (VenueUnavailable, Exception) as e:  # noqa: BLE001
                self.event("data_error", error=repr(e), coin=coin)
                s = {"mid": self.marks.get(f"{p['short_venue']}|{p['short_symbol']}", p["entry_short_px"])}
                l = {"mid": self.marks.get(f"{p['long_venue']}|{p['long_symbol']}", p["entry_long_px"])}
            self.marks[f"{p['short_venue']}|{p['short_symbol']}"] = s["mid"]
            self.marks[f"{p['long_venue']}|{p['long_symbol']}"] = l["mid"]
            upnl += p["qty"] * (p["entry_short_px"] - s["mid"]) + p["qty"] * (l["mid"] - p["entry_long_px"])
            p["basis_bps"] = (s["mid"] - l["mid"]) / l["mid"] * 1e4
        self.equity = self.cash + upnl

    def _book_funding(self) -> None:
        for coin, p in self.positions.items():
            for leg, sign in (("short", +1), ("long", -1)):
                venue, sym = p[f"{leg}_venue"], p[f"{leg}_symbol"]
                key = f"{leg}_funding_through_ms"
                try:
                    prints = self._funding_prints(venue, sym, p[key], p[f"{leg}_interval_h"])
                except Exception as e:  # noqa: BLE001
                    self.event("data_error", error=repr(e), coin=coin)
                    continue
                for t, rate in prints:
                    if t <= p[key]:
                        continue
                    mark = self.marks.get(f"{venue}|{sym}", p[f"entry_{leg}_px"])
                    usd = sign * p["qty"] * mark * rate     # positive funding: shorts receive, longs pay
                    self.cash += usd
                    p["funding_usd"] = p.get("funding_usd", 0.0) + usd
                    p[key] = t
                    self.event("funding", coin=coin, venue=venue, leg=leg, rate=rate, usd=usd)
        self._mark()

    def _entries(self) -> None:
        pc = self.pc
        if len(self.positions) >= int(pc.get("max_open", 1)):
            return
        for r in self.rows:
            if r["coin"] in self.positions or r.get("thin") or r.get("outlier"):
                continue
            mean, stab, be = r.get("spread_apr_mean"), r.get("stability"), r.get("breakeven_days")
            if mean is None or mean < float(pc.get("entry_apr", 0.15)) or (stab or 0) < float(pc.get("min_stability", 0.8)) \
                    or be is None or be > float(pc.get("max_breakeven_days", 7)) or abs(r["basis_bps"]) > 50:
                continue
            self._open(r)
            return

    def _open(self, r: dict) -> None:
        notional = float(self.pc.get("notional_usd", 1000))
        lim = float(self.pc.get("max_notional_per_leg_usd", 2000))
        if notional > lim:
            self.event("entry_rejected", coin=r["coin"], reason=f"notional {notional} > per-leg limit {lim}")
            return
        try:
            s = self._quote(r["short_venue"], r["short_symbol"])
            l = self._quote(r["long_venue"], r["long_symbol"])
        except Exception as e:  # noqa: BLE001
            self.event("data_error", error=repr(e), coin=r["coin"])
            return
        qty = notional / l["ask"]
        short_px, long_px = s["bid"], l["ask"]          # taker: sell at the bid, buy at the ask
        fee = qty * short_px * self.fees[r["short_venue"]] + qty * long_px * self.fees[r["long_venue"]]
        self.cash -= fee
        now_ms = int(self.clock() * 1000)
        self.positions[r["coin"]] = {
            "coin": r["coin"], "short_venue": r["short_venue"], "short_symbol": r["short_symbol"],
            "long_venue": r["long_venue"], "long_symbol": r["long_symbol"], "qty": qty,
            "entry_short_px": short_px, "entry_long_px": long_px, "entry_s": self.clock(), "fees_usd": fee,
            "funding_usd": 0.0, "short_funding_through_ms": now_ms, "long_funding_through_ms": now_ms,
            "short_interval_h": r.get("short_interval_h", 8.0), "long_interval_h": r.get("long_interval_h", 8.0),
            "entry_spread_apr": r.get("spread_apr_mean"), "notional": notional}
        for venue, sym, side, px in ((r["short_venue"], r["short_symbol"], "sell", short_px), (r["long_venue"], r["long_symbol"], "buy", long_px)):
            self.event("fill", coin=sym, market=venue, side=side, qty=qty, px=px, fee=qty * px * self.fees[venue])
        self.event("entry", coin=r["coin"], short=f"{r['short_venue']} {r['short_symbol']}", long=f"{r['long_venue']} {r['long_symbol']}",
                   qty=qty, fees_usd=fee, spread_apr_mean=r.get("spread_apr_mean"), breakeven_days=r.get("breakeven_days"))
        self._mark()

    def _exits(self) -> None:
        by = {r["coin"]: r for r in self.rows}
        min_hold = float(self.pc.get("min_hold_hours", 24)) * 3600
        for coin, p in list(self.positions.items()):
            r = by.get(coin)
            if abs(p.get("basis_bps", 0)) > float(self.pc.get("max_basis_bps", 150)):
                self._close(coin, f"price gap between venues {p['basis_bps']:.0f} bps")
                continue
            if self.clock() - p["entry_s"] < min_hold:
                continue
            same_pair = r and r["short_venue"] == p["short_venue"] and r["long_venue"] == p["long_venue"]
            mean = r.get("spread_apr_mean") if same_pair else None
            if mean is None or mean < float(self.pc.get("exit_apr", 0.05)):
                self._close(coin, "spread faded" if same_pair else "the best pair changed")

    def _close(self, coin: str, why: str) -> None:
        p = self.positions[coin]
        try:
            s = self._quote(p["short_venue"], p["short_symbol"])
            l = self._quote(p["long_venue"], p["long_symbol"])
            s_px, l_px = s["ask"], l["bid"]                 # buy back the short at the ask, sell the long at the bid
        except Exception:  # noqa: BLE001 - close at the last marks so the kill switch always works
            s_px = self.marks.get(f"{p['short_venue']}|{p['short_symbol']}", p["entry_short_px"])
            l_px = self.marks.get(f"{p['long_venue']}|{p['long_symbol']}", p["entry_long_px"])
        q = p["qty"]
        fee = q * s_px * self.fees[p["short_venue"]] + q * l_px * self.fees[p["long_venue"]]
        pnl = q * (p["entry_short_px"] - s_px) + q * (l_px - p["entry_long_px"])
        self.cash += pnl - fee
        for venue, sym, side, px in ((p["short_venue"], p["short_symbol"], "buy", s_px), (p["long_venue"], p["long_symbol"], "sell", l_px)):
            self.event("fill", coin=sym, market=venue, side=side, qty=q, px=px, fee=q * px * self.fees[venue])
        self.event("exit", coin=coin, why=why, held_hours=round((self.clock() - p["entry_s"]) / 3600, 2),
                   funding_usd=p.get("funding_usd", 0.0), fees_usd=p["fees_usd"] + fee, price_pnl_usd=pnl)
        del self.positions[coin]
        self._mark()

    def run_once(self) -> None:
        try:
            self.tick()
        except Exception as e:  # noqa: BLE001
            log.exception("xvenue tick failed")
            self.event("tick_error", error=repr(e))
