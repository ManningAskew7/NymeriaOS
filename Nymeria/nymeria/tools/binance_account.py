"""Binance account tools: balances, orders, and trade history (signed reads).

Every tool takes a required ``account`` and starts its result with the
matching stamp, so a reader can never mistake paper money for real money.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Annotated, Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool

from .binance_client import (
    BinanceClient,
    BinanceError,
    OrderRefused,
    account_stamp,
    client_for,
    describe_order,
    fmt,
    normalize_symbol,
    tool_errors,
    utc_minute,
)
from .registry import ToolGroup, register_tool_group

logger = logging.getLogger(__name__)

_VALUE_ASSET = "USDT"
_MAX_BALANCE_ROWS = 40
_MAX_ROWS = 100


def _percent(rate: Any) -> str:
    return f"{fmt((Decimal(str(rate or 0)) * 100).quantize(Decimal('0.0001')))}%"


def _valuations(client: BinanceClient, assets: list[str]) -> dict[str, Decimal]:
    """Each asset's price in USDT, for the ones Binance quotes against it.

    Most assets trade as ``<ASSET>USDT``. Fiat currencies trade the other way
    round (``USDTTRY``), so that pair is inverted when the direct one is absent.
    """
    prices: dict[str, Decimal] = {_VALUE_ASSET: Decimal(1)}
    wanted = [f"{asset}{_VALUE_ASSET}" for asset in assets if asset != _VALUE_ASSET]
    if not wanted:
        return prices
    try:
        rows = client.public("spot", "/api/v3/ticker/price")
    except BinanceError:
        logger.debug("Binance price list unavailable; balances shown unvalued", exc_info=True)
        return prices
    if not isinstance(rows, list):
        return prices
    table = {str(row.get("symbol")): row.get("price") for row in rows if isinstance(row, dict)}
    for asset in assets:
        direct = Decimal(str(table.get(f"{asset}{_VALUE_ASSET}") or 0))
        inverse = Decimal(str(table.get(f"{_VALUE_ASSET}{asset}") or 0))
        if direct > 0:
            prices[asset] = direct
        elif inverse > 0:
            prices[asset] = 1 / inverse
    return prices


def _key_permissions(client: BinanceClient) -> str:
    """The live key's permission flags, with a warning for the risky ones.

    Only the production exchange serves this endpoint, and it is advisory, so
    any failure is swallowed: balances must not fail because of it. An answer
    that is not an object reads as unknown, never as a key with every flag off.
    """
    if client.account != "live":
        return ""
    try:
        flags = client.signed("GET", "spot", "/sapi/v1/account/apiRestrictions")
    except BinanceError:
        logger.debug("Binance apiRestrictions read failed", exc_info=True)
        return "API key: permissions unknown (the permissions check failed)"
    if not isinstance(flags, dict):
        logger.debug("Binance apiRestrictions answered a %s, not an object", type(flags).__name__)
        return "API key: permissions unknown (Binance's answer to the permissions check was not readable)"
    notes = [
        f"spot trading {'enabled' if flags.get('enableSpotAndMarginTrading') else 'DISABLED (orders will be rejected)'}",
        f"futures {'enabled' if flags.get('enableFutures') else 'disabled'}",
        f"margin {'enabled' if flags.get('enableMargin') else 'disabled'}",
    ]
    if flags.get("enableWithdrawals"):
        notes.append(
            "WITHDRAWALS ENABLED (these tools never withdraw; turn it off in Binance API "
            "Management so a leaked key cannot move funds out)"
        )
    else:
        notes.append("withdrawals disabled")
    notes.append("IP-restricted" if flags.get("ipRestrict") else "no IP restriction")
    return "API key: " + ", ".join(notes)


@tool
@tool_errors
def binance_account(
    account: Literal["live", "demo", "testnet"],
    config: Annotated[RunnableConfig, InjectedToolArg] = None,  # type: ignore[assignment]
) -> str:
    """Spot wallet balances for a Binance account, with an approximate total value.

    Lists each asset held: free (available to trade), locked (reserved by open
    orders) and its approximate value in USDT, largest first, then the total,
    the account's trading fees, and for a live key its permissions.

    Args:
        account: Which account to read. "live" is real money; "demo" (Binance Demo Trading) and "testnet" hold paper money. Each needs its own saved API key.
    """
    client = client_for(account, tool_name="binance_account", config=config)
    data = client.signed("GET", "spot", "/api/v3/account", {"omitZeroBalances": True})
    holdings = []
    for row in data.get("balances") or []:
        free, locked = Decimal(str(row.get("free", 0))), Decimal(str(row.get("locked", 0)))
        if free + locked > 0:
            holdings.append((str(row.get("asset")), free, locked))
    prices = _valuations(client, [asset for asset, _, _ in holdings])
    valued = []
    for asset, free, locked in holdings:
        price = prices.get(asset)
        valued.append((asset, free, locked, (free + locked) * price if price is not None else None))
    valued.sort(key=lambda item: (item[3] is None, -(item[3] or Decimal(0)), item[0]))
    total = sum((value for _, _, _, value in valued if value is not None), Decimal(0))
    unpriced = sum(1 for item in valued if item[3] is None)
    rates = data.get("commissionRates") or {}
    lines = [
        f"{account_stamp(client.account)} Binance spot account: trading "
        f"{'enabled' if data.get('canTrade') else 'DISABLED'}, fees maker {_percent(rates.get('maker'))} "
        f"/ taker {_percent(rates.get('taker'))}."
    ]
    if not valued:
        lines.append("No balances.")
    else:
        lines.append(f"asset,free,locked,approx_{_VALUE_ASSET}")
        for asset, free, locked, value in valued[:_MAX_BALANCE_ROWS]:
            shown = fmt(value.quantize(Decimal("0.01"))) if value is not None else "?"
            lines.append(f"{asset},{fmt(free)},{fmt(locked)},{shown}")
        if len(valued) > _MAX_BALANCE_ROWS:
            lines.append(f"({len(valued) - _MAX_BALANCE_ROWS} smaller balances not shown)")
        summary = f"Total about {fmt(total.quantize(Decimal('0.01')))} {_VALUE_ASSET} across {len(valued)} assets"
        if unpriced:
            summary += f" ({unpriced} with no {_VALUE_ASSET} price are not counted)"
        lines.append(summary + ".")
    permissions = _key_permissions(client)
    if permissions:
        lines.append(permissions)
    return "\n".join(lines)


@tool
@tool_errors
def binance_orders(
    account: Literal["live", "demo", "testnet"],
    symbol: str = "",
    scope: Literal["open", "all"] = "open",
    order_id: str = "",
    limit: int = 20,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,  # type: ignore[assignment]
) -> str:
    """Spot orders on a Binance account: open orders, order history, or one order.

    One line per order: what it is, fill progress, status, and for a leg of an
    order list its list id and role (entry, take profit or stop loss). An exit
    leg still waiting for its entry to fill shows as PENDING_NEW.

    Args:
        account: "live" (real money), "demo" or "testnet" (paper money).
        symbol: Symbol such as "BTCUSDT". Optional for open orders (empty lists every symbol); required for scope="all" and for order_id.
        scope: "open" for orders still working, "all" for the symbol's recent history including filled and cancelled orders.
        order_id: Show only this order (the numeric id from a previous result).
        limit: Most orders to show, 1 to 100 (the most recent ones for scope="all").
    """
    client = client_for(account, tool_name="binance_orders", config=config)
    stamp = account_stamp(client.account)
    name = normalize_symbol(symbol) if symbol.strip() else ""
    if order_id.strip():
        if not name:
            raise OrderRefused("symbol is required with order_id.")
        order = client.signed("GET", "spot", "/api/v3/order", {"symbol": name, "orderId": order_id.strip()})
        return f"{stamp} {describe_order(order)}"
    count = max(1, min(_MAX_ROWS, int(limit)))
    if scope == "all":
        if not name:
            raise OrderRefused('symbol is required for scope="all".')
        orders = client.signed("GET", "spot", "/api/v3/allOrders", {"symbol": name, "limit": count})
        orders = sorted(orders, key=lambda row: row.get("time") or 0, reverse=True)
        if not orders:
            return f"{stamp} No orders on {name} yet."
        return f"{stamp} {len(orders)} most recent {name} orders, newest first:\n" + "\n".join(
            describe_order(order) for order in orders
        )
    orders = client.signed("GET", "spot", "/api/v3/openOrders", {"symbol": name} if name else None)
    where = name or "any symbol"
    if not orders:
        return f"{stamp} No open orders on {where}."
    orders = sorted(orders, key=lambda row: (str(row.get("symbol")), row.get("time") or 0))
    # Never a silent cut: an agent that believes it has seen every open order
    # may leave one working that it meant to cancel.
    cut = (
        f" (showing the first {count}; raise limit or give a symbol to see the rest)"
        if len(orders) > count
        else ""
    )
    return f"{stamp} {len(orders)} open orders on {where}{cut}:\n" + "\n".join(
        describe_order(order) for order in orders[:count]
    )


@tool
@tool_errors
def binance_trades(
    account: Literal["live", "demo", "testnet"],
    symbol: str,
    limit: int = 20,
    order_id: str = "",
    config: Annotated[RunnableConfig, InjectedToolArg] = None,  # type: ignore[assignment]
) -> str:
    """Executed spot trades (fills) on a Binance account for one symbol.

    CSV rows, newest first: time (UTC), side, price, quantity, value in the
    quote asset, fee and fee asset, order id, and whether the fill was a maker
    (rested on the book) or taker. One order can fill in several trades. Ends
    with the total bought and sold in the rows shown.

    Args:
        account: "live" (real money), "demo" or "testnet" (paper money).
        symbol: Symbol such as "BTCUSDT".
        limit: Most recent trades to show, 1 to 100.
        order_id: Only the trades that filled this order.
    """
    client = client_for(account, tool_name="binance_trades", config=config)
    stamp = account_stamp(client.account)
    name = normalize_symbol(symbol)
    params: dict[str, Any] = {"symbol": name, "limit": max(1, min(_MAX_ROWS, int(limit)))}
    if order_id.strip():
        params["orderId"] = order_id.strip()
    trades = client.signed("GET", "spot", "/api/v3/myTrades", params)
    if not trades:
        return f"{stamp} No trades on {name}" + (f" for order {order_id.strip()}." if order_id.strip() else " yet.")
    trades = sorted(trades, key=lambda row: row.get("time") or 0, reverse=True)
    totals = {"BUY": [Decimal(0), Decimal(0)], "SELL": [Decimal(0), Decimal(0)]}
    rows = []
    for trade in trades:
        side = "BUY" if trade.get("isBuyer") else "SELL"
        quantity, value = Decimal(str(trade.get("qty", 0))), Decimal(str(trade.get("quoteQty", 0)))
        totals[side][0] += quantity
        totals[side][1] += value
        rows.append(
            f"{utc_minute(trade.get('time'))},{side},{fmt(trade.get('price', 0))},{fmt(quantity)},{fmt(value)},"
            f"{fmt(trade.get('commission', 0))} {trade.get('commissionAsset', '')},{trade.get('orderId')},"
            f"{'maker' if trade.get('isMaker') else 'taker'}"
        )
    summary = []
    for side, (quantity, value) in totals.items():
        if quantity > 0:
            average = (value / quantity).quantize(Decimal("0.00000001"))
            summary.append(f"{side.lower()} {fmt(quantity)} for {fmt(value)} (average {fmt(average)})")
    return (
        f"{stamp} {len(trades)} most recent {name} trades, newest first:\n"
        "time_utc,side,price,quantity,quote_value,fee,order_id,liquidity\n"
        + "\n".join(rows)
        + "\nTotals in these rows: "
        + "; ".join(summary)
        + "."
    )


BINANCE_ACCOUNT_TOOLS = [
    binance_account,
    binance_orders,
    binance_trades,
]

register_tool_group(ToolGroup(name="binance_account", tools=tuple(BINANCE_ACCOUNT_TOOLS)))
