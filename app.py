import os
import time
import threading
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, render_template

app = Flask(__name__)

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]

KRAKEN_URL = "https://api.kraken.com/0/public/OHLC"

KRAKEN_PAIRS = {
    "BTCUSDT": "XBTUSDT",
    "ETHUSDT": "ETHUSDT",
    "SOLUSDT": "SOLUSDT",
}

POLL_SECONDS = 15
STARTING_BALANCE = 10000.0

lock = threading.RLock()

state = {
    "running": False,
    "balance": STARTING_BALANCE,
    "realized_pnl": 0.0,
    "positions": {},
    "trades": [],
    "signals": {},
    "last_update": None,
    "last_error": None,
    "starting_balance": STARTING_BALANCE,
    "cycles": 0,
}


def fetch_candles(symbol, interval=1, limit=100):
    pair = KRAKEN_PAIRS[symbol]

    response = requests.get(
        KRAKEN_URL,
        params={"pair": pair, "interval": interval},
        timeout=15,
        headers={"User-Agent": "AI-Trader-Autonomous/1.1"},
    )

    response.raise_for_status()

    data = response.json()

    if data.get("error"):
        raise ValueError("; ".join(data["error"]))

    result = data.get("result", {})
    pair_key = next(
        (key for key in result if key != "last"),
        None
    )

    if not pair_key:
        raise ValueError(f"Par {pair} não encontrado na Kraken.")

    rows = result[pair_key]

    # A última vela ainda está em formação.
    rows = rows[:-1]

    rows = rows[-limit:]

    if len(rows) < 30:
        raise ValueError("Histórico insuficiente de candles.")

    candles = []

    for row in rows:
        candles.append({
            "open_time": int(float(row[0]) * 1000),
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[6]),
            "close_time": int(float(row[0]) * 1000) + 60000,
        })

    return candles


def ema(values, period):
    if len(values) < period:
        return None

    alpha = 2 / (period + 1)
    result = sum(values[:period]) / period

    for value in values[period:]:
        result = alpha * value + (1 - alpha) * result

    return result


def rsi(values, period=14):
    if len(values) <= period:
        return None

    gains = []
    losses = []

    for i in range(1, len(values)):
        change = values[i] - values[i - 1]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (
            avg_gain * (period - 1) + gains[i]
        ) / period

        avg_loss = (
            avg_loss * (period - 1) + losses[i]
        ) / period

    if avg_loss == 0:
        return 100.0

    rs = avg_gain / avg_loss

    return 100 - (100 / (1 + rs))


def atr(candles, period=14):
    if len(candles) <= period:
        return None

    trs = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous_close = candles[i - 1]["close"]

        tr = max(
            current["high"] - current["low"],
            abs(current["high"] - previous_close),
            abs(current["low"] - previous_close),
        )

        trs.append(tr)

    return sum(trs[-period:]) / period


def analyze_symbol(symbol):
    candles = fetch_candles(symbol)

    closes = [c["close"] for c in candles]

    fast = ema(closes, 9)
    slow = ema(closes, 21)
    momentum = rsi(closes, 14)
    volatility = atr(candles, 14)

    price = closes[-1]

    if None in (fast, slow, momentum, volatility):
        raise ValueError("Indicadores insuficientes.")

    signal = "AGUARDAR"
    reason = "Condições de entrada não confirmadas."

    if fast > slow and 50 <= momentum <= 68:
        signal = "COMPRA"
        reason = "EMA 9 acima da EMA 21 e RSI favorável."

    elif fast < slow and 32 <= momentum <= 50:
        signal = "VENDA"
        reason = "EMA 9 abaixo da EMA 21 e RSI favorável."

    return {
        "symbol": symbol,
        "price": price,
        "ema9": fast,
        "ema21": slow,
        "rsi": momentum,
        "atr": volatility,
        "signal": signal,
        "reason": reason,
        "candle_time": candles[-1]["close_time"],
        "updated": datetime.now(timezone.utc).isoformat(),
    }


def close_position(symbol, price, reason):
    pos = state["positions"].pop(symbol, None)

    if not pos:
        return

    pnl = (price - pos["entry"]) * pos["quantity"]

    if pos["side"] == "SHORT":
        pnl = -pnl

    state["balance"] += pos["margin"] + pnl
    state["realized_pnl"] += pnl

    state["trades"].insert(0, {
        "symbol": symbol,
        "side": pos["side"],
        "entry": pos["entry"],
        "exit": price,
        "pnl": pnl,
        "reason": reason,
        "closed_at": datetime.now(timezone.utc).isoformat(),
    })

    state["trades"] = state["trades"][:50]


def process_market(symbol):
    analysis = analyze_symbol(symbol)

    state["signals"][symbol] = analysis

    pos = state["positions"].get(symbol)
    price = analysis["price"]

    if pos:
        if pos["side"] == "LONG":
            if price <= pos["stop"]:
                close_position(symbol, price, "STOP LOSS")

            elif price >= pos["target"]:
                close_position(symbol, price, "TAKE PROFIT")

            elif analysis["signal"] == "VENDA":
                close_position(symbol, price, "Sinal contrário")

        else:
            if price >= pos["stop"]:
                close_position(symbol, price, "STOP LOSS")

            elif price <= pos["target"]:
                close_position(symbol, price, "TAKE PROFIT")

            elif analysis["signal"] == "COMPRA":
                close_position(symbol, price, "Sinal contrário")

        return

    if analysis["signal"] not in ("COMPRA", "VENDA"):
        return

    equity = (
        state["balance"]
        + sum(p["margin"] for p in state["positions"].values())
    )

    risk_cash = equity * 0.01

    stop_distance = max(
        analysis["atr"] * 1.5,
        price * 0.001
    )

    quantity = risk_cash / stop_distance

    notional = quantity * price
    max_notional = equity * 0.10

    if notional > max_notional:
        quantity = max_notional / price
        notional = max_notional

    margin = notional

    if margin <= 0 or state["balance"] < margin:
        return

    side = (
        "LONG"
        if analysis["signal"] == "COMPRA"
        else "SHORT"
    )

    if side == "LONG":
        stop = price - stop_distance
        target = price + stop_distance * 2
    else:
        stop = price + stop_distance
        target = price - stop_distance * 2

    state["balance"] -= margin

    state["positions"][symbol] = {
        "symbol": symbol,
        "side": side,
        "entry": price,
        "quantity": quantity,
        "margin": margin,
        "stop": stop,
        "target": target,
        "opened_at": datetime.now(timezone.utc).isoformat(),
    }


def snapshot():
    positions = []
    unrealized = 0.0

    for symbol, pos in state["positions"].items():
        current = state["signals"].get(
            symbol, {}
        ).get("price", pos["entry"])

        pnl = (current - pos["entry"]) * pos["quantity"]

        if pos["side"] == "SHORT":
            pnl = -pnl

        unrealized += pnl

        positions.append({
            **pos,
            "current": current,
            "unrealized_pnl": pnl,
        })

    equity = (
        state["balance"]
        + sum(p["margin"] for p in state["positions"].values())
        + unrealized
    )

    return {
        "running": state["running"],
        "balance": state["balance"],
        "equity": equity,
        "realized_pnl": state["realized_pnl"],
        "unrealized_pnl": unrealized,
        "positions": positions,
        "signals": list(state["signals"].values()),
        "trades": state["trades"][:20],
        "last_update": state["last_update"],
        "last_error": state["last_error"],
        "cycles": state["cycles"],
        "mode": "SIMULAÇÃO",
        "symbols": SYMBOLS,
    }


@app.get("/")
def home():
    return render_template("index.html", symbols=SYMBOLS)


@app.get("/health")
def health():
    return jsonify({
        "ok": True,
        "app": "AI TRADER AUTONOMOUS",
        "version": "1.1.0",
        "data_source": "Kraken",
    })


@app.get("/api/status")
def status():
    with lock:
        return jsonify(snapshot())


@app.post("/api/start")
def start():
    with lock:
        state["running"] = True
        state["last_error"] = None

    return jsonify({
        "ok": True,
        "message": "Análise iniciada em modo simulado."
    })


@app.post("/api/stop")
def stop():
    with lock:
        state["running"] = False

    return jsonify({
        "ok": True,
        "message": "Análise pausada."
    })


@app.post("/api/reset")
def reset():
    with lock:
        state["running"] = False
        state["balance"] = STARTING_BALANCE
        state["realized_pnl"] = 0.0
        state["positions"] = {}
        state["trades"] = []
        state["signals"] = {}
        state["last_update"] = None
        state["last_error"] = None
        state["cycles"] = 0

    return jsonify({
        "ok": True,
        "message": "Simulação reiniciada."
    })


@app.post("/api/tick")
def tick():
    with lock:
        if not state["running"]:
            return jsonify(snapshot())

        errors = []

        for symbol in SYMBOLS:
            try:
                process_market(symbol)

            except Exception as exc:
                errors.append(
                    f"{symbol}: {str(exc)[:120]}"
                )

        state["cycles"] += 1
        state["last_update"] = datetime.now(
            timezone.utc
        ).isoformat()

        state["last_error"] = (
            " | ".join(errors) if errors else None
        )

        return jsonify(snapshot())


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=False
    )
