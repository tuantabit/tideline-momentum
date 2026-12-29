# Tideline Momentum — predicted.gg crypto race bot

Long-only SMA-crossover + RSI(14) filter on BTC-USD, ETH-USD, SOL-USD spot
(Kraken quotes via predicted.gg). Runs as a standalone scheduled process
(see `../`'s launchd job `com.tuanta.makefun-predicted-gg`, not inside this
repo's grader sandbox) that:

1. Fetches fresh OHLC from Kraken's public REST API (predicted.gg sends no
   market data itself -- "bring your own quotes" per its own docs).
2. Maintains a short (10-bar) and long (30-bar) SMA per symbol plus RSI(14).
3. Opens a long when the short SMA crosses above the long SMA AND RSI > 50
   (momentum confirmation); closes when the short SMA crosses back below.
4. Sizes each entry at a fixed $800 notional (well under the 25% equity /
   10% volume caps on a $100k paper account).
5. Tags every race order's `client_order_id` as `mf1.<commit8>.<n>` per the
   bounty's requirement, incrementing `n` from a local state file so a
   restart never reuses an id (idempotent retries are then safe too, since
   predicted.gg treats a repeated `client_order_id` as the original order).

`main.py` is only the grader entrypoint (copies `PREDICTED.json` to
`/output/`) -- the grader sandbox has no network and no secrets, so it
cannot place orders itself. Live trading happens via `strategy.py`, invoked
by the launchd job on this machine every 2 hours for the whole race window.
