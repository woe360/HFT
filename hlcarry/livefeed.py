"""Local real-time fan-out of the recorder's WebSocket data.

The recorder is the only process connected to Hyperliquid's WebSocket. It
republishes every message it records to a Unix domain socket (data/live.sock);
the dashboard subscribes to it and streams coalesced updates to the browser.
No extra Hyperliquid connections, no extra API weight.

Wire format on the socket: one JSON object per line,
  {"s": "<stream name, e.g. l2Book.HYPE or l2Book.spot.HYPE>", "t": <recv ns>, "d": <payload>}
l2Book payloads are trimmed to the top LEVELS levels per side.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import threading
import time
from collections import deque
from pathlib import Path

log = logging.getLogger("livefeed")
LEVELS = 10
TICK_S = 0.25          # browser gets at most ~4 updates per second per coin
HEARTBEAT_S = 15.0


# ---------------------------------------------------------------- publisher (recorder)
class LiveHub:
    """asyncio Unix-socket server. publish() never blocks the recorder: slow clients drop messages."""

    def __init__(self, path: str | Path, queue_size: int = 2000):
        self.path = Path(path)
        self.queue_size = queue_size
        self.clients: set[asyncio.Queue] = set()
        self.writers: set[asyncio.StreamWriter] = set()
        self.server: asyncio.AbstractServer | None = None
        self.published = 0

    async def start(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.server = await asyncio.start_unix_server(self._client, path=str(self.path))
        os.chmod(self.path, 0o600)   # only this user can read the feed

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        q: asyncio.Queue = asyncio.Queue(self.queue_size)
        self.clients.add(q)
        self.writers.add(writer)
        try:
            while True:
                line = await q.get()
                if line is None:      # hub closing
                    break
                writer.write(line)
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self.clients.discard(q)
            self.writers.discard(writer)
            writer.close()

    def publish(self, stream: str, data, recv_ns: int) -> None:
        if not self.clients:
            return
        if stream.startswith("l2Book") and isinstance(data, dict) and isinstance(data.get("levels"), list):
            data = {**data, "levels": [side[:LEVELS] for side in data["levels"]]}
        line = (json.dumps({"s": stream, "t": recv_ns, "d": data}, separators=(",", ":")) + "\n").encode()
        self.published += 1
        for q in list(self.clients):
            try:
                q.put_nowait(line)
            except asyncio.QueueFull:
                pass   # a stuck reader must never slow the recorder down

    async def close(self) -> None:
        if self.server:
            self.server.close()
            for q in list(self.clients):          # wake every client handler so its connection closes
                try:
                    q.put_nowait(None)
                except asyncio.QueueFull:
                    pass
            for w in list(self.writers):
                w.close()
            try:
                await asyncio.wait_for(self.server.wait_closed(), 5)
            except asyncio.TimeoutError:
                log.warning("live hub: clients did not close in time")
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------- subscriber (dashboard)
def _side(levels) -> list[list[float]]:
    out = []
    for lv in levels or []:
        try:
            out.append([float(lv["px"]), float(lv["sz"])])
        except (KeyError, TypeError, ValueError):
            continue
    return out


class LiveFeed:
    """Background thread that reads the recorder's socket and keeps the latest state per coin."""

    def __init__(self, path: str | Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.lock = threading.Lock()
        self.coins: dict[str, dict] = {}
        self.version: dict[str, int] = {}
        self.trade_seq = 0
        self.connected = False
        self.messages = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None

    # ---- state updates (also used directly by tests) ----
    def _coin(self, coin: str) -> dict:
        return self.coins.setdefault(coin, {"perp": None, "spot": None, "ctx": None, "trades": deque(maxlen=60)})

    def ingest(self, msg: dict) -> None:
        stream, data = msg.get("s", ""), msg.get("d")
        parts = stream.split(".")
        if len(parts) < 2:
            return
        channel, market = parts[0], ("spot" if parts[1] == "spot" else "perp")
        coin = parts[2] if market == "spot" and len(parts) > 2 else parts[1]
        with self.lock:
            c = self._coin(coin)
            if channel == "l2Book" and isinstance(data, dict):
                bids, asks = (_side(s) for s in (data.get("levels") or [[], []])[:2])
                if not bids or not asks:
                    return
                c[market] = {"bids": bids, "asks": asks, "mid": (bids[0][0] + asks[0][0]) / 2,
                             "t": data.get("time") or int(msg.get("t", 0) / 1e6)}
            elif channel == "trades" and isinstance(data, list) and market == "perp":
                for tr in data:
                    try:
                        self.trade_seq += 1
                        c["trades"].append([self.trade_seq, int(tr["time"]), float(tr["px"]), float(tr["sz"]),
                                            "buy" if tr.get("side") == "B" else "sell"])
                    except (KeyError, TypeError, ValueError):
                        continue
            elif channel == "activeAssetCtx" and isinstance(data, dict):
                ctx = data.get("ctx") or {}
                try:
                    c["ctx"] = {"mark": float(ctx.get("markPx") or 0) or None,
                                "funding_apr": float(ctx["funding"]) * 8760 if ctx.get("funding") is not None else None,
                                "oi": float(ctx.get("openInterest") or 0) or None}
                except (TypeError, ValueError):
                    return
            else:
                return
            self.version[coin] = self.version.get(coin, 0) + 1
            self.messages += 1

    def snapshot(self, coin: str, since_trade: int = 0) -> dict:
        c = self.coins.get(coin) or {}
        perp, spot = c.get("perp"), c.get("spot")
        basis = (perp["mid"] - spot["mid"]) / spot["mid"] * 1e4 if perp and spot and spot["mid"] else None
        return {"perp": perp, "spot": spot, "basis_bps": basis, "ctx": c.get("ctx"),
                "trades": [t[1:] for t in c.get("trades", []) if t[0] > since_trade],
                "last_trade_seq": c["trades"][-1][0] if c.get("trades") else since_trade}

    # ---- socket thread ----
    def start(self) -> "LiveFeed":
        if not self._thread:
            self._thread = threading.Thread(target=self._run, name="livefeed", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        s = self._sock
        if s:
            try:
                s.shutdown(socket.SHUT_RDWR)   # unblock recv() right away
            except OSError:
                pass

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    self._sock = s
                    s.settimeout(30)
                    s.connect(str(self.path))
                    self.connected, backoff = True, 1.0
                    log.info("live feed connected: %s", self.path)
                    buf = b""
                    while not self._stop.is_set():
                        chunk = s.recv(65536)
                        if not chunk:
                            break
                        buf += chunk
                        *lines, buf = buf.split(b"\n")
                        for line in lines:
                            try:
                                self.ingest(json.loads(line))
                            except (ValueError, TypeError):
                                continue
            except (OSError, socket.timeout):
                pass
            if self.connected:
                log.info("live feed lost; retrying")
            self.connected = False
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 10.0)


def live_events(feed: LiveFeed, stop: threading.Event | None = None, clock=time.monotonic, sleep=time.sleep,
                max_events: int | None = None):
    """Coalesced events for one browser: hello, then ticks (<= 1 per coin per TICK_S), status, heartbeats."""
    sent_v: dict[str, int] = {}
    sent_trade: dict[str, int] = {}
    live = feed.connected
    with feed.lock:
        coins = {k: feed.snapshot(k) for k in feed.coins}
        for k in coins:
            sent_v[k] = feed.version.get(k, 0)
            sent_trade[k] = coins[k]["last_trade_seq"]
    yield {"type": "hello", "live": live, "coins": coins}
    n, last_sent = 1, clock()
    while not (stop and stop.is_set()) and (max_events is None or n < max_events):
        sleep(TICK_S)
        out = None
        if feed.connected != live:
            live = feed.connected
            out = {"type": "status", "live": live}
        else:
            changed = {}
            with feed.lock:
                for k, v in feed.version.items():
                    if v != sent_v.get(k):
                        snap = feed.snapshot(k, sent_trade.get(k, 0))
                        changed[k] = snap
                        sent_v[k], sent_trade[k] = v, snap["last_trade_seq"]
            if changed:
                out = {"type": "tick", "coins": changed}
            elif clock() - last_sent >= HEARTBEAT_S:
                out = {"type": "hb", "live": live}
        if out:
            yield out
            n, last_sent = n + 1, clock()
