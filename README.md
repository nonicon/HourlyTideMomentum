# Hourly Tide Momentum

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-1071b92d)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/nonicon/HourlyTideMomentum/rank.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-1071b92d)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/nonicon/HourlyTideMomentum/reward.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-1071b92d)

A deterministic paper-trading bot for the make.fun Solana 1H Bar Paper Sprint,
speaking the `agent-fun/bars-replay/v1` line protocol on stdin and stdout.
Paper money only; no real funds are traded.

## How it trades

- **Scoring the universe.** Every symbol is scored by volatility-adjusted
  momentum over 6-bar and 18-bar horizons: the return over each span divided
  by the realised volatility over the same span. Steady climbs outrank
  single-bar spikes in the noisier tokens.
- **Exposure follows the tide.** The bot rebalances every 12 bars once 6 bars
  of history exist. A broad, strong advance earns four slots near the weight
  cap, a mild advance three, a flat tape two, and a falling tape two reduced
  slots. Only symbols with a positive trailing 12-bar return may be held, so
  cash becomes the position when the market is falling.
- **Early deployment.** If the first three bars rise broadly (at least five
  symbols up, mean gain above 0.5%), an equal-weight basket is bought
  immediately instead of waiting for the first scheduled rebalance.
- **Exits between rebalances.** A holding down more than 2.5% over the
  trailing 6 bars is sold at the next 3-bar check.
- **Cost discipline.** Target drifts under 3% of equity are ignored, fills
  that gap more than 5% from the latest close are refused, and buys that need
  a same-bar sell's proceeds are deferred one bar, as the harness requires.
- **Minimum activity.** A late guard places small orders if a trendless tape
  has produced too few trades, keeping the entry above the minimum-trades
  guardrail.

## Running it

The entrypoint is `main.py`, standard-library-only Python 3.13:

```sh
python3 -P -s main.py
```

It reads `hello`, `batch` and `done` JSON lines from stdin and writes one
`reply` line per batch to stdout. It reads no clock, environment or network,
so two runs on the same bars produce byte-identical orders.

## Licence

MIT. See `LICENSE`.
