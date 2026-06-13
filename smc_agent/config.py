import os

# ── Robinhood ──────────────────────────────────────────────────────────────────
ROBINHOOD_USERNAME = os.environ.get("ROBINHOOD_USERNAME", "")
ROBINHOOD_PASSWORD = os.environ.get("ROBINHOOD_PASSWORD", "")
ROBINHOOD_ACCOUNT  = os.environ.get("ROBINHOOD_ACCOUNT", "513569905")

# ── Risk management ───────────────────────────────────────────────────────────
MAX_TRADE_DOLLARS  = 50
MIN_BUYING_POWER   = 20
MAX_TRADES_PER_DAY = 3

# ── Exit rules ────────────────────────────────────────────────────────────────
PROFIT_TARGET_35  = 0.35   # Sell first contract at +35%
TRAILING_TRIGGER  = 0.40   # Activate trailing stop on second contract at +40%
TRAILING_STOP_PCT = 0.10   # Exit if price drops 10% from peak
STOP_LOSS_PCT     = 0.40   # Safety stop at -40%

# ── Signal filters ─────────────────────────────────────────────────────────────
MIN_STRENGTH   = 75    # Minimum strength score (0–100)
MIN_CONFIDENCE = 80    # Minimum confidence % (0–100)
MIN_MTF_AGREE  = 4     # Minimum timeframes aligned out of 5 (5M/15M/1H/4H/D)

# ── Tradeable symbols ──────────────────────────────────────────────────────────
TRADEABLE_SYMBOLS = ["SPY", "QQQ", "IWM"]

# ── Server ────────────────────────────────────────────────────────────────────
PORT = 5001

# ── Paths ─────────────────────────────────────────────────────────────────────
LOG_DIR       = "/opt/smc_agent"
SIGNALS_LOG   = f"{LOG_DIR}/signals.csv"
TRADES_LOG    = f"{LOG_DIR}/trades.csv"
POSITION_FILE = f"{LOG_DIR}/position.json"
RH_PICKLE     = f"{LOG_DIR}/rh_session"
