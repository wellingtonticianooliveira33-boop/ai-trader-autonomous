
import os
import time
import math
import threading
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, render_template

app = Flask(__name__)

APP_VERSION = "1.2.2"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]

KRAKEN_URL = "https://api.kraken.com/0/public/OHLC"

KRAKEN_PAIRS = {
    "BTCUSDT": "XBTUSDT",
    "ETHUSDT": "ETHUSDT",
    "SOLUSDT": "SOLUSDT",
}

POLL_SECONDS = 15
STARTING_BALANCE = 10000.0

# Gerenciamento de risco: simulação sem ordens reais.
RISK_PER_TRADE = 0.005
MAX_POSITION_NOTIONAL = 0.10
MAX_TOTAL_NOTIONAL = 0.20

lock = threading.RLock()
cycle_lock = threading.Lock()
worker_guard = threading.Lock()
wake_event = threading.Event()

worker = None

state = {
    "running": False,
    "balance": STARTING_BALANCE,
    "realized_pnl": 0.0,
    "positions": {},
    "trades": [],
    "signals": {},
    "last_processed_candle": {},
    "last_update": None,
    "last_error": None,
    "cycles": 0,
    "engine_stage": "INICIALIZANDO",
    "engine_heartbeat": None,
}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def valid_number(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def fetch_candles(symbol, interval=1, limit=100):
    pair = KRAKEN_PAIRS[symbol]

    response = requests.get(
        KRAKEN_URL,
        params={"pair": pair, "interval": interval},
        timeout=15,
        headers={"User-Agent": f"AI-Trader-Autonomous/{APP_VERSION}"},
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

    # Utiliza somente candles fechados.
    rows = result[pair_key][:-1][-limit:]

    if len(rows) < 30:
        raise ValueError("Histórico insuficiente de candles.")

    candles = []

    for row in rows:
        open_ms = int(float(row[0]) * 1000)

        candle = {
            "open_time": open_ms,
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[6]),
            "close_time": open_ms + interval * 60000,
        }

        if not all(valid_number(v) for v in candle.values()):
            raise ValueError("Candlestick contém valor inválido.")

        candles.append(candle)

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

        trs.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous_close),
            abs(current["low"] - previous_close),
        ))

    return sum(trs[-period:]) / period


def analyze_symbol(symbol):
    candles = fetch_candles(symbol)

    closes = [c["close"] for c in candles]

    fast = ema(closes, 9)
    slow = ema(closes, 21)
    momentum = rsi(closes, 14)
    volatility = atr(candles, 14)

    last = candles[-1]
    price = last["close"]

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
        "high": last["high"],
        "low": last["low"],
        "ema9": fast,
        "ema21": slow,
        "rsi": momentum,
        "atr": volatility,
        "signal": signal,
        "reason": reason,
        "candle_time": last["close_time"],
        "updated": now_iso(),
    }


def unrealized_pnl_locked():
    total = 0.0

    for symbol, pos in state["positions"].items():
        current = state["signals"].get(
            symbol, {}
        ).get("price", pos["entry"])

        pnl = (current - pos["entry"]) * pos["quantity"]

        if pos["side"] == "SHORT":
            pnl = -pnl

        total += pnl

    return total


def exposure_locked():
    return sum(
        p["entry"] * p["quantity"]
        for p in state["positions"].values()
    )


def equity_locked():
    reserved = sum(
        p["margin"] for p in state["positions"].values()
    )

    return (
        state["balance"]
        + reserved
        + unrealized_pnl_locked()
    )


def close_position_locked(symbol, price, reason):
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
        "quantity": pos["quantity"],
        "notional": pos["margin"],
        "risk_amount": pos["risk_amount"],
        "pnl": pnl,
        "reason": reason,
        "closed_at": now_iso(),
    })

    state["trades"] = state["trades"][:50]


def process_analysis(analysis):
    symbol = analysis["symbol"]

    with lock:
        if not state["running"]:
            return

        state["signals"][symbol] = analysis

        candle_time = analysis["candle_time"]

        if state["last_processed_candle"].get(symbol) == candle_time:
            return

        state["last_processed_candle"][symbol] = candle_time

        price = analysis["price"]
        high = analysis["high"]
        low = analysis["low"]

        if not all(valid_number(v) for v in (price, high, low)):
            return

        pos = state["positions"].get(symbol)

        # Gerenciamento de posição existente.
        if pos:
            if pos["side"] == "LONG":
                if low <= pos["stop"]:
                    close_position_locked(
                        symbol, pos["stop"], "STOP LOSS"
                    )

                elif high >= pos["target"]:
                    close_position_locked(
                        symbol, pos["target"], "TAKE PROFIT"
                    )

                elif analysis["signal"] == "VENDA":
                    close_position_locked(
                        symbol, price, "SINAL CONTRÁRIO"
                    )

            else:
                if high >= pos["stop"]:
                    close_position_locked(
                        symbol, pos["stop"], "STOP LOSS"
                    )

                elif low <= pos["target"]:
                    close_position_locked(
                        symbol, pos["target"], "TAKE PROFIT"
                    )

                elif analysis["signal"] == "COMPRA":
                    close_position_locked(
                        symbol, price, "SINAL CONTRÁRIO"
                    )

            return

        if analysis["signal"] not in ("COMPRA", "VENDA"):
            return

        if price <= 0 or analysis["atr"] <= 0:
            return

        equity = equity_locked()

        if equity <= 0 or state["balance"] <= 0:
            return

        # Risco financeiro máximo planejado para a entrada.
        risk_budget = equity * RISK_PER_TRADE

        stop_distance = max(
            analysis["atr"] * 1.5,
            price * 0.001
        )

        if stop_distance <= 0:
            return

        risk_quantity = risk_budget / stop_distance

        # Limites de exposição.
        current_exposure = exposure_locked()

        available_exposure = max(
            0.0,
            equity * MAX_TOTAL_NOTIONAL - current_exposure
        )

        max_position = equity * MAX_POSITION_NOTIONAL

        notional = min(
            risk_quantity * price,
            max_position,
            available_exposure,
            state["balance"],
        )

        if notional <= 0:
            return

        quantity = notional / price
        actual_risk = quantity * stop_distance

        if not valid_number(quantity) or quantity <= 0:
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

        if stop <= 0 or target <= 0:
            return

        # Reserva o capital utilizado pela posição simulada.
        state["balance"] -= notional

        state["positions"][symbol] = {
            "symbol": symbol,
            "side": side,
            "entry": price,
            "quantity": quantity,
            "margin": notional,
            "notional": notional,
            "risk_amount": actual_risk,
            "risk_pct": (
                actual_risk / equity * 100
                if equity > 0 else 0
            ),
            "stop": stop,
            "target": target,
            "opened_at": now_iso(),
        }


def run_cycle():
    if not cycle_lock.acquire(blocking=False):
        return

    errors = []

    try:
        with lock:
            if not state["running"]:
                return

            state["engine_stage"] = "INICIANDO CICLO"
            state["engine_heartbeat"] = now_iso()

        for symbol in SYMBOLS:
            with lock:
                if not state["running"]:
                    break

                state["engine_stage"] = f"ANALISANDO {symbol}"
                state["engine_heartbeat"] = now_iso()

            try:
                analysis = analyze_symbol(symbol)
                process_analysis(analysis)

            except Exception as exc:
                errors.append(
                    f"{symbol}: {str(exc)[:150]}"
                )

        with lock:
            state["cycles"] += 1
            state["last_update"] = now_iso()
            state["engine_heartbeat"] = now_iso()

            state["last_error"] = (
                " | ".join(errors) if errors else None
            )

            state["engine_stage"] = (
                "CICLO CONCLUÍDO COM ERROS"
                if errors else "CICLO CONCLUÍDO"
            )

    except Exception as exc:
        with lock:
            state["last_error"] = (
                f"Erro no ciclo: {str(exc)[:200]}"
            )
            state["engine_stage"] = "ERRO NO CICLO"
            state["engine_heartbeat"] = now_iso()

    finally:
        cycle_lock.release()


def background_engine():
    while True:
        try:
            with lock:
                state["engine_stage"] = "AGUARDANDO INICIALIZAÇÃO"
                state["engine_heartbeat"] = now_iso()

            if not state["running"]:
                wake_event.wait(timeout=1)
                wake_event.clear()
                continue

            with lock:
                state["engine_stage"] = "EXECUTANDO ANÁLISE"
                state["engine_heartbeat"] = now_iso()

            run_cycle()

            wake_event.wait(timeout=POLL_SECONDS)
            wake_event.clear()

        except Exception as exc:
            with lock:
                state["last_error"] = (
                    f"Erro na thread: {str(exc)[:200]}"
                )
                state["engine_stage"] = "ERRO - TENTANDO NOVAMENTE"
                state["engine_heartbeat"] = now_iso()

            time.sleep(3)


def ensure_worker():
    global worker

    with worker_guard:
        if worker is None or not worker.is_alive():
            worker = threading.Thread(
                target=background_engine,
                daemon=True,
                name="trader-engine",
            )
            worker.start()

    return worker.is_alive()


def snapshot():
    with lock:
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

        reserved = sum(
            p["margin"] for p in state["positions"].values()
        )

        current_exposure = exposure_locked()
        equity = state["balance"] + reserved + unrealized

        open_risk = sum(
            p["risk_amount"] for p in state["positions"].values()
        )

        return {
            "running": state["running"],
            "engine": "AUTOMÁTICO EM SEGUNDO PLANO",
            "version": APP_VERSION,
            "mode": "SIMULAÇÃO",
            "balance": state["balance"],
            "equity": equity,
            "realized_pnl": state["realized_pnl"],
            "unrealized_pnl": unrealized,
            "reserved_capital": reserved,
            "current_exposure": current_exposure,
            "available_exposure": max(
                0.0,
                equity * MAX_TOTAL_NOTIONAL - current_exposure
            ),
            "open_risk": open_risk,
            "positions": positions,
            "signals": list(state["signals"].values()),
            "trades": state["trades"][:20],
            "last_update": state["last_update"],
            "last_error": state["last_error"],
            "cycles": state["cycles"],
            "symbols": SYMBOLS,
            "risk_per_trade_pct": RISK_PER_TRADE * 100,
            "max_position_pct": MAX_POSITION_NOTIONAL * 100,
            "max_total_exposure_pct": MAX_TOTAL_NOTIONAL * 100,
            "engine_stage": state["engine_stage"],
            "engine_heartbeat": state["engine_heartbeat"],
            "engine_thread_alive": (
                worker.is_alive() if worker else False
            ),
        }


@app.get("/")
def home():
    return render_template("index.html", symbols=SYMBOLS)


@app.get("/health")
def health():
    return jsonify({
        "ok": True,
        "app": "AI TRADER AUTONOMOUS",
        "version": APP_VERSION,
        "data_source": "Kraken",
        "mode": "SIMULAÇÃO",
        "engine": "background-thread",
        "engine_thread_alive": (
            worker.is_alive() if worker else False
        ),
    })


@app.get("/api/status")
def status():
    return jsonify(snapshot())


@app.post("/api/start")
def start():
    alive = ensure_worker()

    with lock:
        state["running"] = True
        state["last_error"] = None
        state["engine_stage"] = "COMANDO DE INICIALIZAÇÃO RECEBIDO"
        state["engine_heartbeat"] = now_iso()

    wake_event.set()

    return jsonify({
        "ok": True,
        "message": "Motor iniciado em modo simulado.",
        "worker_alive": alive,
    })


@app.post("/api/stop")
def stop():
    with lock:
        state["running"] = False
        state["engine_stage"] = "PAUSANDO MOTOR"
        state["engine_heartbeat"] = now_iso()

    wake_event.set()

    return jsonify({
        "ok": True,
        "message": "Motor pausado."
    })


@app.post("/api/reset")
def reset():
    # Evita reiniciar o saldo enquanto um ciclo está operando.
    with cycle_lock:
        with lock:
            state["running"] = False
            state["balance"] = STARTING_BALANCE
            state["realized_pnl"] = 0.0
            state["positions"] = {}
            state["trades"] = []
            state["signals"] = {}
            state["last_processed_candle"] = {}
            state["last_update"] = None
            state["last_error"] = None
            state["cycles"] = 0
            state["engine_stage"] = "SIMULAÇÃO REINICIADA"
            state["engine_heartbeat"] = now_iso()

    wake_event.set()

    return jsonify({
        "ok": True,
        "message": "Simulação reiniciada."
    })


@app.post("/api/tick")
def tick():
    run_cycle()
    return jsonify(snapshot())


# Inicializa a thread do motor.
ensure_worker()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=False,
    )
