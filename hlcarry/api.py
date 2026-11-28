"""Thin read-only client for Hyperliquid's /info endpoint.

No keys, no signing: this module can never place an order.

Rate limits: Hyperliquid budgets REST by weight per IP (about 1200 per minute).
Every process on this Mac shares that one budget, so each gets a slice from
config [api] (see `configure`). One token bucket per process meters every
request by its weight; HTTP 429 backs off exponentially with jitter. Each
process also writes a small usage file (data/api_usage/<proc>.json) that the
dashboard's System page shows.
"""
from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger("api")

URLS = {
    "mainnet": "https://api.hyperliquid.xyz",
    "testnet": "https://api.hyperliquid-testnet.xyz",
}
WS_URLS = {
    "mainnet": "wss://api.hyperliquid.xyz/ws",
    "testnet": "wss://api.hyperliquid-testnet.xyz/ws",
}

# Hyperliquid's documented info weights (approximate): a few cheap types are 2,
# most are 20, and history-style responses add weight per returned item.
LIGHT_TYPES = {"l2Book", "allMids", "clearinghouseState", "orderStatus", "spotClearinghouseState", "exchangeStatus"}
PER_ITEM = {"fundingHistory": 20, "candleSnapshot": 60, "userFills": 20, "userFunding": 20}


def request_weight(body: dict) -> int:
    return 2 if body.get("type") in LIGHT_TYPES else 20


def extra_weight(body: dict, response: Any) -> int:
    per = PER_ITEM.get(body.get("type"))
    if per and isinstance(response, list):
        return len(response) // per
    return 0


class RateLimiter:
    """Token bucket in weight units per minute. Thread-safe; blocks until there's room."""

    def __init__(self, weight_per_min: float, clock=time.monotonic, sleep=time.sleep):
        self.rate = weight_per_min / 60.0
        self.capacity = max(weight_per_min / 6.0, 40.0)  # allow short bursts (~10 s of budget)
        self.tokens = self.capacity
        self.clock, self.sleep = clock, sleep
        self.t = clock()
        self.lock = threading.Lock()
        self.cooldown_until = 0.0

    def set_rate(self, weight_per_min: float) -> None:
        with self.lock:
            self.rate = weight_per_min / 60.0
            self.capacity = max(weight_per_min / 6.0, 40.0)
            self.tokens = min(self.tokens, self.capacity)

    def _refill(self) -> None:
        now = self.clock()
        self.tokens = min(self.capacity, self.tokens + (now - self.t) * self.rate)
        self.t = now

    def acquire(self, weight: float) -> float:
        """Take `weight` tokens, waiting if needed. Returns seconds waited."""
        waited = 0.0
        while True:
            with self.lock:
                self._refill()
                now = self.clock()
                if now < self.cooldown_until:
                    wait = self.cooldown_until - now
                elif self.tokens >= min(weight, self.capacity):
                    self.tokens -= weight  # may go negative for heavy calls: later calls wait it off
                    return waited
                else:
                    wait = (min(weight, self.capacity) - self.tokens) / self.rate
            self.sleep(wait)
            waited += wait

    def charge(self, weight: float) -> None:
        if weight > 0:
            with self.lock:
                self._refill()
                self.tokens -= weight

    def penalize(self, seconds: float) -> None:
        """After a 429: nobody in this process sends anything for a while."""
        with self.lock:
            self.cooldown_until = max(self.cooldown_until, self.clock() + seconds)
            self.tokens = min(self.tokens, 0.0)


class Usage:
    """Per-process request stats, written to data/api_usage/<proc>.json for the dashboard."""

    def __init__(self):
        self.proc = "cli"
        self.budget = 0.0
        self.path: Path | None = None
        self.reqs: deque[tuple[float, int]] = deque()   # (time, weight) over the last hour
        self.r429: deque[float] = deque()
        self.lock = threading.Lock()
        self._last_write = 0.0

    def record(self, weight: int, status: int | None) -> None:
        now = time.time()
        with self.lock:
            self.reqs.append((now, weight))
            if status == 429:
                self.r429.append(now)
            while self.reqs and now - self.reqs[0][0] > 3600:
                self.reqs.popleft()
            while self.r429 and now - self.r429[0] > 3600:
                self.r429.popleft()
        if self.path and now - self._last_write > 15:
            self.write()

    def snapshot(self) -> dict:
        now = time.time()
        with self.lock:
            last_min = [w for t, w in self.reqs if now - t <= 60]
            return {"proc": self.proc, "pid": os.getpid(), "ts": now, "budget_per_min": self.budget,
                    "requests_per_min": len(last_min), "weight_per_min": sum(last_min),
                    "requests_1h": len(self.reqs), "r429_1h": len(self.r429)}

    def write(self) -> None:
        if not self.path:
            return
        self._last_write = time.time()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.snapshot()))
            os.replace(tmp, self.path)
        except OSError:
            log.debug("could not write api usage", exc_info=True)


DEFAULT_BUDGET = 200.0
LIMITER = RateLimiter(DEFAULT_BUDGET)
USAGE = Usage()


def configure(cfg: dict, proc: str) -> None:
    """Give this process its slice of the per-IP weight budget and name its usage file."""
    budget = float(cfg.get("api", {}).get(proc, DEFAULT_BUDGET))
    LIMITER.set_rate(budget)
    USAGE.proc, USAGE.budget = proc, budget
    USAGE.path = Path(cfg["recorder"]["data_dir"]).parent / "api_usage" / f"{proc}.json"
    USAGE.write()


class InfoClient:
    def __init__(self, env: str = "mainnet", timeout: float = 10.0, session=None,
                 limiter: RateLimiter | None = None, usage: Usage | None = None, sleep=time.sleep):
        self.base = URLS[env]
        self.timeout = timeout
        self.s = session or requests.Session()
        self.limiter = limiter or LIMITER
        self.usage = usage or USAGE
        self.sleep = sleep

    def _post(self, body: dict, attempts: int = 6) -> Any:
        last = None
        w = request_weight(body)
        for attempt in range(attempts):
            self.limiter.acquire(w)
            status = None
            try:
                r = self.s.post(f"{self.base}/info", json=body, timeout=self.timeout)
                status = r.status_code
                if status == 429:
                    raise requests.HTTPError("rate limited (429)", response=r)
                r.raise_for_status()
                out = r.json()
                self.limiter.charge(extra_weight(body, out))
                return out
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as e:
                last = e
                backoff = min(30.0, 1.0 * 2**attempt) * (0.5 + random.random())  # exponential + jitter
                if status == 429:
                    self.limiter.penalize(backoff)
                    log.warning("rate limited by Hyperliquid on %s (%s): backing off %.1fs, attempt %d/%d",
                                body["type"], self.usage.proc, backoff, attempt + 1, attempts)
                else:
                    self.sleep(backoff)
            finally:
                self.usage.record(w, status)
        raise RuntimeError(f"info request failed after retries: {body['type']}") from last

    def perp_meta_and_ctxs(self):
        return self._post({"type": "metaAndAssetCtxs"})

    def spot_meta_and_ctxs(self):
        return self._post({"type": "spotMetaAndAssetCtxs"})

    def l2_book(self, coin: str):
        return self._post({"type": "l2Book", "coin": coin})

    def funding_history(self, coin: str, start_ms: int, end_ms: int | None = None):
        body = {"type": "fundingHistory", "coin": coin, "startTime": start_ms}
        if end_ms is not None:
            body["endTime"] = end_ms
        return self._post(body)

    def candles(self, coin: str, interval: str, start_ms: int, end_ms: int):
        return self._post({"type": "candleSnapshot",
                           "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms}})
