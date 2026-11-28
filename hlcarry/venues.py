"""Cross-venue funding scanner (read-only, public endpoints, no keys).

Same coin, two perpetual futures on two exchanges: short the one paying higher
funding, long the one paying lower funding. Price moves cancel (both are perps on
the same asset); the difference in funding is the income.

Venues: Hyperliquid (hourly funding), Binance USD-M futures and Bybit linear
(usually every 8h, some every 4h/2h/1h). Every rate is normalised to per hour.

Endpoints (public):
  Binance  /fapi/v1/premiumIndex (all), /fapi/v1/fundingInfo (intervals), /fapi/v1/ticker/bookTicker (all),
           /fapi/v1/ticker/24hr (all), /fapi/v1/fundingRate?symbol= (history)
  Bybit    /v5/market/tickers?category=linear (all), /v5/market/funding/history?category=linear&symbol=
A venue that refuses us (HTTP 451/403, e.g. a geo-block) is marked unavailable and skipped.
"""
from __future__ import annotations

import logging
import statistics
import time
from dataclasses import asdict, dataclass

import requests

from .api import RateLimiter

log = logging.getLogger("venues")


class VenueUnavailable(Exception):
    pass


class PublicVenue:
    name = "venue"
    base = ""

    def __init__(self, session=None, weight_per_min: float = 300, timeout: float = 15, sleep=time.sleep):
        self.s = session or requests.Session()
        self.limiter = RateLimiter(weight_per_min, sleep=sleep)
        self.timeout = timeout
        self.sleep = sleep
        self.status = "ok"

    def get(self, path: str, params: dict | None = None, weight: int = 1):
        last = None
        for attempt in range(4):
            self.limiter.acquire(weight)
            try:
                r = self.s.get(self.base + path, params=params or {}, timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout) as e:
                last = e
                self.sleep(min(8, 1 * 2 ** attempt))
                continue
            if r.status_code in (451, 403):
                self.status = f"unavailable from this location (HTTP {r.status_code})"
                raise VenueUnavailable(self.status)
            if r.status_code in (418, 429):
                wait = float(r.headers.get("Retry-After", 2 ** attempt * 2))
                log.warning("%s rate limit (HTTP %s): waiting %.0fs", self.name, r.status_code, wait)
                self.limiter.penalize(wait)
                last = requests.HTTPError(str(r.status_code))
                continue
            if r.status_code >= 500:
                last = requests.HTTPError(str(r.status_code))
                self.sleep(min(8, 1 * 2 ** attempt))
                continue
            r.raise_for_status()
            self.status = "ok"
            return r.json()
        self.status = f"error: {last!r}"
        raise RuntimeError(f"{self.name} {path} failed: {last!r}")


@dataclass
class Quote:
    venue: str
    coin: str               # Hyperliquid-style name, e.g. "HYPE", "kPEPE"
    symbol: str             # the venue's own symbol
    funding_hourly: float   # current/predicted rate per hour
    interval_h: float
    mark: float
    bid: float | None
    ask: float | None
    volume_24h: float | None   # USD


def hl_to_cex(coin: str) -> str:
    """Hyperliquid perp name -> USDT-margined symbol (kPEPE -> 1000PEPEUSDT)."""
    return ("1000" + coin[1:] if coin.startswith("k") and coin[1:].isupper() else coin) + "USDT"


class Binance(PublicVenue):
    name = "binance"
    base = "https://fapi.binance.com"

    def quotes(self) -> dict[str, dict]:
        prem = self.get("/fapi/v1/premiumIndex", weight=10)
        info = {r["symbol"]: float(r.get("fundingIntervalHours") or 8) for r in self.get("/fapi/v1/fundingInfo", weight=1)}
        books = {r["symbol"]: r for r in self.get("/fapi/v1/ticker/bookTicker", weight=5)}
        vols = {r["symbol"]: float(r.get("quoteVolume") or 0) for r in self.get("/fapi/v1/ticker/24hr", weight=40)}
        out = {}
        for p in prem:
            sym = p["symbol"]
            if not sym.endswith("USDT"):
                continue
            iv = info.get(sym, 8.0)
            b = books.get(sym, {})
            out[sym] = {"symbol": sym, "funding_hourly": float(p["lastFundingRate"]) / iv, "interval_h": iv,
                        "mark": float(p["markPrice"]), "bid": float(b["bidPrice"]) if b else None,
                        "ask": float(b["askPrice"]) if b else None, "volume_24h": vols.get(sym)}
        return out

    def history(self, symbol: str, start_ms: int, interval_h: float = 8) -> list[tuple[int, float]]:
        rows = self.get("/fapi/v1/fundingRate", {"symbol": symbol, "startTime": start_ms, "limit": 1000}, weight=1)
        return [(int(r["fundingTime"]), float(r["fundingRate"]) / interval_h) for r in rows]


class Bybit(PublicVenue):
    name = "bybit"
    base = "https://api.bybit.com"

    def quotes(self) -> dict[str, dict]:
        d = self.get("/v5/market/tickers", {"category": "linear"}, weight=1)
        out = {}
        for t in (d.get("result") or {}).get("list", []):
            sym = t.get("symbol", "")
            if not sym.endswith("USDT") or not t.get("fundingRate"):
                continue
            iv = float(t.get("fundingIntervalHour") or 8)
            out[sym] = {"symbol": sym, "funding_hourly": float(t["fundingRate"]) / iv, "interval_h": iv,
                        "mark": float(t.get("markPrice") or 0), "bid": float(t["bid1Price"]) if t.get("bid1Price") else None,
                        "ask": float(t["ask1Price"]) if t.get("ask1Price") else None,
                        "volume_24h": float(t.get("turnover24h") or 0)}
        return out

    def history(self, symbol: str, start_ms: int, interval_h: float = 8) -> list[tuple[int, float]]:
        d = self.get("/v5/market/funding/history", {"category": "linear", "symbol": symbol, "startTime": start_ms,
                                                     "endTime": int(time.time() * 1000), "limit": 200}, weight=1)
        rows = (d.get("result") or {}).get("list", [])
        return sorted((int(r["fundingRateTimestamp"]), float(r["fundingRate"]) / interval_h) for r in rows)


def hl_quotes(info_client) -> dict[str, dict]:
    meta, ctxs = info_client.perp_meta_and_ctxs()
    out = {}
    for a, c in zip(meta["universe"], ctxs):
        if a.get("isDelisted"):
            continue
        impact = c.get("impactPxs") or [None, None]
        out[a["name"]] = {"symbol": a["name"], "funding_hourly": float(c["funding"]), "interval_h": 1.0,
                          "mark": float(c["markPx"]), "bid": float(impact[0]) if impact[0] else None,
                          "ask": float(impact[1]) if impact[1] else None,
                          "volume_24h": float(c.get("dayNtlVlm") or 0)}
    return out


@dataclass
class Spread:
    coin: str
    short_venue: str           # pays the higher funding: we're short here
    long_venue: str
    short_symbol: str
    long_symbol: str
    spread_hourly_now: float   # short funding - long funding, per hour
    spread_apr_now: float
    spread_apr_mean: float | None    # lookback mean
    stability: float | None    # share of lookback hours where the spread had the same sign as now
    basis_bps: float           # (short mark - long mark) / long mark
    cost_bps: float            # taker in + out on both venues
    breakeven_days: float | None
    min_volume_24h: float | None
    thin: bool
    outlier: bool = False      # > 300% APR now or > 100 bps price gap: usually a squeeze or a different contract
    short_interval_h: float = 8.0
    long_interval_h: float = 8.0

    def as_dict(self):
        return asdict(self)


def _per_hour_series(hist: list[tuple[int, float]], interval_h: float) -> dict[int, float]:
    """Spread a venue's settlement prints over the hours they cover: {hour_ms: hourly rate}."""
    H = 3_600_000
    out = {}
    for t, r in hist:
        end = t // H * H
        for k in range(int(round(interval_h))):
            out[end - k * H] = r
    return out


def build_spreads(quotes: dict[str, dict[str, dict]], fees: dict[str, dict], min_volume: float = 5e6) -> list[Spread]:
    """quotes: {venue: {coin: quote}} keyed by Hyperliquid coin name. One row per coin: the best pair."""
    rows = []
    coins = set()
    for v in quotes.values():
        coins |= set(v)
    for coin in coins:
        avail = {v: q[coin] for v, q in quotes.items() if coin in q and q[coin]["mark"] > 0}
        if len(avail) < 2 or "hyperliquid" not in avail:
            continue
        hi = max(avail, key=lambda v: avail[v]["funding_hourly"])
        lo = min(avail, key=lambda v: avail[v]["funding_hourly"])
        if hi == lo:
            continue
        sh, lg = avail[hi], avail[lo]
        spread = sh["funding_hourly"] - lg["funding_hourly"]
        basis = (sh["mark"] - lg["mark"]) / lg["mark"] * 1e4
        if abs(basis) > 300:
            continue   # different contract sizes or a different token behind the same ticker
        cost = 2 * (fees[hi]["taker"] + fees[lo]["taker"]) * 1e4
        vols = [q["volume_24h"] for q in (sh, lg) if q.get("volume_24h") is not None]
        mv = min(vols) if vols else None
        rows.append(Spread(coin, hi, lo, sh["symbol"], lg["symbol"], spread, spread * 8760, None, None, basis, cost,
                           cost / (spread * 24 * 1e4) if spread > 0 else None, mv, mv is not None and mv < min_volume,
                           abs(spread * 8760) > 3 or abs(basis) > 100, sh["interval_h"], lg["interval_h"]))
    rows.sort(key=lambda r: r.spread_apr_now, reverse=True)
    return rows


def add_history(row: Spread, hist: dict[str, tuple[list[tuple[int, float]], float]]) -> Spread:
    """hist: {venue: (prints, interval_h)}. Fills the lookback mean and stability."""
    if row.short_venue not in hist or row.long_venue not in hist:
        return row
    a = _per_hour_series(*hist[row.short_venue])
    b = _per_hour_series(*hist[row.long_venue])
    hours = sorted(set(a) & set(b))
    if len(hours) < 8:
        return row
    diffs = [a[h] - b[h] for h in hours]
    mean = statistics.fmean(diffs)
    row.spread_apr_mean = mean * 8760
    sign = 1 if row.spread_hourly_now >= 0 else -1
    row.stability = sum((d >= 0) == (sign > 0) for d in diffs) / len(diffs)
    row.breakeven_days = row.cost_bps / (mean * 24 * 1e4) if mean > 0 else None
    return row


def xscan(cfg: dict, info_client, venues: dict | None = None, top_n: int = 15, lookback_h: int = 72,
          with_history: bool = True) -> dict:
    vcfg = cfg.get("venues", {})
    fees = {"hyperliquid": {"taker": cfg["fees"]["perp_taker"], "maker": cfg["fees"]["perp_maker"]}}
    for v in ("binance", "bybit"):
        fees[v] = {"taker": vcfg.get(v, {}).get("taker", 0.0005), "maker": vcfg.get(v, {}).get("maker", 0.0002)}
    venues = venues or {"binance": Binance(weight_per_min=vcfg.get("binance", {}).get("weight_per_min", 600)),
                        "bybit": Bybit(weight_per_min=vcfg.get("bybit", {}).get("weight_per_min", 120))}
    status = {"hyperliquid": "ok"}
    raw = {}
    try:
        raw["hyperliquid"] = hl_quotes(info_client)
    except Exception as e:  # noqa: BLE001
        status["hyperliquid"] = f"error: {e!r}"
    for name, v in venues.items():
        if not vcfg.get(name, {}).get("enabled", True):
            status[name] = "disabled in config"
            continue
        try:
            raw[name] = v.quotes()
            status[name] = "ok"
        except VenueUnavailable as e:
            status[name] = str(e)
        except Exception as e:  # noqa: BLE001
            status[name] = f"error: {e!r}"
    # key everything by Hyperliquid coin name
    by_coin = {"hyperliquid": raw.get("hyperliquid", {})}
    for name in venues:
        if name in raw:
            by_coin[name] = {c: raw[name][hl_to_cex(c)] for c in by_coin["hyperliquid"] if hl_to_cex(c) in raw[name]}
    rows = build_spreads(by_coin, fees, vcfg.get("min_volume_usd", 5e6))
    if with_history:
        start = int((time.time() - lookback_h * 3600) * 1000)
        # liquid pairs first: a huge "now" rate on a thin book is usually a one-off print
        candidates = [r for r in rows if not (r.thin or r.outlier)][:top_n] + [r for r in rows if r.thin or r.outlier][:max(0, top_n // 3)]
        for row in candidates:
            hist = {}
            for venue, sym in ((row.short_venue, row.short_symbol), (row.long_venue, row.long_symbol)):
                iv = by_coin[venue][row.coin]["interval_h"]
                try:
                    if venue == "hyperliquid":
                        prints = [(int(h["time"]), float(h["fundingRate"])) for h in info_client.funding_history(row.coin, start)]
                    else:
                        prints = venues[venue].history(sym, start, iv)
                    hist[venue] = (prints, iv)
                except Exception as e:  # noqa: BLE001
                    log.info("history %s %s failed: %r", venue, sym, e)
            add_history(row, hist)
    # Rank: liquid first, then by the lookback average (steady income), then by the current rate.
    rows.sort(key=lambda r: (r.thin or r.outlier, r.spread_apr_mean is None,
                             -(r.spread_apr_mean if r.spread_apr_mean is not None else r.spread_apr_now)))
    return {"ts": time.time(), "status": status, "fees": fees, "rows": [r.as_dict() for r in rows],
            "coverage": {k: len(v) for k, v in by_coin.items()}, "lookback_h": lookback_h}


def format_xscan(res: dict, n: int = 20) -> str:
    lines = ["Cross-venue funding spreads (short the high-funding venue, long the low one)",
             "venues: " + ", ".join(f"{k}: {v}" for k, v in res["status"].items()),
             f"{'coin':<8}{'short':<12}{'long':<12}{'APR now':>9}{'APR avg':>9}{'stable':>8}{'basis':>8}{'cost':>7}{'BE days':>9}  flags"]
    for r in res["rows"][:n]:
        fmt = lambda v, f: ("—" if v is None else format(v, f.lstrip("0123456789"))).rjust(int("".join(c for c in f if c.isdigit() and f.index(c) < f.index(".")) or 0) if "." in f else 0)
        lines.append(f"{r['coin']:<8}{r['short_venue']:<12}{r['long_venue']:<12}{r['spread_apr_now']:>9.1%}"
                     f"{fmt(r['spread_apr_mean'], '9.1%')}{fmt(r['stability'], '8.0%')}{r['basis_bps']:>8.1f}"
                     f"{r['cost_bps']:>7.1f}{fmt(r['breakeven_days'], '9.1f')}  {' '.join(f for f, on in (('thin', r['thin']), ('outlier', r.get('outlier'))) if on)}")
    lines.append(f"APR avg/stability over the last {res['lookback_h']}h (top rows only). Fees for Binance/Bybit are unverified guesses in config [venues].")
    return "\n".join(lines)
