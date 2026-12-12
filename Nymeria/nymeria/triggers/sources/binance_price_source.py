"""Binance price alert: fires when a symbol crosses a price or moves by a percentage.

Public market data only (no API key). One read of the latest one-minute
candles per poll, which reach back past the previous check: the candles' highs
and lows are what catch a spike that came and went between two polls, which a
last-price read every 30 seconds would miss.

What the saved state carries, and why:

- ``past``: whether the price was at or beyond the level at the last check.
  A crossing is a change of side, so nothing fires while the price merely
  stays beyond the level.
- ``minute``, ``high``, ``low``: the last candle seen (its open time on the
  exchange's clock) and its extremes at that moment. The same candle is read again by the next check, and only a NEW
  extreme in it counts, so one spike is reported once.
- ``spent``: a one-time alert (the default) that has fired. It stops asking
  the exchange; the trigger keeps polling, which is what lets a failed action
  retry its parked event.
- ``config``: the settings the state belongs to. Any change starts over.

State is replaced only after every request succeeded, so a failed poll leaves
it as it was and the next poll still sees what happened in between (within
the candles read).
"""

import json
import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from . import register_source
from ._binance import DELAY_NOTE, REPORTS_ONLY_NOTE, choice, symbol_problem, unknown_setting
from .base import BaseTriggerSource

logger = logging.getLogger(__name__)

_MINUTE_MS = 60_000
#: One-minute candles read per check: the current minute and the eleven before
#: it. That covers the failing-source backoff (one poll in ten, about five
#: minutes) twice over. After a longer silence (trigger off, server down) an
#: older spike is not reported; a crossing still is, if the price is across.
_CANDLES_READ = 12
_MAX_WINDOW_MINUTES = 1440
_KLINES_PATH = {"spot": "/api/v3/klines", "futures": "/fapi/v1/klines"}
_CROSSES = ("crosses_above", "crosses_below")
_PERCENT = ("rises_by_percent", "falls_by_percent")
_CONDITIONS = _CROSSES + _PERCENT
_FINISHED_NOTE = (
    "This was a one-time alert and is now finished. To watch again, change its price or percent "
    "or switch repeat on, or create a new alert (saving the same settings again does not re-arm it)."
)


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass(frozen=True)
class _Alert:
    symbol: str
    condition: str
    target: Decimal
    window: int
    repeat: bool
    market: str
    account: str

    @property
    def upward(self) -> bool:
        return self.condition in ("crosses_above", "rises_by_percent")

    @property
    def by_percent(self) -> bool:
        return self.condition in _PERCENT

    def signature(self) -> str:
        from ...tools.binance_client import fmt

        return json.dumps(
            [self.symbol, self.condition, fmt(self.target), self.window, self.repeat, self.market, self.account]
        )

    def reached(self, price: Decimal, level: Decimal) -> bool:
        return price >= level if self.upward else price <= level


def _parse(config: dict) -> _Alert:
    """The alert ``config`` describes, or a ValueError naming what is wrong."""
    from ...tools.binance_client import ACCOUNTS, MARKETS, BinanceClient, BinanceError, normalize_symbol, to_decimal

    problem = unknown_setting(config, BinancePriceSource.config_schema)
    if problem:
        raise ValueError(problem)
    symbol = normalize_symbol(config.get("symbol", ""))
    condition = choice(config, "condition", _CONDITIONS)
    market = choice(config, "market", MARKETS, "spot")
    account = choice(config, "account", ACCOUNTS, "live")
    try:
        BinanceClient(account).host(market)
    except BinanceError as exc:
        raise ValueError(str(exc)) from None
    price, percent = config.get("price"), config.get("percent")
    window = config.get("window_minutes", 60)
    # The other condition's field is ignored, not refused: both setup wizards
    # prefill the example's price and send 0 for a number box that was
    # cleared, so a refusal there made a percent alert impossible to save.
    if condition in _CROSSES:
        if price in (None, ""):
            raise ValueError(f"price is required for {condition}: the level to watch for.")
        target = to_decimal(price, "price")
    else:
        if percent in (None, ""):
            raise ValueError(f"percent is required for {condition}: the size of the move to watch for.")
        target = to_decimal(percent, "percent")
        if condition == "falls_by_percent" and target >= 100:
            raise ValueError("percent must be below 100 for falls_by_percent (a price cannot fall by 100%).")
        if isinstance(window, bool) or not isinstance(window, int) or not 1 <= window <= _MAX_WINDOW_MINUTES:
            raise ValueError(f"window_minutes must be a whole number from 1 to {_MAX_WINDOW_MINUTES}, got {window!r}.")
    repeat = config.get("repeat", False)
    if not isinstance(repeat, bool):
        raise ValueError(f"repeat must be true or false, got {repeat!r}.")
    return _Alert(
        symbol=symbol,
        condition=condition,
        target=target,
        window=window if condition in _PERCENT else 0,
        repeat=repeat,
        market=market,
        account=account,
    )


def _new_extremes(rows: List[list], seen: dict) -> Tuple[Optional[Decimal], Optional[Decimal]]:
    """The highest high and lowest low made SINCE the last check (None: none new).

    The candle the last check ended in is read again, so its extremes count
    only where they went beyond what that check already saw.
    """
    highs: List[Decimal] = []
    lows: List[Decimal] = []
    for row in rows:
        opened, high, low = int(row[0]), Decimal(str(row[2])), Decimal(str(row[3]))
        if opened < seen["minute"]:
            continue
        same_candle = opened == seen["minute"]
        if not same_candle or high > Decimal(seen["high"]):
            highs.append(high)
        if not same_candle or low < Decimal(seen["low"]):
            lows.append(low)
    return (max(highs) if highs else None), (min(lows) if lows else None)


def _percent(value: Decimal) -> str:
    from ...tools.binance_client import fmt

    return fmt(value.quantize(Decimal("0.01")))


class BinancePriceSource(BaseTriggerSource):
    """Poll-based price alert on one Binance symbol."""

    name = "binance_price"
    description = (
        "Binance price alert: fires when a symbol's price crosses a level, or rises or falls by a "
        "percentage within a time window. No API key needed. "
        f"{DELAY_NOTE} A spike that came and went between two checks is still caught. "
        f"{REPORTS_ONLY_NOTE} By default an alert fires once and is then finished (repeat keeps it going)."
    )
    category = "finance"
    icon = "bell"
    setup_guide = (
        "Get told when a coin reaches a price or makes a sharp move.\n\n"
        "**Conditions:**\n"
        "- **crosses_above** / **crosses_below**: the price reaches the level you set in **price**\n"
        "- **rises_by_percent** / **falls_by_percent**: the price is that many percent above or "
        "below where it was **window_minutes** ago\n\n"
        "An alert fires **once** and is then finished, unless **repeat** is on. If the price is "
        "already past the level when you save the alert, it fires at the first check and says so.\n\n"
        f"{DELAY_NOTE} {REPORTS_ONLY_NOTE}"
    )
    template_variables = [
        "summary", "note", "symbol", "condition", "target", "level", "price", "high", "low",
        "change_percent", "market", "account",
    ]
    example_config = {"symbol": "BTCUSDT", "condition": "crosses_below", "price": 45000}
    creation_note = (
        f"{DELAY_NOTE} {REPORTS_ONLY_NOTE} One-time by default: the alert fires once and is then "
        "finished (repeat=true keeps it firing on every new crossing)."
    )
    default_prompt_template = (
        "[Binance price alert] {summary} {note}\n"
        "({symbol} on the {market} market, {account} exchange prices. The alert is checked about "
        "every 30 seconds, so the move happened up to about 30 seconds before this message, longer "
        "if the trigger was cooling down or this thread was busy. The price may have moved again "
        "since: read it before acting on it. This alert only reports: a take profit or stop loss "
        "order on the exchange is triggered there the moment its price is reached and does not "
        "wait for this message.)"
    )

    config_schema: Dict[str, Any] = {
        "symbol": {
            "type": "string",
            "description": 'Symbol to watch, written without a separator, for example "BTCUSDT"',
            "required": True,
            "placeholder": "BTCUSDT",
            "order": 1,
        },
        "condition": {
            "type": "string",
            "description": (
                "What to watch for. crosses_above / crosses_below: the price reaches the level in "
                "price (if it is already past the level when the alert is saved, the alert fires at "
                "the first check and says so). rises_by_percent / falls_by_percent: the price is "
                "percent above / below the price window_minutes ago"
            ),
            "required": True,
            "enum": list(_CONDITIONS),
            "strict": True,
            "order": 2,
        },
        "price": {
            "type": "number",
            "description": "The price level, for crosses_above and crosses_below",
            "required": False,
            "placeholder": "45000",
            "order": 3,
        },
        "percent": {
            "type": "number",
            "description": "Size of the move in percent, for rises_by_percent and falls_by_percent",
            "required": False,
            "placeholder": "5",
            "order": 4,
        },
        "window_minutes": {
            "type": "integer",
            "description": f"For the percent conditions: the move is measured over this many minutes (1 to {_MAX_WINDOW_MINUTES})",
            "required": False,
            "default": 60,
            "order": 5,
        },
        "repeat": {
            "type": "boolean",
            "description": (
                "false: fire once, then the alert is finished (to arm it again change its price or "
                "percent or switch repeat on, or delete and recreate it; saving the same settings "
                "again does not). "
                "true: fire on every new crossing, which needs the price to go back to the other side "
                "first; a price hovering at the level then fires repeatedly, so set cooldown_seconds"
            ),
            "required": False,
            "default": False,
            "order": 6,
        },
        "market": {
            "type": "string",
            "description": "spot, or futures (USDT-margined perpetual contract prices)",
            "required": False,
            "default": "spot",
            "enum": ["spot", "futures"],
            "strict": True,
            "order": 7,
            "group": "Advanced",
        },
        "account": {
            "type": "string",
            "description": (
                "Which exchange's prices: live (real market), demo or testnet (the paper-money "
                "exchanges keep their own prices; use the one your orders are on)"
            ),
            "required": False,
            "default": "live",
            "enum": ["live", "demo", "testnet"],
            "strict": True,
            "order": 8,
            "group": "Advanced",
        },
    }

    # -- saving -------------------------------------------------------------

    def validate_config(self, config: dict) -> Tuple[bool, str]:
        try:
            alert = _parse(config)
        except ValueError as exc:
            return False, str(exc)
        problem = symbol_problem(alert.account, alert.market, alert.symbol)
        if problem:
            return False, problem
        return True, "ok"

    # -- polling ------------------------------------------------------------

    def check(
        self,
        config: dict,
        state: dict,
        user_id: str = "",
        thread_id: str | None = None,
    ) -> List[dict]:
        from ...tools.binance_client import BinanceClient, BinanceError, fmt, utc_minute

        alert = _parse(config)
        signature = alert.signature()
        seen: Optional[dict] = state if state.get("config") == signature else None
        if seen is not None and seen.get("spent"):
            return []

        client = BinanceClient(alert.account)
        path = _KLINES_PATH[alert.market]

        def candles(start: Optional[int], limit: int) -> List[list]:
            """``limit`` candles from the minute ``start``; the latest ones for None."""
            rows = client.public(
                alert.market, path, {"symbol": alert.symbol, "interval": "1m", "startTime": start, "limit": limit}
            )
            if not isinstance(rows, list) or not rows:
                raise BinanceError(
                    f"Binance returned no price candles for {alert.symbol} ({alert.market}, {alert.account})."
                )
            return rows

        # Everything is timed by the candles' own (exchange) clock, never this
        # server's. The latest candles are read on every check, so how many
        # are read IS the look-back: a spike older than that (possible only
        # after a silence that long) is history, not an alert.
        rows = candles(None, _CANDLES_READ)
        minute = int(rows[-1][0])
        last = Decimal(str(rows[-1][4]))
        new_high, new_low = _new_extremes(rows, seen) if seen is not None else (None, None)

        reference: Optional[Decimal] = None
        level = alert.target
        if alert.by_percent:
            # The move is measured against the price one window ago: the open
            # of the candle that started then.
            reference = Decimal(str(candles(minute - alert.window * _MINUTE_MS, 1)[0][1]))
            if reference <= 0:
                raise BinanceError(f"Binance returned no usable price for {alert.symbol} {alert.window} minutes ago.")
            step = reference * alert.target / 100
            level = reference + step if alert.upward else reference - step

        reached = alert.reached(last, level)
        toward = new_high if alert.upward else new_low  # the extreme on the alert's side
        away = new_low if alert.upward else new_high
        touched = toward is not None and alert.reached(toward, level)
        if seen is None:
            fire, why = reached, "already"
        elif not seen["past"]:
            fire, why = reached or touched, "crossed" if reached else "touched"
        else:
            # Beyond the level at both checks: a crossing only if the price
            # went back to the other side in between.
            retreated = away is not None and not alert.reached(away, level)
            fire, why = reached and retreated, "crossed"

        high = max(new_high, last) if new_high is not None else last
        low = min(new_low, last) if new_low is not None else last
        events: List[dict] = []
        if fire:
            events.append(
                {
                    "summary": self._summary(alert, why, last, level, reference, toward),
                    "note": (
                        ""
                        if alert.repeat
                        else _FINISHED_NOTE
                    ),
                    "symbol": alert.symbol,
                    "condition": alert.condition,
                    "target": fmt(alert.target),
                    "level": fmt(level),
                    "price": fmt(last),
                    "high": fmt(high),
                    "low": fmt(low),
                    "change_percent": _percent((last - reference) / reference * 100) if reference else "",
                    "market": alert.market,
                    "account": alert.account,
                }
            )
            logger.info("binance_price source: %s", events[0]["summary"])

        # Every request has succeeded: only now does the saved state move.
        # Only this source's own keys are written; the trigger manager keeps
        # its own (``trigger_id``) in the same dict.
        state.update(
            {
                "config": signature,
                "minute": minute,
                "high": str(rows[-1][2]),
                "low": str(rows[-1][3]),
                "price": fmt(last),
                "past": reached,
                "spent": bool(fire and not alert.repeat),
                "fired": utc_minute(_now_ms()) if fire else "",
            }
        )
        return events

    @staticmethod
    def _summary(
        alert: _Alert,
        why: str,
        last: Decimal,
        level: Decimal,
        reference: Optional[Decimal],
        extreme: Optional[Decimal],
    ) -> str:
        from ...tools.binance_client import fmt

        side = "above" if alert.upward else "below"
        if reference is None:
            if why == "already":
                return (
                    f"{alert.symbol} was already at or {side} {fmt(level)} when this alert started "
                    f"watching: last price {fmt(last)}."
                )
            if why == "touched":
                return (
                    f"{alert.symbol} touched {fmt(level)} since the last check "
                    f"({'high' if alert.upward else 'low'} {fmt(extreme)}) and is now at {fmt(last)}."
                )
            return f"{alert.symbol} crossed {side} {fmt(level)}: last price {fmt(last)}."
        moved = "rose" if alert.upward else "fell"
        span = f"{alert.window} minutes"
        wanted = f"(alert at {fmt(alert.target)}%)"
        change = _percent(abs(last - reference) / reference * 100)
        if why == "already":
            return (
                f"{alert.symbol} was already {'up' if alert.upward else 'down'} {change}% over {span} when "
                f"this alert started watching: from {fmt(reference)} to {fmt(last)} {wanted}."
            )
        if why == "touched" and extreme is not None:
            peak = _percent(abs(extreme - reference) / reference * 100)
            return (
                f"{alert.symbol} was {'up' if alert.upward else 'down'} {peak}% over {span} at its "
                f"{'high' if alert.upward else 'low'} since the last check ({fmt(extreme)}, measured from "
                f"{fmt(reference)}) and is now at {fmt(last)} {wanted}."
            )
        return f"{alert.symbol} {moved} {change}% in {span}: from {fmt(reference)} to {fmt(last)} {wanted}."

    # -- reading ------------------------------------------------------------

    def describe_state(self, config: dict, state: dict) -> str:
        from ...tools.binance_client import fmt

        try:
            alert = _parse(config)
        except ValueError:
            return ""
        if state.get("config") != alert.signature():
            return "not checked yet"
        if state.get("spent"):
            return (
                f"finished: fired once at {state.get('fired', '?')} UTC and no longer watching "
                "(to arm it again change its price or percent or switch repeat on; saving the "
                "same settings again does not)"
            )
        side = "above" if alert.upward else "below"
        if alert.by_percent:
            goal = f"a {'rise' if alert.upward else 'fall'} of {fmt(alert.target)}% within {alert.window} minutes"
        else:
            goal = f"{fmt(alert.target)} or {side}"
        seen_at = f"{alert.symbol} last seen at {state.get('price', '?')}"
        if not state.get("past"):
            return f"armed: {seen_at}, waiting for {goal}"
        if alert.by_percent:
            return f"{seen_at}, already past {goal}: fires again after the move has eased off"
        return (
            f"{seen_at}, at or {side} {fmt(alert.target)}: fires again after the price has been back "
            f"{'below' if alert.upward else 'above'} it"
        )

    def get_sample_event(self, config: dict) -> dict:
        symbol = str(config.get("symbol") or "BTCUSDT").upper()
        return {
            "summary": f"{symbol} crossed below 45000: last price 44980.5.",
            "note": _FINISHED_NOTE,
            "symbol": symbol,
            "condition": "crosses_below",
            "target": "45000",
            "level": "45000",
            "price": "44980.5",
            "high": "45120",
            "low": "44975",
            "change_percent": "",
            "market": "spot",
            "account": "live",
        }


register_source("binance_price", BinancePriceSource)
