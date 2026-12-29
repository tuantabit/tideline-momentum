#!/usr/bin/env python3
"""Live crypto race bot for predicted.gg (make.fun bounty predicted-crypto-week-02).

Run periodically (every ~2h) by the launchd job com.tuanta.makefun-predicted-gg.
Each run: fetch fresh Kraken quotes, update rolling price history, compute
SMA(10)/SMA(30) crossover + RSI(14) filter per symbol, and place/close a
long position via predicted.gg's order API when the signal changes. All
race orders are tagged client_order_id=mf1.<commit8>.<n> per the bounty spec.

State (positions, price history, order counter) persists in state.json next
to this script so a restart (or a new launchd tick) picks up where the last
run left off -- no in-memory state survives between invocations.
"""
import json
import os
import pathlib
import urllib.request
import urllib.error
from datetime import datetime, timezone

HERE = pathlib.Path(__file__).resolve().parent
STATE_PATH = HERE / "state.json"
LOG_PATH = HERE / "strategy.log"
API_KEY_PATH = pathlib.Path.home() / ".config/makefun-bounty/predicted-gg/api_key"
COMMIT8_PATH = HERE / "commit8.txt"

SYMBOLS = {
    # predicted.gg symbol -> kraken public ticker pair
    "BTC-USD": "XBTUSD",
    "ETH-USD": "ETHUSD",
    "SOL-USD": "SOLUSD",
}
NOTIONAL_USD = 800.0
SHORT_N, LONG_N = 10, 30
RSI_N = 14
MAX_HISTORY = 200


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"{ts} {msg}"
    print(line)
    with open(LOG_PATH, "a") as f:
        f.write(line + "\n")


def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {"history": {s: [] for s in SYMBOLS}, "position": {s: None for s in SYMBOLS}, "order_n": 0}


def save_state(state):
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, STATE_PATH)


def fetch_kraken_price(pair):
    url = f"https://api.kraken.com/0/public/Ticker?pair={pair}"
    with urllib.request.urlopen(url, timeout=15) as r:
        data = json.load(r)
    if data.get("error"):
        raise RuntimeError(f"Kraken error for {pair}: {data['error']}")
    (result_key, ticker), = data["result"].items()
    return float(ticker["c"][0])  # last trade price


def sma(series, n):
    if len(series) < n:
        return None
    return sum(series[-n:]) / n


def rsi(series, n):
    if len(series) < n + 1:
        return None
    gains, losses = [], []
    for i in range(-n, 0):
        delta = series[i] - series[i - 1]
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains) / n
    avg_loss = sum(losses) / n
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def api_request(path, method="GET", body=None):
    api_key = API_KEY_PATH.read_text().strip()
    url = f"https://predicted.gg{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        err_body = e.read().decode(errors="replace")
        raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {err_body}")


def place_order(symbol, side, qty, client_order_id):
    body = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": side,
        "qty": f"{qty:.8f}",
        "type": "market",
        "time_in_force": "gtc",
    }
    return api_request("/v1/orders", "POST", body)


def main():
    if not COMMIT8_PATH.exists():
        log("ERROR: commit8.txt missing -- run `git rev-parse --short=8 HEAD > commit8.txt` after committing the repo, before the first live tick.")
        return
    commit8 = COMMIT8_PATH.read_text().strip()

    state = load_state()
    for symbol, kraken_pair in SYMBOLS.items():
        try:
            price = fetch_kraken_price(kraken_pair)
        except Exception as e:
            log(f"{symbol}: quote fetch failed: {e}")
            continue

        hist = state["history"].setdefault(symbol, [])
        hist.append(price)
        if len(hist) > MAX_HISTORY:
            hist[:] = hist[-MAX_HISTORY:]

        short = sma(hist, SHORT_N)
        long_ = sma(hist, LONG_N)
        r = rsi(hist, RSI_N)
        pos = state["position"].get(symbol)

        if short is None or long_ is None or r is None:
            log(f"{symbol}: price={price:.2f} warming up history ({len(hist)}/{LONG_N} bars)")
            continue

        want_long = short > long_ and r > 50
        log(f"{symbol}: price={price:.2f} sma{SHORT_N}={short:.2f} sma{LONG_N}={long_:.2f} rsi={r:.1f} position={pos} want_long={want_long}")

        if want_long and pos is None:
            qty = round(NOTIONAL_USD / price, 6)
            n = state["order_n"]
            coid = f"mf1.{commit8}.{n}"
            try:
                resp = place_order(symbol, "buy", qty, coid)
                state["order_n"] = n + 1
                state["position"][symbol] = {"qty": qty, "entry_price": price, "client_order_id": coid}
                log(f"{symbol}: OPENED long qty={qty} coid={coid} order_id={resp.get('order', {}).get('id')}")
            except Exception as e:
                log(f"{symbol}: open order failed: {e}")

        elif not want_long and pos is not None:
            qty = pos["qty"]
            n = state["order_n"]
            coid = f"mf1.{commit8}.{n}"
            try:
                resp = place_order(symbol, "sell", qty, coid)
                state["order_n"] = n + 1
                state["position"][symbol] = None
                log(f"{symbol}: CLOSED long qty={qty} coid={coid} order_id={resp.get('order', {}).get('id')}")
            except Exception as e:
                log(f"{symbol}: close order failed: {e}")

        save_state(state)


if __name__ == "__main__":
    main()
