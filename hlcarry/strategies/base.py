"""The strategy API: what a strategy (built-in or your own) can see and do.

Paper only. A strategy never talks to an exchange. Every order goes through the
book's paper executor and the same risk engine the other books use (per-coin and
gross notional, leverage, order rate, daily loss), and the KILL file stops it.

A strategy is a class with a few hooks; the book calls them:

    class MyStrategy(Strategy):
        name = "my-idea"
        coins = ["HYPE"]          # coins whose books/trades you want each tick
        timer_s = 60              # how often on_timer runs
        tick_s = 60               # how often the book wakes up (lower for market making)

        def on_start(self, ctx): ...
        def on_timer(self, ctx): ...              # most logic lives here
        def on_book(self, ctx, coin, book): ...   # every tick, per coin in `coins`
        def on_trade(self, ctx, coin, trades): ...# new public trades since last tick
        def on_fill(self, ctx, fill): ...         # one of our orders filled
        def on_funding(self, ctx, coin, usd): ... # funding booked on a perp position

`ctx` (a Ctx) is the only way to read data and place orders; see the methods below.
Keep your own state in `ctx.state` (a dict saved with the book), not in globals.
"""
from __future__ import annotations


class Strategy:
    name = "strategy"
    label = ""                 # short description shown on the Strategies page
    aggressive = False         # shows an "aggressive" tag and risk note
    risk_note = ""
    coins: list[str] = []
    timer_s = 60
    tick_s = 60

    def __init__(self, params: dict | None = None):
        self.params = dict(params or {})

    def p(self, key: str, default=None):
        """A parameter from the book's config ([paper.books.params] or the builder spec)."""
        return self.params.get(key, default)

    # hooks: override what you need
    def on_start(self, ctx: "Ctx") -> None: ...
    def on_timer(self, ctx: "Ctx") -> None: ...
    def on_book(self, ctx: "Ctx", coin: str, book: dict) -> None: ...
    def on_trade(self, ctx: "Ctx", coin: str, trades: list[dict]) -> None: ...
    def on_fill(self, ctx: "Ctx", fill: dict) -> None: ...
    def on_funding(self, ctx: "Ctx", coin: str, usd: float) -> None: ...

    def report(self, ctx: "Ctx") -> dict:
        """Extra numbers for the Strategies page (optional)."""
        return {}


class Ctx:
    """Documentation stub of the context a strategy receives (the real one is
    runtime.BookCtx). Listed here so strategy authors have one place to look.

    Time and data
      now() -> float                         seconds since epoch (simulated in backtests)
      book(coin, market="perp") -> dict|None {"bid","ask","mid","bids":[(px,sz)],"asks":[...]}
      fresh_book(coin)                       the same, fetched from the exchange now (recorded books can be ~12 s old)
      mid(coin, market="perp") -> float|None
      spread_bps(coin, market="perp")
      funding_apr(coin, window="now"|"8h"|"24h"|"72h")   annualised, + = longs pay shorts
      basis_bps(coin)                        (perp mid - spot mid) / spot mid
      xvenue_spread(coin) -> APR|None        best cross-venue funding spread (from the xvenue scan)
      candles(coin, interval="1h", n=48)     [{"t","o","h","l","c","v"}]
      price_change(coin, hours) -> %         volatility(coin, hours=24) -> annualised %
      volume_usd(coin)                       24h perp volume
      spot_of(coin) -> str|None              the spot book paired with a perp (for carry)
      opportunities()                        the shared carry scan (funding, basis, costs)

    Portfolio
      equity(), cash(), position(coin, market="perp"), positions(), open_orders(coin=None)

    Orders (paper; each passes the risk engine, rejections come back as {"status":"rejected"})
      place_market(coin, side, qty, market="perp", tag="")
      place_limit(coin, side, qty, px, market="perp", post_only=True, tag="") -> order id | None
      cancel(order_id), cancel_all(coin=None)
      Spot can't be sold short (Hyperliquid spot has no borrowing); such orders are rejected.

    Records
      log(msg, **data)       goes to the Activity log
      event(kind, **data)    e.g. "entry"/"exit" with coin and why
      state                  dict saved with the book
    """
