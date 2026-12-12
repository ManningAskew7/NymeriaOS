"""Binance spot trading tools: place, cancel and modify orders.

Three rules run through this module.

1. Nothing is sent that a local check can already refuse. Price and quantity
   are validated against the symbol's own rules first, and a refusal names the
   rule and the nearest valid value. A quantity is rounded DOWN to the step
   size (never up: that would spend more than asked), and the result says so.
   The rule is strictest where a rejection costs something: an entry whose
   exits Binance would then reject (too small, over the open-order cap) is
   refused before the entry, and a modify whose replacement Binance would
   reject AFTER cancelling the original is refused before the cancel.
2. A placement whose outcome is unknown is LOOKED UP, never repeated. Every
   order and order list carries a client id minted here, so a timeout or 5xx
   is resolved by asking Binance for that id.
3. Take profit and stop loss are the exchange's own linked orders (order
   lists), so they execute on Binance whether or not this process is running.
   The one case that cannot be a single atomic list is a MARKET entry with
   exits (a list's entry leg must be a limit order): there the entry is placed,
   then the exits for exactly what filled, and a failure of the second step is
   reported in the first line as UNPROTECTED.
"""

from __future__ import annotations

import logging
import time
from decimal import ROUND_DOWN, Decimal
from typing import Annotated, Any, Literal, Optional

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool

from .binance_client import (
    BinanceClient,
    BinanceError,
    OrderRefused,
    SymbolRules,
    account_stamp,
    client_for,
    describe_order,
    floor_to_step,
    fmt,
    new_client_order_id,
    normalize_symbol,
    order_role_key,
    to_decimal,
    tool_errors,
)
from .registry import ToolGroup, register_tool_group

logger = logging.getLogger(__name__)

_ORDER_PATH = "/api/v3/order"
_LIST_PATHS = {
    "oco": "/api/v3/orderList/oco",
    "oto": "/api/v3/orderList/oto",
    "otoco": "/api/v3/orderList/otoco",
    "opo": "/api/v3/orderList/opo",
    "opoco": "/api/v3/orderList/opoco",
}
_QUOTE_PRECISION = Decimal("0.00000001")
# How long to wait before looking up an order whose placement got no answer.
_UNKNOWN_OUTCOME_WAIT_SECONDS = 1.0
_OPEN_STATUSES = {"NEW", "PARTIALLY_FILLED"}
_PRICED_TYPES = {"LIMIT", "LIMIT_MAKER", "STOP_LOSS_LIMIT", "TAKE_PROFIT_LIMIT"}
_TRIGGER_TYPES = {"STOP_LOSS", "STOP_LOSS_LIMIT", "TAKE_PROFIT", "TAKE_PROFIT_LIMIT"}
# The highest standard spot fee. A buy's fee usually comes out of the coins
# bought, so anything sized before the fill assumes the exits get this much
# less than the entry.
_WORST_CASE_FEE = Decimal("0.002")


def _opposite(side: str) -> str:
    return "SELL" if side == "BUY" else "BUY"


def _optional(value: str, name: str) -> Optional[Decimal]:
    return to_decimal(value, name) if str(value or "").strip() else None


def _percent_of(value: str, name: str) -> Optional[Decimal]:
    """``"25%"`` as the fraction 0.25, or None when ``value`` is not a percentage."""
    text = str(value or "").strip()
    if not text.endswith("%"):
        return None
    percent = to_decimal(text[:-1], name)
    if percent > 100:
        raise OrderRefused(f"{name} cannot be more than 100%, got {text}.")
    return percent / 100


def _last_price(client: BinanceClient, symbol: str) -> Decimal:
    return Decimal(str(client.public("spot", "/api/v3/ticker/price", {"symbol": symbol})["price"]))


def _free_balance(client: BinanceClient, asset: str) -> Decimal:
    data = client.signed("GET", "spot", "/api/v3/account", {"omitZeroBalances": True})
    for row in data.get("balances") or []:
        if row.get("asset") == asset:
            return Decimal(str(row.get("free", 0)))
    return Decimal(0)


class _Sizing:
    """How big the order is: a base quantity, or a quote amount for a market order."""

    def __init__(self) -> None:
        self.quantity: Optional[Decimal] = None
        self.quote: Optional[Decimal] = None
        self.notes: list[str] = []


def _size_order(
    client: BinanceClient,
    rules: SymbolRules,
    *,
    side: str,
    quantity: str,
    quote_amount: str,
    unit_price: Optional[Decimal],
    market_order: bool,
) -> _Sizing:
    """Turn the caller's quantity or quote_amount into what the order will carry.

    ``unit_price`` is what one unit of the base asset is expected to cost: the
    limit price for a priced order, else the trigger or last price. A market
    order sized in the quote asset goes out as a quote amount (Binance fills
    it for exactly that much); everything else becomes a base quantity.
    """
    has_quantity, has_quote = bool(quantity.strip()), bool(quote_amount.strip())
    if has_quantity == has_quote:
        raise OrderRefused(
            f"Give exactly one of quantity (an amount of {rules.base}) or quote_amount "
            f"(an amount of {rules.quote})."
        )
    sizing = _Sizing()
    if has_quantity:
        fraction = _percent_of(quantity, "quantity")
        if fraction is not None:
            if side != "SELL":
                raise OrderRefused(
                    f"A percentage quantity means a share of your free {rules.base}, which only "
                    f"makes sense when selling. To buy with a share of your {rules.quote}, use "
                    'quote_amount, for example quote_amount="25%".'
                )
            free = _free_balance(client, rules.base)
            if free <= 0:
                raise OrderRefused(f"No free {rules.base} to sell.")
            wanted = free * fraction
            sizing.notes.append(f"{quantity.strip()} of the free {fmt(free)} {rules.base}")
        else:
            wanted = to_decimal(quantity, "quantity")
        sizing.quantity = _fit(rules, wanted, sizing.notes, market_order=market_order)
        return sizing
    fraction = _percent_of(quote_amount, "quote_amount")
    if fraction is not None:
        if side != "BUY":
            raise OrderRefused(
                f"A percentage quote_amount means a share of your free {rules.quote}, which only "
                f"makes sense when buying. To sell a share of your {rules.base}, use quantity, "
                'for example quantity="50%".'
            )
        free = _free_balance(client, rules.quote)
        if free <= 0:
            raise OrderRefused(f"No free {rules.quote} to buy with.")
        amount = (free * fraction).quantize(_QUOTE_PRECISION, rounding=ROUND_DOWN)
        sizing.notes.append(f"{quote_amount.strip()} of the free {fmt(free)} {rules.quote} = {fmt(amount)} {rules.quote}")
    else:
        amount = to_decimal(quote_amount, "quote_amount")
    if market_order and rules.quote_qty_market_allowed:
        if rules.min_notional_applies_to_market and 0 < amount < rules.min_notional:
            raise OrderRefused(
                f"quote_amount {fmt(amount)} {rules.quote} is under {rules.symbol}'s minimum order "
                f"value of {fmt(rules.min_notional)} {rules.quote}."
            )
        sizing.quote = amount
        return sizing
    if unit_price is None or unit_price <= 0:
        raise OrderRefused("quote_amount needs a price to convert at; give quantity instead.")
    converted = (amount / unit_price).quantize(_QUOTE_PRECISION, rounding=ROUND_DOWN)
    sizing.notes.append(f"{fmt(amount)} {rules.quote} at {fmt(unit_price)} is {fmt(converted)} {rules.base}")
    sizing.quantity = _fit(rules, amount / unit_price, sizing.notes, market_order=market_order)
    return sizing


def _fit(rules: SymbolRules, wanted: Decimal, notes: list[str], *, market_order: bool = False) -> Decimal:
    fitted = rules.fit_quantity(wanted, market_order=market_order)
    if fitted != wanted:
        notes.append(f"quantity rounded down to {fmt(fitted)} (step {fmt(rules.step_size)})")
    return fitted


def _check_exits_placeable(
    rules: SymbolRules,
    *,
    entry_side: str,
    entry_quantity: Decimal,
    deducts_fee: bool,
    profit: Optional[Decimal],
    loss: Optional[Decimal],
    reference: Decimal,
) -> None:
    """Refuse an entry whose exits would be under the symbol's minimum order value.

    The exits cover what the entry delivers: for a buy, the quantity less the
    fee, rounded DOWN to the step. Near the minimum that one lost step puts an
    exit under the minimum order value. Binance then rejects it after the
    entry has filled (hours later, for a resting entry), leaving a position
    with no stop that is too small to protect with any order.
    """
    if rules.min_notional <= 0 or (profit is None and loss is None):
        return
    step = rules.step_size
    covered = floor_to_step(entry_quantity * (1 - _WORST_CASE_FEE) if deducts_fee else entry_quantity, step)
    # A take profit is valued at its own price. A stop fills at market, so it
    # is valued at the lower of its trigger and the price it is judged from.
    prices = ([profit] if profit is not None else []) + ([min(loss, reference)] if loss is not None else [])
    lowest = min(prices)
    if covered * lowest >= rules.min_notional:
        return
    needed = _ceil_to_step(rules.min_notional / lowest, step)
    entry_needed = needed
    if deducts_fee:
        entry_needed = _ceil_to_step(needed / (1 - _WORST_CASE_FEE), step)
        while step > 0 and floor_to_step(entry_needed * (1 - _WORST_CASE_FEE), step) < needed:
            entry_needed += step
    raise OrderRefused(
        "The exits would be too small to place: "
        + ("after the fee and rounding down to the quantity step " if deducts_fee else "")
        + f"they would cover about {fmt(covered)} {rules.base}, worth "
        f"{fmt((covered * lowest).quantize(Decimal('0.01')))} {rules.quote} at {fmt(lowest)}, under {rules.symbol}'s "
        f"minimum order value of {fmt(rules.min_notional)} {rules.quote}. Binance would reject them and leave "
        f"the position with no take profit or stop loss. For exits at these prices the entry must be at least "
        f"{fmt(entry_needed)} {rules.base} (about {fmt((entry_needed * reference).quantize(Decimal('0.01')))} "
        f"{rules.quote})."
    )


def _ceil_to_step(value: Decimal, step: Decimal) -> Decimal:
    floored = floor_to_step(value, step)
    return floored if floored == value or step <= 0 else floored + step


def _check_exit_capacity(
    client: BinanceClient, rules: SymbolRules, *, exit_side: str, profit: Optional[Decimal], loss: Optional[Decimal]
) -> None:
    """Refuse a market entry whose exits would go over the symbol's open-order caps.

    Binance caps open trigger orders (every stop-loss and take-profit TYPE) and
    open order lists per account and symbol. Over the cap the exits are
    rejected after the entry has filled; one read of the open orders refuses
    the entry while nothing has moved yet.
    """
    pair = profit is not None and loss is not None
    # A take profit that sells rests as a limit order; one that buys back is a
    # trigger order, as every stop loss is.
    if pair:
        new_triggers = 1 if exit_side == "SELL" else 2
    else:
        new_triggers = 1 if loss is not None else 0
    if not ((rules.max_algo_orders and new_triggers) or (rules.max_order_lists and pair)):
        return
    open_orders = client.signed("GET", "spot", "/api/v3/openOrders", {"symbol": rules.symbol})
    rows = [row for row in open_orders if isinstance(row, dict)] if isinstance(open_orders, list) else []
    triggers = sum(1 for row in rows if str(row.get("type")) in _TRIGGER_TYPES)
    lists = len({row["orderListId"] for row in rows if isinstance(row.get("orderListId"), int) and row["orderListId"] >= 0})
    consequence = (
        "so the exits for this entry would be rejected after it filled, leaving the position unprotected. "
        "Cancel one first (binance_orders lists them) or place the entry without exits."
    )
    if rules.max_algo_orders and new_triggers and triggers + new_triggers > rules.max_algo_orders:
        raise OrderRefused(
            f"{rules.symbol} allows {rules.max_algo_orders} open trigger orders (stop loss, take profit, "
            f"trailing stop) per account and {triggers} are open, {consequence}"
        )
    if rules.max_order_lists and pair and lists + 1 > rules.max_order_lists:
        raise OrderRefused(
            f"{rules.symbol} allows {rules.max_order_lists} open order lists per account and {lists} are open, "
            f"{consequence}"
        )


def _check_exit_prices(
    rules: SymbolRules,
    *,
    exit_side: str,
    reference: Decimal,
    reference_name: str,
    take_profit: Optional[Decimal],
    stop_loss: Optional[Decimal],
) -> None:
    """Refuse a take profit or stop loss on the wrong side of ``reference``.

    For exits that SELL (protecting something bought) the take profit must be
    above and the stop loss below; for exits that BUY, the reverse. An exit on
    the wrong side would fire the moment it is placed.
    """
    selling = exit_side == "SELL"
    if take_profit is not None:
        rules.check_price(take_profit, "take_profit")
        if (take_profit <= reference) if selling else (take_profit >= reference):
            raise OrderRefused(
                f"take_profit {fmt(take_profit)} must be {'above' if selling else 'below'} the "
                f"{reference_name} {fmt(reference)} for exits that {exit_side.lower()}; as given "
                "it would trigger immediately."
            )
    if stop_loss is not None:
        rules.check_price(stop_loss, "stop_loss")
        if (stop_loss >= reference) if selling else (stop_loss <= reference):
            raise OrderRefused(
                f"stop_loss {fmt(stop_loss)} must be {'below' if selling else 'above'} the "
                f"{reference_name} {fmt(reference)} for exits that {exit_side.lower()}; as given "
                "it would trigger immediately."
            )


def _check_price_band(
    client: BinanceClient, rules: SymbolRules, prices: list[tuple[str, str, Optional[Decimal]]]
) -> None:
    """Refuse a price or trigger price Binance would reject as too far from the market.

    Binance judges every price an order carries against a band around the
    symbol's average price over the last few minutes, each by the side of the
    order it belongs to. Measured on the demo exchange: a trigger price is
    judged too (a market stop's included), and so are the pending exit legs
    of a list, at placement. For most orders that rejection is clean. For a
    market entry with exits it is not: the entry fills first and the exits
    are refused after it, leaving a position with no stop.

    ``prices`` is (argument name, side, price) for each price the order
    carries; a ``None`` price is skipped. The average is read only when there
    is something to judge.
    """
    average: Optional[Decimal] = None
    for name, side, price in prices:
        down, up = rules.buy_price_band if side == "BUY" else rules.sell_price_band
        if price is None or up <= 0:
            continue
        if average is None:
            average = Decimal(str(client.public("spot", "/api/v3/avgPrice", {"symbol": rules.symbol})["price"]))
        lowest, highest = average * down, average * up
        if lowest <= price <= highest:
            continue
        # Shown rounded inward to the price step, so either end can be used as is.
        tick = rules.tick_size
        raise OrderRefused(
            f"{name} {fmt(price)} is outside the range Binance accepts for a {side.lower()} on {rules.symbol} "
            f"right now: {fmt(_ceil_to_step(lowest, tick))} to {fmt(floor_to_step(highest, tick))} "
            f"({fmt(down)}x to {fmt(up)}x of the {rules.average_price_minutes}-minute average price "
            f"{fmt(floor_to_step(average, tick))})."
        )


def _oco_legs(side: str, take_profit: Decimal, stop_loss: Decimal, *, pending: bool = False) -> dict[str, Any]:
    """The above/below leg parameters of an OCO pair whose orders are on ``side``.

    Selling: the take profit rests above the market as a limit order and the
    stop loss sits below as a market-on-trigger order. Buying mirrors it: the
    stop loss is above, the take profit below (as a trigger order, because the
    below leg cannot be a plain limit). ``pending`` spells the same legs for
    the exits of an entry-with-exits list.
    """
    above, below = ("pendingAbove", "pendingBelow") if pending else ("above", "below")
    if side == "SELL":
        return {
            f"{above}Type": "LIMIT_MAKER",
            f"{above}Price": take_profit,
            f"{above}ClientOrderId": new_client_order_id("tp"),
            f"{below}Type": "STOP_LOSS",
            f"{below}StopPrice": stop_loss,
            f"{below}ClientOrderId": new_client_order_id("sl"),
        }
    return {
        f"{above}Type": "STOP_LOSS",
        f"{above}StopPrice": stop_loss,
        f"{above}ClientOrderId": new_client_order_id("sl"),
        f"{below}Type": "TAKE_PROFIT",
        f"{below}StopPrice": take_profit,
        f"{below}ClientOrderId": new_client_order_id("tp"),
    }


def _single_exit(symbol: str, side: str, quantity: Decimal, take_profit: Optional[Decimal], stop_loss: Optional[Decimal]) -> dict[str, Any]:
    """One exit order: a resting limit for a take profit, a trigger order for a stop loss."""
    if take_profit is not None:
        return {
            "symbol": symbol,
            "side": side,
            "type": "LIMIT",
            "timeInForce": "GTC",
            "quantity": quantity,
            "price": take_profit,
            "newClientOrderId": new_client_order_id("tp"),
            "newOrderRespType": "RESULT",
        }
    return {
        "symbol": symbol,
        "side": side,
        "type": "STOP_LOSS",
        "quantity": quantity,
        "stopPrice": stop_loss,
        "newClientOrderId": new_client_order_id("sl"),
        "newOrderRespType": "RESULT",
    }


def _place(client: BinanceClient, path: str, params: dict[str, Any]) -> dict[str, Any]:
    """POST an order or order list, resolving an unknown outcome by lookup.

    On a timeout, a dropped connection or a 5xx, the placement is NOT sent
    again. Binance is asked for the client id instead: found means it was
    placed, and anything else is reported as unknown with the id to check.
    """
    try:
        return client.signed("POST", "spot", path, params)
    except BinanceError as exc:
        if not exc.unknown_outcome:
            raise
        is_list = "listClientOrderId" in params
        client_id = params["listClientOrderId"] if is_list else params["newClientOrderId"]
        time.sleep(_UNKNOWN_OUTCOME_WAIT_SECONDS)
        try:
            if is_list:
                return client.signed("GET", "spot", "/api/v3/orderList", {"origClientOrderId": client_id})
            return client.signed(
                "GET", "spot", _ORDER_PATH, {"symbol": params["symbol"], "origClientOrderId": client_id}
            )
        except BinanceError as lookup:
            # Measured on the demo exchange: an unknown order answers -2013, an unknown list -2018.
            missing = lookup.code in (-2013, -2018)
            found = "was NOT found when looked up a moment later" if missing else "could not be looked up"
            raise BinanceError(
                f"Binance did not answer the placement, and the order {found} (client id {client_id}). "
                f'Its outcome is UNKNOWN: it may still appear. Check binance_orders(symbol="{params["symbol"]}", '
                'scope="all") before placing anything again, so the order is not doubled.',
                unknown_outcome=True,
            ) from exc


def _describe_list(response: dict[str, Any]) -> str:
    """An order-list response as its list id plus one line per leg."""
    reports = response.get("orderReports") or []
    if reports:
        legs = "\n".join(f"  {describe_order(report)}" for report in reports)
    else:
        legs = "\n".join(
            f"  order {leg.get('orderId')} {leg.get('symbol')} (client id {leg.get('clientOrderId')})"
            for leg in response.get("orders") or []
        )
    return f"order list {response.get('orderListId')}:\n{legs}"


def _with_trade_fees(client: BinanceClient, rules: SymbolRules, order: dict[str, Any], notes: list[str]) -> dict[str, Any]:
    """Give an order that came back without ``fills`` its fees.

    Only the placement answer carries fills. An order resolved by the
    unknown-outcome lookup has none, and exits sized without the fee would be
    for more coins than arrived. Its trades carry the same fee fields; when
    they cannot be read either, the highest standard fee is assumed.
    """
    executed = Decimal(str(order.get("executedQty", 0)))
    if "fills" in order or executed <= 0:
        return order
    try:
        trades = client.signed(
            "GET", "spot", "/api/v3/myTrades", {"symbol": rules.symbol, "orderId": order.get("orderId")}
        )
    except BinanceError:
        trades = None
    if isinstance(trades, list) and trades:
        return {**order, "fills": trades}
    if order.get("side") != "BUY":
        return order
    notes.append("the entry's fee could not be read, so the exits assume the highest standard fee (0.2%)")
    return {**order, "assumedBaseFee": executed * _WORST_CASE_FEE}


def _filled_summary(order: dict[str, Any], rules: SymbolRules) -> tuple[Decimal, str]:
    """(net base quantity received, human summary) for a filled market order.

    A buy's fee is usually charged in the asset bought, so what arrives is
    less than what executed; exits must be sized to what actually arrived.
    """
    executed = Decimal(str(order.get("executedQty", 0)))
    spent = Decimal(str(order.get("cummulativeQuoteQty", 0)))
    fees: dict[str, Decimal] = {}
    for fill in order.get("fills") or []:
        asset = str(fill.get("commissionAsset") or "")
        fees[asset] = fees.get(asset, Decimal(0)) + Decimal(str(fill.get("commission", 0)))
    net = executed
    if order.get("side") == "BUY":
        net -= fees.get(rules.base, Decimal(0)) + Decimal(str(order.get("assumedBaseFee", 0)))
    average = (spent / executed).quantize(_QUOTE_PRECISION) if executed > 0 else Decimal(0)
    fee_text = ", ".join(f"{fmt(amount)} {asset}" for asset, amount in fees.items() if amount > 0)
    summary = (
        f"{fmt(executed)} {rules.base} at average {fmt(average)} for {fmt(spent)} {rules.quote}"
        + (f" (fee {fee_text})" if fee_text else "")
        + f", order {order.get('orderId')}, status {order.get('status')}"
    )
    return net, summary


def _notes(notes: list[str]) -> str:
    return ("\nNote: " + "; ".join(notes) + ".") if notes else ""


@tool
@tool_errors
def binance_spot_order(
    account: Literal["live", "demo", "testnet"],
    symbol: str,
    side: Literal["buy", "sell"],
    order_type: Literal["market", "limit", "stop", "take_profit", "trailing_stop", "oco"],
    quantity: str = "",
    quote_amount: str = "",
    price: str = "",
    trigger_price: str = "",
    trailing_percent: str = "",
    take_profit: str = "",
    stop_loss: str = "",
    time_in_force: Literal["GTC", "IOC", "FOK"] = "GTC",
    post_only: bool = False,
    validate_only: bool = False,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,  # type: ignore[assignment]
) -> str:
    """Place a spot order on Binance: buy or sell a coin with funds the account holds.

    account="live" spends REAL money and a fill cannot be undone; "demo" and
    "testnet" use paper money. Spot cannot go short: a sell needs coins you hold.

    Order types:
    - market: fill now at the best available prices.
    - limit: fill at `price` or better; rests on the book until it fills.
    - stop: when the market reaches `trigger_price`, sell (trigger below the
      market, a stop loss) or buy (trigger above, a breakout entry).
    - take_profit: when the market reaches `trigger_price`, sell (trigger above
      the market) or buy (trigger below).
    - trailing_stop: a stop that follows the market at `trailing_percent`
      distance and fires when price reverses by that much.
    - oco: a take profit and a stop loss as one linked pair; when one fills
      the other is cancelled. `side` is the side of the pair itself: "sell" to
      protect coins you hold, "buy" to buy back after a sale.
    stop and take_profit fill at market once triggered unless `price` is also
    given, which makes the triggered order a limit order at that price.

    Attached exits: with market or limit, set take_profit and/or stop_loss to
    place the exits together with the entry. They are linked orders on the
    exchange, so they work while Nymeria is offline. With a limit entry the
    exits activate only once the entry has filled completely (a partly filled
    entry has none yet, so IOC is refused with exits). With a market entry
    they are placed right after the fill; if that second step fails the
    result starts with UNPROTECTED.

    Price, quantity and minimum order value (the exits' too) are checked
    against the symbol's rules before anything is sent; a refusal names the
    rule. A quantity is rounded down to the symbol's step size, and the
    result says so.

    Args:
        account: "live" (real money), "demo" or "testnet" (paper money).
        symbol: Symbol without a separator, e.g. "BTCUSDT" (buys or sells BTC, priced in USDT).
        side: "buy" or "sell" the first asset of the symbol.
        order_type: One of the types above.
        quantity: Amount of the first asset, e.g. "0.01". When selling, a percentage such as "100%" means that share of the free balance. Give quantity or quote_amount, not both.
        quote_amount: Amount of the second asset to spend (buy) or receive (sell), e.g. "50" for 50 USDT. When buying, "25%" means that share of the free balance.
        price: Limit price. Required for limit; optional for stop, take_profit and trailing_stop.
        trigger_price: Price that activates a stop or take_profit; for trailing_stop, an optional price the market must reach before trailing starts.
        trailing_percent: Trailing distance in percent for trailing_stop, e.g. "1.5".
        take_profit: Exit price to attach to a market or limit entry; the profit leg for oco.
        stop_loss: Exit trigger price to attach to a market or limit entry; the loss leg for oco. Fills at market once triggered, at no guaranteed price.
        time_in_force: For orders with a limit price: GTC rests until filled or cancelled, IOC fills what it can now and cancels the rest, FOK fills completely now or not at all.
        post_only: For limit: reject the order instead of letting it fill immediately as a taker.
        validate_only: Check the order and report what would be sent without placing it.
    """
    client = client_for(account, tool_name="binance_spot_order", config=config)
    stamp = account_stamp(client.account)
    rules = client.rules("spot", symbol)
    rules.require_trading()
    order_side = side.upper()
    limit_price = _optional(price, "price")
    trigger = _optional(trigger_price, "trigger_price")
    profit, loss = _optional(take_profit, "take_profit"), _optional(stop_loss, "stop_loss")
    has_exits = profit is not None or loss is not None

    if order_type in ("market", "limit", "oco"):
        if trigger is not None or trailing_percent.strip():
            raise OrderRefused(f"trigger_price and trailing_percent do not apply to order_type={order_type!r}.")
    elif has_exits:
        raise OrderRefused(
            "take_profit and stop_loss attach to market and limit entries (or form an oco). "
            f"order_type={order_type!r} is itself a trigger order; place the exits separately."
        )
    if post_only and order_type != "limit":
        raise OrderRefused("post_only applies to order_type=\"limit\" only.")
    if post_only and time_in_force != "GTC":
        raise OrderRefused("post_only orders rest on the book, so time_in_force must be GTC.")
    if order_type == "market" and limit_price is not None:
        raise OrderRefused('A market order has no price. Use order_type="limit" to set one.')
    if limit_price is not None:
        rules.check_price(limit_price, "price")

    if order_type == "market":
        return _market_order(
            client, rules, stamp, order_side, quantity, quote_amount, profit, loss, validate_only
        )
    if order_type == "limit":
        if limit_price is None:
            raise OrderRefused('order_type="limit" needs price.')
        return _limit_order(
            client, rules, stamp, order_side, quantity, quote_amount, limit_price,
            profit, loss, time_in_force, post_only, validate_only,
        )
    if order_type == "oco":
        return _oco_order(client, rules, stamp, order_side, quantity, quote_amount, limit_price, profit, loss, validate_only)
    return _trigger_order(
        client, rules, stamp, order_side, order_type, quantity, quote_amount, limit_price,
        trigger, trailing_percent, time_in_force, validate_only,
    )


_TESTED = "VALID: Binance accepted it as a test and nothing was placed."
_CHECKED_LOCALLY = (
    "VALID by local checks only, nothing was placed (Binance has no test call for linked orders)."
)


def _test_order(client: BinanceClient, params: dict[str, Any]) -> None:
    """Ask Binance to validate a single order without placing it."""
    client.signed("POST", "spot", f"{_ORDER_PATH}/test", params)


def _market_order(
    client: BinanceClient,
    rules: SymbolRules,
    stamp: str,
    side: str,
    quantity: str,
    quote_amount: str,
    profit: Optional[Decimal],
    loss: Optional[Decimal],
    validate_only: bool,
) -> str:
    if "MARKET" not in rules.order_types:
        raise OrderRefused(f"{rules.symbol} does not accept market orders.")
    last = _last_price(client, rules.symbol)
    sizing = _size_order(
        client, rules, side=side, quantity=quantity, quote_amount=quote_amount, unit_price=last, market_order=True
    )
    if sizing.quantity is not None:
        rules.check_notional(sizing.quantity, last, market_order=True)
    exit_side = _opposite(side)
    if profit is not None or loss is not None:
        _check_exit_prices(
            rules, exit_side=exit_side, reference=last, reference_name="current price",
            take_profit=profit, stop_loss=loss,
        )
        _check_price_band(client, rules, [("take_profit", exit_side, profit), ("stop_loss", exit_side, loss)])
        if profit is not None and loss is not None and not rules.oco_allowed:
            raise OrderRefused(f"{rules.symbol} does not allow linked take-profit and stop-loss orders (OCO).")
        expected = sizing.quantity
        if expected is None:
            assert sizing.quote is not None
            expected = floor_to_step(sizing.quote / last, rules.market_step_size or rules.step_size)
        _check_exits_placeable(
            rules, entry_side=side, entry_quantity=expected, deducts_fee=side == "BUY",
            profit=profit, loss=loss, reference=last,
        )
        _check_exit_capacity(client, rules, exit_side=exit_side, profit=profit, loss=loss)
    params: dict[str, Any] = {
        "symbol": rules.symbol,
        "side": side,
        "type": "MARKET",
        "quantity": sizing.quantity,
        "quoteOrderQty": sizing.quote,
        "newClientOrderId": new_client_order_id("entry" if (profit is not None or loss is not None) else "order"),
        "newOrderRespType": "FULL",
    }
    size_text = (
        f"{fmt(sizing.quantity)} {rules.base}" if sizing.quantity is not None else f"{fmt(sizing.quote)} {rules.quote} worth"
    )
    exits_text = _exit_plan(exit_side, profit, loss)
    has_exits = profit is not None or loss is not None
    if validate_only:
        _test_order(client, params)
        verdict = "VALID: Binance accepted it as a test and nothing was placed."
        if has_exits:
            verdict = (
                "VALID: Binance accepted the entry as a test and nothing was placed. The exits were checked "
                "against the symbol's rules here only (Binance has no test call for them)."
            )
        return (
            f"{stamp} {verdict} Would place: market {side} {size_text} of {rules.symbol} "
            f"(last price {fmt(last)}){exits_text}.{_notes(sizing.notes)}"
        )
    try:
        order = _place(client, _ORDER_PATH, params)
    except BinanceError as exc:
        if not (exc.unknown_outcome and has_exits):
            raise
        raise BinanceError(
            f'{exc} No take profit or stop loss was placed: once that read shows the entry filled, place them '
            f'with order_type="oco" (or a single stop), side="{exit_side.lower()}".',
            unknown_outcome=True,
        ) from exc
    order = _with_trade_fees(client, rules, order, sizing.notes)
    received, summary = _filled_summary(order, rules)
    head = f"{stamp} Market {side} {rules.symbol}: {summary}."
    if not has_exits:
        return head + _notes(sizing.notes)
    if received <= 0:
        return head + "\nNothing filled, so no exits were placed." + _notes(sizing.notes)
    exit_quantity = floor_to_step(received, rules.step_size)
    if exit_quantity != received:
        sizing.notes.append(
            f"exits sized to {fmt(exit_quantity)} {rules.base}: what arrived after the fee, rounded down to the "
            f"step {fmt(rules.step_size)}"
        )
    try:
        rules.fit_quantity(exit_quantity)
        if profit is not None and loss is not None:
            response = _place(
                client,
                _LIST_PATHS["oco"],
                {
                    "symbol": rules.symbol,
                    "side": exit_side,
                    "quantity": exit_quantity,
                    **_oco_legs(exit_side, profit, loss),
                    "listClientOrderId": new_client_order_id("order"),
                    "newOrderRespType": "RESULT",
                },
            )
            exits = "Exits placed, linked so that one filling cancels the other, as " + _describe_list(response)
        else:
            response = _place(client, _ORDER_PATH, _single_exit(rules.symbol, exit_side, exit_quantity, profit, loss))
            exits = "Exit placed: " + describe_order(response)
    except (BinanceError, OrderRefused) as exc:
        entry_line = f"Entry: market {side} {rules.symbol}: {summary}.\n"
        how = (
            f'order_type="oco" (or a single stop), side="{exit_side.lower()}", '
            f'quantity="{fmt(exit_quantity if exit_quantity > 0 else received)}"'
        )
        if isinstance(exc, BinanceError) and exc.unknown_outcome:
            # Not "the exits were not placed": they may exist, and a second
            # set could be accepted (a buy-back pair locks only quote).
            return (
                f"{stamp} EXITS UNKNOWN: the entry filled, and Binance did not confirm whether the exits were "
                f"placed. {exc}\n{entry_line}"
                f'Read binance_orders(symbol="{rules.symbol}", scope="open") first. If the exits are there, the '
                f"position is protected and nothing more is needed; only if they are not, place them with {how}."
                + _notes(sizing.notes)
            )
        return (
            f"{stamp} UNPROTECTED: the entry filled but the exits were NOT placed. {exc}\n{entry_line}"
            f"The position has no take profit or stop loss. Place them now with {how}."
            + _notes(sizing.notes)
        )
    return f"{head}\n{exits}{_notes(sizing.notes)}"


def _exit_plan(exit_side: str, profit: Optional[Decimal], loss: Optional[Decimal]) -> str:
    parts = []
    if profit is not None:
        parts.append(f"take profit {exit_side} at {fmt(profit)}")
    if loss is not None:
        parts.append(f"stop loss {exit_side} triggering at {fmt(loss)}")
    return (", then exits: " + " and ".join(parts)) if parts else ""


def _limit_order(
    client: BinanceClient,
    rules: SymbolRules,
    stamp: str,
    side: str,
    quantity: str,
    quote_amount: str,
    limit_price: Decimal,
    profit: Optional[Decimal],
    loss: Optional[Decimal],
    time_in_force: str,
    post_only: bool,
    validate_only: bool,
) -> str:
    kind = "LIMIT_MAKER" if post_only else "LIMIT"
    if kind not in rules.order_types:
        raise OrderRefused(f"{rules.symbol} does not accept {kind} orders.")
    sizing = _size_order(
        client, rules, side=side, quantity=quantity, quote_amount=quote_amount, unit_price=limit_price, market_order=False
    )
    assert sizing.quantity is not None
    rules.check_notional(sizing.quantity, limit_price)
    tif = None if post_only else time_in_force
    exit_side = _opposite(side)
    described = f"limit {side} {fmt(sizing.quantity)} {rules.base} of {rules.symbol} at {fmt(limit_price)}"

    if profit is None and loss is None:
        _check_price_band(client, rules, [("price", side, limit_price)])
        params: dict[str, Any] = {
            "symbol": rules.symbol,
            "side": side,
            "type": kind,
            "timeInForce": tif,
            "quantity": sizing.quantity,
            "price": limit_price,
            "newClientOrderId": new_client_order_id("order"),
            "newOrderRespType": "RESULT",
        }
        if validate_only:
            _test_order(client, params)
            return f"{stamp} {_TESTED} Would place: {described}.{_notes(sizing.notes)}"
        return f"{stamp} Placed {describe_order(_place(client, _ORDER_PATH, params))}.{_notes(sizing.notes)}"

    if time_in_force == "IOC":
        raise OrderRefused(
            "An IOC entry cannot carry attached exits: they activate only when the entry fills completely, "
            "so a partial fill would be left with no take profit or stop loss. Use GTC (rests until filled) "
            "or FOK (fills completely or not at all)."
        )
    _check_exit_prices(
        rules, exit_side=exit_side, reference=limit_price, reference_name="entry price",
        take_profit=profit, stop_loss=loss,
    )
    _check_price_band(
        client, rules, [("price", side, limit_price), ("take_profit", exit_side, profit), ("stop_loss", exit_side, loss)]
    )
    both = profit is not None and loss is not None
    if not rules.oto_allowed or (both and not rules.oco_allowed):
        raise OrderRefused(f"{rules.symbol} does not allow an entry with attached exits.")
    # A buy's fee usually comes out of the coins bought, so exits sized to the
    # full entry quantity would be short of balance. The "one pays the other"
    # lists size the exits from what the entry actually delivered; they exist
    # for buy entries only.
    pays_other = side == "BUY" and rules.opo_allowed
    _check_exits_placeable(
        rules, entry_side=side, entry_quantity=sizing.quantity, deducts_fee=pays_other,
        profit=profit, loss=loss, reference=limit_price,
    )
    params = {
        "symbol": rules.symbol,
        "listClientOrderId": new_client_order_id("order"),
        "newOrderRespType": "RESULT",
        "workingType": kind,
        "workingSide": side,
        "workingClientOrderId": new_client_order_id("entry"),
        "workingPrice": limit_price,
        "workingQuantity": sizing.quantity,
        "workingTimeInForce": tif,
        "pendingSide": exit_side,
    }
    if not pays_other:
        params["pendingQuantity"] = sizing.quantity
        if side == "BUY":
            sizing.notes.append(
                "the exits are sized to the full entry quantity; if the buy fee is charged in "
                f"{rules.base} they can be rejected for insufficient balance when the entry fills"
            )
    if both:
        assert profit is not None and loss is not None
        params.update(_oco_legs(exit_side, profit, loss, pending=True))
        path = _LIST_PATHS["opoco" if pays_other else "otoco"]
    else:
        single = _single_exit(rules.symbol, exit_side, sizing.quantity, profit, loss)
        params.update(
            {
                "pendingType": single["type"],
                "pendingPrice": single.get("price"),
                "pendingStopPrice": single.get("stopPrice"),
                "pendingTimeInForce": single.get("timeInForce"),
                "pendingClientOrderId": single["newClientOrderId"],
            }
        )
        path = _LIST_PATHS["opo" if pays_other else "oto"]
    plan = f"{described}{_exit_plan(exit_side, profit, loss)} (the exits activate when the entry fills completely)"
    if validate_only:
        return f"{stamp} {_CHECKED_LOCALLY} Would place: {plan}.{_notes(sizing.notes)}"
    response = _place(client, path, params)
    return (
        f"{stamp} Placed {plan}, as {_describe_list(response)}{_notes(sizing.notes)}"
    )


def _oco_order(
    client: BinanceClient,
    rules: SymbolRules,
    stamp: str,
    side: str,
    quantity: str,
    quote_amount: str,
    limit_price: Optional[Decimal],
    profit: Optional[Decimal],
    loss: Optional[Decimal],
    validate_only: bool,
) -> str:
    if profit is None or loss is None:
        raise OrderRefused('order_type="oco" needs both take_profit and stop_loss.')
    if limit_price is not None:
        raise OrderRefused('order_type="oco" takes take_profit and stop_loss, not price.')
    if quote_amount.strip():
        raise OrderRefused(f'order_type="oco" is sized with quantity (an amount of {rules.base}), not quote_amount.')
    if not rules.oco_allowed:
        raise OrderRefused(f"{rules.symbol} does not allow OCO orders.")
    last = _last_price(client, rules.symbol)
    _check_exit_prices(
        rules, exit_side=side, reference=last, reference_name="current price", take_profit=profit, stop_loss=loss
    )
    _check_price_band(client, rules, [("take_profit", side, profit), ("stop_loss", side, loss)])
    sizing = _size_order(
        client, rules, side=side, quantity=quantity, quote_amount="", unit_price=last, market_order=False
    )
    assert sizing.quantity is not None
    rules.check_notional(sizing.quantity, min(profit, loss))
    plan = (
        f"OCO {side} {fmt(sizing.quantity)} {rules.base} of {rules.symbol}: take profit at {fmt(profit)}, "
        f"stop loss triggering at {fmt(loss)} (current price {fmt(last)})"
    )
    if validate_only:
        return f"{stamp} {_CHECKED_LOCALLY} Would place: {plan}.{_notes(sizing.notes)}"
    response = _place(
        client,
        _LIST_PATHS["oco"],
        {
            "symbol": rules.symbol,
            "side": side,
            "quantity": sizing.quantity,
            **_oco_legs(side, profit, loss),
            "listClientOrderId": new_client_order_id("order"),
            "newOrderRespType": "RESULT",
        },
    )
    return f"{stamp} Placed {plan}, as {_describe_list(response)}{_notes(sizing.notes)}"


def _trigger_order(
    client: BinanceClient,
    rules: SymbolRules,
    stamp: str,
    side: str,
    order_type: str,
    quantity: str,
    quote_amount: str,
    limit_price: Optional[Decimal],
    trigger: Optional[Decimal],
    trailing_percent: str,
    time_in_force: str,
    validate_only: bool,
) -> str:
    last = _last_price(client, rules.symbol)
    selling = side == "SELL"
    trailing_bips: Optional[int] = None
    if order_type == "trailing_stop":
        if not rules.trailing_allowed:
            raise OrderRefused(f"{rules.symbol} does not allow trailing stops.")
        bips = to_decimal(trailing_percent, "trailing_percent") * 100
        if bips != bips.to_integral_value():
            raise OrderRefused("trailing_percent supports two decimal places at most, e.g. \"1.25\".")
        trailing_bips = int(bips)
        # With an activation price the order starts trailing once the market
        # reaches it. Binance decides "reaches" from the order type, so the
        # type follows which side of the market the activation price is on.
        base_type = "STOP_LOSS"
        if trigger is not None:
            rules.check_price(trigger, "trigger_price")
            beyond = trigger > last if selling else trigger < last
            base_type = "TAKE_PROFIT" if beyond else "STOP_LOSS"
        lowest, highest = rules.trailing_range(side, base_type)
        if highest and not (lowest <= trailing_bips <= highest):
            raise OrderRefused(
                f"trailing_percent must be between {fmt(Decimal(lowest) / 100)} and "
                f"{fmt(Decimal(highest) / 100)} for this {rules.symbol} order, got {trailing_percent.strip()}."
            )
        label = f"trailing stop {side} trailing {trailing_percent.strip()}%" + (
            f" once the market reaches {fmt(trigger)}" if trigger is not None else ""
        )
    else:
        if trailing_percent.strip():
            raise OrderRefused('trailing_percent applies to order_type="trailing_stop" only.')
        if trigger is None:
            raise OrderRefused(f'order_type="{order_type}" needs trigger_price.')
        rules.check_price(trigger, "trigger_price")
        base_type = "STOP_LOSS" if order_type == "stop" else "TAKE_PROFIT"
        # stop: sell below / buy above. take_profit: sell above / buy below.
        needs_below = selling if order_type == "stop" else not selling
        if (trigger >= last) if needs_below else (trigger <= last):
            other = "take_profit" if order_type == "stop" else "stop"
            raise OrderRefused(
                f"A {order_type} {side.lower()} needs trigger_price {'below' if needs_below else 'above'} "
                f"the current price {fmt(last)}, got {fmt(trigger)}; it would trigger immediately. "
                f'To {side.lower()} when the market reaches {fmt(trigger)}, use order_type="{other}".'
            )
        label = f"{order_type.replace('_', ' ')} {side} triggering at {fmt(trigger)}"
    kind = f"{base_type}_LIMIT" if limit_price is not None else base_type
    if kind not in rules.order_types:
        hint = "give price to make it a limit order once triggered" if limit_price is None else "omit price"
        raise OrderRefused(f"{rules.symbol} does not accept {kind} orders; {hint}.")
    _check_price_band(client, rules, [("trigger_price", side, trigger), ("price", side, limit_price)])
    sizing = _size_order(
        client, rules, side=side, quantity=quantity, quote_amount=quote_amount,
        unit_price=limit_price or trigger or last, market_order=False,
    )
    assert sizing.quantity is not None
    rules.check_notional(sizing.quantity, limit_price or trigger or last)
    # A sell-side trigger order is an exit: label it, so a later read or a
    # trigger event can say which kind filled.
    role = "order"
    if selling:
        role = "tp" if order_type == "take_profit" else "sl"
    params: dict[str, Any] = {
        "symbol": rules.symbol,
        "side": side,
        "type": kind,
        "timeInForce": time_in_force if limit_price is not None else None,
        "quantity": sizing.quantity,
        "price": limit_price,
        "stopPrice": trigger,
        "trailingDelta": trailing_bips,
        "newClientOrderId": new_client_order_id(role),
        "newOrderRespType": "RESULT",
    }
    described = (
        f"{label}, {fmt(sizing.quantity)} {rules.base} of {rules.symbol}, "
        + (f"as a limit order at {fmt(limit_price)}" if limit_price is not None else "filling at market")
        + f" (current price {fmt(last)})"
    )
    if validate_only:
        _test_order(client, params)
        return f"{stamp} {_TESTED} Would place: {described}.{_notes(sizing.notes)}"
    order = _place(client, _ORDER_PATH, params)
    return f"{stamp} Placed {described}: {describe_order(order)}.{_notes(sizing.notes)}"


def _cancelled_lines(payload: Any) -> list[str]:
    """Flatten a cancel response (orders and order lists) into one line per order."""
    lines: list[str] = []
    for item in payload if isinstance(payload, list) else [payload]:
        if not isinstance(item, dict):
            continue
        reports = item.get("orderReports")
        if reports:
            lines.append(f"order list {item.get('orderListId')} cancelled:")
            lines.extend(f"  {describe_order(report)}" for report in reports)
            for report in reports:
                filled = Decimal(str(report.get("executedQty") or 0))
                if order_role_key(report) == "entry" and filled > 0:
                    lines.append(
                        f"  Note: entry order {report.get('orderId')} had already filled {fmt(filled)} before the "
                        "cancel. That fill stands, and it now has no take profit or stop loss from this list."
                    )
        else:
            lines.append(describe_order(item))
    return lines


@tool
@tool_errors
def binance_cancel_orders(
    account: Literal["live", "demo", "testnet"],
    symbol: str,
    order_id: str,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,  # type: ignore[assignment]
) -> str:
    """Cancel open spot orders on Binance: one order, or every open order on a symbol.

    Cancelling one leg of an order list (an entry with attached exits, or an
    OCO pair) cancels the WHOLE list, including a take profit or stop loss that
    was protecting a position. An order that has already filled cannot be
    cancelled; the fill stands, and what a partly filled entry has bought
    stays in the account with no exits.

    Args:
        account: "live" (real money), "demo" or "testnet" (paper money).
        symbol: Symbol the order is on, e.g. "BTCUSDT".
        order_id: The numeric order id to cancel, or "all" to cancel every open order on the symbol.
    """
    client = client_for(account, tool_name="binance_cancel_orders", config=config)
    stamp = account_stamp(client.account)
    name = normalize_symbol(symbol)
    target = order_id.strip()
    if not target:
        raise OrderRefused('order_id is required: a numeric order id, or "all".')
    if target.lower() == "all":
        try:
            payload = client.signed("DELETE", "spot", "/api/v3/openOrders", {"symbol": name})
        except BinanceError as exc:
            if exc.code == -2011:
                return f"{stamp} No open orders on {name} to cancel."
            raise
        lines = _cancelled_lines(payload)
        return f"{stamp} Cancelled every open order on {name}:\n" + "\n".join(lines)
    payload = client.signed("DELETE", "spot", _ORDER_PATH, {"symbol": name, "orderId": target})
    lines = _cancelled_lines(payload)
    if isinstance(payload, dict) and payload.get("orderReports"):
        return (
            f"{stamp} Order {target} belongs to an order list, so the whole list was cancelled:\n"
            + "\n".join(lines)
        )
    return f"{stamp} Cancelled {lines[0] if lines else f'order {target}'}."


@tool
@tool_errors
def binance_modify_order(
    account: Literal["live", "demo", "testnet"],
    symbol: str,
    order_id: str,
    price: str = "",
    trigger_price: str = "",
    quantity: str = "",
    config: Annotated[RunnableConfig, InjectedToolArg] = None,  # type: ignore[assignment]
) -> str:
    """Change the price, trigger price or remaining quantity of an open spot order on Binance.

    Give at least one of price, trigger_price or quantity; an empty one keeps
    its current value. Reducing only the quantity keeps the order's place
    in the queue. Any other change replaces the order: the old one is cancelled
    and a new one placed under a NEW order id (returned), losing the queue
    position. A change Binance would reject after the cancel (a trigger price
    on the wrong side of the market, a post-only price that would fill at
    once) is refused and nothing changes; if a replacement is rejected anyway,
    no order is left working and the result says so.

    Not modified in place: a trailing stop (only its quantity can be reduced)
    and a leg of an order list (an entry with attached exits, or an OCO
    pair). The refusal says what to cancel and place instead.

    Args:
        account: "live" (real money), "demo" or "testnet" (paper money).
        symbol: Symbol the order is on, e.g. "BTCUSDT".
        order_id: Numeric id of the open order to change.
        price: New limit price.
        trigger_price: New trigger price, for a stop or take-profit order.
        quantity: New quantity still to fill (not counting what already filled).
    """
    client = client_for(account, tool_name="binance_modify_order", config=config)
    stamp = account_stamp(client.account)
    rules = client.rules("spot", symbol)
    new_price = _optional(price, "price")
    new_trigger = _optional(trigger_price, "trigger_price")
    new_quantity = _optional(quantity, "quantity")
    if new_price is None and new_trigger is None and new_quantity is None:
        raise OrderRefused("Give at least one of price, trigger_price or quantity to change.")
    if not order_id.strip():
        raise OrderRefused("order_id is required: the numeric id of the open order to change.")
    order = client.signed("GET", "spot", _ORDER_PATH, {"symbol": rules.symbol, "orderId": order_id.strip()})
    number = order.get("orderId")
    list_id = order.get("orderListId")
    # A leg still waiting on its entry (PENDING_NEW) is a live list leg too.
    if isinstance(list_id, int) and list_id >= 0 and order.get("status") in _OPEN_STATUSES | {"PENDING_NEW"}:
        raise OrderRefused(_list_leg_refusal(order, list_id))
    if order.get("status") not in _OPEN_STATUSES:
        raise OrderRefused(f"Order {number} is {order.get('status')}, so there is nothing left to change.")
    kind, side = str(order.get("type")), str(order.get("side"))
    if order.get("pegPriceType"):
        raise OrderRefused(
            f"Order {number} is a pegged order (its price follows the book). Replacing it here would turn it "
            "into a plain order, so it is not modified: cancel it and place a new one."
        )
    if new_price is not None and kind not in _PRICED_TYPES:
        raise OrderRefused(f"Order {number} is a {kind} order and has no limit price to change.")
    if new_trigger is not None and kind not in _TRIGGER_TYPES:
        raise OrderRefused(f"Order {number} is a {kind} order and has no trigger price to change.")
    executed = Decimal(str(order.get("executedQty", 0)))
    remaining = Decimal(str(order.get("origQty", 0))) - executed
    current_price = Decimal(str(order.get("price") or 0))
    current_trigger = Decimal(str(order.get("stopPrice") or 0))
    notes: list[str] = []
    if new_price is not None:
        rules.check_price(new_price, "price")
    if new_trigger is not None:
        rules.check_price(new_trigger, "trigger_price")
    target_quantity = _fit(rules, new_quantity, notes) if new_quantity is not None else remaining
    effective_price = new_price if new_price is not None else current_price
    effective_trigger = new_trigger if new_trigger is not None else current_trigger
    same_prices = effective_price == current_price and effective_trigger == current_trigger
    if same_prices and target_quantity == remaining:
        # A replace that changes nothing would still give up the queue position.
        raise OrderRefused(f"Order {number} already has those values, so there is nothing to change.")

    if same_prices and target_quantity < remaining and rules.amend_allowed:
        amended = client.signed(
            "PUT",
            "spot",
            f"{_ORDER_PATH}/amend/keepPriority",
            {
                "symbol": rules.symbol,
                "orderId": number,
                "newQty": executed + target_quantity,
                # Without this Binance mints a random client id for the amended
                # order, and its take-profit or stop-loss label is lost.
                "newClientOrderId": order.get("clientOrderId"),
            },
        )
        shown = amended.get("amendedOrder") if isinstance(amended, dict) else None
        detail = describe_order(shown) if isinstance(shown, dict) else f"order {number}"
        return (
            f"{stamp} Reduced the remaining quantity to {fmt(target_quantity)} {rules.base}, keeping the "
            f"order's place in the queue: {detail}.{_notes(notes)}"
        )
    if order.get("trailingDelta"):
        raise OrderRefused(
            f"Order {number} is a trailing stop. A replacement would start trailing again from the current "
            "price and lose the level it has already followed the market to, so it is not replaced (a "
            "quantity reduction alone is made in place where the symbol supports it). To change it, "
            "cancel it and place a new trailing_stop."
        )
    if not rules.cancel_replace_allowed:
        raise OrderRefused(
            f"{rules.symbol} does not support replacing an order in one step. Cancel order "
            f"{number} and place a new one."
        )
    reference = effective_price if effective_price > 0 else effective_trigger
    if reference > 0:
        rules.check_notional(target_quantity, reference)
    # Binance cancels the old order first and judges the new one second, so a
    # replacement it rejects leaves NOTHING working. The two rejections that
    # can be foreseen are refused here, before the cancel.
    lost = f"Binance would cancel order {number} and then reject its replacement, leaving no order working. Nothing was changed."
    if kind in _TRIGGER_TYPES and effective_trigger > 0:
        last = _last_price(client, rules.symbol)
        # A stop sells below the market and buys above it; a take profit is the reverse.
        needs_below = (side == "SELL") == kind.startswith("STOP_LOSS")
        if (effective_trigger >= last) if needs_below else (effective_trigger <= last):
            raise OrderRefused(
                f"Order {number} is a {kind} {side} and needs its trigger price "
                f"{'below' if needs_below else 'above'} the current price {fmt(last)}, got "
                f"{fmt(effective_trigger)}: it would trigger immediately. {lost}"
            )
    # A replacement is a new order: Binance judges every price it carries
    # again, the unchanged ones included.
    _check_price_band(
        client,
        rules,
        [
            ("price", side, effective_price if kind in _PRICED_TYPES and effective_price > 0 else None),
            ("trigger_price", side, effective_trigger if kind in _TRIGGER_TYPES and effective_trigger > 0 else None),
        ],
    )
    if kind == "LIMIT_MAKER":
        book = client.public("spot", "/api/v3/ticker/bookTicker", {"symbol": rules.symbol})
        best = Decimal(str(book["askPrice" if side == "BUY" else "bidPrice"]))
        if best > 0 and ((effective_price >= best) if side == "BUY" else (effective_price <= best)):
            raise OrderRefused(
                f"Order {number} is post-only, and a {side.lower()} at {fmt(effective_price)} would fill "
                f"immediately against the best {'ask' if side == 'BUY' else 'bid'} {fmt(best)}. {lost}"
            )
    iceberg = Decimal(str(order.get("icebergQty") or 0))
    params: dict[str, Any] = {
        "symbol": rules.symbol,
        "side": side,
        "type": kind,
        "cancelReplaceMode": "STOP_ON_FAILURE",
        "cancelOrderId": number,
        "quantity": target_quantity,
        "price": effective_price if kind in _PRICED_TYPES else None,
        "stopPrice": effective_trigger if kind in _TRIGGER_TYPES and effective_trigger > 0 else None,
        "timeInForce": order.get("timeInForce") if kind in _PRICED_TYPES and kind != "LIMIT_MAKER" else None,
        # What the order was placed with and the replacement would otherwise
        # lose: a hidden (iceberg) size, its self-trade rule, its strategy tags.
        "icebergQty": iceberg if iceberg > 0 else None,
        "selfTradePreventionMode": order.get("selfTradePreventionMode"),
        "strategyId": order.get("strategyId"),
        "strategyType": order.get("strategyType"),
        "newClientOrderId": new_client_order_id(order_role_key(order)),
        "newOrderRespType": "RESULT",
    }
    try:
        response = client.signed("POST", "spot", f"{_ORDER_PATH}/cancelReplace", params)
    except BinanceError as exc:
        return _replace_failure(client, stamp, rules, order, params, exc)
    replacement = response.get("newOrderResponse") or {}
    return (
        f"{stamp} Replaced order {number} (cancelled) with {describe_order(replacement)}."
        f"{_notes(notes)}"
    )


def _list_leg_refusal(order: dict[str, Any], list_id: int) -> str:
    """Why a list leg is not modified, and what to place instead.

    The wrong advice here costs money: told to "place a new one", an agent
    whose entry has already filled repeats the entry and doubles the position.
    """
    head = (
        f"Order {order.get('orderId')} belongs to order list {list_id}, and replacing one leg would cancel "
        "the whole list, so it is not modified in place. Cancel the list with binance_cancel_orders"
    )
    role = order_role_key(order)
    if order.get("status") == "PENDING_NEW" or role == "entry":
        partly = role == "entry" and Decimal(str(order.get("executedQty") or 0)) > 0
        return (
            f"{head} and place the entry with its exits again."
            + (" What the entry has already filled stays in the account without exits." if partly else "")
        )
    if role in ("tp", "sl"):
        return (
            f"{head}, then place the exits again on the coins they were protecting: binance_spot_order("
            f'order_type="oco", side="{str(order.get("side")).lower()}", ...) for a take profit and stop loss pair, '
            "or a single stop or take_profit order. If this list came from an entry with exits, that entry has "
            "already filled: do not place it again."
        )
    return (
        f"{head} and place what you want now: an oco on coins you already hold, or the entry with its exits "
        "again if the entry has not filled."
    )


def _reason(part: Any) -> str:
    if isinstance(part, dict) and part.get("msg"):
        return f"{part.get('msg')} (code {part.get('code')})"
    return "no reason given"


def _replace_failure(
    client: BinanceClient,
    stamp: str,
    rules: SymbolRules,
    order: dict[str, Any],
    params: dict[str, Any],
    exc: BinanceError,
) -> str:
    """Say exactly what state a failed replace left behind.

    The dangerous case is the cancel succeeding and the new order being
    rejected: nothing is working any more, which matters most when the order
    was a stop loss.
    """
    order_id = order.get("orderId")
    if exc.unknown_outcome:
        time.sleep(_UNKNOWN_OUTCOME_WAIT_SECONDS)
        try:
            found = client.signed(
                "GET", "spot", _ORDER_PATH, {"symbol": rules.symbol, "origClientOrderId": params["newClientOrderId"]}
            )
            return f"{stamp} Replaced order {order_id} (cancelled) with {describe_order(found)}."
        except BinanceError:
            # The replacement is not there (yet). What the original is doing
            # now settles most of what the caller needs to know.
            pass
        try:
            current = client.signed("GET", "spot", _ORDER_PATH, {"symbol": rules.symbol, "orderId": order_id})
        except BinanceError:
            return (
                f"[Error]: {stamp} Binance did not answer the replace, and neither the new order nor order "
                f"{order_id} could be read a moment later. The outcome is UNKNOWN: order {order_id} may or "
                f'may not still be working. Check binance_orders(symbol="{rules.symbol}", scope="all") before '
                "doing anything else."
            )
        status = current.get("status")
        if status in _OPEN_STATUSES:
            return (
                f"[Error]: {stamp} Binance did not answer the replace. Order {order_id} is still working "
                f"unchanged (status {status}) and no replacement exists so far. The replace may still be "
                f"applied late: check binance_orders for {rules.symbol} before changing the order again."
            )
        return (
            f"[Error]: {stamp} Binance did not answer the replace. Order {order_id} is now {status} and its "
            f"replacement was not found, so there may be NO order working. Check "
            f'binance_orders(symbol="{rules.symbol}", scope="open") and place a new order if nothing is there.'
        )
    data = exc.data if isinstance(exc.data, dict) else {}
    cancel_result, new_result = data.get("cancelResult"), data.get("newOrderResult")
    if cancel_result == "SUCCESS" and new_result != "SUCCESS":
        return (
            f"[Error]: {stamp} Order {order_id} was CANCELLED but its replacement was rejected: "
            f"{_reason(data.get('newOrderResponse'))}. No order is working now. Place a new one."
        )
    if cancel_result == "FAILURE":
        return (
            f"[Error]: {stamp} Order {order_id} was not changed: it could not be cancelled "
            f"({_reason(data.get('cancelResponse'))}), so no replacement was attempted. It may have "
            "filled or been cancelled already; check binance_orders."
        )
    return f"[Error]: {stamp} {exc}"


BINANCE_SPOT_TOOLS = [
    binance_spot_order,
    binance_cancel_orders,
    binance_modify_order,
]

register_tool_group(ToolGroup(name="binance_spot", tools=tuple(BINANCE_SPOT_TOOLS)))
