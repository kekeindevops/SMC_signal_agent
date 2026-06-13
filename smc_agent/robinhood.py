"""
Robinhood client for the SMC agent.
Handles login, option buying, partial and full closes.
Credentials via env vars: ROBINHOOD_USERNAME, ROBINHOOD_PASSWORD, ROBINHOOD_ACCOUNT.
"""

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Optional

import pytz

import config

log = logging.getLogger(__name__)
ET = pytz.timezone("America/New_York")

_logged_in = False


def _ensure_login() -> bool:
    global _logged_in
    if _logged_in:
        return True
    if not config.ROBINHOOD_USERNAME or not config.ROBINHOOD_PASSWORD:
        log.warning("Robinhood credentials not set — skipping")
        return False
    try:
        import robin_stocks.robinhood as r
        r.login(config.ROBINHOOD_USERNAME, config.ROBINHOOD_PASSWORD,
                store_session=True, pickle_name=config.RH_PICKLE)
        _logged_in = True
        log.info("Robinhood login successful")
        return True
    except Exception as e:
        log.error("Robinhood login failed: %s", e)
        return False


def _buying_power() -> float:
    try:
        import robin_stocks.robinhood as r
        profile = r.load_account_profile(account_number=config.ROBINHOOD_ACCOUNT, info=None)
        return float(profile.get("buying_power", 0) or 0)
    except Exception as e:
        log.error("get_buying_power failed: %s", e)
        return 0.0


def _find_best_option(symbol: str, direction: str, expiry: str,
                      current_price: float, max_spend: float) -> Optional[dict]:
    try:
        import robin_stocks.robinhood as r
        opt_type = "call" if direction == "CALL" else "put"
        options = r.find_options_by_expiration(symbol, expiry, optionType=opt_type)
        if not options:
            log.warning("No %s options for %s exp=%s", opt_type, symbol, expiry)
            return None

        max_premium = max_spend / 100.0
        candidates = []
        for opt in options:
            try:
                strike = float(opt["strike_price"])
                bid    = float(opt.get("bid_price") or 0)
                ask    = float(opt.get("ask_price") or 0)
                mid    = (bid + ask) / 2 if bid > 0 and ask > 0 else 0
                if mid <= 0 or mid > max_premium:
                    continue
                # ATM/1-strike OTM preference
                if opt_type == "call" and strike >= current_price:
                    candidates.append((abs(strike - current_price), mid, strike, opt))
                elif opt_type == "put" and strike <= current_price:
                    candidates.append((abs(current_price - strike), mid, strike, opt))
            except (ValueError, KeyError):
                continue

        if not candidates:
            log.warning("No affordable %s options for %s (max=$%.2f)", opt_type, symbol, max_spend)
            return None

        candidates.sort(key=lambda x: x[0])
        _, mid, strike, opt = candidates[0]
        return {"option": opt, "mid": round(mid, 2), "strike": str(strike)}
    except Exception as e:
        log.error("_find_best_option failed: %s", e)
        return None


def _get_option_mid(symbol: str, strike: str, expiry: str, opt_type: str) -> float:
    try:
        import robin_stocks.robinhood as r
        opts = r.find_options_by_expiration_and_strike(symbol, expiry, strike, opt_type)
        if opts and opts[0]:
            bid = float(opts[0].get("bid_price") or 0)
            ask = float(opts[0].get("ask_price") or 0)
            if bid > 0 and ask > 0:
                return round((bid + ask) / 2, 2)
            return round(float(opts[0].get("adjusted_mark_price") or 0), 2)
    except Exception as e:
        log.error("_get_option_mid failed: %s", e)
    return 0.0


def _open_sync(symbol: str, direction: str, expiry: str,
               current_price: float, max_spend: float) -> Optional[dict]:
    if not _ensure_login():
        return None

    bp = _buying_power()
    if bp < config.MIN_BUYING_POWER:
        log.info("Robinhood buying_power=$%.2f — skipping (not funded)", bp)
        return None

    result = _find_best_option(symbol, direction, expiry, current_price,
                               min(max_spend, bp))
    if not result:
        return None

    opt    = result["option"]
    mid    = result["mid"]
    strike = result["strike"]
    opt_type = "call" if direction == "CALL" else "put"

    try:
        import robin_stocks.robinhood as r
        order = r.order_buy_option_limit(
            positionEffect="open",
            creditOrDebit="debit",
            price=mid,
            symbol=symbol,
            quantity=1,
            expirationDate=expiry,
            strike=strike,
            optionType=opt_type,
            account_number=config.ROBINHOOD_ACCOUNT,
        )
        log.info("RH opened: %s %s strike=%s exp=%s price=%.2f order=%s",
                 symbol, direction, strike, expiry, mid, order.get("id"))
        return {
            "underlying": symbol,
            "direction": direction,
            "strike": strike,
            "expiry": expiry,
            "option_type": opt_type,
            "entry_price": mid,
            "quantity": 1,
            "order_id": order.get("id"),
        }
    except Exception as e:
        log.error("RH open order failed: %s", e)
        return None


def _close_sync(position: dict, reason: str, quantity: int) -> bool:
    if not _ensure_login():
        return False

    symbol   = position["underlying"]
    strike   = position["strike"]
    expiry   = position["expiry"]
    opt_type = position["option_type"]

    mid = _get_option_mid(symbol, strike, expiry, opt_type)
    sell_price = max(round(mid, 2), 0.01)

    try:
        import robin_stocks.robinhood as r
        order = r.order_sell_option_limit(
            positionEffect="close",
            creditOrDebit="credit",
            price=sell_price,
            symbol=symbol,
            quantity=quantity,
            expirationDate=expiry,
            strike=strike,
            optionType=opt_type,
            account_number=config.ROBINHOOD_ACCOUNT,
        )
        log.info("RH closed: %s qty=%d reason=%s price=%.2f order=%s",
                 symbol, quantity, reason, sell_price, order.get("id"))
        return True
    except Exception as e:
        log.error("RH close failed: %s", e)
        return False


# ── Public async interface ─────────────────────────────────────────────────────

async def open_position(symbol: str, direction: str, expiry: str,
                        current_price: float, max_spend: float) -> Optional[dict]:
    return await asyncio.to_thread(
        _open_sync, symbol, direction, expiry, current_price, max_spend
    )


async def close_position(position: dict, reason: str, quantity: int) -> bool:
    return await asyncio.to_thread(_close_sync, position, reason, quantity)


def get_option_mid(symbol: str, strike: str, expiry: str, opt_type: str) -> float:
    return _get_option_mid(symbol, strike, expiry, opt_type)
