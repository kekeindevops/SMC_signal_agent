"""
SMC Agent — Flask server on port 5001.
Receives TradingView webhook signals from the SMC Signal pine script,
applies confluence filters, and places trades on Robinhood Agentic.
"""

import asyncio
import logging
import sys
import threading
import time
from datetime import datetime

import pytz
from flask import Flask, jsonify, request

from trader import SMCTrader
import config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(f"{config.LOG_DIR}/smc_agent.log"),
    ],
)
log = logging.getLogger(__name__)

app    = Flask(__name__)
trader = SMCTrader()
ET     = pytz.timezone("America/New_York")


def _is_market_hours() -> bool:
    now = datetime.now(ET)
    if now.weekday() >= 5:
        return False
    market_open  = now.replace(hour=9, minute=30, second=0, microsecond=0)
    market_close = now.replace(hour=15, minute=45, second=0, microsecond=0)
    return market_open <= now <= market_close


# ── Webhook ────────────────────────────────────────────────────────────────────

@app.route("/webhook", methods=["POST"])
def webhook():
    data = request.get_json(force=True, silent=True)
    if not data:
        return jsonify({"status": "ignored", "reason": "empty payload"}), 200

    log.info("SMC webhook: %s", data)

    if not _is_market_hours():
        return jsonify({"status": "ignored", "reason": "outside market hours"}), 200

    signal    = str(data.get("signal", "")).upper().strip()
    symbol    = str(data.get("symbol", "")).upper().strip()

    try:
        close_price = float(data.get("close", 0))
        vwap        = float(data.get("vwap", 0))
        strength    = int(float(data.get("strength", 0)))
        confidence  = int(float(data.get("confidence", 0)))
        mtf_agree   = int(float(data.get("mtf_agree", 0)))
    except (ValueError, TypeError) as e:
        return jsonify({"status": "ignored", "reason": f"bad numeric field: {e}"}), 200

    if signal not in ("CALL", "PUT"):
        return jsonify({"status": "ignored", "reason": f"unknown signal: {signal}"}), 200

    result = asyncio.run(trader.process_signal(
        symbol, signal, close_price, vwap, strength, confidence, mtf_agree
    ))
    return jsonify(result), 200


# ── Status & control ───────────────────────────────────────────────────────────

@app.route("/status", methods=["GET"])
def status():
    return jsonify({
        "status":           "running",
        "strategy":         "SMC",
        "market_hours":     _is_market_hours(),
        "current_position": trader.current_position,
        "trades_today":     trader.trades_today,
        "done_for_day":     trader.done_for_day,
        "time_et":          datetime.now(ET).isoformat(),
    })


@app.route("/position", methods=["GET"])
def position():
    result = asyncio.run(trader.check_position())
    return jsonify(result)


@app.route("/close", methods=["POST"])
def close_position():
    result = asyncio.run(trader.close_position("manual close"))
    return jsonify(result)


# ── Position monitor ───────────────────────────────────────────────────────────

def _position_monitor():
    """Background thread: check open position every 30 seconds."""
    time.sleep(30)
    while True:
        time.sleep(30)
        try:
            if trader.current_position and _is_market_hours():
                result = asyncio.run(trader.check_position())
                log.info("SMC monitor: %s", result.get("status", "unknown"))
        except Exception as e:
            log.error("SMC monitor error: %s", e)


_monitor = threading.Thread(target=_position_monitor, daemon=True, name="smc-monitor")
_monitor.start()


if __name__ == "__main__":
    import os
    os.makedirs(config.LOG_DIR, exist_ok=True)
    log.info("SMC Agent starting on port %s", config.PORT)
    log.info("Max trade: $%s | Min strength: %s | Min confidence: %s%% | Min MTF: %s/5",
             config.MAX_TRADE_DOLLARS, config.MIN_STRENGTH,
             config.MIN_CONFIDENCE, config.MIN_MTF_AGREE)
    app.run(host="0.0.0.0", port=config.PORT, debug=False)
