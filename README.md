# Tideline Momentum

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/tuantabit/tideline-momentum/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/tuantabit/tideline-momentum/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

An entry for make.fun's [`predicted-crypto-week-02`](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) bounty: race a live crypto
trading bot on predicted.gg for a seven-day window.

## What the bot does

`strategy.py` watches three spot pairs (`BTC-USD`, `ETH-USD`, `SOL-USD`),
priced off Kraken's public ticker since predicted.gg does not itself supply
quotes. For each symbol it keeps a short and a long rolling average of price
plus a 14-sample RSI, and:

- opens a long once the short average crosses above the long one while RSI
  agrees (RSI above 50);
- closes that long on the opposite crossover, or earlier if price drops more
  than `STOP_LOSS_FRAC` (4% by default) below the entry — a hard stop meant
  to cap the drawdown on any single losing trade, which matters directly for
  this bounty's risk-averse `MPPM(gamma=10)` scoring.

Every order carries `client_order_id = mf1.<commit8>.<n>` as the bounty's
repo-to-tape attribution rule requires, `<n>` a counter persisted in
`state.json` so it is never reused across a restarted run.

## Where it runs

- `main.py` is the grader entrypoint only. The bounty's sandbox has no
  network and no secrets, so the only thing it does is hand
  `PREDICTED.json` to `/output/PREDICTED.json`.
- `strategy.py` places the actual live orders. It runs outside that sandbox,
  as a standalone process invoked every two hours for the whole race window
  by the launchd job `com.tuanta.makefun-predicted-gg` on the entrant's own
  machine. Each invocation is a fresh process: all state (price history,
  open positions, the order counter) lives in `state.json`, not in memory,
  so a missed or restarted tick resumes exactly where the last one stopped.

## Repository layout

| Path | What it is |
|---|---|
| `main.py` | Grader entrypoint |
| `strategy.py` | The live bot (run outside the sandbox) |
| `PREDICTED.json` | Signed bind-by-receipt file linking this repo to the `tideline-momentum` predicted.gg agent |
| `LICENSE` | MIT |

`state.json`, `state.json.tmp`, `strategy.log` and `commit8.txt` are runtime
artifacts the bot writes on its own machine; they are deliberately left out
of the commit (see `.gitignore`).
