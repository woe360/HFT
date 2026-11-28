"""Daily P&L for the calendar.

For each local calendar day (config [account] timezone, default Europe/Vilnius):

  net      = end-of-day paper equity - previous end-of-day equity
             (the first day is measured from the starting equity)
  funding  = sum of funding prints booked that day
  fees     = sum of fill fees that day (shown as a cost)
  price    = net - funding + fees     (basis / price drift between the legs, so the parts add up)

Rows are merged into data/paper/daily.json, so history survives even if the
equity samples are ever trimmed.
"""
from __future__ import annotations

import calendar as cal
import json
import os
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def local_day(ts: float, tz: ZoneInfo) -> date:
    return datetime.fromtimestamp(ts, tz).date()


def compute_daily(equity_rows: list[dict], events: list[dict], start_equity: float, tz: ZoneInfo,
                  latest: tuple[float, float] | None = None) -> dict[str, dict]:
    """{iso date: row} for every day with an equity sample. `latest` = (ts, equity) of the newest state."""
    close: dict[date, float] = {}
    for r in sorted(equity_rows, key=lambda r: r["ts"]):
        close[local_day(r["ts"], tz)] = float(r["equity_usd"])
    if latest:
        d = local_day(latest[0], tz)
        if d >= max(close, default=d):
            close[d] = float(latest[1])

    funding: dict[date, float] = {}
    fees: dict[date, float] = {}
    flows: dict[date, float] = {}
    trades: dict[date, int] = {}
    fill_ts = sorted(e["ts"] for e in events if e.get("event") == "fill")
    import bisect

    def has_fill_near(t: float) -> bool:
        i = bisect.bisect_left(fill_ts, t - 5)
        return i < len(fill_ts) and fill_ts[i] <= t + 5

    for e in events:
        k, d = e.get("event"), local_day(e["ts"], tz)
        if k == "funding":
            funding[d] = funding.get(d, 0.0) + float(e["usd"])
        elif k == "capital_change":                     # paper deposit / withdrawal: moves equity, isn't P&L
            flows[d] = flows.get(d, 0.0) + float(e["usd"])
        elif k == "fill":
            fees[d] = fees.get(d, 0.0) + float(e["fee"])
        elif k in ("entry", "exit"):
            trades[d] = trades.get(d, 0) + 1
            if k == "entry" and not has_fill_near(e["ts"]):   # older loop versions logged only the entry summary
                fees[d] = fees.get(d, 0.0) + float(e.get("fees_usd", 0.0))

    out, prev = {}, start_equity
    for d in sorted(close):
        net = close[d] - prev - flows.get(d, 0.0)
        f, c = funding.get(d, 0.0), fees.get(d, 0.0)
        out[d.isoformat()] = {"date": d.isoformat(), "equity": close[d], "net": net, "funding": f, "fees": c,
                              "price": net - f + c, "trades": trades.get(d, 0), "flow": flows.get(d, 0.0)}
        prev = close[d]
    return out


def merge_saved(path: Path, fresh: dict[str, dict]) -> dict[str, dict]:
    saved = {}
    if path.exists():
        try:
            saved = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            saved = {}
    merged = {**saved, **fresh}   # recomputed days win; days we can no longer recompute are kept
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(merged, indent=1, sort_keys=True))
        os.replace(tmp, path)
    except OSError:
        pass
    return merged


def month_view(rows: dict[str, dict], year: int, month: int, today: date, started: date | None) -> dict:
    ndays = cal.monthrange(year, month)[1]
    days = []
    for n in range(1, ndays + 1):
        d = date(year, month, n)
        r = rows.get(d.isoformat())
        days.append({"date": d.isoformat(), "day": n, "weekday": d.weekday(), "today": d == today,
                     "future": d > today, "before_start": bool(started and d < started),
                     **({k: r[k] for k in ("net", "funding", "fees", "price", "equity", "trades")} if r else {})})
    have = [x for x in days if "net" in x]
    # Monday-first weeks with a total per week
    weeks, week = [], [None] * days[0]["weekday"]
    for x in days:
        week.append(x)
        if len(week) == 7:
            weeks.append(week)
            week = []
    if week:
        weeks.append(week + [None] * (7 - len(week)))
    week_totals = [sum(x["net"] for x in w if x and "net" in x) if any(x and "net" in x for x in w) else None
                   for w in weeks]
    tot = lambda k: sum(x[k] for x in have)
    first = min((date.fromisoformat(k) for k in rows), default=started or today)
    return {
        "month": f"{year:04d}-{month:02d}", "label": date(year, month, 1).strftime("%B %Y"),
        "weeks": weeks, "week_totals": week_totals,
        "totals": {"net": tot("net"), "funding": tot("funding"), "fees": tot("fees"), "price": tot("price"),
                   "days_up": sum(x["net"] > 0 for x in have), "days_down": sum(x["net"] < 0 for x in have),
                   "days": len(have),
                   "best": max(have, key=lambda x: x["net"], default=None),
                   "worst": min(have, key=lambda x: x["net"], default=None)},
        "max_abs": max((abs(x["net"]) for x in have), default=0.0),
        "first_month": f"{first.year:04d}-{first.month:02d}",
        "current_month": f"{today.year:04d}-{today.month:02d}",
        "has_prev": (year, month) > (first.year, first.month),
        "has_next": (year, month) < (today.year, today.month),
    }
