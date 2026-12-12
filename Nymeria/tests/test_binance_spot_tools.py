"""Binance spot trading tools: what reaches the exchange and what the caller is told.

Each test states a behavior from the Binance tools plan (B7 to B14): what is
sent, what is refused before anything is sent, and what the result says.
"Nothing was sent" is asserted on the fake's record of POST/PUT/DELETE calls,
because a refusal that still placed an order is the failure that costs money.

Edges not covered: iceberg and pegged orders (not exposed by the tool), and
self-trade-prevention modes (left at the symbol default).
"""

from __future__ import annotations

import httpx
import pytest

from _binance_fake import ALICE, LIVE_HOST, save_credential, seq, setup, symbol_entry  # type: ignore[import-not-found]

from nymeria.tools import binance_spot as spot

ORDER = "/api/v3/order"
OCO = "/api/v3/orderList/oco"


@pytest.fixture
def exchange(tmp_path, monkeypatch):
    fake, repo = setup(tmp_path, monkeypatch)
    save_credential(repo)
    # An unknown outcome waits before its lookup; tests must not really sleep.
    monkeypatch.setattr(spot, "_UNKNOWN_OUTCOME_WAIT_SECONDS", 0.0)
    return fake, repo


def place(**args) -> str:
    return spot.binance_spot_order.invoke({"account": "demo", "symbol": "BTCUSDT", **args}, config=ALICE)


def writes(fake) -> list:
    return [call for call in fake.calls if call.method in ("POST", "PUT", "DELETE")]


def echo_order(call) -> dict:
    """Answer a placement the way Binance does: the order as accepted."""
    params = call.params
    return {
        "symbol": params["symbol"],
        "orderId": 1001,
        "orderListId": -1,
        "clientOrderId": params.get("newClientOrderId", ""),
        "price": params.get("price", "0"),
        "origQty": params.get("quantity", "0"),
        "executedQty": "0",
        "cummulativeQuoteQty": "0",
        "status": "NEW",
        "type": params["type"],
        "side": params["side"],
        "stopPrice": params.get("stopPrice", "0"),
        "transactTime": 1765497600000,
    }


def filled_market(executed: str = "0.00100000", spent: str = "50.00000000", fee: str = "0.00000100", fee_asset: str = "BTC"):
    def answer(call) -> dict:
        return {
            **echo_order(call),
            "origQty": executed,
            "executedQty": executed,
            "cummulativeQuoteQty": spent,
            "status": "FILLED",
            "fills": [{"price": "50000.00", "qty": executed, "commission": fee, "commissionAsset": fee_asset}],
        }

    return answer


def list_response(call) -> dict:
    """Answer a list placement the way Binance does: one report per leg."""
    params = call.params
    symbol = params.get("symbol", "BTCUSDT")  # a list lookup by client id carries no symbol
    reports = []

    def leg(prefix: str, *, side: str, quantity: str, status: str = "NEW") -> None:
        if f"{prefix}Type" not in params:
            return
        reports.append(
            {
                "symbol": symbol,
                "orderId": 2001 + len(reports),
                "orderListId": 77,
                "clientOrderId": params.get(f"{prefix}ClientOrderId", ""),
                "price": params.get(f"{prefix}Price", "0.00000000"),
                "origQty": quantity,
                "executedQty": "0.00000000",
                "cummulativeQuoteQty": "0.00000000",
                "status": status,
                "type": params[f"{prefix}Type"],
                "side": side,
                "stopPrice": params.get(f"{prefix}StopPrice", "0.00000000"),
                "transactTime": 1765497600000,
            }
        )

    if "workingType" in params:
        leg("working", side=params["workingSide"], quantity=params["workingQuantity"])
        # The "one pays the other" lists carry no pending quantity: Binance
        # sets it from what the entry delivers.
        waiting = params.get("pendingQuantity", "0.00000000")
        for prefix in ("pending", "pendingAbove", "pendingBelow"):
            leg(prefix, side=params["pendingSide"], quantity=waiting, status="PENDING_NEW")
    else:
        for prefix in ("above", "below"):
            leg(prefix, side=params.get("side", "SELL"), quantity=params.get("quantity", "0"))
    return {
        "orderListId": 77,
        "orders": [
            {"symbol": symbol, "orderId": report["orderId"], "clientOrderId": report["clientOrderId"]}
            for report in reports
        ]
        or [{"symbol": symbol, "orderId": 2001, "clientOrderId": "leg"}],
        "orderReports": reports,
    }


# -- market orders -----------------------------------------------------------


def test_market_buy_by_quote_amount_spends_exactly_that_much(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, filled_market())

    result = place(side="buy", order_type="market", quote_amount="50")

    sent = fake.sent("POST", ORDER)
    assert len(sent) == 1
    assert sent[0].params["type"] == "MARKET" and sent[0].params["side"] == "BUY"
    assert sent[0].params["quoteOrderQty"] == "50"
    assert "quantity" not in sent[0].params
    assert result.startswith("[DEMO] Market BUY BTCUSDT: 0.001 BTC at average 50000 for 50 USDT (fee 0.000001 BTC)")
    assert "status FILLED" in result


def test_selling_a_percentage_uses_the_free_balance_rounded_down(exchange):
    fake, _ = exchange  # free BTC is 0.12345678, step 0.00001
    fake.on("POST", ORDER, filled_market(executed="0.06172", spent="3086.00"))

    result = place(side="sell", order_type="market", quantity="50%")

    assert fake.sent("POST", ORDER)[0].params["quantity"] == "0.06172"
    assert "50% of the free 0.12345678 BTC" in result
    assert "quantity rounded down to 0.06172 (step 0.00001)" in result


def test_buying_a_percentage_of_the_quote_balance(exchange):
    fake, _ = exchange  # free USDT is 1000
    fake.on("POST", ORDER, filled_market())

    place(side="buy", order_type="market", quote_amount="25%")

    assert fake.sent("POST", ORDER)[0].params["quoteOrderQty"] == "250"


@pytest.mark.parametrize(
    "args, reason",
    [
        ({"side": "buy", "quantity": "50%"}, "only makes sense when selling"),
        ({"side": "sell", "quote_amount": "50%"}, "only makes sense when buying"),
        ({"side": "buy"}, "exactly one of quantity"),
        ({"side": "buy", "quantity": "0.01", "quote_amount": "50"}, "exactly one of quantity"),
        ({"side": "sell", "quantity": "150%"}, "cannot be more than 100%"),
        ({"side": "buy", "quantity": "abc"}, "quantity must be a number"),
        ({"side": "buy", "quantity": "0.000001"}, "minimum order quantity"),
        ({"side": "buy", "quote_amount": "4.99"}, "minimum order value of 5 USDT"),
        ({"side": "buy", "quantity": "0.00009"}, "minimum order value of 5 USDT"),
        ({"side": "buy", "quantity": "0.01", "price": "50000"}, "A market order has no price"),
        ({"side": "buy", "quantity": "0.01", "trigger_price": "51000"}, "do not apply"),
        ({"side": "buy", "quantity": "0.01", "post_only": True}, "post_only applies to"),
    ],
)
def test_a_market_order_that_cannot_be_right_is_refused_and_nothing_is_sent(exchange, args, reason):
    fake, _ = exchange

    result = place(order_type="market", **args)

    assert result.startswith("[Error]: [DEMO]")
    assert reason in result
    assert writes(fake) == []


def test_selling_with_no_free_balance_is_refused(exchange):
    fake, _ = exchange
    fake.balances = [{"asset": "USDT", "free": "10", "locked": "0"}]

    result = place(side="sell", order_type="market", quantity="100%")

    assert "No free BTC to sell" in result
    assert writes(fake) == []


def test_a_symbol_that_is_not_trading_is_refused(exchange):
    fake, _ = exchange
    fake.symbols = [symbol_entry(status="BREAK")]

    result = place(side="buy", order_type="market", quote_amount="50")

    assert "not trading right now (status BREAK)" in result
    assert writes(fake) == []


def test_without_a_credential_nothing_is_sent(tmp_path, monkeypatch):
    fake, _ = setup(tmp_path, monkeypatch)  # no credential saved

    result = spot.binance_spot_order.invoke(
        {"account": "live", "symbol": "BTCUSDT", "side": "buy", "order_type": "market", "quote_amount": "50"},
        config=ALICE,
    )

    assert result.startswith("[Error]: [LIVE] No usable Binance live credential")
    assert fake.calls == []


def test_a_live_order_goes_to_the_live_exchange_and_says_live(exchange):
    fake, repo = exchange
    save_credential(repo, provider="binance")
    fake.on("POST", ORDER, filled_market())

    result = spot.binance_spot_order.invoke(
        {"account": "live", "symbol": "BTCUSDT", "side": "buy", "order_type": "market", "quote_amount": "50"},
        config=ALICE,
    )

    assert result.startswith("[LIVE] Market BUY")
    assert {call.host for call in fake.calls} == {LIVE_HOST}


# -- limit orders ------------------------------------------------------------


def test_limit_order_carries_price_quantity_and_time_in_force(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, echo_order)

    result = place(side="buy", order_type="limit", quantity="0.01", price="45000", time_in_force="IOC")

    params = fake.sent("POST", ORDER)[0].params
    assert (params["type"], params["price"], params["quantity"], params["timeInForce"]) == ("LIMIT", "45000", "0.01", "IOC")
    assert result.startswith("[DEMO] Placed order 1001, BTCUSDT BUY LIMIT, quantity 0.01, price 45000, status NEW")


def test_limit_quote_amount_becomes_a_quantity_at_the_limit_price(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, echo_order)

    result = place(side="buy", order_type="limit", quote_amount="100", price="45000")

    assert fake.sent("POST", ORDER)[0].params["quantity"] == "0.00222"  # 100 / 45000 = 0.002222..., floored
    assert "quantity rounded down to 0.00222" in result
    # The conversion is shown at a readable precision, not Decimal's 28 digits.
    assert "Note: 100 USDT at 45000 is 0.00222222 BTC; quantity rounded down" in result


def test_post_only_is_a_maker_order_with_no_time_in_force(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, echo_order)

    place(side="sell", order_type="limit", quantity="0.01", price="55000", post_only=True)

    params = fake.sent("POST", ORDER)[0].params
    assert params["type"] == "LIMIT_MAKER"
    assert "timeInForce" not in params


@pytest.mark.parametrize(
    "args, reason",
    [
        ({"quantity": "0.01"}, "needs price"),
        ({"quantity": "0.01", "price": "45000.005"}, "Nearest valid prices: 45000 or 45000.01"),
        ({"quantity": "0.0001", "price": "45000"}, "minimum order value of 5 USDT"),
        ({"quantity": "0.01", "price": "45000", "post_only": True, "time_in_force": "FOK"}, "must be GTC"),
        ({"quantity": "0.01", "price": "45000", "trailing_percent": "1"}, "do not apply"),
        ({"quantity": "0.01", "price": "-5"}, "price must be greater than zero"),
    ],
)
def test_a_limit_order_that_breaks_a_rule_is_refused_and_nothing_is_sent(exchange, args, reason):
    fake, _ = exchange

    result = place(side="buy", order_type="limit", **args)

    assert result.startswith("[Error]: [DEMO]")
    assert reason in result
    assert writes(fake) == []


# -- entries with attached exits (B9) ---------------------------------------


def test_limit_buy_with_both_exits_is_one_linked_list_sized_by_what_the_entry_delivers(exchange):
    fake, _ = exchange
    fake.on("POST", "/api/v3/orderList/opoco", list_response)

    result = place(side="buy", order_type="limit", quantity="0.01", price="45000", take_profit="50000", stop_loss="43000")

    assert [call.path for call in writes(fake)] == ["/api/v3/orderList/opoco"]
    params = writes(fake)[0].params
    assert (params["workingType"], params["workingSide"], params["workingPrice"], params["workingQuantity"]) == (
        "LIMIT", "BUY", "45000", "0.01",
    )
    assert params["pendingSide"] == "SELL"
    assert (params["pendingAboveType"], params["pendingAbovePrice"]) == ("LIMIT_MAKER", "50000")
    assert (params["pendingBelowType"], params["pendingBelowStopPrice"]) == ("STOP_LOSS", "43000")
    assert "pendingQuantity" not in params  # the exchange sizes the exits from the fill
    assert params["workingClientOrderId"].startswith("nym-entry-")
    assert params["pendingAboveClientOrderId"].startswith("nym-tp-")
    assert params["pendingBelowClientOrderId"].startswith("nym-sl-")
    assert "the exits activate when the entry fills completely" in result
    assert "order list 77" in result


def test_without_pay_the_other_support_the_exits_carry_the_entry_quantity_and_a_warning(exchange):
    fake, _ = exchange
    fake.symbols = [symbol_entry(opoAllowed=False)]
    fake.on("POST", "/api/v3/orderList/otoco", list_response)

    result = place(side="buy", order_type="limit", quantity="0.01", price="45000", take_profit="50000", stop_loss="43000")

    params = writes(fake)[0].params
    assert params["pendingQuantity"] == "0.01"
    assert "can be rejected for insufficient balance" in result


def test_limit_sell_with_exits_buys_back_with_the_stop_above(exchange):
    fake, _ = exchange
    fake.on("POST", "/api/v3/orderList/otoco", list_response)

    place(side="sell", order_type="limit", quantity="0.01", price="55000", take_profit="50000", stop_loss="57000")

    params = writes(fake)[0].params
    assert params["pendingSide"] == "BUY" and params["pendingQuantity"] == "0.01"
    assert (params["pendingAboveType"], params["pendingAboveStopPrice"]) == ("STOP_LOSS", "57000")
    assert (params["pendingBelowType"], params["pendingBelowStopPrice"]) == ("TAKE_PROFIT", "50000")


def test_a_single_attached_stop_is_a_two_order_list(exchange):
    fake, _ = exchange
    fake.on("POST", "/api/v3/orderList/opo", list_response)

    place(side="buy", order_type="limit", quantity="0.01", price="45000", stop_loss="43000")

    params = writes(fake)[0].params
    assert (params["pendingType"], params["pendingStopPrice"], params["pendingSide"]) == ("STOP_LOSS", "43000", "SELL")
    assert "pendingPrice" not in params
    assert params["pendingClientOrderId"].startswith("nym-sl-")


def test_a_single_attached_take_profit_rests_as_a_limit_order(exchange):
    fake, _ = exchange
    fake.on("POST", "/api/v3/orderList/opo", list_response)

    place(side="buy", order_type="limit", quantity="0.01", price="45000", take_profit="50000")

    params = writes(fake)[0].params
    assert (params["pendingType"], params["pendingPrice"], params["pendingTimeInForce"]) == ("LIMIT", "50000", "GTC")


@pytest.mark.parametrize(
    "side, price, exits, reason",
    [
        ("buy", "45000", {"take_profit": "44000"}, "take_profit 44000 must be above the entry price 45000"),
        ("buy", "45000", {"stop_loss": "45000"}, "stop_loss 45000 must be below the entry price 45000"),
        ("sell", "55000", {"take_profit": "56000"}, "take_profit 56000 must be below the entry price 55000"),
        ("sell", "55000", {"stop_loss": "54000"}, "stop_loss 54000 must be above the entry price 55000"),
        ("buy", "45000", {"take_profit": "50000.001"}, "take_profit 50000.001 is not a multiple"),
    ],
)
def test_an_exit_on_the_wrong_side_of_the_entry_is_refused(exchange, side, price, exits, reason):
    fake, _ = exchange

    result = place(side=side, order_type="limit", quantity="0.01", price=price, **exits)

    assert reason in result
    assert writes(fake) == []


def test_market_buy_with_exits_protects_exactly_what_arrived(exchange):
    """The fee came out of the coins bought, so the exits are for less than executed."""
    fake, _ = exchange
    fake.on("POST", ORDER, filled_market(executed="0.00100000", fee="0.00000150"))
    fake.on("POST", OCO, list_response)

    result = place(side="buy", order_type="market", quote_amount="50", take_profit="55000", stop_loss="48000")

    assert [call.path for call in writes(fake)] == [ORDER, OCO]
    exits = fake.sent("POST", OCO)[0].params
    assert exits["side"] == "SELL"
    assert exits["quantity"] == "0.00099"  # 0.001 - 0.0000015 = 0.0009985, floored to the step
    assert (exits["aboveType"], exits["abovePrice"]) == ("LIMIT_MAKER", "55000")
    assert (exits["belowType"], exits["belowStopPrice"]) == ("STOP_LOSS", "48000")
    assert fake.sent("POST", ORDER)[0].params["newClientOrderId"].startswith("nym-entry-")
    assert result.startswith("[DEMO] Market BUY BTCUSDT")
    assert "one filling cancels the other" in result


def test_a_fee_paid_in_another_asset_leaves_the_full_quantity_to_protect(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, filled_market(executed="0.00100000", fee="0.0001", fee_asset="BNB"))
    fake.on("POST", OCO, list_response)

    place(side="buy", order_type="market", quote_amount="50", take_profit="55000", stop_loss="48000")

    assert fake.sent("POST", OCO)[0].params["quantity"] == "0.001"


def test_market_entry_with_one_exit_places_one_exit_order(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, seq(filled_market(fee="0"), echo_order))

    result = place(side="buy", order_type="market", quote_amount="50", stop_loss="48000")

    entry, exit_order = fake.sent("POST", ORDER)
    assert (exit_order.params["type"], exit_order.params["side"], exit_order.params["stopPrice"]) == ("STOP_LOSS", "SELL", "48000")
    assert exit_order.params["quantity"] == "0.001"
    assert "Exit placed: order 1001, BTCUSDT SELL STOP_LOSS" in result


def test_when_the_exits_fail_the_result_leads_with_unprotected_and_the_entry_is_not_repeated(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, filled_market())
    fake.on("POST", OCO, (400, {"code": -2010, "msg": "Order would trigger immediately."}))

    result = place(side="buy", order_type="market", quote_amount="50", take_profit="55000", stop_loss="48000")

    assert result.startswith("[DEMO] UNPROTECTED: the entry filled but the exits were NOT placed.")
    assert "Order would trigger immediately." in result
    assert "0.001 BTC at average 50000" in result  # the entry is still reported in full
    assert 'side="sell"' in result
    assert len(fake.sent("POST", ORDER)) == 1


def test_market_exits_on_the_wrong_side_are_refused_before_the_entry(exchange):
    fake, _ = exchange  # last price 50000

    result = place(side="buy", order_type="market", quote_amount="50", take_profit="49000")

    assert "take_profit 49000 must be above the current price 50000" in result
    assert writes(fake) == []


def test_nothing_filled_means_no_exits(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, lambda call: {**echo_order(call), "status": "EXPIRED", "fills": []})

    result = place(side="buy", order_type="market", quote_amount="50", stop_loss="48000")

    assert "Nothing filled, so no exits were placed." in result
    assert len(writes(fake)) == 1


# -- oco (B10) ---------------------------------------------------------------


def test_oco_sell_puts_the_profit_leg_above_and_the_stop_below(exchange):
    fake, _ = exchange
    fake.on("POST", OCO, list_response)

    result = place(side="sell", order_type="oco", quantity="100%", take_profit="55000", stop_loss="48000")

    params = fake.sent("POST", OCO)[0].params
    assert (params["side"], params["quantity"]) == ("SELL", "0.12345")
    assert (params["aboveType"], params["abovePrice"]) == ("LIMIT_MAKER", "55000")
    assert (params["belowType"], params["belowStopPrice"]) == ("STOP_LOSS", "48000")
    assert params["listClientOrderId"].startswith("nym-order-")
    assert result.startswith("[DEMO] Placed OCO SELL 0.12345 BTC of BTCUSDT: take profit at 55000, stop loss triggering at 48000")


def test_oco_buy_mirrors_the_legs(exchange):
    fake, _ = exchange
    fake.on("POST", OCO, list_response)

    place(side="buy", order_type="oco", quantity="0.01", take_profit="45000", stop_loss="52000")

    params = fake.sent("POST", OCO)[0].params
    assert (params["aboveType"], params["aboveStopPrice"]) == ("STOP_LOSS", "52000")
    assert (params["belowType"], params["belowStopPrice"]) == ("TAKE_PROFIT", "45000")


@pytest.mark.parametrize(
    "args, reason",
    [
        ({"quantity": "0.01", "take_profit": "55000"}, "needs both take_profit and stop_loss"),
        ({"quantity": "0.01", "take_profit": "49000", "stop_loss": "48000"}, "take_profit 49000 must be above the current price"),
        ({"quantity": "0.01", "take_profit": "55000", "stop_loss": "51000"}, "stop_loss 51000 must be below the current price"),
        ({"quote_amount": "50", "take_profit": "55000", "stop_loss": "48000"}, "sized with quantity"),
        ({"quantity": "0.01", "price": "50000", "take_profit": "55000", "stop_loss": "48000"}, "not price"),
        ({"quantity": "0.0001", "take_profit": "55000", "stop_loss": "48000"}, "minimum order value"),
    ],
)
def test_an_oco_that_would_misfire_is_refused(exchange, args, reason):
    fake, _ = exchange

    result = place(side="sell", order_type="oco", **args)

    assert reason in result
    assert writes(fake) == []


def test_a_symbol_without_oco_support_refuses_it(exchange):
    fake, _ = exchange
    fake.symbols = [symbol_entry(ocoAllowed=False)]

    result = place(side="sell", order_type="oco", quantity="0.01", take_profit="55000", stop_loss="48000")

    assert "does not allow OCO orders" in result
    assert writes(fake) == []


# -- trigger orders ----------------------------------------------------------


def test_stop_sell_below_the_market_fills_at_market_when_triggered(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, echo_order)

    result = place(side="sell", order_type="stop", quantity="0.01", trigger_price="48000")

    params = fake.sent("POST", ORDER)[0].params
    assert (params["type"], params["stopPrice"]) == ("STOP_LOSS", "48000")
    assert "price" not in params and "timeInForce" not in params
    assert params["newClientOrderId"].startswith("nym-sl-")
    assert "stop SELL triggering at 48000" in result and "filling at market" in result


def test_a_price_makes_the_triggered_order_a_limit_order(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, echo_order)

    place(side="sell", order_type="stop", quantity="0.01", trigger_price="48000", price="47900", time_in_force="GTC")

    params = fake.sent("POST", ORDER)[0].params
    assert (params["type"], params["stopPrice"], params["price"], params["timeInForce"]) == (
        "STOP_LOSS_LIMIT", "48000", "47900", "GTC",
    )


def test_take_profit_sell_above_the_market(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, echo_order)

    place(side="sell", order_type="take_profit", quantity="0.01", trigger_price="55000")

    params = fake.sent("POST", ORDER)[0].params
    assert (params["type"], params["stopPrice"]) == ("TAKE_PROFIT", "55000")
    assert params["newClientOrderId"].startswith("nym-tp-")


@pytest.mark.parametrize(
    "side, order_type, trigger, reason",
    [
        ("sell", "stop", "51000", 'use order_type="take_profit"'),
        ("buy", "stop", "49000", 'use order_type="take_profit"'),
        ("sell", "take_profit", "49000", 'use order_type="stop"'),
        ("buy", "take_profit", "51000", 'use order_type="stop"'),
        ("sell", "stop", "50000", "it would trigger immediately"),
        ("sell", "stop", "", "needs trigger_price"),
    ],
)
def test_a_trigger_on_the_wrong_side_of_the_market_is_refused_with_the_right_type_named(
    exchange, side, order_type, trigger, reason
):
    fake, _ = exchange  # last price 50000

    result = place(side=side, order_type=order_type, quantity="0.01", trigger_price=trigger)

    assert reason in result
    assert writes(fake) == []


def test_a_trigger_order_cannot_carry_attached_exits(exchange):
    fake, _ = exchange

    result = place(side="buy", order_type="stop", quantity="0.01", trigger_price="51000", stop_loss="49000")

    assert "attach to market and limit entries" in result
    assert writes(fake) == []


def test_trailing_stop_converts_percent_to_basis_points(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, echo_order)

    result = place(side="sell", order_type="trailing_stop", quantity="0.01", trailing_percent="1.5")

    params = fake.sent("POST", ORDER)[0].params
    assert (params["type"], params["trailingDelta"]) == ("STOP_LOSS", "150")
    assert "stopPrice" not in params
    assert "trailing stop SELL trailing 1.5%" in result


def test_a_trailing_sell_that_activates_above_the_market_is_a_take_profit_type(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, echo_order)

    place(side="sell", order_type="trailing_stop", quantity="0.01", trailing_percent="2", trigger_price="55000")
    place(side="sell", order_type="trailing_stop", quantity="0.01", trailing_percent="2", trigger_price="48000")

    above, below = fake.sent("POST", ORDER)
    assert (above.params["type"], above.params["stopPrice"], above.params["trailingDelta"]) == ("TAKE_PROFIT", "55000", "200")
    assert (below.params["type"], below.params["stopPrice"]) == ("STOP_LOSS", "48000")


@pytest.mark.parametrize(
    "percent, reason",
    [("0.05", "between 0.1 and 20"), ("25", "between 0.1 and 20"), ("1.555", "two decimal places"), ("", "trailing_percent must be")],
)
def test_a_trailing_distance_outside_the_symbols_range_is_refused(exchange, percent, reason):
    fake, _ = exchange

    result = place(side="sell", order_type="trailing_stop", quantity="0.01", trailing_percent=percent)

    assert reason in result
    assert writes(fake) == []


# -- validate_only (B11) -----------------------------------------------------


def test_validate_only_asks_the_test_endpoint_and_places_nothing(exchange):
    fake, _ = exchange
    fake.on("POST", f"{ORDER}/test", {})

    result = place(side="buy", order_type="limit", quantity="0.01", price="45000", validate_only=True)

    assert [call.path for call in writes(fake)] == [f"{ORDER}/test"]
    assert result.startswith(
        "[DEMO] VALID: Binance accepted it as a test and nothing was placed. "
        "Would place: limit BUY 0.01 BTC of BTCUSDT at 45000."
    )


def test_validate_only_surfaces_what_the_exchange_would_reject(exchange):
    fake, _ = exchange
    fake.on("POST", f"{ORDER}/test", (400, {"code": -2010, "msg": "Account has insufficient balance for requested action."}))

    result = place(side="buy", order_type="market", quote_amount="50", validate_only=True)

    assert result.startswith("[Error]: [DEMO] Binance error -2010: Account has insufficient balance")
    assert fake.sent("POST", ORDER) == []


@pytest.mark.parametrize(
    "order",
    [
        {"side": "sell", "order_type": "oco", "quantity": "0.01", "take_profit": "55000", "stop_loss": "48000"},
        {"side": "buy", "order_type": "limit", "quantity": "0.01", "price": "45000", "take_profit": "55000", "stop_loss": "44000"},
        {"side": "buy", "order_type": "limit", "quantity": "0.01", "price": "45000", "stop_loss": "44000"},
        {"side": "sell", "order_type": "limit", "quantity": "0.01", "price": "55000", "take_profit": "50500"},
    ],
    ids=["oco", "entry-with-both-exits", "entry-with-stop", "sell-entry-with-buy-back"],
)
def test_validate_only_on_a_linked_list_sends_nothing_at_all(exchange, order):
    fake, _ = exchange

    result = place(**order, validate_only=True)

    assert writes(fake) == []
    assert result.startswith("[DEMO] VALID by local checks only, nothing was placed (Binance has no test call for linked orders).")


def test_validate_only_still_refuses_what_local_checks_catch(exchange):
    fake, _ = exchange

    result = place(side="buy", order_type="limit", quantity="0.01", price="45000.005", validate_only=True)

    assert result.startswith("[Error]: [DEMO] price 45000.005 is not a multiple")
    assert writes(fake) == []


# -- unknown outcomes (B12) --------------------------------------------------


def test_an_unanswered_placement_is_looked_up_not_repeated(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, httpx.ReadTimeout("timed out"))
    fake.on(
        "GET",
        ORDER,
        lambda call: _resting(555, status="NEW", clientOrderId=call.params["origClientOrderId"]),
    )

    result = place(side="buy", order_type="limit", quantity="0.01", price="45000")

    posts = fake.sent("POST", ORDER)
    lookups = fake.sent("GET", ORDER)
    assert len(posts) == 1
    assert lookups[0].params["origClientOrderId"] == posts[0].params["newClientOrderId"]
    assert result.startswith("[DEMO] Placed order 555, BTCUSDT BUY LIMIT")


def test_a_server_error_whose_order_is_not_found_is_reported_unknown(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, (503, {"code": -1001, "msg": "Internal error; unable to process your request."}))
    fake.on("GET", ORDER, (400, {"code": -2013, "msg": "Order does not exist."}))

    result = place(side="buy", order_type="limit", quantity="0.01", price="45000")

    assert result.startswith("[Error]: [DEMO]")
    assert "UNKNOWN" in result and "was NOT found" in result
    assert "Check binance_orders" in result
    assert len(fake.sent("POST", ORDER)) == 1


def test_an_unanswered_order_list_that_is_not_found_is_reported_as_not_found(exchange):
    """Binance answers an unknown LIST with its own code (-2018), not the unknown-order one."""
    fake, _ = exchange
    fake.on("POST", OCO, httpx.ConnectError("reset"))
    fake.on("GET", "/api/v3/orderList", (400, {"code": -2018, "msg": "Order list does not exist."}))

    result = place(side="sell", order_type="oco", quantity="0.01", take_profit="55000", stop_loss="48000")

    assert result.startswith("[Error]: [DEMO]")
    assert "UNKNOWN" in result and "was NOT found when looked up" in result
    assert len(fake.sent("POST", OCO)) == 1


def test_an_unanswered_order_list_is_looked_up_by_its_list_id(exchange):
    fake, _ = exchange
    fake.on("POST", OCO, httpx.ConnectError("reset"))
    fake.on("GET", "/api/v3/orderList", list_response)

    result = place(side="sell", order_type="oco", quantity="0.01", take_profit="55000", stop_loss="48000")

    posted = fake.sent("POST", OCO)
    assert len(posted) == 1
    assert fake.sent("GET", "/api/v3/orderList")[0].params["origClientOrderId"] == posted[0].params["listClientOrderId"]
    assert "order list 77" in result


def test_a_definite_rejection_is_reported_as_is_with_no_lookup(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, (400, {"code": -2010, "msg": "Account has insufficient balance for requested action."}))

    result = place(side="buy", order_type="limit", quantity="0.01", price="45000")

    assert result.startswith("[Error]: [DEMO] Binance error -2010: Account has insufficient balance")
    assert fake.sent("GET", ORDER) == []


# -- cancel (B14) ------------------------------------------------------------


def cancel(**args) -> str:
    return spot.binance_cancel_orders.invoke({"account": "demo", "symbol": "BTCUSDT", **args}, config=ALICE)


def _resting(order_id: int = 9, **overrides) -> dict:
    order = {
        "symbol": "BTCUSDT", "orderId": order_id, "orderListId": -1, "clientOrderId": "web_x", "price": "45000",
        "origQty": "0.01", "executedQty": "0", "cummulativeQuoteQty": "0", "status": "CANCELED",
        "type": "LIMIT", "side": "BUY", "stopPrice": "0", "timeInForce": "GTC",
    }
    order.update(overrides)
    return order


def test_cancel_one_order(exchange):
    fake, _ = exchange
    fake.on("DELETE", ORDER, _resting(9))

    result = cancel(order_id=" 9 ")

    assert fake.sent("DELETE", ORDER)[0].params["orderId"] == "9"
    assert result == "[DEMO] Cancelled order 9, BTCUSDT BUY LIMIT, quantity 0.01, price 45000, status CANCELED."


def test_cancelling_a_list_leg_says_the_whole_list_went(exchange):
    fake, _ = exchange
    fake.on(
        "DELETE",
        ORDER,
        {
            "orderListId": 31,
            "orderReports": [
                # A cancel report names the order's own id as origClientOrderId;
                # clientOrderId is a fresh id Binance mints for the cancel.
                _resting(10, type="LIMIT_MAKER", side="SELL", orderListId=31,
                         origClientOrderId="nym-tp-0123456789abcdef0123", clientOrderId="Xk3cancel1"),
                _resting(11, type="LIMIT", side="BUY", orderListId=31,
                         origClientOrderId="nym-entry-0123456789abcdef0123", clientOrderId="Xk3cancel2"),
            ],
        },
    )

    result = cancel(order_id="10")

    assert result.startswith("[DEMO] Order 10 belongs to an order list, so the whole list was cancelled:")
    assert "order 10, BTCUSDT SELL LIMIT_MAKER" in result and "order list 31 (take profit leg)" in result
    assert "order 11, BTCUSDT BUY LIMIT" in result and "order list 31 (entry leg)" in result


def test_cancel_all_reports_every_order_and_list(exchange):
    fake, _ = exchange
    fake.on("DELETE", "/api/v3/openOrders", [_resting(1), {"orderListId": 5, "orderReports": [_resting(2, orderListId=5)]}])

    result = cancel(order_id="ALL")

    assert fake.sent("DELETE", "/api/v3/openOrders")[0].params["symbol"] == "BTCUSDT"
    assert "order 1, BTCUSDT" in result and "order list 5 cancelled:" in result and "order 2, BTCUSDT" in result


def test_cancel_all_with_nothing_open_is_not_an_error(exchange):
    fake, _ = exchange
    fake.on("DELETE", "/api/v3/openOrders", (400, {"code": -2011, "msg": "Unknown order sent."}))

    assert cancel(order_id="all") == "[DEMO] No open orders on BTCUSDT to cancel."


def test_cancelling_an_unknown_order_explains_why(exchange):
    fake, _ = exchange
    fake.on("DELETE", ORDER, (400, {"code": -2011, "msg": "Unknown order sent."}))

    result = cancel(order_id="404")

    assert result.startswith("[Error]: [DEMO] Binance error -2011")
    assert "already filled, or already cancelled" in result


def test_cancel_needs_an_explicit_target(exchange):
    """An empty order_id must never fall through to "cancel everything"."""
    fake, _ = exchange

    result = cancel(order_id="  ")

    assert 'a numeric order id, or "all"' in result
    assert writes(fake) == []


# -- modify ------------------------------------------------------------------


def modify(**args) -> str:
    return spot.binance_modify_order.invoke({"account": "demo", "symbol": "BTCUSDT", "order_id": "9", **args}, config=ALICE)


def _open(**overrides) -> dict:
    return _resting(9, **{"status": "NEW", "origQty": "0.01000000", "executedQty": "0.00200000", **overrides})


def test_reducing_only_the_quantity_keeps_queue_priority(exchange):
    fake, _ = exchange
    fake.on("GET", ORDER, _open(clientOrderId="nym-tp-0123456789abcdef0123", side="SELL", price="55000"))
    # The amend response is its own shape: qty and cumulativeQuoteQty, not the
    # origQty and cummulativeQuoteQty every other order payload uses.
    fake.on(
        "PUT",
        f"{ORDER}/amend/keepPriority",
        lambda call: {
            "transactTime": 1741926410255,
            "executionId": 75,
            "amendedOrder": {
                "symbol": "BTCUSDT", "orderId": 9, "orderListId": -1,
                "origClientOrderId": "nym-tp-0123456789abcdef0123",
                "clientOrderId": call.params.get("newClientOrderId", "randomFromBinance"),
                "price": "55000.00000000", "qty": call.params["newQty"], "executedQty": "0.00200000",
                "cumulativeQuoteQty": "110.00000000", "status": "PARTIALLY_FILLED", "timeInForce": "GTC",
                "type": "LIMIT", "side": "SELL", "workingTime": 1741926410242,
            },
        },
    )

    result = modify(quantity="0.005")

    amend = fake.sent("PUT", f"{ORDER}/amend/keepPriority")[0].params
    assert amend["newQty"] == "0.007"  # 0.002 already filled + 0.005 still to fill
    # Binance mints a random client id on an amend unless told otherwise, which
    # would drop the order's take-profit label on every later read.
    assert amend["newClientOrderId"] == "nym-tp-0123456789abcdef0123"
    assert fake.sent("POST", f"{ORDER}/cancelReplace") == []
    assert "keeping the order's place in the queue" in result
    assert "quantity 0.007, price 55000, filled 0.002 at average 55000, status PARTIALLY_FILLED, take profit" in result


def test_changing_the_price_replaces_the_order_and_reports_the_new_id(exchange):
    fake, _ = exchange
    fake.on("GET", ORDER, _open(clientOrderId="nym-tp-0123456789abcdef0123", side="SELL", price="55000"))
    fake.on(
        "POST",
        f"{ORDER}/cancelReplace",
        lambda call: {"cancelResult": "SUCCESS", "newOrderResult": "SUCCESS", "newOrderResponse": {**echo_order(call), "orderId": 77}},
    )

    result = modify(price="56000")

    params = fake.sent("POST", f"{ORDER}/cancelReplace")[0].params
    assert (params["cancelOrderId"], params["cancelReplaceMode"]) == ("9", "STOP_ON_FAILURE")
    assert (params["side"], params["type"], params["price"], params["timeInForce"]) == ("SELL", "LIMIT", "56000", "GTC")
    assert params["quantity"] == "0.008"  # what was still unfilled
    assert params["newClientOrderId"].startswith("nym-tp-")  # the role survives the replace
    assert result.startswith("[DEMO] Replaced order 9 (cancelled) with order 77, BTCUSDT SELL LIMIT")


def test_moving_a_stop_keeps_its_type_and_quantity(exchange):
    fake, _ = exchange
    fake.on("GET", ORDER, _open(type="STOP_LOSS", side="SELL", price="0", stopPrice="48000", executedQty="0"))
    fake.on(
        "POST",
        f"{ORDER}/cancelReplace",
        lambda call: {"cancelResult": "SUCCESS", "newOrderResult": "SUCCESS", "newOrderResponse": echo_order(call)},
    )

    modify(trigger_price="49000")

    params = fake.sent("POST", f"{ORDER}/cancelReplace")[0].params
    assert (params["type"], params["stopPrice"], params["quantity"]) == ("STOP_LOSS", "49000", "0.01")
    assert "price" not in params and "timeInForce" not in params


def test_a_failed_cancel_leaves_the_order_untouched(exchange):
    fake, _ = exchange
    fake.on("GET", ORDER, _open())
    fake.on(
        "POST",
        f"{ORDER}/cancelReplace",
        (400, {
            "code": -2022,
            "msg": "Order cancel-replace failed.",
            "data": {
                "cancelResult": "FAILURE",
                "newOrderResult": "NOT_ATTEMPTED",
                "cancelResponse": {"code": -2011, "msg": "Unknown order sent."},
            },
        }),
    )

    result = modify(price="46000")

    assert "Order 9 was not changed" in result
    assert "no replacement was attempted" in result


@pytest.mark.parametrize(
    "order, args, reason",
    [
        (_open(orderListId=31), {"price": "46000"}, "belongs to order list 31"),
        # An exit leg waiting on its entry is still a list leg, not a finished order.
        (_open(orderListId=31, status="PENDING_NEW", origQty="0"), {"price": "46000"}, "belongs to order list 31"),
        (_open(status="FILLED"), {"price": "46000"}, "is FILLED"),
        (_open(orderListId=31, status="FILLED"), {"price": "46000"}, "is FILLED"),
        (_open(type="STOP_LOSS", price="0", stopPrice="48000"), {"price": "46000"}, "has no limit price to change"),
        (_open(), {"trigger_price": "46000"}, "has no trigger price to change"),
        (_open(), {"price": "46000.005"}, "is not a multiple"),
        (_open(), {"quantity": "0.00001", "price": "46000"}, "minimum order value"),
        (_open(), {}, "at least one of price, trigger_price or quantity"),
    ],
)
def test_a_modify_that_cannot_work_changes_nothing(exchange, order, args, reason):
    fake, _ = exchange
    fake.on("GET", ORDER, order)

    result = modify(**args)

    assert result.startswith("[Error]: [DEMO]")
    assert reason in result
    assert writes(fake) == []


def test_a_symbol_without_one_step_replace_is_told_to_cancel_and_replace(exchange):
    fake, _ = exchange
    fake.symbols = [symbol_entry(cancelReplaceAllowed=False)]
    fake.on("GET", ORDER, _open())

    result = modify(price="46000")

    assert "does not support replacing an order in one step" in result
    assert writes(fake) == []


# -- review round ------------------------------------------------------------


def test_a_trailing_distance_valid_only_for_the_other_direction_is_refused(exchange):
    fake, _ = exchange
    entry = symbol_entry()
    for f in entry["filters"]:
        if f["filterType"] == "TRAILING_DELTA":
            f.update(minTrailingBelowDelta=50, maxTrailingBelowDelta=1000)  # 0.5% to 10% below the market
    fake.symbols = [entry]

    # A sell trailing stop sits below the market; 0.2% is allowed only above it.
    result = place(side="sell", order_type="trailing_stop", quantity="0.01", trailing_percent="0.2")

    assert result.startswith("[Error]: [DEMO] trailing_percent must be between 0.5 and 10 for")
    assert writes(fake) == []


OPEN_ORDERS = "/api/v3/openOrders"
REPLACE = f"{ORDER}/cancelReplace"
TIMEOUT = httpx.ReadTimeout("no answer")
NOT_FOUND = (400, {"code": -2013, "msg": "Order does not exist."})


def replaced(call) -> dict:
    return {"cancelResult": "SUCCESS", "newOrderResult": "SUCCESS", "newOrderResponse": {**echo_order(call), "orderId": 77}}


# modify: a replacement Binance would reject destroys the order it replaces


@pytest.mark.parametrize(
    "order, new_trigger, needs",
    [
        (dict(type="STOP_LOSS", side="SELL", price="0", stopPrice="48000"), "51000", "below"),
        (dict(type="STOP_LOSS_LIMIT", side="BUY", price="52100", stopPrice="52000"), "49000", "above"),
        (dict(type="TAKE_PROFIT", side="SELL", price="0", stopPrice="55000"), "49000", "above"),
        (dict(type="TAKE_PROFIT_LIMIT", side="BUY", price="45100", stopPrice="45000"), "51000", "below"),
    ],
    ids=["stop-sell", "stop-buy", "take-profit-sell", "take-profit-buy"],
)
def test_a_trigger_moved_to_the_wrong_side_of_the_market_is_refused_before_the_cancel(
    exchange, order, new_trigger, needs
):
    """Binance cancels first and rejects the new order second, which would leave nothing working."""
    fake, _ = exchange  # last price 50000
    fake.on("GET", ORDER, _open(executedQty="0", **order))

    result = modify(trigger_price=new_trigger)

    assert result.startswith("[Error]: [DEMO] Order 9")
    assert f"needs its trigger price {needs} the current price 50000, got {new_trigger}" in result
    assert "Nothing was changed" in result
    assert writes(fake) == []


@pytest.mark.parametrize(
    "side, price, crosses",
    [("BUY", "50010", True), ("BUY", "50000", False), ("SELL", "49990", True), ("SELL", "50000", False)],
)
def test_a_post_only_price_moved_through_the_book_is_refused_before_the_cancel(exchange, side, price, crosses):
    fake, _ = exchange
    fake.on("GET", ORDER, _open(type="LIMIT_MAKER", side=side, price="45000" if side == "BUY" else "55000"))
    fake.on("GET", "/api/v3/ticker/bookTicker", {"symbol": "BTCUSDT", "bidPrice": "49990.00", "askPrice": "50010.00"})
    fake.on("POST", REPLACE, replaced)

    result = modify(price=price)

    if crosses:
        assert "is post-only" in result and "would fill immediately" in result
        assert "Nothing was changed" in result
        assert writes(fake) == []
    else:
        sent = fake.sent("POST", REPLACE)[0].params
        assert (sent["type"], sent["price"]) == ("LIMIT_MAKER", price)
        assert "timeInForce" not in sent
        assert result.startswith("[DEMO] Replaced order 9")


@pytest.mark.parametrize("change", [{"trigger_price": "47000"}, {"price": "47000"}, {"quantity": "0.02"}])
def test_a_trailing_stop_is_never_replaced(exchange, change):
    """A replacement would restart the trail from the current price and lose the level it had followed to."""
    fake, _ = exchange
    fake.on(
        "GET", ORDER,
        _open(type="STOP_LOSS_LIMIT", side="SELL", price="47500", stopPrice="0", trailingDelta=150, executedQty="0"),
    )

    result = modify(**change)

    assert "is a trailing stop" in result and "cancel it and place a new trailing_stop" in result
    assert writes(fake) == []


def test_a_trailing_stops_quantity_can_still_be_reduced_in_place(exchange):
    fake, _ = exchange
    fake.on("GET", ORDER, _open(type="STOP_LOSS", side="SELL", price="0", stopPrice="0", trailingDelta=150, executedQty="0"))
    fake.on("PUT", f"{ORDER}/amend/keepPriority", {"amendedOrder": {"orderId": 9, "symbol": "BTCUSDT", "qty": "0.005"}})

    result = modify(quantity="0.005")

    assert [call.path for call in writes(fake)] == [f"{ORDER}/amend/keepPriority"]
    assert "keeping the order's place in the queue" in result


@pytest.mark.parametrize("change", [{"price": "45000"}, {"quantity": "0.008"}, {"price": "45000.00", "quantity": "0.00800"}])
def test_a_modify_that_changes_nothing_is_refused(exchange, change):
    fake, _ = exchange
    fake.on("GET", ORDER, _open())  # LIMIT BUY at 45000, 0.008 still to fill

    result = modify(**change)

    assert "already has those values" in result
    assert writes(fake) == []


def test_changing_only_the_limit_price_of_a_stop_limit_keeps_its_trigger(exchange):
    fake, _ = exchange
    fake.on("GET", ORDER, _open(type="STOP_LOSS_LIMIT", side="SELL", price="47900", stopPrice="48000", executedQty="0"))
    fake.on("POST", REPLACE, replaced)

    modify(price="47800")

    sent = fake.sent("POST", REPLACE)[0].params
    assert (sent["type"], sent["price"], sent["stopPrice"], sent["timeInForce"]) == ("STOP_LOSS_LIMIT", "47800", "48000", "GTC")


def test_a_trigger_off_the_tick_grid_is_refused(exchange):
    fake, _ = exchange
    fake.on("GET", ORDER, _open(type="STOP_LOSS", side="SELL", price="0", stopPrice="48000"))

    result = modify(trigger_price="48000.005")

    assert "trigger_price 48000.005 is not a multiple" in result
    assert writes(fake) == []


def test_a_replacement_keeps_the_orders_other_settings(exchange):
    """An iceberg order must not come back fully visible, nor lose its self-trade rule."""
    fake, _ = exchange
    fake.on(
        "GET", ORDER,
        _open(icebergQty="0.00100000", selfTradePreventionMode="EXPIRE_TAKER", strategyId=7, strategyType=1000001),
    )
    fake.on("POST", REPLACE, replaced)

    modify(price="46000")

    sent = fake.sent("POST", REPLACE)[0].params
    assert sent["icebergQty"] == "0.001"
    assert sent["selfTradePreventionMode"] == "EXPIRE_TAKER"
    assert (sent["strategyId"], sent["strategyType"]) == ("7", "1000001")


def test_a_plain_order_is_replaced_without_settings_it_never_had(exchange):
    fake, _ = exchange
    fake.on("GET", ORDER, _open(icebergQty="0.00000000"))
    fake.on("POST", REPLACE, replaced)

    modify(price="46000")

    sent = fake.sent("POST", REPLACE)[0].params
    assert not {"icebergQty", "selfTradePreventionMode", "strategyId", "strategyType", "stopPrice", "trailingDelta"} & set(sent)


def test_a_pegged_order_is_not_replaced_as_a_plain_one(exchange):
    fake, _ = exchange
    fake.on("GET", ORDER, _open(pegPriceType="PRIMARY_PEG"))

    result = modify(quantity="0.02")

    assert "pegged" in result
    assert writes(fake) == []


def test_without_in_place_amend_a_reduction_replaces_the_order(exchange):
    fake, _ = exchange
    fake.symbols = [symbol_entry(amendAllowed=False)]
    fake.on("GET", ORDER, _open())
    fake.on("POST", REPLACE, replaced)

    modify(quantity="0.005")

    assert [call.path for call in writes(fake)] == [REPLACE]
    assert fake.sent("POST", REPLACE)[0].params["quantity"] == "0.005"


def test_a_replacement_rejected_for_a_reason_nothing_local_can_foresee_says_nothing_is_working(exchange):
    fake, _ = exchange
    fake.on("GET", ORDER, _open())
    fake.on(
        "POST", REPLACE,
        (409, {
            "code": -2021,
            "msg": "Order cancel-replace partially failed.",
            "data": {
                "cancelResult": "SUCCESS",
                "newOrderResult": "FAILURE",
                "newOrderResponse": {"code": -2010, "msg": "Account has insufficient balance for requested action."},
            },
        }),
    )

    result = modify(quantity="0.02")

    assert result.startswith("[Error]: [DEMO] Order 9 was CANCELLED but its replacement was rejected")
    assert "Account has insufficient balance for requested action. (code -2010)" in result
    assert "No order is working now" in result


@pytest.mark.parametrize(
    "later, expected",
    [
        (_open(), "Order 9 is still working unchanged (status NEW)"),
        (_open(status="CANCELED"), "Order 9 is now CANCELED and its replacement was not found, so there may be NO order working"),
    ],
    ids=["still-working", "cancelled"],
)
def test_an_unanswered_replace_says_what_became_of_the_original(exchange, later, expected):
    fake, _ = exchange
    reads = seq(_open(), later)
    fake.on("GET", ORDER, lambda call: NOT_FOUND if "origClientOrderId" in call.params else reads.pop(0))
    fake.on("POST", REPLACE, TIMEOUT)

    result = modify(price="46000")

    assert result.startswith("[Error]: [DEMO] Binance did not answer the replace.")
    assert expected in result
    assert len(fake.sent("POST", REPLACE)) == 1  # never sent twice


def test_an_unanswered_replace_that_did_happen_is_reported_as_done(exchange):
    fake, _ = exchange
    fake.on(
        "GET", ORDER,
        lambda call: _open(orderId=77, price="46000") if "origClientOrderId" in call.params else _open(),
    )
    fake.on("POST", REPLACE, TIMEOUT)

    result = modify(price="46000")

    assert result.startswith("[DEMO] Replaced order 9 (cancelled) with order 77, BTCUSDT BUY LIMIT")
    assert len(fake.sent("POST", REPLACE)) == 1


@pytest.mark.parametrize(
    "leg, says, never_says",
    [
        (
            dict(status="PENDING_NEW", origQty="0", side="SELL", clientOrderId="nym-sl-0123456789abcdef0123"),
            "place the entry with its exits again",
            "oco",
        ),
        (
            dict(clientOrderId="nym-entry-0123456789abcdef0123", executedQty="0"),
            "place the entry with its exits again",
            "oco",
        ),
        (
            dict(side="SELL", type="STOP_LOSS", price="0", stopPrice="48000", clientOrderId="nym-sl-0123456789abcdef0123"),
            'order_type="oco", side="sell"',
            "place the entry with its exits again",
        ),
    ],
    ids=["exit-waiting-on-its-entry", "the-entry-itself", "exit-of-a-filled-entry"],
)
def test_a_list_leg_refusal_says_what_to_place_instead(exchange, leg, says, never_says):
    """Repeating a filled entry to move its stop would double the position."""
    fake, _ = exchange
    fake.on("GET", ORDER, _open(orderListId=31, **leg))

    result = modify(trigger_price="47000") if leg.get("type") == "STOP_LOSS" else modify(price="46000")

    assert "belongs to order list 31" in result
    assert says in result and never_says not in result
    assert writes(fake) == []


def test_a_live_exit_leg_refusal_warns_against_repeating_the_entry(exchange):
    fake, _ = exchange
    fake.on(
        "GET", ORDER,
        _open(orderListId=31, side="SELL", type="STOP_LOSS", price="0", stopPrice="48000",
              clientOrderId="nym-sl-0123456789abcdef0123"),
    )

    assert "do not place it again" in modify(trigger_price="47000")


# entries whose exits could not be placed afterwards


@pytest.mark.parametrize("validate_only", [False, True])
def test_a_market_entry_too_small_for_its_exits_is_refused_before_anything_fills(exchange, validate_only):
    """5.5 USDT buys 0.00011 BTC; the fee and the step floor leave 0.0001, worth 4.5 USDT at the stop."""
    fake, _ = exchange

    result = place(
        side="buy", order_type="market", quote_amount="5.5", take_profit="55000", stop_loss="45000",
        validate_only=validate_only,
    )

    assert result.startswith("[Error]: [DEMO] The exits would be too small to place")
    assert "about 0.0001 BTC, worth 4.5 USDT at 45000, under BTCUSDT's minimum order value of 5 USDT" in result
    assert "at least 0.00013 BTC (about 6.5 USDT)" in result
    assert writes(fake) == []


def test_a_limit_entry_too_small_for_its_exits_is_refused(exchange):
    """With pay-the-other lists Binance sizes the exits after the fill, so they would fail hours later."""
    fake, _ = exchange

    result = place(side="buy", order_type="limit", quantity="0.00011", price="46000", take_profit="50000", stop_loss="44000")

    assert "The exits would be too small to place" in result
    assert "worth 4.4 USDT at 44000" in result
    assert writes(fake) == []


def test_a_sell_entry_whose_buy_back_is_too_small_is_refused(exchange):
    fake, _ = exchange  # selling loses no coins to a fee, so the buy-back is for the full 0.0001

    result = place(side="sell", order_type="limit", quantity="0.0001", price="55000", take_profit="45000")

    assert "about 0.0001 BTC, worth 4.5 USDT at 45000" in result
    assert writes(fake) == []


def test_an_entry_just_large_enough_for_its_exits_goes_through(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, filled_market(executed="0.00013000", spent="6.50000000", fee="0.00000013"))
    fake.on("POST", OCO, list_response)

    result = place(side="buy", order_type="market", quantity="0.00013", take_profit="55000", stop_loss="45000")

    assert fake.sent("POST", OCO)[0].params["quantity"] == "0.00012"
    assert result.startswith("[DEMO] Market BUY BTCUSDT")


def _open_stops(count: int) -> list:
    return [
        _resting(100 + n, status="NEW", type="STOP_LOSS", side="SELL", price="0", stopPrice="40000")
        for n in range(count)
    ]


def test_a_market_entry_whose_stop_would_exceed_the_trigger_order_cap_is_refused(exchange):
    """BTCUSDT allows 5 open trigger orders; a sixth stop is rejected after the entry has filled."""
    fake, _ = exchange
    fake.on("GET", OPEN_ORDERS, _open_stops(5))

    result = place(side="buy", order_type="market", quote_amount="50", stop_loss="48000")

    assert "allows 5 open trigger orders" in result and "5 are open" in result
    assert fake.sent("GET", OPEN_ORDERS)[0].params["symbol"] == "BTCUSDT"
    assert writes(fake) == []


def test_room_under_the_trigger_order_cap_lets_the_entry_through(exchange):
    fake, _ = exchange
    fake.on("GET", OPEN_ORDERS, _open_stops(4))
    fake.on("POST", ORDER, filled_market())
    fake.on("POST", OCO, list_response)

    result = place(side="buy", order_type="market", quote_amount="50", take_profit="55000", stop_loss="48000")

    assert [call.path for call in writes(fake)] == [ORDER, OCO]  # a sell OCO adds one trigger order: the stop
    assert result.startswith("[DEMO] Market BUY")


def test_a_buy_back_pair_counts_as_two_trigger_orders(exchange):
    fake, _ = exchange
    fake.on("GET", OPEN_ORDERS, _open_stops(4))

    result = place(side="sell", order_type="market", quantity="0.01", take_profit="45000", stop_loss="52000")

    assert "allows 5 open trigger orders" in result
    assert writes(fake) == []


def test_a_market_entry_whose_exit_pair_would_exceed_the_order_list_cap_is_refused(exchange):
    fake, _ = exchange
    fake.on("GET", OPEN_ORDERS, [_resting(200 + n, status="NEW", orderListId=n // 2) for n in range(40)])

    result = place(side="buy", order_type="market", quote_amount="50", take_profit="55000", stop_loss="48000")

    assert "allows 20 open order lists" in result and "20 are open" in result
    assert writes(fake) == []


def test_a_resting_take_profit_is_not_a_trigger_order(exchange):
    """A take profit that sells is a plain limit order, so a full trigger-order cap does not block it."""
    fake, _ = exchange
    fake.on("GET", OPEN_ORDERS, _open_stops(5))
    fake.on("POST", ORDER, seq(filled_market(fee="0"), echo_order))

    result = place(side="buy", order_type="market", quote_amount="50", take_profit="55000")

    assert fake.sent("GET", OPEN_ORDERS) == []
    assert "Exit placed: order 1001, BTCUSDT SELL LIMIT" in result


def test_a_market_order_without_exits_does_not_read_the_open_orders(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, filled_market())

    place(side="buy", order_type="market", quote_amount="50")

    assert fake.sent("GET", OPEN_ORDERS) == []


def _found_filled(call) -> dict:
    """What the lookup returns: the order, with no fills (only the placement answer carries them)."""
    return {
        **_resting(1001, status="FILLED", type="MARKET", side="BUY", price="0", origQty="0.00100000",
                   executedQty="0.00100000", cummulativeQuoteQty="50.00000000"),
        "clientOrderId": call.params["origClientOrderId"],
    }


def test_an_entry_found_by_lookup_still_sizes_its_exits_after_the_fee(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, TIMEOUT)
    fake.on("GET", ORDER, _found_filled)
    fake.on("GET", "/api/v3/myTrades", [{"qty": "0.00100000", "commission": "0.00000100", "commissionAsset": "BTC"}])
    fake.on("POST", OCO, list_response)

    result = place(side="buy", order_type="market", quote_amount="50", take_profit="55000", stop_loss="48000")

    assert fake.sent("GET", "/api/v3/myTrades")[0].params["orderId"] == "1001"
    assert fake.sent("POST", OCO)[0].params["quantity"] == "0.00099"
    assert "(fee 0.000001 BTC)" in result
    assert len(fake.sent("POST", ORDER)) == 1  # the entry was looked up, not repeated


def test_when_the_fee_cannot_be_read_the_exits_assume_the_highest_standard_fee(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, TIMEOUT)
    fake.on("GET", ORDER, _found_filled)
    fake.on("GET", "/api/v3/myTrades", (500, {"code": -1001, "msg": "Internal error."}))
    fake.on("POST", OCO, list_response)

    result = place(side="buy", order_type="market", quote_amount="50", take_profit="55000", stop_loss="48000")

    assert fake.sent("POST", OCO)[0].params["quantity"] == "0.00099"  # 0.001 less 0.2%, floored to the step
    assert "fee could not be read" in result


def test_exits_that_got_no_answer_are_reported_unknown_not_missing(exchange):
    """Telling the agent to place them again could double a buy-back."""
    fake, _ = exchange
    fake.on("POST", ORDER, filled_market())
    fake.on("POST", OCO, TIMEOUT)
    fake.on("GET", "/api/v3/orderList", (400, {"code": -2018, "msg": "Order list does not exist."}))

    result = place(side="buy", order_type="market", quote_amount="50", take_profit="55000", stop_loss="48000")

    assert result.startswith("[DEMO] EXITS UNKNOWN: the entry filled, and Binance did not confirm whether the exits were placed.")
    assert "NOT placed" not in result and "has no take profit" not in result
    assert 'scope="open"' in result
    assert len(fake.sent("POST", OCO)) == 1


def test_an_unanswered_entry_with_exits_says_no_exits_were_placed(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, TIMEOUT)
    fake.on("GET", ORDER, NOT_FOUND)

    result = place(side="buy", order_type="market", quote_amount="50", stop_loss="48000")

    assert result.startswith("[Error]: [DEMO] Binance did not answer the placement")
    assert "No take profit or stop loss was placed" in result
    assert 'scope="all"' in result
    assert len(writes(fake)) == 1


def test_the_unprotected_result_names_the_quantity_the_exits_were_tried_for(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, filled_market())  # 0.001 less a 0.000001 fee: 0.000999 arrived
    fake.on("POST", OCO, (400, {"code": -2010, "msg": "Filter failure: NOTIONAL"}))

    result = place(side="buy", order_type="market", quote_amount="50", take_profit="55000", stop_loss="48000")

    assert result.startswith("[DEMO] UNPROTECTED")
    assert 'quantity="0.00099"' in result
    assert "exits sized to 0.00099 BTC" in result


def test_an_entry_that_may_fill_only_in_part_cannot_carry_exits(exchange):
    """An IOC entry that fills partly never activates its exits: they wait for a complete fill."""
    fake, _ = exchange

    result = place(side="buy", order_type="limit", quantity="0.01", price="45000", stop_loss="44000", time_in_force="IOC")

    assert "IOC" in result and "exits" in result
    assert writes(fake) == []


@pytest.mark.parametrize("tif", ["GTC", "FOK"])
def test_an_entry_with_exits_carries_its_time_in_force(exchange, tif):
    fake, _ = exchange
    fake.on("POST", "/api/v3/orderList/opoco", list_response)

    result = place(
        side="buy", order_type="limit", quantity="0.01", price="45000", take_profit="55000", stop_loss="44000",
        time_in_force=tif,
    )

    assert fake.sent("POST", "/api/v3/orderList/opoco")[0].params["workingTimeInForce"] == tif
    assert "quantity set when the entry fills, trigger 44000, status PENDING_NEW, order list 77 (stop loss leg)" in result


def test_cancelling_a_list_whose_entry_had_partly_filled_says_that_part_is_unprotected(exchange):
    fake, _ = exchange
    fake.on(
        "DELETE", ORDER,
        {
            "orderListId": 31,
            "orderReports": [
                _resting(11, type="LIMIT", side="BUY", orderListId=31, executedQty="0.004", cummulativeQuoteQty="180",
                         origClientOrderId="nym-entry-0123456789abcdef0123"),
                _resting(12, type="STOP_LOSS", side="SELL", orderListId=31, origQty="0", price="0", stopPrice="44000",
                         origClientOrderId="nym-sl-0123456789abcdef0123"),
            ],
        },
    )

    result = cancel(order_id="11")

    assert "entry order 11 had already filled 0.004 before the cancel" in result
    assert "no take profit or stop loss" in result


def test_a_cancelled_exit_pair_carries_no_entry_warning(exchange):
    """A take profit that had partly sold is not an entry left without exits."""
    fake, _ = exchange
    fake.on(
        "DELETE", ORDER,
        {
            "orderListId": 31,
            "orderReports": [
                _resting(11, orderListId=31, type="LIMIT_MAKER", side="SELL", executedQty="0.004",
                         origClientOrderId="nym-tp-0123456789abcdef0123"),
                _resting(12, orderListId=31, type="STOP_LOSS", side="SELL", origClientOrderId="nym-sl-0123456789abcdef0123"),
            ],
        },
    )

    assert "already filled" not in cancel(order_id="11")


# order shapes the suite did not pin


@pytest.mark.parametrize(
    "trigger, kind", [("45000", "TAKE_PROFIT"), ("52000", "STOP_LOSS")], ids=["waits-for-a-dip", "waits-for-a-rise"]
)
def test_a_trailing_buy_takes_its_type_from_the_side_its_activation_price_is_on(exchange, trigger, kind):
    fake, _ = exchange  # last price 50000
    fake.on("POST", ORDER, echo_order)

    place(side="buy", order_type="trailing_stop", quantity="0.01", trailing_percent="1", trigger_price=trigger)

    sent = fake.sent("POST", ORDER)[0].params
    assert (sent["type"], sent["stopPrice"], sent["trailingDelta"]) == (kind, trigger, "100")


@pytest.mark.parametrize(
    "side, above, below", [("sell", "nym-tp-", "nym-sl-"), ("buy", "nym-sl-", "nym-tp-")]
)
def test_oco_legs_are_named_for_what_they_are(exchange, side, above, below):
    """A later read says "the stop loss filled" from these ids."""
    fake, _ = exchange
    fake.on("POST", OCO, list_response)
    prices = dict(take_profit="55000", stop_loss="48000") if side == "sell" else dict(take_profit="45000", stop_loss="52000")

    place(side=side, order_type="oco", quantity="0.01", **prices)

    sent = fake.sent("POST", OCO)[0].params
    assert sent["aboveClientOrderId"].startswith(above) and sent["belowClientOrderId"].startswith(below)


@pytest.mark.parametrize(
    "order, label",
    [
        (dict(side="buy", order_type="stop", trigger_price="52000"), "nym-order-"),  # a breakout entry
        (dict(side="buy", order_type="take_profit", trigger_price="45000"), "nym-order-"),  # a dip buy
        (dict(side="sell", order_type="stop", trigger_price="48000"), "nym-sl-"),
        (dict(side="sell", order_type="take_profit", trigger_price="55000"), "nym-tp-"),
    ],
)
def test_only_a_sell_trigger_order_is_named_as_an_exit(exchange, order, label):
    fake, _ = exchange
    fake.on("POST", ORDER, echo_order)

    place(quantity="0.01", **order)

    assert fake.sent("POST", ORDER)[0].params["newClientOrderId"].startswith(label)


def test_a_symbol_without_quote_sized_market_orders_gets_a_converted_quantity(exchange):
    fake, _ = exchange
    fake.symbols = [symbol_entry(quoteOrderQtyMarketAllowed=False)]
    fake.on("POST", ORDER, filled_market())

    result = place(side="buy", order_type="market", quote_amount="50")

    sent = fake.sent("POST", ORDER)[0].params
    assert sent["quantity"] == "0.001" and "quoteOrderQty" not in sent
    assert "50 USDT at 50000 is 0.001 BTC" in result


@pytest.mark.parametrize(
    "symbol, order",
    [
        (dict(ocoAllowed=False), dict(side="buy", order_type="market", quote_amount="50", take_profit="55000", stop_loss="48000")),
        (dict(otoAllowed=False), dict(side="buy", order_type="limit", quantity="0.01", price="45000", stop_loss="44000")),
        (dict(ocoAllowed=False), dict(side="buy", order_type="limit", quantity="0.01", price="45000", take_profit="55000", stop_loss="44000")),
    ],
    ids=["market-pair-without-oco", "limit-exit-without-oto", "limit-pair-without-oco"],
)
def test_a_symbol_that_cannot_link_orders_refuses_attached_exits(exchange, symbol, order):
    fake, _ = exchange
    fake.symbols = [symbol_entry(**symbol)]

    result = place(**order)

    assert "does not allow" in result
    assert writes(fake) == []


def test_a_symbol_without_market_stops_asks_for_a_limit_price(exchange):
    fake, _ = exchange
    fake.symbols = [symbol_entry(orderTypes=["LIMIT", "MARKET", "STOP_LOSS_LIMIT"])]

    result = place(side="sell", order_type="stop", quantity="0.01", trigger_price="48000")

    assert "does not accept STOP_LOSS orders; give price to make it a limit order once triggered" in result
    assert writes(fake) == []


def test_validating_a_trigger_order_asks_the_exchange(exchange):
    fake, _ = exchange
    fake.on("POST", f"{ORDER}/test", {})

    result = place(side="sell", order_type="stop", quantity="0.01", trigger_price="48000", validate_only=True)

    assert [call.path for call in writes(fake)] == [f"{ORDER}/test"]
    assert result.startswith("[DEMO] VALID: Binance accepted it as a test and nothing was placed.")


def test_validating_a_market_entry_with_exits_says_which_part_binance_checked(exchange):
    fake, _ = exchange
    fake.on("POST", f"{ORDER}/test", {})

    result = place(side="buy", order_type="market", quote_amount="50", stop_loss="48000", validate_only=True)

    assert [call.path for call in writes(fake)] == [f"{ORDER}/test"]
    assert result.startswith("[DEMO] VALID: Binance accepted the entry as a test and nothing was placed.")
    assert "The exits were checked against the symbol's rules here only" in result


def test_a_market_sell_with_exits_buys_back_what_was_sold(exchange):
    """Selling pays its fee in the quote asset, so the buy-back is for the full quantity sold."""
    fake, _ = exchange
    fake.on("POST", ORDER, lambda call: {**filled_market(fee="0.05", fee_asset="USDT")(call), "side": "SELL"})
    fake.on("POST", OCO, list_response)

    place(side="sell", order_type="market", quantity="0.001", take_profit="45000", stop_loss="52000")

    exits = fake.sent("POST", OCO)[0].params
    assert (exits["side"], exits["quantity"]) == ("BUY", "0.001")
    assert (exits["aboveType"], exits["aboveStopPrice"]) == ("STOP_LOSS", "52000")
    assert (exits["belowType"], exits["belowStopPrice"]) == ("TAKE_PROFIT", "45000")


# -- the price band: Binance refuses a price or trigger too far from the average price --
#
# Measured on the demo exchange (2026-12-12): the band applies to a limit
# price, to a trigger price (a market stop included), and to the pending exit
# legs of a list, each judged by its own side. The fake's BTCUSDT allows a buy
# from 0.5x to 1.2x and a sell from 0.8x to 2x of the 5-minute average, which
# the fake reports as 50000 unless a test routes /api/v3/avgPrice.

AVERAGE = "/api/v3/avgPrice"


@pytest.mark.parametrize(
    "args, named",
    [
        # The dangerous one: the entry would fill first and the stop be rejected after it.
        (dict(side="buy", order_type="market", quantity="0.01", stop_loss="39999"), "stop_loss 39999"),
        (dict(side="buy", order_type="market", quantity="0.01", take_profit="100001"), "take_profit 100001"),
        (dict(side="sell", order_type="market", quantity="0.01", stop_loss="60001"), "stop_loss 60001"),
        (dict(side="buy", order_type="limit", quantity="0.01", price="24999"), "price 24999"),
        (dict(side="sell", order_type="limit", quantity="0.01", price="100001"), "price 100001"),
        (dict(side="buy", order_type="limit", quantity="0.01", price="45000", stop_loss="39999"), "stop_loss 39999"),
        (dict(side="buy", order_type="limit", quantity="0.01", price="45000", take_profit="100001"), "take_profit 100001"),
        # Only the entry is out of range here; its exit is fine.
        (dict(side="buy", order_type="limit", quantity="0.01", price="24999", take_profit="45000"), "price 24999"),
        (dict(side="sell", order_type="oco", quantity="0.01", take_profit="55000", stop_loss="39999"), "stop_loss 39999"),
        (dict(side="sell", order_type="stop", quantity="0.01", trigger_price="39999"), "trigger_price 39999"),
        (dict(side="buy", order_type="stop", quantity="0.01", trigger_price="60001"), "trigger_price 60001"),
        (dict(side="sell", order_type="stop", quantity="0.01", trigger_price="45000", price="39999"), "price 39999"),
    ],
)
@pytest.mark.parametrize("validate_only", [False, True])
def test_a_price_outside_the_symbols_band_is_refused_and_nothing_is_sent(exchange, args, named, validate_only):
    fake, _ = exchange
    fake.on("POST", ORDER, filled_market())

    result = place(**args, validate_only=validate_only)

    assert result.startswith(f"[Error]: [DEMO] {named} is outside the range Binance accepts")
    assert "5-minute average price 50000" in result
    assert writes(fake) == []


def test_the_band_refusal_gives_the_range_for_that_side(exchange):
    fake, _ = exchange

    sell = place(side="sell", order_type="stop", quantity="0.01", trigger_price="39999")
    buy = place(side="buy", order_type="limit", quantity="0.01", price="60001")

    assert "for a sell on BTCUSDT right now: 40000 to 100000 (0.8x to 2x of the" in sell
    assert "for a buy on BTCUSDT right now: 25000 to 60000 (0.5x to 1.2x of the" in buy


@pytest.mark.parametrize(
    "args",
    [
        dict(side="buy", order_type="market", quantity="0.01", stop_loss="40000", take_profit="100000"),
        dict(side="buy", order_type="limit", quantity="0.01", price="25000"),
        dict(side="buy", order_type="limit", quantity="0.01", price="30000"),  # inside the buy band, outside the sell band
        dict(side="sell", order_type="limit", quantity="0.01", price="70000"),  # inside the sell band, outside the buy band
        dict(side="sell", order_type="stop", quantity="0.01", trigger_price="40000"),
        dict(side="buy", order_type="stop", quantity="0.01", trigger_price="60000"),
    ],
)
def test_a_price_on_the_edge_of_the_band_or_inside_it_is_placed(exchange, args):
    fake, _ = exchange
    fake.on("POST", ORDER, filled_market() if args["order_type"] == "market" else echo_order)
    fake.on("POST", OCO, list_response)

    result = place(**args)

    assert result.startswith("[DEMO]")
    assert fake.sent("POST", ORDER)


def test_the_band_is_measured_from_the_average_price_not_the_last_price(exchange):
    """After a fast move the two differ, and Binance judges by the average."""
    fake, _ = exchange
    fake.on("GET", AVERAGE, {"mins": 5, "price": "60000.00"})

    result = place(side="buy", order_type="market", quantity="0.01", stop_loss="45000")

    assert "stop_loss 45000 is outside the range" in result and "48000 to 120000" in result
    assert writes(fake) == []


def test_the_range_shown_is_rounded_inward_to_the_price_step(exchange):
    """Either end of the range named in the refusal can be used as given."""
    fake, _ = exchange
    fake.on("GET", AVERAGE, {"mins": 5, "price": "47677.16646460"})

    result = place(side="sell", order_type="stop", quantity="0.01", trigger_price="38000")

    assert "right now: 38141.74 to 95354.33 (0.8x to 2x of the 5-minute average price 47677.16)" in result


def test_a_symbol_with_no_price_band_is_not_checked_against_one(exchange):
    fake, _ = exchange
    entry = symbol_entry()
    entry["filters"] = [f for f in entry["filters"] if f["filterType"] != "PERCENT_PRICE_BY_SIDE"]
    fake.symbols = [entry]
    fake.on("POST", ORDER, echo_order)

    result = place(side="sell", order_type="stop", quantity="0.01", trigger_price="20000")

    assert result.startswith("[DEMO] Placed")
    assert fake.sent("GET", AVERAGE) == []


def test_an_order_with_no_price_of_its_own_reads_no_average(exchange):
    fake, _ = exchange
    fake.on("POST", ORDER, filled_market())

    place(side="buy", order_type="market", quantity="0.01")

    assert fake.sent("GET", AVERAGE) == []


@pytest.mark.parametrize(
    "order, change, named",
    [
        (dict(type="LIMIT", side="BUY", price="45000"), {"price": "24999"}, "price 24999"),
        (dict(type="STOP_LOSS", side="SELL", price="0", stopPrice="45000"), {"trigger_price": "39999"}, "trigger_price 39999"),
    ],
)
def test_a_modify_to_a_price_outside_the_band_is_refused_before_anything_changes(exchange, order, change, named):
    fake, _ = exchange
    fake.on("GET", ORDER, _open(**order))
    fake.on("POST", REPLACE, replaced)

    result = modify(**change)

    assert f"{named} is outside the range Binance accepts" in result
    assert writes(fake) == []
