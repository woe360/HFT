"""Performance metrics for a paper book.

All returns are on the book's own capital. Risk-adjusted ratios use hourly equity
returns annualised with sqrt(8760); the risk-free rate is config [metrics]
risk_free_rate (default 0). Under MIN_DAYS of data every ratio is flagged "early":
a few days of a slow carry can make Sharpe look absurdly good or bad, and the rough
confidence band (+/- 1/sqrt(years)) shows how little it means yet.
"""
from __future__ import annotations

import math
import statistics

MIN_DAYS = 7
HOURS_PER_YEAR = 8760


def hourly_closes(series: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Last equity value in each clock hour, in time order."""
    out: dict[int, tuple[float, float]] = {}
    for t, v in series:
        out[int(t // 3600)] = (t, v)
    return [out[k] for k in sorted(out)]


def hourly_returns(series: list[tuple[float, float]], capital: float) -> list[float]:
    """Hour-on-hour returns on capital. When hours are missing (the Mac slept), the change across the
    gap is spread evenly over the hours it covers, so annualising with sqrt(8760) stays consistent
    and the P&L isn't dropped."""
    hc = hourly_closes(series)
    out = []
    for a, b in zip(hc, hc[1:]):
        k = max(1, int(b[0] // 3600) - int(a[0] // 3600))
        out += [(b[1] - a[1]) / capital / k] * k
    return out


def twr(series: list[tuple[float, float]], flows: list[tuple[float, float]], start_value: float) -> float:
    """Time-weighted return: chain the period returns, treating each deposit/withdrawal as moving the
    base at the moment it happens (flow added to the start of the period it falls in)."""
    flows = sorted(flows)
    pts = sorted(series)
    if not pts:
        return 0.0
    growth, prev_v, prev_t, i = 1.0, start_value, None, 0
    for t, v in pts:
        f = 0.0
        while i < len(flows) and flows[i][0] <= t:
            f += flows[i][1]
            i += 1
        base = prev_v + f
        if base > 0:
            growth *= v / base
        prev_v, prev_t = v, t
    return growth - 1


def ratios(rets: list[float], rf_per_period: float = 0.0, periods_per_year: float = HOURS_PER_YEAR) -> dict:
    """Sharpe, Sortino and annualised volatility of a return series."""
    if len(rets) < 2:
        return {"sharpe": None, "sortino": None, "volatility": None}
    ex = [r - rf_per_period for r in rets]
    mu, sd = statistics.fmean(ex), statistics.pstdev(rets)
    dsd = math.sqrt(sum(min(0.0, r) ** 2 for r in ex) / len(ex))
    k = math.sqrt(periods_per_year)
    return {"sharpe": mu / sd * k if sd > 0 else None,
            "sortino": mu / dsd * k if dsd > 0 else None,
            "volatility": sd * k}


def drawdowns(series: list[tuple[float, float]], start_value: float) -> dict:
    """Max drawdown ($, %), its longest duration (hours below a previous peak) and the current drawdown."""
    if not series:
        return {"max_drawdown": 0.0, "max_drawdown_pct": 0.0, "max_drawdown_hours": 0.0,
                "current_drawdown": 0.0, "current_drawdown_pct": 0.0}
    peak, peak_t = start_value, series[0][0]
    mdd = mdd_pct = 0.0
    longest, under_since = 0.0, None
    for t, v in series:
        if v >= peak:
            if under_since is not None:
                longest = max(longest, t - under_since)
                under_since = None
            peak, peak_t = v, t
        else:
            if under_since is None:
                under_since = peak_t
            if v - peak < mdd:
                mdd, mdd_pct = v - peak, (v - peak) / peak
    if under_since is not None:
        longest = max(longest, series[-1][0] - under_since)
    last = series[-1][1]
    return {"max_drawdown": mdd, "max_drawdown_pct": mdd_pct, "max_drawdown_hours": longest / 3600,
            "current_drawdown": min(0.0, last - peak), "current_drawdown_pct": min(0.0, (last - peak) / peak)}


def daily_stats(nets: list[float]) -> dict:
    wins, losses = [n for n in nets if n > 0], [n for n in nets if n < 0]
    return {"days": len(nets),
            "win_rate": len(wins) / len(nets) if nets else None,
            "profit_factor": (sum(wins) / -sum(losses)) if losses else None,
            "avg_win_day": statistics.fmean(wins) if wins else None,
            "avg_loss_day": statistics.fmean(losses) if losses else None,
            "best_day": max(nets) if nets else None, "worst_day": min(nets) if nets else None}


def exposure(open_flags: list[tuple[float, int]]) -> float | None:
    """Share of time with at least one open position."""
    if len(open_flags) < 2:
        return None
    span = open_flags[-1][0] - open_flags[0][0]
    on = sum(b[0] - a[0] for a, b in zip(open_flags, open_flags[1:]) if a[1] > 0)
    return on / span if span > 0 else None


def compute(capital: float, series: list[tuple[float, float]], daily: list[dict], *, now: float,
            started_s: float | None, funding: float = 0.0, fees: float = 0.0, open_flags=(), closed_hold_hours=(),
            traded_notional: float = 0.0, imbalances=(), gross_exposure: float = 0.0, round_trip_fees: float = 0.0,
            risk_free_rate: float = 0.0) -> dict:
    days_running = (now - started_s) / 86400 if started_s else 0.0
    equity = series[-1][1] if series else capital
    ret = (equity - capital) / capital
    years = days_running / 365
    m = {"return": ret, "days_running": days_running, "early": days_running < MIN_DAYS,
         "apr": ret / years if days_running >= 1 else None,
         "cagr": ((1 + ret) ** (1 / years) - 1) if days_running >= 1 and ret > -1 else None}
    m.update(drawdowns(series, capital))
    h_rets = hourly_returns(series, capital)
    m.update(ratios(h_rets, risk_free_rate / HOURS_PER_YEAR))
    m["ratio_hours"] = len(h_rets)
    m["sharpe_band"] = 1 / math.sqrt(len(h_rets) / HOURS_PER_YEAR) if len(h_rets) >= 2 else None
    m["calmar"] = (m["apr"] / abs(m["max_drawdown_pct"])) if m["apr"] is not None and m["max_drawdown_pct"] < 0 else None
    m.update(daily_stats([r["net"] for r in daily]))
    m["exposure"] = exposure(list(open_flags))
    m["avg_hold_hours"] = statistics.fmean(closed_hold_hours) if closed_hold_hours else None
    m["turnover"] = traded_notional / capital
    m["fees_pct_gross"] = fees / funding if funding > 0 else None        # costs as a share of funding income
    m["cost_coverage"] = funding / fees if fees > 0 else None            # funding collected / fees paid
    m["payback_progress"] = funding / round_trip_fees if round_trip_fees > 0 else None
    m["avg_hedge_imbalance"] = statistics.fmean(imbalances) if imbalances else None
    m["gross_exposure"] = gross_exposure
    m["leverage"] = gross_exposure / equity if equity > 0 else None
    return {k: (None if isinstance(v, float) and (math.isnan(v) or math.isinf(v)) else v) for k, v in m.items()}
