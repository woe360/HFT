# Trend rules out of sample, 28 Nov 2026

**Question:** the leverage lab showed the trend rules making +31.8% at 1x over the last 180 days.
Is that a real edge, or one lucky stretch?

**Answer:** one lucky stretch. With the same rules and parameters, the strategy lost money in
**6 of the 7** earlier 180-day windows on BTC/ETH/SOL/HYPE, and in 6 of 7 on eight other liquid
coins. Over the whole period since January 2023 it lost 83% at 1x. Leverage made every bad window
worse. No parameter combination tried was profitable over the full period: there is no plateau of
good settings, only a recent good regime.

## Method

* **Rules:** exactly the trend-lev / lab rules: 48h breakout, 2.5 ATR stop, 3 ATR trailing stop,
  ATR% filter 0.3–4%, fixed leverage L (one position at L × equity).
* **Data:** Hyperliquid's API only returns the latest 5,000 hourly candles (back to 4 May 2026), so
  older history uses Binance USD-M perps (1h candles and funding, Jan 2023 → now). Binance prices
  track Hyperliquid's closely for these coins. Costs and margin are Hyperliquid's: 0.045% taker
  fee plus 2 bps slippage per side, and maintenance margin of 1/(2 × the coin's max leverage).
* **Coin sets:** the original BTC, ETH, SOL and HYPE (HYPE from May 2025, when Binance listed it),
  and eight other liquid perps not used before: DOGE, XRP, AVAX, LINK, SUI, BNB, ADA, LTC.
* **Per window:** the 180-day return and max drawdown, plus 90-day runs started every 3 days inside
  the window: the share that lost money, and the median ending multiple.
* **Harness check:** on the lab's own window (Jun–Nov 2026), this harness on Binance data gives
  +44% at 1x (the lab got +31.8% on Hyperliquid data). Same direction; the gap comes from the price
  source and funding.

## Results: BTC / ETH / SOL / HYPE

| Window | 1x return | 1x max DD | 1x 90d runs losing | 1x median | 2x return | 3x return |
|---|---|---|---|---|---|---|
| Jan–Jul 2023 | +2.2% | 28.8% | 61% | 0.94× | −6.2% | −21.6% |
| Jul–Dec 2023 | −17.9% | 35.8% | 81% | 0.90× | −38.7% | −58.0% |
| Dec 2023–Jun 2024 | −20.4% | 46.4% | 97% | 0.78× | −42.5% | −62.4% |
| Jun–Dec 2024 | −22.8% | 47.9% | 68% | 0.93× | −46.0% | −65.7% |
| Dec 2024–Jun 2025 | −54.1% | 60.7% | 100% | 0.71× | −81.2% | −93.1% |
| Jun–Dec 2025 | −48.0% | 59.6% | 94% | 0.69× | −77.0% | −91.2% |
| Dec 2025–Jun 2026 | **+30.4%** | 35.7% | 35% | 1.07× | +40.8% | +29.4% |
| *Lab window, Jun–Nov 2026* | *+31.8% (HL data)* | *26.2%* | *18%* | *1.06×* | | *+60.5%* |
| **Jan 2023 → now** | **−83.0%** | 93% | | | **−98.9%** | **−99.8%** |

## Results: eight other coins (DOGE, XRP, AVAX, LINK, SUI, BNB, ADA, LTC)

| Window | 1x return | 1x max DD | 1x 90d runs losing | 1x median | 2x return | 3x return |
|---|---|---|---|---|---|---|
| Jan–Jul 2023 | −57.8% | 66.4% | 100% | 0.65× | −85.0% | −95.4% |
| Jul–Dec 2023 | −63.3% | 64.0% | 100% | 0.80× | −88.8% | −97.1% |
| Dec 2023–Jun 2024 | −72.6% | 76.5% | 100% | 0.43× | −94.0% | −98.9% |
| Jun–Dec 2024 | −14.2% | 49.2% | 48% | 1.04× | −50.3% | −79.9% |
| Dec 2024–Jun 2025 | −32.8% | 56.2% | 68% | 0.90× | −66.6% | −87.5% |
| Jun–Dec 2025 | −14.6% | 47.1% | 23% | 1.19× | −40.0% | −64.7% |
| Dec 2025–Jun 2026 | **+25.9%** | 24.5% | 16% | 1.06× | +37.6% | +32.8% |
| **Jan 2023 → now** | **−97.7%** | 99% | | | **−99.8%** | **−99.8%** |

No window ended in liquidation at 1x–3x: the stops always exited first. The losses come from
many small stopped-out trades plus fees, not from blow-ups.

## Parameter sensitivity (1x, Jan 2023 → now)

| Breakout lookback | Stop 1.5 ATR | Stop 2.5 ATR | Stop 3.5 ATR |
|---|---|---|---|
| 24h | −98.1% / −98.3% | −94.3% / −98.3% | −93.2% / −94.8% |
| 48h (used) | −92.6% / −97.7% | **−83.0% / −97.7%** | −67.8% / −95.7% |
| 96h | −41.5% / −93.4% | −10.9% / −91.1% | −61.7% / −79.1% |

(First number: BTC/ETH/SOL/HYPE. Second: the eight other coins. Trailing stop = stop + 0.5 ATR.)

Every combination loses over the full period. Slower settings (96h lookback) lose less because
they trade less, so they pay less in fees and get whipsawed less. Even so, nothing here is a
profitable plateau.

## What it means

* **The +31.8% in the lab is one regime.** The last ~11 months (Dec 2025 onward) trended
  unusually cleanly. Before that, the same rules bled money for nearly three years.
* **Fees and whipsaw are the main costs.** About 130 trades per 180 days at about 0.13% per round
  trip is roughly 17% a year of drag at 1x, before any losing trades.
* **Leverage doesn't rescue a strategy without an edge.** 2x and 3x lost 99%+ over the full period.
* **The live trend-1x / trend-2x / trend-lev books** will show what happens next. They aren't
  evidence of an edge until they hold up through a choppy stretch.
* **If trend is worth pursuing,** the direction is slower signals (4h or daily bars, longer
  lookbacks), fewer trades, maker entries and a regime filter. That's a new strategy, and it would
  need its own out-of-sample test.
