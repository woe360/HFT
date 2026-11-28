"""My strategy (paper only).

Runs as its own paper book. Edit and save: the paper loop reloads it within a
minute. If it raises, only this book is disabled (see the Activity log).
Allowed imports: math, statistics, collections, dataclasses, typing, itertools,
functools, datetime, random and hlcarry.strategies. Trade only through ctx.
"""
from hlcarry.strategies import Strategy

BOOK = {"name": "my-idea", "capital": 10000, "params": {"coin": "HYPE", "notional_usd": 1000, "entry_apr": 0.20},
        "limits": {"max_daily_loss_usd": 100}}


class MyStrategy(Strategy):
    name = "my-idea"
    label = "Short the perp when funding is high (example)"
    timer_s = 60

    def on_timer(self, ctx):
        coin = self.p("coin", "HYPE")
        apr = ctx.funding_apr(coin, "8h")          # annualised; + means longs pay shorts
        mid = ctx.mid(coin)
        if apr is None or mid is None:
            return
        pos = ctx.position(coin)
        if pos == 0 and apr > self.p("entry_apr", 0.20):
            r = ctx.place_market(coin, "sell", self.p("notional_usd", 1000) / mid, tag="entry")
            if r["status"] == "filled":
                ctx.event("entry", coin=coin, why=f"8h funding {apr:.0%} APR")
        elif pos < 0 and apr < self.p("entry_apr", 0.20) / 2:
            ctx.place_market(coin, "buy", -pos, tag="exit")
            ctx.event("exit", coin=coin, why=f"8h funding fell to {apr:.0%} APR")
