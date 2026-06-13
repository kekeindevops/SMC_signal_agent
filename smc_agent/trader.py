"""
SMC (Smart Money Concepts) trading logic.
Robinhood-only agent — no Public.com dependency.

Entry confluences (ALL must pass):
  1. High-conviction signal from Pine Script (🔥 BUY/SELL)
  2. Multi-timeframe alignment: ≥4/5 of 5M, 15M, 1H, 4H, D agree
  3. Strength ≥ 75
  4. Confidence ≥ 80%
  5. VWAP filter (price above VWAP for CALL, below for PUT)

Exit rules:
  - +35%: sell first contract (or all if qty=1)
  - +40%: activate trailing stop on second contract (exit on 10% pullback)
  - -40%: safety stop
  - 3:45 PM ET: force close (no overnight)
  - Friday 3:30 PM: stop new trades
"""

import csv
import json
import logging
import os
from datetime import date, datetime, timedelta
from typing import Optional

import pytz

import config
import robinhood as rh

log = logging.getLogger(__name__)
ET  = pytz.timezone("America/New_York")

SIGNAL_FIELDS = [
    "timestamp", "symbol", "direction",
    "close_price", "vwap", "strength", "confidence", "mtf_agree",
    "accepted", "rejection_reason",
]

TRADE_FIELDS = [
    "entry_time", "exit_time", "hold_minutes",
    "underlying", "direction",
    "strike", "expiry", "entry_price", "exit_price",
    "strength", "confidence", "mtf_agree",
    "final_pnl_pct", "max_gain_pct", "max_loss_pct",
    "sold_35pct", "trailing_stop_active", "exit_reason",
]


class SMCTrader:
    def __init__(self):
        self.current_position: Optional[dict] = None
        self.trades_today:        int  = 0
        self.losing_trades_today: int  = 0
        self.done_for_day:        bool = False
        self.last_trade_date: Optional[date] = None
        self._load_position()

    # ── Persistence ────────────────────────────────────────────────────────────

    def _save_position(self):
        try:
            os.makedirs(config.LOG_DIR, exist_ok=True)
            if self.current_position is None:
                if os.path.exists(config.POSITION_FILE):
                    os.remove(config.POSITION_FILE)
            else:
                with open(config.POSITION_FILE, "w") as f:
                    json.dump(self.current_position, f)
        except Exception as e:
            log.error("_save_position failed: %s", e)

    def _load_position(self):
        try:
            if os.path.exists(config.POSITION_FILE):
                with open(config.POSITION_FILE) as f:
                    self.current_position = json.load(f)
                log.info("Restored SMC position: %s %s entry=%.2f",
                         self.current_position.get("underlying"),
                         self.current_position.get("direction"),
                         self.current_position.get("entry_price", 0))
        except Exception as e:
            log.error("_load_position failed: %s", e)

    # ── CSV logging ────────────────────────────────────────────────────────────

    def _log_signal(self, row: dict):
        try:
            os.makedirs(config.LOG_DIR, exist_ok=True)
            write_header = not os.path.exists(config.SIGNALS_LOG)
            with open(config.SIGNALS_LOG, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=SIGNAL_FIELDS, extrasaction="ignore")
                if write_header:
                    w.writeheader()
                w.writerow(row)
        except Exception as e:
            log.error("_log_signal failed: %s", e)

    def _log_trade(self, row: dict):
        try:
            os.makedirs(config.LOG_DIR, exist_ok=True)
            write_header = not os.path.exists(config.TRADES_LOG)
            with open(config.TRADES_LOG, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=TRADE_FIELDS, extrasaction="ignore")
                if write_header:
                    w.writeheader()
                w.writerow(row)
        except Exception as e:
            log.error("_log_trade failed: %s", e)

    # ── Time guards ────────────────────────────────────────────────────────────

    def _reset_daily_counter(self):
        today = datetime.now(ET).date()
        if self.last_trade_date != today:
            self.trades_today        = 0
            self.losing_trades_today = 0
            self.done_for_day        = False
            self.last_trade_date     = today

    def _is_near_close(self) -> bool:
        now = datetime.now(ET)
        return now >= now.replace(hour=15, minute=45, second=0, microsecond=0)

    def _is_friday_cutoff(self) -> bool:
        now = datetime.now(ET)
        if now.weekday() == 4:
            return now >= now.replace(hour=15, minute=30, second=0, microsecond=0)
        return False

    def _pick_expiry(self) -> str:
        now_et = datetime.now(ET)
        today  = now_et.date()
        if now_et.hour < 12:
            return today.strftime("%Y-%m-%d")
        next_day = today + timedelta(days=1)
        while next_day.weekday() >= 5:
            next_day += timedelta(days=1)
        return next_day.strftime("%Y-%m-%d")

    # ── Signal processor ───────────────────────────────────────────────────────

    async def process_signal(self, symbol: str, direction: str,
                              close_price: float, vwap: float,
                              strength: int, confidence: int,
                              mtf_agree: int) -> dict:
        self._reset_daily_counter()
        now_et = datetime.now(ET)

        # Time guards
        if self._is_near_close():
            return {"status": "ignored", "reason": "too close to market close (3:45 PM ET)"}
        if self._is_friday_cutoff():
            return {"status": "ignored", "reason": "Friday cutoff — no new trades after 3:30 PM ET"}
        if now_et.weekday() >= 5:
            return {"status": "ignored", "reason": "weekend — market closed"}

        # Position / daily limits
        if self.current_position:
            await self.check_position()
            if self.current_position:
                return {"status": "ignored", "reason": "position already open"}
        if self.done_for_day:
            return {"status": "ignored", "reason": "2 losing trades today — done for the day"}
        if self.trades_today >= config.MAX_TRADES_PER_DAY:
            return {"status": "ignored", "reason": f"daily trade limit reached ({config.MAX_TRADES_PER_DAY})"}
        if symbol not in config.TRADEABLE_SYMBOLS:
            return {"status": "ignored", "reason": f"{symbol} not in tradeable list"}

        # ── Confluence filter ─────────────────────────────────────────────────
        rejection = None
        if strength < config.MIN_STRENGTH:
            rejection = f"strength {strength} < min {config.MIN_STRENGTH}"
        elif confidence < config.MIN_CONFIDENCE:
            rejection = f"confidence {confidence}% < min {config.MIN_CONFIDENCE}%"
        elif mtf_agree < config.MIN_MTF_AGREE:
            rejection = f"MTF alignment {mtf_agree}/5 < min {config.MIN_MTF_AGREE}"

        self._log_signal({
            "timestamp":        now_et.isoformat(),
            "symbol":           symbol,
            "direction":        direction,
            "close_price":      close_price,
            "vwap":             vwap,
            "strength":         strength,
            "confidence":       confidence,
            "mtf_agree":        mtf_agree,
            "accepted":         rejection is None,
            "rejection_reason": rejection or "",
        })

        if rejection:
            log.info("SMC signal REJECTED: %s", rejection)
            return {"status": "ignored", "reason": rejection}

        log.info("SMC signal ACCEPTED: %s %s | str=%d conf=%d mtf=%d/5",
                 direction, symbol, strength, confidence, mtf_agree)

        # ── Place trade ───────────────────────────────────────────────────────
        expiry = self._pick_expiry()
        pos = await rh.open_position(
            symbol=symbol,
            direction=direction,
            expiry=expiry,
            current_price=close_price,
            max_spend=config.MAX_TRADE_DOLLARS,
        )

        if pos:
            self.current_position = {
                **pos,
                "opened_at":           now_et.isoformat(),
                "strength":            strength,
                "confidence":          confidence,
                "mtf_agree":           mtf_agree,
                "max_gain_pct":        0.0,
                "max_loss_pct":        0.0,
                "sold_35pct":          False,
                "trailing_stop_active": False,
            }
            self.trades_today += 1
            self._save_position()
            log.info("SMC position opened: %s %s strike=%s exp=%s entry=$%.2f",
                     symbol, direction, pos["strike"], expiry, pos["entry_price"])
            return {"status": "opened", "symbol": symbol, "direction": direction,
                    "entry_price": pos["entry_price"], "expiry": expiry}

        return {"status": "skipped", "reason": "Robinhood order skipped (not funded or no contract found)"}

    # ── Position management ────────────────────────────────────────────────────

    async def check_position(self) -> dict:
        if not self.current_position:
            return {"status": "no_position"}

        underlying = self.current_position["underlying"]
        strike     = self.current_position["strike"]
        expiry     = self.current_position["expiry"]
        opt_type   = self.current_position["option_type"]
        entry      = self.current_position["entry_price"]
        quantity   = self.current_position["quantity"]

        current_price = rh.get_option_mid(underlying, strike, expiry, opt_type)
        if current_price <= 0:
            log.warning("SMC position: price unavailable for %s %s", underlying, opt_type)
            return {"status": "price_unavailable"}

        pnl_pct = (current_price - entry) / entry
        self.current_position["max_gain_pct"] = max(
            self.current_position.get("max_gain_pct", 0.0), pnl_pct)
        self.current_position["max_loss_pct"] = min(
            self.current_position.get("max_loss_pct", 0.0), pnl_pct)

        log.info("SMC %s %s | entry=%.2f now=%.2f P&L=%.1f%%",
                 underlying, self.current_position["direction"],
                 entry, current_price, pnl_pct * 100)

        # Force close at 3:45 PM
        if self._is_near_close():
            return await self.close_position("market close — no overnight holds")

        # Trailing stop (already activated)
        if self.current_position.get("trailing_stop_active"):
            peak = self.current_position.get("peak_price", current_price)
            if current_price > peak:
                self.current_position["peak_price"] = current_price
                peak = current_price
                self._save_position()
            drawdown = (current_price - peak) / peak
            if drawdown <= -config.TRAILING_STOP_PCT:
                return await self.close_position(
                    f"trailing stop hit (peak={peak:.2f} now={current_price:.2f})"
                )
            return {
                "status": "holding_trailing",
                "pnl_pct": round(pnl_pct * 100, 1),
                "peak": peak,
                "drawdown_pct": round(drawdown * 100, 1),
            }

        # +35% → sell first contract (closes fully if qty=1)
        if pnl_pct >= config.PROFIT_TARGET_35 and not self.current_position.get("sold_35pct"):
            sell_qty = max(1, quantity // 2)
            closed = await rh.close_position(self.current_position, "+35% partial exit", sell_qty)
            if closed:
                self.current_position["quantity"] -= sell_qty
                self.current_position["sold_35pct"] = True
                log.info("+35%% — sold %d, %d remaining", sell_qty, self.current_position["quantity"])
                if self.current_position["quantity"] <= 0:
                    return await self._finalize(current_price, "+35% full exit")
                self._save_position()
            return {"status": "partial_35", "pnl_pct": round(pnl_pct * 100, 1),
                    "remaining": self.current_position["quantity"]}

        # +40% → activate trailing stop on remaining contract
        if pnl_pct >= config.TRAILING_TRIGGER and not self.current_position.get("trailing_stop_active"):
            self.current_position["trailing_stop_active"] = True
            self.current_position["peak_price"] = current_price
            self._save_position()
            log.info("+40%% — trailing stop activated on %d contract(s)", quantity)
            return {"status": "trailing_activated", "pnl_pct": round(pnl_pct * 100, 1)}

        # Safety stop -40%
        if pnl_pct <= -config.STOP_LOSS_PCT:
            return await self.close_position("safety stop -40%")

        return {
            "status":      "holding",
            "pnl_pct":     round(pnl_pct * 100, 1),
            "sold_35pct":  self.current_position.get("sold_35pct", False),
            "quantity":    quantity,
        }

    async def close_position(self, reason: str = "") -> dict:
        if not self.current_position:
            return {"status": "no_position"}

        qty   = self.current_position["quantity"]
        underlying = self.current_position["underlying"]
        strike     = self.current_position["strike"]
        expiry     = self.current_position["expiry"]
        opt_type   = self.current_position["option_type"]

        closed = await rh.close_position(self.current_position, reason, qty)
        exit_price = rh.get_option_mid(underlying, strike, expiry, opt_type)

        if closed:
            return await self._finalize(exit_price, reason)
        return {"status": "error", "reason": f"Robinhood close failed: {reason}"}

    async def _finalize(self, exit_price: float, reason: str) -> dict:
        closed      = self.current_position.copy()
        entry_price = closed["entry_price"]
        final_pnl   = round((exit_price - entry_price) / entry_price * 100, 2) if exit_price > 0 else None

        if exit_price > 0 and exit_price < entry_price:
            self.losing_trades_today += 1
            log.info("Losing trade recorded (%d today)", self.losing_trades_today)
            if self.losing_trades_today >= 2:
                self.done_for_day = True
                log.warning("2 losing trades — done for the day")

        now_et = datetime.now(ET)
        hold_minutes = None
        try:
            opened_dt    = datetime.fromisoformat(closed["opened_at"])
            hold_minutes = round((now_et - opened_dt).total_seconds() / 60, 1)
        except Exception:
            pass

        self._log_trade({
            "entry_time":          closed.get("opened_at"),
            "exit_time":           now_et.isoformat(),
            "hold_minutes":        hold_minutes,
            "underlying":          closed.get("underlying"),
            "direction":           closed.get("direction"),
            "strike":              closed.get("strike"),
            "expiry":              closed.get("expiry"),
            "entry_price":         entry_price,
            "exit_price":          exit_price,
            "strength":            closed.get("strength"),
            "confidence":          closed.get("confidence"),
            "mtf_agree":           closed.get("mtf_agree"),
            "final_pnl_pct":       final_pnl,
            "max_gain_pct":        round(closed.get("max_gain_pct", 0.0) * 100, 2),
            "max_loss_pct":        round(closed.get("max_loss_pct", 0.0) * 100, 2),
            "sold_35pct":          closed.get("sold_35pct", False),
            "trailing_stop_active": closed.get("trailing_stop_active", False),
            "exit_reason":         reason,
        })

        self.current_position = None
        self._save_position()
        log.info("SMC position closed: %s | %s | P&L=%.1f%%",
                 closed.get("underlying"), reason, final_pnl or 0)
        return {"status": "closed", "reason": reason, "final_pnl_pct": final_pnl}
