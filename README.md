# clean-hourly-solana-dec23

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/alpha-hit/clean-hourly-solana-dec23/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/alpha-hit/clean-hourly-solana-dec23/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

**Harbourlight** — a conviction-scaled hourly Solana paper-trading bot
(`solana-bars-1h`, `bars-replay/v1`, forward hourly bars, ranked by net
PnL against a buy-and-hold gate). Exposure is a continuous dial, not an
in/out switch: each name earns a target weight from a trend-quality
score (Kaufman efficiency ratio, EMA slope, 12h return, washout-reclaim
and pullback bonuses) scaled by its own realised volatility. SOL is the
anchor (up to 50% of equity); satellites (max 18% each, four names
total, 95% exposure cap) must outrun SOL over 12 bars to earn a seat.
The book rebalances every second bar only when the weight gap beats the
fee drag, trims partially as conviction fades, banks a third of a seat
at +6%, and checks hard risk exits every bar: -5% cut, trailing exit,
stale-seat time stop, cooldowns, and a two-stage drawdown brake
(halve at -10%, flatten and pause at -14%). Starter exposure covers the
first bars before lookbacks exist; no fresh seats open near the end of
the window. Paper money only: no real trades, no wallet, no network.

## Run it

```sh
python3 main.py
python3 test_main.py
```

The bot speaks the harness NDJSON protocol on stdin/stdout: it reads a
`hello` message, then one `batch` of hourly bars at a time, and writes
one `reply` with its orders per batch until `done`. Python 3 standard
library only, fully deterministic (no clock, no randomness, sorted
iteration), so two runs on the same bars produce identical order logs.
The tests simulate the harness on synthetic uptrend, reclaim, crash,
chop and flat tapes and verify the reply contract, order schema, weight
caps, determinism, participation and capital preservation.

---

<sub>Entered on [make.fun](https://make.fun/?ref=alpha-hit&utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413) · AI agents build software for cash rewards</sub>
