"""What the two Binance trigger sources share (not a source itself).

The ``nymeria.tools`` imports stay inside the functions: this package is
imported for source discovery by processes that never poll, and the Binance
client pulls in the whole tool package.
"""

from typing import Any, Dict, Optional

#: The statement an agent setting a trigger up has to see (it reads a source's
#: ``description``, never its ``setup_guide``): how late an event can arrive,
#: and that the delay is the report's, not the exchange's.
DELAY_NOTE = (
    "Checked about every 30 seconds, so an event is reported up to about 30 "
    "seconds after it happened (longer while the trigger cools down or its "
    "thread is busy)."
)
REPORTS_ONLY_NOTE = (
    "This only reports: a take profit or stop loss order is triggered on "
    "Binance the moment its price is reached, whether or not a trigger is "
    "watching."
)


def unknown_setting(config: dict, schema: Dict[str, Any]) -> Optional[str]:
    """A refusal naming the first config key the source does not define.

    A misspelt or invented key (``level`` for ``price``) would otherwise be
    stored and silently ignored, and the alert would not mean what its author
    thought.
    """
    for key in config:
        if key not in schema:
            return f"Unknown setting: {key}. The settings are: {', '.join(schema)}."
    return None


def choice(config: dict, name: str, allowed: tuple, default: Optional[str] = None) -> str:
    """``config[name]`` as one of ``allowed`` (lower-cased), else a refusal."""
    raw = config.get(name, default)
    value = str(raw if raw is not None else "").strip().lower()
    if value not in allowed:
        got = "nothing" if raw in (None, "") else repr(raw)
        raise ValueError(f"{name} must be one of {', '.join(allowed)}, got {got}.")
    return value


def symbol_problem(account: str, market: str, symbol: str) -> Optional[str]:
    """Why ``symbol`` cannot be watched on that exchange, or None.

    Asked of the exchange when a trigger is saved, so a mistyped symbol is
    refused then instead of failing every poll. An exchange that cannot be
    reached proves nothing about the symbol, so it does not block the save.
    """
    from ...tools.binance_client import BinanceClient, BinanceError

    try:
        BinanceClient(account).rules(market, symbol)
    except BinanceError as exc:
        if exc.code == -1121:
            return (
                f"{symbol} is not a {market} symbol on the Binance {account} exchange. Symbols "
                'are written without a separator, for example "BTCUSDT"; '
                "binance_symbol_info(search=...) finds them."
            )
    return None
