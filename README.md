<img src="hlcarry/static/brand/flamingo-logo.png" alt="Flamingo" width="180">

# Flamingo

Flamingo is the app; `hlcarry` is still the Python package, CLI (`python -m hlcarry`), launchd labels (`com.hlcarry.*`) and data layout, so nothing running had to change.

A small-scale version of a professional market-neutral setup on Hyperliquid.
Read-only and paper only. There is no code path that signs or sends a real order.

## What's here

| Module | Job |
|---|---|
| `hlcarry/recorder.py` | Streams `l2Book`, `trades`, `activeAssetCtx` over WebSocket for a few coins, polls REST asset contexts every minute as a cross-check, writes everything raw to `data/raw/<stream>/<date>/<hour>.jsonl.gz` with a local receive timestamp. Reconnects with backoff and logs every connect, drop and stale feed to `_events`, so gaps are visible. |
| `hlcarry/scanner.py` | Ranks cash-and-carry trades (buy spot, short perp, collect funding) by **net edge after fees and slippage**, using the funding average over the lookback and live order books walked at your trade size. |
| `hlcarry/risk.py` | Limits (per-coin notional, gross notional, leverage, daily loss, order rate, stale data, hedge imbalance) and a sticky kill switch that cancels and flattens. Fails closed. |
| `hlcarry/watch.py` | Re-runs the scanner every 15 min and pops a macOS notification when a coin clears costs (TAKER = actionable now, MAKER = only with limit orders). 6h cooldown per coin. Also logs to `data/alerts.jsonl`. |
| `hlcarry/backtest.py` | Replays Hyperliquid funding history with a simple rule (enter when 24h funding > X% APR, exit at half that), charging costs per round trip. Sweeps a few thresholds and compares with "always on". |
| `hlcarry/paper.py` | Paper executor that fills against a book snapshot, charges taker fees and applies hourly funding, so the risk layer can be tested end to end. |

## Run it

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

python -m hlcarry scan                 # rank carry opportunities now
python -m hlcarry scan --coins ETH,BTC --json
python -m hlcarry record               # record until Ctrl-C (run under systemd/tmux on a VPS)
python -m hlcarry watch                # leave running: alerts when a trade clears costs
python -m hlcarry backtest --days 180  # did carry pay over the last 6 months? add --maker to compare
python -m hlcarry status               # kill switch state + data on disk
python -m hlcarry kill "reason"        # trip the kill switch; delete ./KILL to re-arm
pytest -q                              # 15 tests, no network needed
```

Override anything in `config/default.toml` with `config/local.toml` (git-ignored).

## Paper loop and dashboard

```bash
python -m hlcarry paper                # paper trading loop on live data (Ctrl-C to stop, state survives restarts)
python -m hlcarry paper-status         # equity, PnL, open carries
python -m hlcarry ui                   # dashboard at http://127.0.0.1:8787 (read-only)
```

The paper loop runs scanner -> risk -> paper executor every minute. It enters a
carry when the projected edge over `paper.hold_hours` (default 30 days, at the
72h average funding, after taker fees and slippage) clears `min_net_edge_bps`,
books real funding prints from `fundingHistory`, and exits when trailing funding
drops below `paper.exit_apr`. State and fills live in `data/paper/`; delete that
folder to start over. Orders still only ever reach `PaperExecutor`.

## Ask Flamingo (assistant)

The dashboard's **Ask** page answers questions about the strategy and the live paper
book using Claude (`claude-opus-5-5`) with read-only tools over the dashboard's own
data and `docs/strategy.md`. It cannot trade, change settings or touch the kill switch.

It needs an Anthropic API key, which Flamingo never stores in the repo or config.
Put it in your macOS Keychain once:

```bash
security add-generic-password -a "$USER" -s flamingo-anthropic -w
```

or set `ANTHROPIC_API_KEY` in the dashboard's environment. Token usage per answer is
logged to `data/chat_usage.jsonl`, and the page shows the running cost of the chat.

## How to read the scanner

All numbers are bps of notional per leg over `hold_hours` (default 1 week):

* **carry** = mean hourly funding over the lookback x hold hours
* **fees** = 4 taker fills (enter and exit, spot and perp). About 23 bps at base tier.
* **slip** = walking today's books at `notional_usd`, both legs, both ways
* **NET** = carry - fees - slip. **APR cap** = NET annualised on the capital it ties up (full spot + perp margin).

Rule of thumb from the fee math: at base-tier taker fees a carry needs roughly
**12%+ APR funding sustained for a week** just to break even. Holding longer, or
entering with maker orders, is what makes it pay. Flags: `below-min`,
`thin-book`, `funding-unstable` (funding positive in under 70% of lookback hours).

## Guesses to verify (marked in config)

* Fee rates are the base tier as I remember them. Check the Hyperliquid fee page.
* Spot names for BTC/ETH/SOL are assumed to be `UBTC`/`UETH`/`USOL`. Check `spotMeta`.
* Positive funding only: shorting spot needs borrowing, which v1 doesn't do.

## Next milestones

1. Run `record` on a VPS for 48h with zero unexplained gaps in `_events`.
2. Backtest from recorded data: entry/exit rules, maker vs taker entry, funding flips.
3. Paper loop: scanner -> risk -> paper executor on live data for 2+ weeks.
4. Testnet orders with a trade-only API wallet (Hyperliquid "agent" key, cannot withdraw).
5. Tiny mainnet size. Only then think about a market maker, and only then Rust.

## Security rules

* No keys in this repo, ever. `.gitignore` blocks `.env`, `*.key`, `config/local.toml`.
* When orders arrive (milestone 4) use a Hyperliquid API/agent wallet: it can trade but not withdraw.
* The kill switch file is checked on every order, so ops can stop it from a shell without the code cooperating.
