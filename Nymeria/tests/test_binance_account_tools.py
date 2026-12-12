"""Binance account tools: balances, orders and trades (signed reads).

Edges not covered: pagination past the 100-row cap (the tools clamp and say
"most recent", they do not page).
"""

from __future__ import annotations

import httpx
import pytest

from _binance_fake import ALICE, DEMO_HOST, save_credential, setup  # type: ignore[import-not-found]

from nymeria.tools import binance_account as account


@pytest.fixture
def exchange(tmp_path, monkeypatch):
    return setup(tmp_path, monkeypatch)


def _order(order_id: int = 1, **overrides) -> dict:
    order = {
        "symbol": "BTCUSDT",
        "orderId": order_id,
        "orderListId": -1,
        "clientOrderId": "web_abc",
        "price": "45000.00000000",
        "origQty": "0.01000000",
        "executedQty": "0.00000000",
        "cummulativeQuoteQty": "0.00000000",
        "status": "NEW",
        "timeInForce": "GTC",
        "type": "LIMIT",
        "side": "BUY",
        "stopPrice": "0.00000000",
        "time": 1765497600000,
    }
    order.update(overrides)
    return order


def test_account_lists_balances_by_value_with_a_total(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.balances = [
        {"asset": "USDT", "free": "1000.00000000", "locked": "0.00000000"},
        {"asset": "BTC", "free": "0.10000000", "locked": "0.02000000"},
        {"asset": "MYSTERY", "free": "5.00000000", "locked": "0.00000000"},
        {"asset": "EMPTY", "free": "0.00000000", "locked": "0.00000000"},
    ]

    result = account.binance_account.invoke({"account": "demo"}, config=ALICE)

    lines = result.splitlines()
    assert lines[0] == "[DEMO] Binance spot account: trading enabled, fees maker 0.1% / taker 0.1%."
    assert lines[1] == "asset,free,locked,approx_USDT"
    assert lines[2:5] == ["BTC,0.1,0.02,6000", "USDT,1000,0,1000", "MYSTERY,5,0,?"]
    assert lines[5] == "Total about 7000 USDT across 3 assets (1 with no USDT price are not counted)."
    assert {call.host for call in fake.calls} == {DEMO_HOST}


def test_an_empty_account_says_so(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.balances = []

    result = account.binance_account.invoke({"account": "demo"}, config=ALICE)

    assert result.splitlines()[1] == "No balances."


def test_a_live_key_with_withdrawals_enabled_is_called_out(exchange):
    fake, repo = exchange
    save_credential(repo, provider="binance")
    fake.on(
        "GET",
        "/sapi/v1/account/apiRestrictions",
        {"enableSpotAndMarginTrading": True, "enableWithdrawals": True, "ipRestrict": False, "enableFutures": False},
    )

    result = account.binance_account.invoke({"account": "live"}, config=ALICE)

    assert result.startswith("[LIVE]")
    assert "WITHDRAWALS ENABLED" in result
    assert "spot trading enabled" in result
    assert "no IP restriction" in result


def test_a_safe_live_key_reports_withdrawals_disabled(exchange):
    fake, repo = exchange
    save_credential(repo, provider="binance")
    fake.on(
        "GET",
        "/sapi/v1/account/apiRestrictions",
        {"enableSpotAndMarginTrading": False, "enableWithdrawals": False, "ipRestrict": True},
    )

    result = account.binance_account.invoke({"account": "live"}, config=ALICE)

    assert "withdrawals disabled" in result
    assert "WITHDRAWALS ENABLED" not in result
    assert "spot trading DISABLED (orders will be rejected)" in result
    assert "IP-restricted" in result


def test_paper_accounts_never_ask_for_key_permissions(exchange):
    """The sandbox does not serve that endpoint; asking would only add a failed call."""
    fake, repo = exchange
    save_credential(repo)

    result = account.binance_account.invoke({"account": "demo"}, config=ALICE)

    assert fake.sent(path="/sapi/v1/account/apiRestrictions") == []
    assert "API key:" not in result


def test_a_permissions_failure_does_not_cost_the_balances(exchange):
    fake, repo = exchange
    save_credential(repo, provider="binance")
    fake.on("GET", "/sapi/v1/account/apiRestrictions", (400, {"code": -2015, "msg": "Invalid API-key."}))

    result = account.binance_account.invoke({"account": "live"}, config=ALICE)

    assert result.startswith("[LIVE] Binance spot account")
    assert "USDT,1000,0,1000" in result
    # A missing line would read as "nothing to report": say the check failed.
    assert "API key: permissions unknown (the permissions check failed)" in result


def test_a_price_list_that_is_not_a_list_leaves_the_balances_unvalued(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on("GET", "/api/v3/ticker/price", 7)

    result = account.binance_account.invoke({"account": "demo"}, config=ALICE)

    assert "BTC,0.12345678,0.01,?" in result


def test_no_credential_returns_the_setup_hint_and_sends_nothing(exchange):
    fake, _ = exchange

    result = account.binance_account.invoke({"account": "live"}, config=ALICE)

    assert result.startswith("[Error]: [LIVE] No usable Binance live credential")
    assert 'provider "binance_live"' in result
    assert fake.calls == []


def _through_the_tool_node(args: dict, result: str) -> str:
    """The text the agent sees once the tool node has added its auth guidance."""
    from langchain_core.messages import ToolMessage

    from nymeria.vendor.react_agent.nodes import SafeToolNode

    message = ToolMessage(content=result, tool_call_id="call-1", name="binance_account")
    call = {"name": "binance_account", "args": args, "id": "call-1"}
    # Only the class's own static candidate check is reached through `self`.
    return SafeToolNode._augment_auth_failure(SafeToolNode, message, call, ALICE).content  # type: ignore[arg-type]


def test_a_rejected_demo_key_points_the_agent_at_the_demo_credential(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on("GET", "/api/v3/account", (401, {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}))

    seen = _through_the_tool_node({"account": "demo"}, account.binance_account.invoke({"account": "demo"}, config=ALICE))

    assert seen.startswith("[Error]: [DEMO] Binance error -2015")
    assert '[Auth check]' in seen and 'Provider "binance_demo", credential status: connected' in seen
    assert 'auth_test(provider="binance_demo")' in seen
    assert "binance_live" not in seen


def test_a_rejected_live_key_points_the_agent_at_the_live_credential(exchange):
    fake, repo = exchange
    save_credential(repo)  # only the demo account is connected
    result = "[Error]: [LIVE] Binance error -2015: Invalid API-key, IP, or permissions for action."

    seen = _through_the_tool_node({"account": "live"}, result)

    assert 'Provider "binance_live", credential status: needs_setup' in seen
    assert 'request_credential(provider="binance_live")' in seen


def test_open_orders_across_every_symbol_send_no_symbol_filter(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on(
        "GET",
        "/api/v3/openOrders",
        [
            _order(7, symbol="ETHUSDT", side="SELL", price="3000.00000000", origQty="1.00000000"),
            _order(5, clientOrderId="nym-sl-0123456789abcdef0123", type="STOP_LOSS", price="0.00000000",
                   stopPrice="44000.00000000", side="SELL", orderListId=12),
        ],
    )

    result = account.binance_orders.invoke({"account": "demo"}, config=ALICE)

    call = fake.sent("GET", "/api/v3/openOrders")[0]
    assert "symbol" not in call.params
    lines = result.splitlines()
    assert lines[0] == "[DEMO] 2 open orders on any symbol:"
    assert lines[1] == (
        "order 5, BTCUSDT SELL STOP_LOSS, quantity 0.01, trigger 44000, status NEW, "
        "order list 12 (stop loss leg), placed 2025-12-12 00:00 UTC"
    )
    assert lines[2].startswith("order 7, ETHUSDT SELL LIMIT, quantity 1, price 3000, status NEW")


def test_no_open_orders_is_a_plain_answer(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on("GET", "/api/v3/openOrders", [])

    result = account.binance_orders.invoke({"account": "demo", "symbol": "btc/usdt"}, config=ALICE)

    assert result == "[DEMO] No open orders on BTCUSDT."
    assert fake.sent("GET", "/api/v3/openOrders")[0].params["symbol"] == "BTCUSDT"


def test_order_history_is_newest_first_and_shows_the_fill_average(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on(
        "GET",
        "/api/v3/allOrders",
        [
            _order(1, status="CANCELED", time=1765497600000),
            _order(2, status="FILLED", executedQty="0.01000000", cummulativeQuoteQty="451.00000000", time=1765501200000),
        ],
    )

    result = account.binance_orders.invoke({"account": "demo", "symbol": "BTCUSDT", "scope": "all", "limit": 500}, config=ALICE)

    assert fake.sent("GET", "/api/v3/allOrders")[0].params["limit"] == "100"
    lines = result.splitlines()
    assert lines[1].startswith("order 2,") and "filled 0.01 at average 45100, status FILLED" in lines[1]
    assert lines[2].startswith("order 1,") and "status CANCELED" in lines[2]


@pytest.mark.parametrize("args", [{"scope": "all"}, {"order_id": "12"}])
def test_history_and_single_order_need_a_symbol(exchange, args):
    fake, repo = exchange
    save_credential(repo)

    result = account.binance_orders.invoke({"account": "demo", **args}, config=ALICE)

    assert result.startswith("[Error]: [DEMO] symbol is required")
    assert fake.sent(path="/api/v3/allOrders") == [] and fake.sent(path="/api/v3/order") == []


def test_one_order_is_looked_up_by_id(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on("GET", "/api/v3/order", _order(42, clientOrderId="nym-tp-0123456789abcdef0123", side="SELL", price="55000.00000000"))

    result = account.binance_orders.invoke({"account": "demo", "symbol": "BTCUSDT", "order_id": "42"}, config=ALICE)

    assert fake.sent("GET", "/api/v3/order")[0].params["orderId"] == "42"
    assert result.startswith("[DEMO] order 42, BTCUSDT SELL LIMIT, quantity 0.01, price 55000, status NEW, take profit")


def test_trades_are_rows_with_totals_per_side(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on(
        "GET",
        "/api/v3/myTrades",
        [
            {"price": "50000.00", "qty": "0.01", "quoteQty": "500.00", "commission": "0.00001", "commissionAsset": "BTC",
             "time": 1765497600000, "isBuyer": True, "isMaker": False, "orderId": 9},
            {"price": "52000.00", "qty": "0.03", "quoteQty": "1560.00", "commission": "0.00003", "commissionAsset": "BTC",
             "time": 1765501200000, "isBuyer": True, "isMaker": True, "orderId": 10},
            {"price": "53000.00", "qty": "0.02", "quoteQty": "1060.00", "commission": "1.06", "commissionAsset": "USDT",
             "time": 1765504800000, "isBuyer": False, "isMaker": False, "orderId": 11},
        ],
    )

    result = account.binance_trades.invoke({"account": "demo", "symbol": "BTCUSDT", "order_id": " 9 "}, config=ALICE)

    assert fake.sent("GET", "/api/v3/myTrades")[0].params["orderId"] == "9"
    lines = result.splitlines()
    assert lines[1] == "time_utc,side,price,quantity,quote_value,fee,order_id,liquidity"
    assert lines[2] == "2025-12-12 02:00,SELL,53000,0.02,1060,1.06 USDT,11,taker"
    assert lines[4] == "2025-12-12 00:00,BUY,50000,0.01,500,0.00001 BTC,9,taker"
    assert lines[5] == "Totals in these rows: buy 0.04 for 2060 (average 51500); sell 0.02 for 1060 (average 53000)."


def test_no_trades_is_a_plain_answer(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on("GET", "/api/v3/myTrades", [])

    assert account.binance_trades.invoke({"account": "demo", "symbol": "BTCUSDT"}, config=ALICE) == "[DEMO] No trades on BTCUSDT yet."


def test_an_exchange_rejection_is_an_error_stamped_with_the_account(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on("GET", "/api/v3/account", (401, {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}))

    result = account.binance_account.invoke({"account": "demo"}, config=ALICE)

    assert result.startswith("[Error]: [DEMO] Binance error -2015")


def test_an_account_that_cannot_trade_says_so_first(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on(
        "GET",
        "/api/v3/account",
        {"canTrade": False, "commissionRates": {"maker": "0.00100000", "taker": "0.00100000"}, "balances": fake.balances},
    )

    result = account.binance_account.invoke({"account": "demo"}, config=ALICE)

    assert result.splitlines()[0] == "[DEMO] Binance spot account: trading DISABLED, fees maker 0.1% / taker 0.1%."


@pytest.mark.parametrize(
    "price_list",
    [(500, {"code": -1001, "msg": "Internal error; unable to process your request."}), httpx.ConnectError("refused")],
    ids=["exchange-error", "no-connection"],
)
def test_balances_survive_a_failed_price_list_unvalued(exchange, price_list):
    """The price list only adds the USDT column: losing it must not cost the balances."""
    fake, repo = exchange
    save_credential(repo)
    fake.on("GET", "/api/v3/ticker/price", price_list)

    result = account.binance_account.invoke({"account": "demo"}, config=ALICE)

    assert fake.sent("GET", "/api/v3/ticker/price")  # the valuation was attempted
    assert result.splitlines() == [
        "[DEMO] Binance spot account: trading enabled, fees maker 0.1% / taker 0.1%.",
        "asset,free,locked,approx_USDT",
        "USDT,1000,0,1000",
        "BTC,0.12345678,0.01,?",
        "Total about 1000 USDT across 2 assets (1 with no USDT price are not counted).",
    ]


def _many_balances(fake, count: int) -> None:
    """``count`` assets A00, A01, ... each holding 1 unit worth its index plus one USDT."""
    fake.balances = [{"asset": f"A{i:02d}", "free": "1.00000000", "locked": "0.00000000"} for i in range(count)]
    fake.on("GET", "/api/v3/ticker/price", [{"symbol": f"A{i:02d}USDT", "price": str(i + 1)} for i in range(count)])


def test_balances_past_the_row_cap_are_cut_smallest_first_and_counted(exchange):
    fake, repo = exchange
    save_credential(repo)
    cap = account._MAX_BALANCE_ROWS
    held = cap + 3
    _many_balances(fake, held)

    lines = account.binance_account.invoke({"account": "demo"}, config=ALICE).splitlines()

    rows = lines[2:-2]
    assert rows == [f"A{i:02d},1,0,{i + 1}" for i in range(held - 1, held - 1 - cap, -1)]
    assert lines[-2] == "(3 smaller balances not shown)"
    # The total still counts what was cut: 1 + 2 + ... + held.
    assert lines[-1] == f"Total about {held * (held + 1) // 2} USDT across {held} assets."


def test_balances_at_exactly_the_row_cap_are_all_shown_with_no_cut_note(exchange):
    fake, repo = exchange
    save_credential(repo)
    cap = account._MAX_BALANCE_ROWS
    _many_balances(fake, cap)

    lines = account.binance_account.invoke({"account": "demo"}, config=ALICE).splitlines()

    assert len(lines[2:-1]) == cap
    assert not any("not shown" in line for line in lines)
    assert lines[-1] == f"Total about {cap * (cap + 1) // 2} USDT across {cap} assets."


@pytest.mark.parametrize("limit, sent", [(500, "100"), (101, "100"), (100, "100"), (1, "1"), (0, "1"), (-3, "1")])
def test_trades_limit_is_clamped_to_what_binance_accepts(exchange, limit, sent):
    fake, repo = exchange
    save_credential(repo)
    fake.on("GET", "/api/v3/myTrades", [])

    account.binance_trades.invoke({"account": "demo", "symbol": "BTCUSDT", "limit": limit}, config=ALICE)

    assert [call.params["limit"] for call in fake.sent("GET", "/api/v3/myTrades")] == [sent]


@pytest.mark.parametrize(
    "flags, expected",
    [
        (
            {"enableSpotAndMarginTrading": True, "enableMargin": True, "enableFutures": False, "ipRestrict": True},
            "API key: spot trading enabled, futures disabled, margin enabled, withdrawals disabled, IP-restricted",
        ),
        (
            {"enableSpotAndMarginTrading": True, "enableMargin": False, "enableFutures": True, "ipRestrict": True},
            "API key: spot trading enabled, futures enabled, margin disabled, withdrawals disabled, IP-restricted",
        ),
    ],
    ids=["margin-only", "futures-only"],
)
def test_key_permissions_keep_futures_and_margin_apart(exchange, flags, expected):
    fake, repo = exchange
    save_credential(repo, provider="binance")
    fake.on("GET", "/sapi/v1/account/apiRestrictions", flags)

    result = account.binance_account.invoke({"account": "live"}, config=ALICE)

    assert result.splitlines()[-1] == expected


@pytest.mark.parametrize("answer", [[], [{"enableWithdrawals": True}], "ok", 7], ids=["empty-list", "list", "string", "number"])
def test_a_permissions_answer_that_is_not_an_object_reads_as_unknown(exchange, answer):
    """Binance answering the advisory check in an unexpected shape must neither cost the
    balances nor be read as a clean key."""
    fake, repo = exchange
    save_credential(repo, provider="binance")
    fake.on("GET", "/sapi/v1/account/apiRestrictions", answer)

    result = account.binance_account.invoke({"account": "live"}, config=ALICE)

    lines = result.splitlines()
    assert lines[0].startswith("[LIVE] Binance spot account: trading enabled")
    assert "USDT,1000,0,1000" in lines
    assert lines[-1] == "API key: permissions unknown (Binance's answer to the permissions check was not readable)"
