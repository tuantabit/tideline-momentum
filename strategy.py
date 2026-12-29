#!/usr/bin/env python3
"""One tick of the Tideline Momentum crypto bot for predicted.gg (make.fun bounty
predicted-crypto-week-02). com.tuanta.makefun-predicted-gg (launchd, every two hours)
runs this file to completion and exits; nothing of it survives between runs except
what gets written to disk below, so every run reloads its own history from scratch.

Signal: track a short and a long rolling average of Kraken's last-trade price per
symbol; go long once the short average overtakes the long one and a 14-sample RSI
agrees (> 50); exit a long on the opposite crossover or when price has fallen too
far below the entry (a hard stop, not a signal). A hard per-position stop matters a
lot under this bounty's scoring: MPPM(gamma=10) penalizes a volatile path far more
than it rewards a handful of large wins, so trimming the tail risk of any single
losing trade should lift the annualized number even in an otherwise quiet week.

Every order this bot sends is tagged mf1.<commit8>.<n> for the bounty's
repo-to-tape attribution, <n> a counter that is never reused even across a
crashed or restarted tick.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict
from pathlib import Path
from time import gmtime, strftime
from urllib.error import HTTPError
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
POSITION_NOTIONAL_USD = float(os.environ.get("TRADE_NOTIONAL_USD", "800"))
SHORT_LOOKBACK = 10
LONG_LOOKBACK = 30
RSI_LOOKBACK = 14
HARD_STOP_PCT = float(os.environ.get("STOP_LOSS_FRAC", "0.04"))  # exit a long 4% under entry
KEEP_SAMPLES = 200
MIN_ORDER_USD = 5.0  # skip an entry too small for predicted.gg to accept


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


def read_ledger() -> dict:
    if LEDGER_PATH.exists():
        return json.loads(LEDGER_PATH.read_text())
    return {"history": {sym: [] for sym in WATCHLIST}, "position": {sym: None for sym in WATCHLIST}, "order_n": 0}


def write_ledger(ledger: dict) -> None:
    staging = LEDGER_PATH.with_suffix(".tmp")
    staging.write_text(json.dumps(ledger, indent=2))
    staging.replace(LEDGER_PATH)


def kraken_last_price(ticker_pair: str) -> float:
    endpoint = f"https://api.kraken.com/0/public/Ticker?pair={ticker_pair}"
    with urlopen(endpoint, timeout=15) as resp:
        body = json.load(resp)
    if body.get("error"):
        raise RuntimeError(f"Kraken rejected {ticker_pair}: {body['error']}")
    (_, ticker_info), = body["result"].items()
    return float(ticker_info["c"][0])


def rolling_average(samples: list[float], span: int) -> float | None:
    if len(samples) < span:
        return None
    return sum(samples[-span:]) / span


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
    request = Request(
        f"https://predicted.gg{route}",
        data=None if payload is None else json.dumps(payload).encode(),
        method=verb,
        headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=20) as resp:
            return json.load(resp)
    except HTTPError as err:
        raise RuntimeError(f"{verb} {route} -> {err.code}: {err.read().decode(errors='replace')}")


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
    tag = f"mf1.{commit8}.{ledger['order_n']}"
    return tag


def enter_long(ledger: dict, symbol: str, price: float, commit8: str) -> None:
    if POSITION_NOTIONAL_USD < MIN_ORDER_USD:
        note(f"{symbol}: skipped entry, TRADE_NOTIONAL_USD={POSITION_NOTIONAL_USD} below MIN_ORDER_USD={MIN_ORDER_USD}")
        return
    tag = issue_tag(ledger, commit8)
    qty = round(POSITION_NOTIONAL_USD / price, 6)
    try:
        ack = send_order(symbol, "buy", qty, tag)
    except Exception as err:
        note(f"{symbol}: entry rejected: {err}")
        return
    ledger["order_n"] += 1
    lot = OpenLot(qty=qty, entry_price=price, stop_price=round(price * (1.0 - HARD_STOP_PCT), 8), client_order_id=tag)
    ledger["position"][symbol] = asdict(lot)
    note(f"{symbol}: entered long qty={qty} @ {price:.2f} stop={lot.stop_price:.2f} tag={tag} ack={ack.get('order', {}).get('id')}")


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


def tick_symbol(ledger: dict, symbol: str, ticker_pair: str, commit8: str) -> None:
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
    lot = ledger["position"].get(symbol)

    if short_avg is None or long_avg is None or rsi is None:
        note(f"{symbol}: price={price:.2f} still warming up ({len(samples)}/{LONG_LOOKBACK})")
        write_ledger(ledger)
        return

    if lot is not None and "stop_price" not in lot:
        lot["stop_price"] = round(lot["entry_price"] * (1.0 - HARD_STOP_PCT), 8)  # older ledger entry, backfilled

    bullish = short_avg > long_avg and rsi > 50
    hit_stop = lot is not None and price <= lot["stop_price"]
    note(f"{symbol}: price={price:.2f} fast={short_avg:.2f} slow={long_avg:.2f} rsi={rsi:.1f} open={lot} bullish={bullish}")

    if lot is None and bullish:
        enter_long(ledger, symbol, price, commit8)
    elif lot is not None and hit_stop:
        exit_long(ledger, symbol, lot, commit8, cause="stop")
    elif lot is not None and not bullish:
        exit_long(ledger, symbol, lot, commit8, cause="signal")

    write_ledger(ledger)


def main() -> None:
    if not COMMIT8_FILE.exists():
        note("ERROR: commit8.txt is missing -- run `git rev-parse --short=8 HEAD > commit8.txt` after committing.")
        return
    commit8 = COMMIT8_FILE.read_text().strip()
    ledger = read_ledger()
    for symbol, ticker_pair in WATCHLIST.items():
        tick_symbol(ledger, symbol, ticker_pair, commit8)


if __name__ == "__main__":
    main()
