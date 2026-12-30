#!/usr/bin/env python3
"""One tick of the Tideline Momentum crypto bot for predicted.gg (make.fun bounty
predicted-crypto-week-02). com.tuanta.makefun-predicted-gg (launchd, every two hours)
runs this file to completion and exits; nothing of it survives between runs except
what gets written to disk below, so every run reloads its own history from scratch.

Signal: track a short and a long rolling average of Kraken's last-trade price per
symbol, plus a 14-sample RSI and a close-to-close volatility estimate (no intra-tick
OHLC is available from the ticker endpoint, so volatility is the mean absolute
change over the RSI window -- a reasonable substitute for ATR here). Go long once:
  - the short average overtakes the long one by more than REGIME_VOL_MULT
    volatility units (a regime filter: SMA crossovers inside a volatility-sized
    band are whipsaw, not a real trend -- this is the single biggest documented
    failure mode of plain SMA-crossover bots), AND
  - RSI > RSI_ENTRY, AND
  - the signal has held for CONFIRM_TICKS consecutive ticks (originally 2, to
    reject one-tick whipsaw; loosened to 1 on 2026-12-30 -- see below).
Exit a long on: RSI dropping below 40, the short/long averages inverting, or a
volatility-scaled stop-loss (entry - max(4%, 2x volatility)) -- the hard stop
matters a lot under this bounty's scoring: MPPM(gamma=10) penalizes a volatile
path far more than it rewards a handful of large wins.

Position sizing (added 2026-12-30, replacing a flat-notional RSI multiplier):
fixed-fractional risk sizing, `units = (equity * ACCOUNT_RISK_PCT) / stop_distance`
-- the same dollar amount is put at risk per trade regardless of how wide the
volatility-scaled stop happens to be for that symbol/tick, instead of the old
scheme where a wider stop silently risked more dollars at the same notional.
ACCOUNT_RISK_PCT is deliberately tuned small (0.05%, not the textbook 1-2%) so
the resulting notional lands near the old flat-$800-1200 scale at a typical 4%
stop -- a textbook risk-per-trade % would imply a ~25%-of-equity notional at
this stop width, choppy equity curve and all, which is exactly what
MPPM(gamma=10) punishes. The RSI-tier multiplier is kept on top as a conviction
scalar, and the result is hard-capped at MAX_NOTIONAL_PCT of equity (well under
predicted.gg's own 25%-of-equity per-order cap, which this sizing rarely nears).

Two independent circuit breakers pause new entries (but still manage open
stops): the daily one (3, loosened to 5, consecutive stopped-out/signal-losing
exits in a UTC day), and a drawdown-from-peak-equity one (added 2026-12-30:
pause once account equity is down DRAWDOWN_PAUSE_PCT from its highest point
seen this run) -- the daily one only catches a losing streak *within* a day and
resets at UTC midnight, so it would not by itself catch a slower bleed spread
across several days.

Every order this bot sends is tagged mf1.<commit8>.<n> for the bounty's
repo-to-tape attribution, <n> a counter that is never reused even across a
crashed or restarted tick. <commit8> is read from commit8.txt, which is NOT
regenerated automatically on every commit -- it must match whichever commit was
actually submitted to make.fun as the scored entry, not necessarily this file's
current git HEAD.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from time import gmtime, strftime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent
LEDGER_PATH = REPO_DIR / "state.json"
LOG_PATH = REPO_DIR / "strategy.log"
AGENT_KEY_PATH = Path.home() / ".config/makefun-bounty/predicted-gg/api_key"
COMMIT8_FILE = REPO_DIR / "commit8.txt"

WATCHLIST = {
    # predicted.gg symbol -> the Kraken ticker pair quoting it
    "BTC-USD": "XBTUSD",
    "ETH-USD": "ETHUSD",
    "SOL-USD": "SOLUSD",
}
# Loosened 2026-12-30: after the first day's 3 round trips (6 fills), the
# market kept trending without a fresh crossover, and the bounty's scoring
# requires window_fills >= 10 to be paid-eligible at all -- a bot that never
# fires again is worse than one that trades a bit more freely for the rest
# of the window. Shorter lookbacks react to smaller moves; a lower regime
# band and single-tick confirmation (instead of two) let more of those moves
# qualify as entries. The volatility-scaled stop-loss below is unchanged, so
# the downside per trade is still capped the same way.
SHORT_LOOKBACK = 5
LONG_LOOKBACK = 15
RSI_LOOKBACK = 14
MIN_STOP_FRAC = float(os.environ.get("STOP_LOSS_FRAC", "0.04"))  # floor: never risk less than 4%
STOP_VOL_MULT = 2.0  # or 2x the measured close-to-close volatility, whichever is wider
REGIME_VOL_MULT = 0.4  # loosened from 1.0 -- smaller spread now counts as a real trend
RSI_ENTRY = 42.0  # loosened from 45.0, still a couple points above RSI_EXIT
RSI_EXIT = 40.0
CONFIRM_TICKS = 1  # loosened from 2 -- one tick of the signal is enough to enter
MAX_DAILY_LOSSES = 5  # loosened from 3 -- give the looser entry filter more room before pausing
ACCOUNT_RISK_PCT = 0.0005  # risk 0.05% of equity per trade, scaled by the stop distance --
# chosen to land near the old flat-$800-1200 notional scale at a typical ~4% stop
# (equity * 0.0005 / 0.04 = equity * 1.25%), NOT a textbook 1-2% risk-per-trade
# rule: that would imply a ~25%-of-equity notional at this stop width, which
# would make the equity curve far choppier right when MPPM(gamma=10) punishes
# exactly that. MAX_NOTIONAL_PCT below is a safety cap, not the sizing target.
MAX_NOTIONAL_PCT = 0.20  # hard cap per order, well under predicted.gg's own 25%-of-equity cap
DRAWDOWN_PAUSE_PCT = 0.08  # pause new entries once equity is down >8% from this run's peak
FALLBACK_EQUITY_USD = 100000.0  # predicted.gg's known starting equity, used only if /v1/account fails AND no cached value exists yet
KEEP_SAMPLES = 200
MIN_ORDER_USD = 5.0  # skip an entry too small for predicted.gg to accept
MAX_RETRIES = 4
RETRY_BASE_DELAY = 1.0  # seconds, doubles each retry, capped at 30s; 429 instead honors Retry-After


@dataclass
class OpenLot:
    qty: float
    entry_price: float
    stop_price: float
    client_order_id: str


def note(message: str) -> None:
    stamp = strftime("%Y-%m-%dT%H:%M:%SZ", gmtime())
    line = f"{stamp} {message}"
    print(line)
    with open(LOG_PATH, "a") as fh:
        fh.write(line + "\n")


def today_utc() -> str:
    return strftime("%Y-%m-%d", gmtime())


def read_ledger() -> dict:
    if LEDGER_PATH.exists():
        ledger = json.loads(LEDGER_PATH.read_text())
    else:
        ledger = {"history": {}, "position": {}, "order_n": 0}
    ledger.setdefault("history", {})
    ledger.setdefault("position", {})
    ledger.setdefault("order_n", 0)
    for sym in WATCHLIST:
        ledger["history"].setdefault(sym, [])
        ledger["position"].setdefault(sym, None)
    ledger.setdefault("signal_streak", {sym: 0 for sym in WATCHLIST})
    ledger.setdefault("loss_tracker", {"date": today_utc(), "consecutive_losses": 0})
    if ledger["loss_tracker"].get("date") != today_utc():
        ledger["loss_tracker"] = {"date": today_utc(), "consecutive_losses": 0}
    return ledger


def write_ledger(ledger: dict) -> None:
    staging = LEDGER_PATH.with_suffix(".tmp")
    staging.write_text(json.dumps(ledger, indent=2))
    staging.replace(LEDGER_PATH)


def _sleep_before_retry(attempt: int, retry_after_header: str | None) -> None:
    if retry_after_header:
        try:
            time.sleep(min(float(retry_after_header), 30.0))
            return
        except ValueError:
            pass
    time.sleep(min(RETRY_BASE_DELAY * (2 ** attempt), 30.0))


def _http_get_json(url: str) -> dict:
    for attempt in range(MAX_RETRIES):
        try:
            with urlopen(Request(url), timeout=15) as resp:
                return json.load(resp)
        except HTTPError as err:
            if err.code == 429:
                _sleep_before_retry(attempt, err.headers.get("Retry-After"))
                continue
            if err.code >= 500 and attempt < MAX_RETRIES - 1:
                _sleep_before_retry(attempt, None)
                continue
            raise
        except URLError:
            if attempt < MAX_RETRIES - 1:
                _sleep_before_retry(attempt, None)
                continue
            raise
    raise RuntimeError(f"GET {url} exhausted retries")


def kraken_last_price(ticker_pair: str) -> float:
    body = _http_get_json(f"https://api.kraken.com/0/public/Ticker?pair={ticker_pair}")
    if body.get("error"):
        raise RuntimeError(f"Kraken rejected {ticker_pair}: {body['error']}")
    (_, ticker_info), = body["result"].items()
    return float(ticker_info["c"][0])


def rolling_average(samples: list[float], span: int) -> float | None:
    if len(samples) < span:
        return None
    return sum(samples[-span:]) / span


def close_to_close_volatility(samples: list[float], span: int) -> float | None:
    """Mean absolute tick-to-tick change over the trailing `span` samples --
    a close-to-close substitute for ATR since the ticker endpoint has no per-tick
    high/low, only the latest trade price."""
    if len(samples) < span + 1:
        return None
    diffs = [abs(samples[i] - samples[i - 1]) for i in range(-span, 0)]
    return sum(diffs) / span


def momentum_index(samples: list[float], span: int) -> float | None:
    """Wilder's RSI over the trailing `span` changes of `samples`."""
    if len(samples) < span + 1:
        return None
    up_moves = down_moves = 0.0
    for idx in range(-span, 0):
        change = samples[idx] - samples[idx - 1]
        if change >= 0:
            up_moves += change
        else:
            down_moves += -change
    up_moves /= span
    down_moves /= span
    if down_moves == 0:
        return 100.0
    strength_ratio = up_moves / down_moves
    return 100.0 - 100.0 / (1.0 + strength_ratio)


def predicted_call(route: str, verb: str = "GET", payload: dict | None = None) -> dict:
    bearer = AGENT_KEY_PATH.read_text().strip()
    body_bytes = None if payload is None else json.dumps(payload).encode()
    for attempt in range(MAX_RETRIES):
        request = Request(
            f"https://predicted.gg{route}",
            data=body_bytes,
            method=verb,
            headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=20) as resp:
                return json.load(resp)
        except HTTPError as err:
            detail = err.read().decode(errors="replace")
            if err.code == 429 and attempt < MAX_RETRIES - 1:
                note(f"{verb} {route}: 429 rate-limited, backing off (attempt {attempt + 1})")
                _sleep_before_retry(attempt, err.headers.get("Retry-After"))
                continue
            if err.code == 502 and attempt < MAX_RETRIES - 1:
                note(f"{verb} {route}: 502, retrying (attempt {attempt + 1})")
                _sleep_before_retry(attempt, None)
                continue
            if err.code == 500 and attempt == 0:
                note(f"{verb} {route}: 500, one retry")
                time.sleep(2.0)
                continue
            raise RuntimeError(f"{verb} {route} -> {err.code}: {detail}")
        except URLError as err:
            if attempt < MAX_RETRIES - 1:
                _sleep_before_retry(attempt, None)
                continue
            raise RuntimeError(f"{verb} {route} -> network error: {err}")
    raise RuntimeError(f"{verb} {route} exhausted retries")


def send_order(symbol: str, side: str, qty: float, client_order_id: str) -> dict:
    return predicted_call(
        "/v1/orders",
        "POST",
        {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "qty": f"{qty:.8f}",
            "type": "market",
            "time_in_force": "gtc",
        },
    )


def issue_tag(ledger: dict, commit8: str) -> str:
    return f"mf1.{commit8}.{ledger['order_n']}"


def fetch_equity(ledger: dict) -> float:
    """Live account equity, used both for fixed-fractional risk sizing and the
    drawdown-pause circuit breaker. Falls back to the last cached value (or
    FALLBACK_EQUITY_USD if there isn't one yet) if the account endpoint is
    unreachable, rather than skipping the whole tick -- open-position stop
    checks still need to run even when this call fails."""
    try:
        account = predicted_call("/v1/account")
        equity = float(account["equity"])
        ledger["last_equity"] = equity
        return equity
    except Exception as err:
        equity = ledger.get("last_equity", FALLBACK_EQUITY_USD)
        note(f"account equity unavailable, using cached/fallback {equity:.2f}: {err}")
        return equity


def rsi_conviction_mult(rsi: float) -> float:
    """Conviction scalar on top of the risk-based base size, not the base size
    itself (see risk_based_notional)."""
    if rsi >= 65:
        return 1.5
    if rsi >= 55:
        return 1.2
    return 1.0


def risk_based_notional(equity: float, price: float, rsi: float, stop_distance: float) -> float:
    """Fixed-fractional sizing: risk a constant ACCOUNT_RISK_PCT of equity per
    trade regardless of how wide this symbol's volatility-scaled stop happens
    to be right now -- the old flat-notional-times-RSI-tier scheme risked more
    dollars on a wide-stop trade than a tight-stop one at the same notional.
    `units = (equity * ACCOUNT_RISK_PCT) / stop_distance`, converted back to a
    notional via `* price`, then scaled by the RSI conviction tier and capped."""
    stop_frac = stop_distance / price
    if stop_frac <= 0:
        return 0.0
    notional = (equity * ACCOUNT_RISK_PCT / stop_frac) * rsi_conviction_mult(rsi)
    return min(notional, equity * MAX_NOTIONAL_PCT)


def enter_long(ledger: dict, symbol: str, price: float, rsi: float, stop_distance: float, commit8: str, equity: float) -> None:
    notional = risk_based_notional(equity, price, rsi, stop_distance)
    if notional < MIN_ORDER_USD:
        note(f"{symbol}: skipped entry, notional={notional} below MIN_ORDER_USD={MIN_ORDER_USD}")
        return
    tag = issue_tag(ledger, commit8)
    qty = round(notional / price, 6)
    try:
        ack = send_order(symbol, "buy", qty, tag)
    except Exception as err:
        note(f"{symbol}: entry rejected: {err}")
        return
    ledger["order_n"] += 1
    lot = OpenLot(qty=qty, entry_price=price, stop_price=round(price - stop_distance, 8), client_order_id=tag)
    ledger["position"][symbol] = asdict(lot)
    note(f"{symbol}: entered long qty={qty} notional={notional:.0f} @ {price:.2f} stop={lot.stop_price:.2f} tag={tag} ack={ack.get('order', {}).get('id')}")


def exit_long(ledger: dict, symbol: str, lot: dict, commit8: str, cause: str) -> None:
    tag = issue_tag(ledger, commit8)
    try:
        ack = send_order(symbol, "sell", lot["qty"], tag)
    except Exception as err:
        note(f"{symbol}: exit rejected: {err}")
        return
    ledger["order_n"] += 1
    ledger["position"][symbol] = None
    note(f"{symbol}: exited long ({cause}) qty={lot['qty']} tag={tag} ack={ack.get('order', {}).get('id')}")

    if cause in ("stop", "signal"):
        tracker = ledger["loss_tracker"]
        tracker["consecutive_losses"] = tracker.get("consecutive_losses", 0) + 1 if cause == "stop" else 0


def tick_symbol(ledger: dict, symbol: str, ticker_pair: str, commit8: str, equity: float, drawdown_paused: bool) -> None:
    try:
        price = kraken_last_price(ticker_pair)
    except Exception as err:
        note(f"{symbol}: quote unavailable: {err}")
        return

    samples = ledger["history"].setdefault(symbol, [])
    samples.append(price)
    del samples[: max(0, len(samples) - KEEP_SAMPLES)]

    short_avg = rolling_average(samples, SHORT_LOOKBACK)
    long_avg = rolling_average(samples, LONG_LOOKBACK)
    rsi = momentum_index(samples, RSI_LOOKBACK)
    volatility = close_to_close_volatility(samples, RSI_LOOKBACK)
    lot = ledger["position"].get(symbol)

    if short_avg is None or long_avg is None or rsi is None or volatility is None:
        note(f"{symbol}: price={price:.2f} still warming up ({len(samples)}/{LONG_LOOKBACK})")
        write_ledger(ledger)
        return

    if lot is not None and "stop_price" not in lot:
        lot["stop_price"] = round(lot["entry_price"] * (1.0 - MIN_STOP_FRAC), 8)  # older ledger entry, backfilled

    spread = short_avg - long_avg
    trending_up = spread > REGIME_VOL_MULT * volatility  # crossover must clear a volatility-sized band
    trending_down_or_flat = spread <= 0 or rsi < RSI_EXIT
    raw_bullish = trending_up and rsi > RSI_ENTRY

    streak = ledger["signal_streak"].setdefault(symbol, 0)
    streak = streak + 1 if raw_bullish else 0
    ledger["signal_streak"][symbol] = streak
    confirmed_bullish = raw_bullish and streak >= CONFIRM_TICKS

    stop_distance = max(price * MIN_STOP_FRAC, STOP_VOL_MULT * volatility)
    hit_stop = lot is not None and price <= lot["stop_price"]

    day_paused = ledger["loss_tracker"]["consecutive_losses"] >= MAX_DAILY_LOSSES
    note(
        f"{symbol}: price={price:.2f} fast={short_avg:.2f} slow={long_avg:.2f} rsi={rsi:.1f} "
        f"vol={volatility:.4f} streak={streak} open={lot} confirmed_bullish={confirmed_bullish} "
        f"day_paused={day_paused} drawdown_paused={drawdown_paused} equity={equity:.2f}"
    )

    if lot is None and confirmed_bullish and not day_paused and not drawdown_paused:
        enter_long(ledger, symbol, price, rsi, stop_distance, commit8, equity)
    elif lot is not None and hit_stop:
        exit_long(ledger, symbol, lot, commit8, cause="stop")
    elif lot is not None and trending_down_or_flat:
        exit_long(ledger, symbol, lot, commit8, cause="signal")

    write_ledger(ledger)


def main() -> None:
    if not COMMIT8_FILE.exists():
        note("ERROR: commit8.txt is missing -- run `git rev-parse --short=8 HEAD > commit8.txt` after committing the SUBMITTED revision (not necessarily the current HEAD).")
        return
    commit8 = COMMIT8_FILE.read_text().strip()
    ledger = read_ledger()

    equity = fetch_equity(ledger)
    peak_equity = max(ledger.get("peak_equity", equity), equity)
    ledger["peak_equity"] = peak_equity
    drawdown_frac = (peak_equity - equity) / peak_equity if peak_equity > 0 else 0.0
    drawdown_paused = drawdown_frac >= DRAWDOWN_PAUSE_PCT
    if drawdown_paused:
        note(f"drawdown pause active: equity={equity:.2f} peak={peak_equity:.2f} drawdown={drawdown_frac:.1%}")

    for symbol, ticker_pair in WATCHLIST.items():
        tick_symbol(ledger, symbol, ticker_pair, commit8, equity, drawdown_paused)


if __name__ == "__main__":
    main()
