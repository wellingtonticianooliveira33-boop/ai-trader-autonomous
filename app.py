import os
import time
import math
import threading
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)

APP_VERSION = "1.2.4"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
KRAKEN_URL = "https://api.kraken.com/0/public/OHLC"
KRAKEN_TICKER_URL = "https://api.kraken.com/0/public/Ticker"

KRAKEN_PAIRS = {
    "BTCUSDT": "XBTUSDT",
    "ETHUSDT": "ETHUSDT",
    "SOLUSDT": "SOLUSDT",
}

POLL_SECONDS = 15
STARTING_BALANCE = 10000.0

RISK_PER_TRADE = 0.005
MAX_POSITION_NOTIONAL = 0.10
MAX_TOTAL_NOTIONAL = 0.20

lock = threading.RLock()
cycle_lock = threading.Lock()
worker_guard = threading.Lock()
wake_event = threading.Event()
worker = None

DEFAULT_CONFIG = {
    "management_mode": "manual",
    "individual_target_mode": "fixed",
    "individual_stop_mode": "fixed",
    "individual_target_usd": 100.0,
    "individual_stop_usd": 30.0,
    "global_target_enabled": True,
    "global_stop_enabled": True,
    "global_target_usd": 100.0,
    "global_stop_usd": 30.0,
}

state = {
    "running": False,
    "balance": STARTING_BALANCE,
    "realized_pnl": 0.0,
    "positions": {},
    "trades": [],
    "signals": {},
    "live_prices": {},
    "ticker_updated": None,
    "last_processed_candle": {},
    "last_update": None,
    "last_error": None,
    "cycles": 0,
    "engine_stage": "INICIALIZANDO",
    "engine_heartbeat": None,
    "config": DEFAULT_CONFIG.copy(),
    "session_start_equity": STARTING_BALANCE,
    "global_locked": False,
    "global_reason": None,
    "session_pnl": 0.0,
}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def valid_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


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
    pair_key = next((key for key in result if key != "last"), None)

    if not pair_key:
        raise ValueError(f"Par {pair} não encontrado na Kraken.")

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

        if candle["low"] <= 0 or candle["close"] <= 0:
            raise ValueError("Preço inválido recebido.")

        candles.append(candle)

    return candles


def fetch_ticker_prices():
    """Obtém uma fotografia dos últimos preços dos três mercados."""
    pairs = ",".join(KRAKEN_PAIRS[s] for s in SYMBOLS)
    response = requests.get(
        KRAKEN_TICKER_URL,
        params={"pair": pairs},
        timeout=12,
        headers={"User-Agent": f"AI-Trader-Autonomous/{APP_VERSION}"},
    )
    response.raise_for_status()
    data = response.json()

    if data.get("error"):
        raise ValueError("; ".join(data["error"]))

    result = data.get("result", {})
    prices = {}

    for symbol in SYMBOLS:
        requested_pair = KRAKEN_PAIRS[symbol]
        pair_key = next(
            (key for key in result
             if key.upper() == requested_pair.upper()),
            None,
        )

        # Kraken pode devolver o nome normalizado do par, por isso
        # usamos também a correspondência sem pontuação como alternativa.
        if pair_key is None:
            normalize = lambda value: "".join(
                ch for ch in value.upper() if ch.isalnum()
            )
            wanted = normalize(requested_pair)
            pair_key = next(
                (key for key in result if normalize(key) == wanted),
                None,
            )

        if pair_key is None:
            raise ValueError(f"Ticker não retornou o par {requested_pair}.")

        ticker = result[pair_key]
        last_trade = ticker.get("c")

        if not isinstance(last_trade, (list, tuple)) or not last_trade:
            raise ValueError(f"Preço atual inválido para {symbol}.")

        price = float(last_trade[0])

        if not valid_number(price) or price <= 0:
            raise ValueError(f"Preço atual inválido para {symbol}.")

        prices[symbol] = price

    return prices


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
        "candle_close": price,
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


def current_price_locked(symbol, fallback=None):
    price = state["live_prices"].get(symbol)
    if valid_number(price) and price > 0:
        return price

    signal_price = state["signals"].get(symbol, {}).get("price")
    if valid_number(signal_price) and signal_price > 0:
        return signal_price

    return fallback if valid_number(fallback) and fallback > 0 else 0.0


def refresh_live_prices():
    prices = fetch_ticker_prices()

    with lock:
        state["live_prices"].update(prices)
        state["ticker_updated"] = now_iso()

    return prices


def unrealized_pnl_locked():
    total = 0.0

    for symbol, pos in state["positions"].items():
        current = current_price_locked(symbol, pos["entry"])
        pnl = (current - pos["entry"]) * pos["quantity"]

        if pos["side"] == "SHORT":
            pnl = -pnl

        total += pnl

    return total


def reserved_locked():
    return sum(p["margin"] for p in state["positions"].values())


def exposure_locked():
    return sum(
        p["entry"] * p["quantity"]
        for p in state["positions"].values()
    )


def equity_locked():
    return (
        state["balance"]
        + reserved_locked()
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
        "notional": pos["notional"],
        "risk_amount": pos["risk_amount"],
        "pnl": pnl,
        "reason": reason,
        "closed_at": now_iso(),
    })
    state["trades"] = state["trades"][:100]


def close_all_locked(reason):
    for symbol in list(state["positions"].keys()):
        pos = state["positions"].get(symbol)
        if not pos:
            continue

        price = current_price_locked(symbol, pos["entry"])
        close_position_locked(symbol, price, reason)


def check_global_limits_locked():
    if not state["running"] or state["global_locked"]:
        return False

    config = state["config"]
    session_pnl = equity_locked() - state["session_start_equity"]
    state["session_pnl"] = session_pnl
    reason = None

    if (
        config["global_target_enabled"]
        and session_pnl >= config["global_target_usd"]
    ):
        reason = "META GLOBAL ATINGIDA"
    elif (
        config["global_stop_enabled"]
        and session_pnl <= -config["global_stop_usd"]
    ):
        reason = "STOP LOSS GLOBAL ATINGIDO"

    if not reason:
        return False

    state["running"] = False
    state["global_locked"] = True
    state["global_reason"] = reason
    close_all_locked(reason)

    state["session_pnl"] = (
        equity_locked() - state["session_start_equity"]
    )
    state["engine_stage"] = reason
    state["engine_heartbeat"] = now_iso()
    state["last_update"] = now_iso()
    return True


def check_live_position_limits():
    """Verifica stops e alvos e retorna os símbolos encerrados."""
    closed = set()
    with lock:
        if not state["running"]:
            return closed
        for symbol, pos in list(state["positions"].items()):
            current = state["live_prices"].get(symbol)
            if not valid_number(current) or current <= 0:
                continue
            reason = None
            if pos["side"] == "LONG":
                if current <= pos["stop"]:
                    reason = "STOP LOSS (TICKER)"
                elif current >= pos["target"]:
                    reason = "TAKE PROFIT (TICKER)"
            else:
                if current >= pos["stop"]:
                    reason = "STOP LOSS (TICKER)"
                elif current <= pos["target"]:
                    reason = "TAKE PROFIT (TICKER)"
            if reason:
                close_position_locked(symbol, current, reason)
                closed.add(symbol)
                candle_time = state["signals"].get(symbol, {}).get("candle_time")
                if candle_time is not None:
                    state["last_processed_candle"][symbol] = candle_time
        check_global_limits_locked()
    return closed


def process_analysis(analysis, blocked=False):
    symbol = analysis["symbol"]

    with lock:
        if not state["running"]:
            return

        # Preserva os dados do candle fechado para os indicadores.
        # O preço ao vivo fica separado em state["live_prices"].
        state["signals"][symbol] = analysis

        if check_global_limits_locked():
            return

        candle_time = analysis["candle_time"]
        if state["last_processed_candle"].get(symbol) == candle_time:
            return

        state["last_processed_candle"][symbol] = candle_time

        if blocked:
            return

        price = analysis["price"]
        high = analysis["high"]
        low = analysis["low"]

        if not all(valid_number(v) for v in (price, high, low)):
            return

        pos = state["positions"].get(symbol)

        # Fallback pelo candle fechado: cobre movimentos que ocorreram
        # entre consultas, mas a ordem intr candle não é conhecida.
        if pos:
            close_reason = None
            close_price = price

            if pos["side"] == "LONG":
                if low <= pos["stop"]:
                    close_reason = "STOP LOSS (FAIXA DO CANDLE)"
                    close_price = pos["stop"]
                elif high >= pos["target"]:
                    close_reason = "TAKE PROFIT (FAIXA DO CANDLE)"
                    close_price = pos["target"]
                elif analysis["signal"] == "VENDA":
                    close_reason = "SINAL CONTRÁRIO"
            else:
                if high >= pos["stop"]:
                    close_reason = "STOP LOSS (FAIXA DO CANDLE)"
                    close_price = pos["stop"]
                elif low <= pos["target"]:
                    close_reason = "TAKE PROFIT (FAIXA DO CANDLE)"
                    close_price = pos["target"]
                elif analysis["signal"] == "COMPRA":
                    close_reason = "SINAL CONTRÁRIO"

            if close_reason:
                close_position_locked(symbol, close_price, close_reason)
                check_global_limits_locked()
            return

        if analysis["signal"] not in ("COMPRA", "VENDA"):
            return

        if price <= 0 or analysis["atr"] <= 0:
            return

        equity = equity_locked()
        if equity <= 0 or state["balance"] <= 0:
            return

        config = state["config"]
        risk_budget = equity * RISK_PER_TRADE
        auto_stop_distance = max(
            analysis["atr"] * 1.5,
            price * 0.001
        )

        if auto_stop_distance <= 0:
            return

        risk_quantity = risk_budget / auto_stop_distance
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
        if not valid_number(quantity) or quantity <= 0:
            return

        side = "LONG" if analysis["signal"] == "COMPRA" else "SHORT"

        if config["management_mode"] == "automatic":
            target_mode = "auto"
            stop_mode = "auto"
        elif config["management_mode"] == "manual":
            target_mode = "fixed"
            stop_mode = "fixed"
        else:
            target_mode = config["individual_target_mode"]
            stop_mode = config["individual_stop_mode"]

        if stop_mode == "fixed":
            stop_distance = config["individual_stop_usd"] / quantity
            actual_risk = config["individual_stop_usd"]
        else:
            stop_distance = auto_stop_distance
            actual_risk = quantity * stop_distance

        if target_mode == "fixed":
            target_distance = config["individual_target_usd"] / quantity
        else:
            target_distance = auto_stop_distance * 2

        if side == "LONG":
            stop = price - stop_distance
            target = price + target_distance
        else:
            stop = price + stop_distance
            target = price - target_distance

        if stop <= 0 or target <= 0:
            return

        state["balance"] -= notional
        state["positions"][symbol] = {
            "symbol": symbol,
            "side": side,
            "entry": price,
            "quantity": quantity,
            "margin": notional,
            "notional": notional,
            "risk_amount": actual_risk,
            "risk_pct": actual_risk / equity * 100,
            "stop": stop,
            "target": target,
            "target_amount": (
                config["individual_target_usd"]
                if target_mode == "fixed" else None
            ),
            "stop_amount": (
                config["individual_stop_usd"]
                if stop_mode == "fixed" else None
            ),
            "target_mode": target_mode,
            "stop_mode": stop_mode,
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
            state["engine_stage"] = "ATUALIZANDO PREÇOS AO VIVO"
            state["engine_heartbeat"] = now_iso()

        # Ticker é consultado uma vez por ciclo para os três ativos.
        closed = set()
        try:
            refresh_live_prices()
            closed = check_live_position_limits()
        except Exception as exc:
            errors.append(f"Ticker: {str(exc)[:140]}")


        for symbol in SYMBOLS:
            with lock:
                if not state["running"]:
                    break
                state["engine_stage"] = f"ANALISANDO {symbol}"
                state["engine_heartbeat"] = now_iso()

            try:
                analysis = analyze_symbol(symbol)
                process_analysis(analysis, blocked=symbol in closed)
            except Exception as exc:
                errors.append(f"{symbol}: {str(exc)[:140]}")

        with lock:
            # Confere novamente após a atualização dos sinais/candles.
            check_global_limits_locked()
            state["cycles"] += 1
            state["last_update"] = now_iso()
            state["engine_heartbeat"] = now_iso()
            state["last_error"] = " | ".join(errors) if errors else None

            if state["global_locked"]:
                state["engine_stage"] = state["global_reason"]
            elif state["running"]:
                state["engine_stage"] = (
                    "CICLO CONCLUÍDO COM AVISOS"
                    if errors else "CICLO CONCLUÍDO"
                )
            else:
                state["engine_stage"] = "MOTOR PAUSADO"

    except Exception as exc:
        with lock:
            state["last_error"] = f"Erro no ciclo: {str(exc)[:200]}"
            state["engine_stage"] = "ERRO NO CICLO"
            state["engine_heartbeat"] = now_iso()
    finally:
        cycle_lock.release()


def background_engine():
    while True:
        try:
            with lock:
                if not state["running"]:
                    if not state["global_locked"]:
                        state["engine_stage"] = "AGUARDANDO INICIALIZAÇÃO"
                    state["engine_heartbeat"] = now_iso()

            if not state["running"]:
                wake_event.wait(timeout=1)
                wake_event.clear()
                continue

            run_cycle()
            wake_event.wait(timeout=POLL_SECONDS)
            wake_event.clear()

        except Exception as exc:
            with lock:
                state["last_error"] = f"Erro na thread: {str(exc)[:200]}"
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


def validate_config(data):
    if not isinstance(data, dict):
        raise ValueError("Configuração inválida.")

    config = state["config"].copy()
    mode = data.get("management_mode", config["management_mode"])

    if mode not in ("manual", "automatic", "custom"):
        raise ValueError("Modo de gerenciamento inválido.")

    config["management_mode"] = mode

    for key in ("individual_target_mode", "individual_stop_mode"):
        value = data.get(key, config[key])
        if value not in ("fixed", "auto"):
            raise ValueError(f"Valor inválido: {key}")
        config[key] = value

    numeric_fields = (
        "individual_target_usd",
        "individual_stop_usd",
        "global_target_usd",
        "global_stop_usd",
    )

    for key in numeric_fields:
        value = data.get(key, config[key])
        if not valid_number(value) or value <= 0 or value > 100000000:
            raise ValueError(f"{key}: informe um valor positivo válido.")
        config[key] = float(value)

    for key in ("global_target_enabled", "global_stop_enabled"):
        value = data.get(key, config[key])
        if not isinstance(value, bool):
            raise ValueError(f"{key}: valor booleano inválido.")
        config[key] = value

    return config


def snapshot():
    with lock:
        positions = []
        unrealized = 0.0

        for symbol, pos in state["positions"].items():
            current = current_price_locked(symbol, pos["entry"])
            pnl = (current - pos["entry"]) * pos["quantity"]
            if pos["side"] == "SHORT":
                pnl = -pnl

            unrealized += pnl
            positions.append({
                **pos,
                "current": current,
                "unrealized_pnl": pnl,
            })

        reserved = reserved_locked()
        current_exposure = exposure_locked()
        equity = state["balance"] + reserved + unrealized
        state["session_pnl"] = equity - state["session_start_equity"]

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
            "live_prices": state["live_prices"].copy(),
            "ticker_updated": state["ticker_updated"],
            "poll_seconds": POLL_SECONDS,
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
            "engine_thread_alive": worker.is_alive() if worker else False,
            "config": state["config"].copy(),
            "session_start_equity": state["session_start_equity"],
            "session_pnl": state["session_pnl"],
            "global_locked": state["global_locked"],
            "global_reason": state["global_reason"],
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
        "data_source": "Kraken OHLC + Ticker público",
        "mode": "SIMULAÇÃO",
        "engine": "background-thread",
        "engine_thread_alive": worker.is_alive() if worker else False,
    })


@app.get("/api/status")
def status():
    return jsonify(snapshot())


@app.post("/api/config")
def update_config():
    try:
        data = request.get_json(silent=True) or {}
        with lock:
            config = validate_config(data)
            state["config"] = config

        return jsonify({
            "ok": True,
            "message": "Configuração atualizada.",
            "config": config,
        })
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.post("/api/start")
def start():
    alive = ensure_worker()

    with lock:
        if not state["running"]:
            state["global_locked"] = False
            state["global_reason"] = None
            state["session_start_equity"] = equity_locked()
            state["session_pnl"] = 0.0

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
        state["engine_stage"] = "MOTOR PAUSADO"
        state["engine_heartbeat"] = now_iso()

    wake_event.set()
    return jsonify({
        "ok": True,
        "message": "Motor pausado. Posições mantidas abertas."
    })


@app.post("/api/reset")
def reset():
    with cycle_lock:
        with lock:
            state["running"] = False
            state["balance"] = STARTING_BALANCE
            state["realized_pnl"] = 0.0
            state["positions"] = {}
            state["trades"] = []
            state["signals"] = {}
            state["live_prices"] = {}
            state["ticker_updated"] = None
            state["last_processed_candle"] = {}
            state["last_update"] = None
            state["last_error"] = None
            state["cycles"] = 0
            state["session_start_equity"] = STARTING_BALANCE
            state["session_pnl"] = 0.0
            state["global_locked"] = False
            state["global_reason"] = None
            state["engine_stage"] = "SIMULAÇÃO REINICIADA"
            state["engine_heartbeat"] = now_iso()

    wake_event.set()
    return jsonify({
        "ok": True,
        "message": "Simulação reiniciada. Configurações mantidas."
    })


@app.post("/api/tick")
def tick():
    run_cycle()
    return jsonify(snapshot())


ensure_worker()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=False,
    )
