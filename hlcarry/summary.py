"""Morning summary of yesterday (local time), built from the data by plain rules.

  python -m hlcarry summary [--date 2026-11-26] [--notify]

Saved to data/summaries/YYYY-MM-DD.json, added to the journal, shown as a card on
Overview, and (with --notify, as the 08:00 launchd job does) sent as a one-line
macOS notification.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path


def _money(v: float) -> str:
    return ("+" if v >= 0 else "−") + f"${abs(v):,.2f}"


def build(dash, day: date) -> dict:
    """dash: a ui.Dashboard (it already knows the books, daily rows, journal and health)."""
    tz = dash._tz()
    d0 = datetime.combine(day, datetime.min.time(), tz).timestamp()
    d1 = d0 + 86400
    books, total = [], {"net": 0.0, "funding": 0.0, "fees": 0.0, "price": 0.0}
    for name in dash.book_names():
        rows = dash._daily_book(name)
        r = rows.get(day.isoformat()) or {}
        snap = dash._snap(name)
        cap = float((snap or {}).get("capital_usd") or dash._spec(name).get("capital", dash.default_capital))
        cum = (snap["equity_usd"] - cap) if snap else 0.0
        b = {"name": name, "net": r.get("net", 0.0), "funding": r.get("funding", 0.0), "fees": r.get("fees", 0.0),
             "price": r.get("price", 0.0), "cumulative": cum, "active": bool(r)}
        for k in total:
            total[k] += b[k]
        books.append(b)
    ev = [e for e in dash.events(100_000) if d0 <= e["ts"] < d1]
    counts = {
        "fills": sum(e["event"] == "fill" for e in ev),
        "entries": sum(e["event"] == "entry" for e in ev),
        "exits": sum(e["event"] == "exit" for e in ev),
        "funding_prints": sum(e["event"] == "funding" for e in ev),
        "risk_rejects": sum(e["event"] in ("entry_rejected", "health_fail", "exit_failed") for e in ev),
        "kill_switch": sum(e["event"] == "kill_switch" for e in ev),
    }
    try:
        q = dash.health().window_quality(d0, min(d1, time.time()))
        coverage, gaps = q["coverage"], q["gaps"]
    except Exception:  # noqa: BLE001
        coverage, gaps = None, []
    xv = dash.cache._d.get("xvenue")
    spreads = []
    if xv and xv[1]:
        spreads = [{"coin": r["coin"], "short": r["short_venue"], "long": r["long_venue"], "apr": r["spread_apr_mean"]}
                   for r in xv[1].get("rows", []) if r.get("spread_apr_mean") is not None and not (r.get("thin") or r.get("outlier"))][:3]
    notable = []
    if counts["kill_switch"]:
        notable.append("The kill switch was tripped.")
    for e in ev:
        if e["event"] == "entry":
            notable.append(f"{e.get('book')}: entered {e.get('coin')}.")
        elif e["event"] == "exit":
            notable.append(f"{e.get('book')}: exited {e.get('coin')} ({e.get('why')}).")
    if counts["risk_rejects"]:
        notable.append(f"{counts['risk_rejects']} orders rejected by the risk checks.")
    big = [g for g in gaps if g["minutes"] >= 15]
    if big:
        notable.append(f"{len(big)} data gaps ({sum(g['minutes'] for g in big):.0f} min, mostly {big[0]['cause']}).")
    headline = (f"Yesterday {_money(total['net'])} across {len(books)} books "
                f"(funding {_money(total['funding'])}, fees ${total['fees']:,.2f})"
                + (f", data {coverage:.0%} complete" if coverage is not None else "") + ".")
    return {"date": day.isoformat(), "created": time.time(), "headline": headline, "total": total, "books": books,
            "counts": counts, "coverage": coverage, "gaps": gaps[:10], "spreads": spreads, "notable": notable[:8]}


def save(dash, s: dict) -> Path:
    d = dash.root / "summaries"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{s['date']}.json"
    p.write_text(json.dumps(s, indent=1, default=str))
    try:
        dash.journal().append({"type": "summary", "source": "summary", "summary": s["headline"], "data": {"date": s["date"]}})
    except Exception:  # noqa: BLE001
        pass
    return p


def latest(root: Path) -> dict | None:
    files = sorted((Path(root) / "summaries").glob("*.json"))
    return json.loads(files[-1].read_text()) if files else None


def notify(headline: str) -> None:
    if sys.platform != "darwin":
        return
    subprocess.run(["osascript", "-e", f"display notification {json.dumps(headline)} with title \"Flamingo morning summary\""],
                   capture_output=True, timeout=5)


def run(cfg: dict, day: date | None = None, send: bool = False) -> dict:
    from .ui import Dashboard
    dash = Dashboard(cfg)
    day = day or (datetime.now(dash._tz()).date() - timedelta(days=1))
    s = build(dash, day)
    save(dash, s)
    if send:
        notify(s["headline"])
    return s
