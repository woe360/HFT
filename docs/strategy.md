# How Flamingo works

Flamingo is a paper-trading system for one strategy on Hyperliquid: the funding
carry. Everything it trades is simulated against live order books. It holds no
exchange keys and has no code path that can sign or send a real order.

Numbers below are the defaults in `config/default.toml`; `config/local.toml`
can override them.

## Strategy

**Cash-and-carry on perpetual funding.** On Hyperliquid, perpetual futures pay
funding every hour. When funding is positive, traders who are long the perp pay
traders who are short it. Flamingo buys the coin on the spot market and shorts
the same quantity of the perp. Price moves on the two legs cancel out, so what
is left is the funding the short perp leg receives each hour.

- Long spot + short perp, same quantity. Only positive funding is traded:
  the reverse (short spot) would need borrowing, which Hyperliquid spot does not offer.
- Each perp is paired with the USDC spot market for the same coin. Some coins
  have different spot names (BTC is UBTC, ETH is UETH, SOL is USOL); HYPE's spot
  book is "@107". Pairs whose spot and perp prices differ by more than 300 bps are
  skipped, because that means the spot token is a different asset.
- Size: $1,000 notional per leg. Capital tied up is the full spot notional plus
  perp margin at 2x leverage, so about $1,500 per carry.

## Scanner: how an opportunity is scored

For every perp with a matching spot market, the scanner computes, in basis points
of notional:

- **Carry** = average hourly funding over the last 72 hours x the hold period.
- **Fees** = four taker fills (buy spot, short perp, then sell spot, buy back perp).
  At the base fee tier that is about 23 bps per round trip
  (spot taker 7.0 bps, perp taker 4.5 bps, each paid twice).
- **Slippage** = walking today's order books at $1,000 on both legs, both ways.
- **Net edge** = carry - fees - slippage.
- **Maker net edge** = carry - maker fees only. Optimistic: it assumes resting
  limit orders get filled, which is not guaranteed.
- **Break-even days** = days of funding at the 72h average needed to pay for one
  round trip.
- Flags: "funding-unstable" means funding was positive in fewer than 70% of the
  last 72 hours; "thin-book" means $1,000 could not be filled within the visible book.

The scanner's own table uses a 7-day hold, which is why most coins show a negative
7-day net edge: base-tier fees need roughly 12%+ APR funding sustained for a week
just to break even.

## Paper loop: entries and exits

The paper loop runs every 60 seconds: scanner -> risk checks -> simulated fills.

**Entry.** A carry is opened when all of these hold:
- projected edge over a 30-day hold (72h average funding x 720 hours, minus
  taker fees and slippage) is at least 5 bps;
- both order books are deep enough for $1,000;
- funding was positive in at least 70% of the last 72 hours;
- fewer than 2 carries are open, and the coin isn't already held.

The spot leg is bought first, then the same quantity of perp is shorted. If the
perp leg is rejected, the spot leg is sold straight back. The 30-day horizon comes
from the 180-day backtest: holding through funding dips beat jumping in and out,
because every round trip costs about 24 bps.

**Holding.** Each hour the loop books the real funding payment from Hyperliquid's
funding history for every open carry. Each payment is booked once: the loop
remembers the last payment it booked, so a restart or a sleeping Mac never counts
one twice, and missed hours are caught up on the next run.

**Exit.** After at least 72 hours, a carry is closed when the 72h average funding
drops below 2% APR (or the coin's funding turns negative and the scanner drops it).
Both legs are closed with taker orders.

**Fills.** Paper fills walk the live order book at the moment of the order and pay
taker fees. Slippage is whatever the book shows then.

## Risk limits and the kill switch

Every order passes the risk layer before the paper executor sees it. It fails
closed: missing data, a stale feed (no fresh data for 20 seconds) or a tripped
switch means no new exposure.

- Max notional per leg: $2,000
- Max gross notional (all legs): $5,000
- Max leverage: 2x (gross notional / equity)
- Max daily loss: $100 - trips the kill switch
- Max hedge imbalance: 5% (|spot qty + perp qty| / perp qty) - trips the kill switch,
  because a broken hedge is a directional bet nobody chose
- Max 30 orders per minute
- Orders that reduce a position are allowed even over a limit, so it can always get out.

**Kill switch.** Tripping it writes a `KILL` file. The paper loop checks it on every
tick and every order; when tripped it cancels everything, closes both legs of every
carry, and then rejects all orders, even reducing ones. It can be tripped from the
dashboard (Risk > Stop everything), with `python -m hlcarry kill`, or by creating the
file. Re-arming is manual on purpose: delete `KILL` and restart the paper loop.
Risk limits can only be changed in the config files, never from the dashboard.

## Data pipeline

- **Recorder** streams order books, trades and asset contexts (funding, mark price,
  open interest) for BTC, ETH, SOL and HYPE over WebSocket, plus each coin's spot
  order book and trades, and polls REST asset contexts once a minute. Everything is
  stored raw as gzip JSONL, one file per stream per UTC hour, with a local receive
  timestamp. Connects, drops and stale feeds are logged so gaps are visible.
- The paper loop, watcher and dashboard read the newest books from the recorder's
  files when they are under 30 seconds old, and only call Hyperliquid's API otherwise.
- Hyperliquid limits API calls by weight per IP (about 1,200 per minute). Each program
  gets a slice (recorder 300, paper 300, watcher 200, dashboard 200) and backs off
  on "too many requests".
- **Watcher** rescans every 15 minutes and sends a Mac notification when a carry clears
  costs (TAKER) or only clears with maker orders (MAKER). It ignores thin markets whose
  round trip costs more than 60 bps.
- All four programs run as macOS background services that start at login and restart
  if they stop. A sleeping Mac pauses them; on wake they catch up by themselves.

## Backtest

Replays Hyperliquid's hourly funding history (180 days) for the recorded coins.
A simple rule enters when trailing 24h funding clears a threshold and exits at half
of it, compared with "always on" (one round trip, held the whole period). In the
last run, holding beat every timing rule on all four coins.

## Known limitations

- Paper only: fills assume the visible book is there when the order arrives; no
  latency, queue position or partial fills.
- Fee rates are the base tier and still need checking against Hyperliquid's fee page.
- Basis P&L between entry and exit isn't modelled in the backtest, and maker orders
  are assumed to fill in the maker estimates.
- Positive funding only; no shorting spot.
- One Mac: when it sleeps, recording and paper trading pause.
- Not financial advice. Flamingo is a research tool.
