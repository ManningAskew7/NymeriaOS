"""The ``binance_orders`` trigger source: order events on the owner's account.

Each test edits the fake exchange's order history between two ``check()``
calls, the way the real account changes between two polls, and asserts on the
events returned and on what the saved state lets the next poll see.

Edges not covered: margin and futures orders (not built), and an order
archived by Binance while it was being tracked beyond the "no such order"
answer tested here.
"""

from __future__ import annotations

import copy

import pytest

from _binance_fake import DEMO_HOST, LIVE_HOST, save_credential, setup  # type: ignore[import-not-found]

from nymeria.triggers.sources import binance_orders_source as orders_source
from nymeria.triggers.sources import get_source

OPEN = "/api/v3/openOrders"
ALL = "/api/v3/allOrders"
ONE = "/api/v3/order"
CONFIG = {"account": "demo", "symbols": "BTCUSDT"}


def order(order_id: int, **overrides) -> dict:
    row = {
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
        "time": 1797072000000,
        "updateTime": 1797072600000,
    }
    row.update(overrides)
    return row


def filled(row: dict, quantity: str = "0.01000000", quote: str = "450.00000000") -> None:
    row.update(status="FILLED", executedQty=quantity, cummulativeQuoteQty=quote)


class Account:
    def __init__(self, tmp_path, monkeypatch) -> None:
        self.fake, self.repo = setup(tmp_path, monkeypatch)
        save_credential(self.repo)
        self.source = get_source("binance_orders")
        self.state: dict = {}
        self.config = dict(CONFIG)

    def check(self, user: str = "alice") -> list[dict]:
        return self.source.check(self.config, self.state, user)

    def started_with(self, *orders: dict) -> None:
        """Put orders on the exchange and take the baseline check."""
        self.fake.orders = list(orders)
        assert self.check() == []


@pytest.fixture
def account(tmp_path, monkeypatch):
    return Account(tmp_path, monkeypatch)


# -- the first check ----------------------------------------------------------


def test_the_first_check_fires_nothing_and_records_where_the_account_stands(account):
    account.fake.orders = [order(1, status="FILLED", executedQty="0.01000000"), order(2), order(3, status="CANCELED")]

    assert account.check() == []

    assert account.state["symbols"] == {"BTCUSDT": {"next_id": 4, "open": {"2": "0.00000000"}}}
    assert {call.host for call in account.fake.calls} == {DEMO_HOST}
    signed = [call for call in account.fake.calls if call.path in (OPEN, ALL)]
    assert signed and all(call.headers["x-mbx-apikey"] == "test-api-key" for call in signed)


def test_a_symbol_with_no_order_history_starts_from_the_beginning(account):
    account.started_with()

    account.fake.orders = [order(7, status="FILLED", executedQty="0.01000000", cummulativeQuoteQty="450.00000000")]

    assert [event["order_id"] for event in account.check()] == ["7"]


# -- fills --------------------------------------------------------------------


def test_an_open_order_that_filled_fires_one_event_with_the_fill(account):
    resting = order(2)
    account.started_with(order(1, status="FILLED"), resting)

    filled(resting)
    events = account.check()

    assert len(events) == 1
    event = events[0]
    assert event["event"] == "filled"
    assert event["status"] == "FILLED"
    assert (event["account"], event["symbol"], event["side"], event["order_type"]) == ("demo", "BTCUSDT", "BUY", "LIMIT")
    assert (event["order_id"], event["order_list_id"], event["role"]) == ("2", "", "")
    assert (event["quantity"], event["filled_quantity"], event["new_fill_quantity"]) == ("0.01", "0.01", "0.01")
    assert (event["average_price"], event["quote_amount"], event["limit_price"]) == ("45000", "450", "45000")
    assert event["trigger_price"] == ""
    assert event["updated_at"] == "2026-12-12 10:50"
    assert event["summary"] == (
        "[DEMO] Order filled: order 2, BTCUSDT BUY LIMIT, quantity 0.01, price 45000, "
        "filled 0.01 at average 45000, status FILLED, placed 2026-12-12 10:40 UTC."
    )
    assert account.check() == []


def test_a_filled_stop_loss_is_named_as_the_stop_loss(account):
    stop = order(
        5, side="SELL", type="STOP_LOSS", price="0.00000000", stopPrice="44000.00000000",
        clientOrderId="nym-sl-0123456789abcdef0123",
    )
    account.started_with(stop)

    filled(stop, quote="439.50000000")
    event = account.check()[0]

    assert event["role"] == "stop loss"
    assert event["trigger_price"] == "44000"
    assert event["limit_price"] == ""
    assert event["average_price"] == "43950"
    assert event["summary"].startswith("[DEMO] Stop loss filled: order 5, BTCUSDT SELL STOP_LOSS, ")


def test_an_order_placed_and_filled_between_two_checks_is_reported(account):
    account.started_with(order(1, status="FILLED"))

    account.fake.orders.append(
        order(2, type="MARKET", price="0.00000000", status="FILLED", executedQty="0.01000000",
              cummulativeQuoteQty="500.00000000")
    )
    events = account.check()

    assert [(event["event"], event["order_id"], event["average_price"]) for event in events] == [
        ("filled", "2", "50000")
    ]
    assert account.check() == []


def test_a_partial_fill_reports_the_new_amount_and_the_final_fill_reports_once(account):
    resting = order(2)
    account.started_with(resting)

    resting.update(status="PARTIALLY_FILLED", executedQty="0.00400000", cummulativeQuoteQty="180.00000000")
    first = account.check()
    assert [(e["event"], e["new_fill_quantity"], e["filled_quantity"]) for e in first] == [
        ("partially_filled", "0.004", "0.004")
    ]
    assert first[0]["summary"].startswith("[DEMO] Order partly filled (0.004 more): order 2, ")
    assert account.check() == []

    filled(resting)
    last = account.check()
    assert [(e["event"], e["new_fill_quantity"], e["filled_quantity"]) for e in last] == [("filled", "0.006", "0.01")]
    assert account.check() == []


# -- which events -------------------------------------------------------------


def test_fills_only_stays_silent_about_a_cancelled_order(account):
    resting = order(2)
    account.started_with(resting)

    resting.update(status="CANCELED")

    assert account.check() == []
    assert account.state["symbols"]["BTCUSDT"]["open"] == {}


def test_fills_only_still_reports_a_fill_that_came_just_before_the_cancel(account):
    resting = order(2)
    account.started_with(resting)

    resting.update(status="CANCELED", executedQty="0.00300000", cummulativeQuoteQty="135.00000000")
    events = account.check()

    assert [(e["event"], e["status"], e["new_fill_quantity"]) for e in events] == [
        ("partially_filled", "CANCELED", "0.003")
    ]
    assert events[0]["summary"].startswith(
        "[DEMO] Order partly filled (0.003 more) and the rest was cancelled: order 2, "
    )


@pytest.mark.parametrize(
    "status, ending",
    [("CANCELED", "and the rest was cancelled"), ("EXPIRED", "and the rest expired"),
     ("REJECTED", "and the rest was rejected")],
)
def test_with_cancels_included_a_fill_just_before_the_end_is_still_reported_as_a_fill(account, status, ending):
    # "canceled" alone would hide that 0.003 was bought first.
    account.config["events"] = "fills_and_cancels"
    resting = order(2)
    account.started_with(resting)

    resting.update(status=status, executedQty="0.00300000", cummulativeQuoteQty="135.00000000")
    events = account.check()

    assert [(e["event"], e["status"], e["new_fill_quantity"]) for e in events] == [
        ("partially_filled", status, "0.003")
    ]
    assert events[0]["summary"].startswith(f"[DEMO] Order partly filled (0.003 more) {ending}: order 2, ")


def test_an_order_cancelled_after_a_fill_already_reported_is_a_cancel_not_a_second_fill(account):
    account.config["events"] = "fills_and_cancels"
    resting = order(2)
    account.started_with(resting)
    resting.update(status="PARTIALLY_FILLED", executedQty="0.00300000", cummulativeQuoteQty="135.00000000")
    assert [e["event"] for e in account.check()] == ["partially_filled"]

    resting.update(status="CANCELED")
    events = account.check()

    assert [(e["event"], e["new_fill_quantity"], e["filled_quantity"]) for e in events] == [("canceled", "0", "0.003")]
    assert events[0]["summary"].startswith("[DEMO] Order cancelled: order 2, ")


@pytest.mark.parametrize(
    "status, expected",
    [("CANCELED", "canceled"), ("EXPIRED", "expired"), ("EXPIRED_IN_MATCH", "expired"), ("REJECTED", "rejected")],
)
def test_with_cancels_included_an_order_that_ended_unfilled_fires(account, status, expected):
    account.config["events"] = "fills_and_cancels"
    resting = order(2)
    account.started_with(resting)

    resting.update(status=status)
    events = account.check()

    assert [(e["event"], e["status"], e["new_fill_quantity"]) for e in events] == [(expected, status, "0")]
    assert events[0]["summary"].startswith(f"[DEMO] Order {'cancelled' if expected == 'canceled' else expected}: ")


@pytest.mark.parametrize("narrower", ["fills", "fills_and_cancels"])
def test_a_new_resting_order_fires_only_when_all_events_are_asked_for(account, narrower):
    account.config["events"] = narrower
    account.started_with(order(1, status="FILLED"))
    account.fake.orders.append(order(2))
    assert account.check() == []

    # Changing which events are wanted keeps what is being tracked.
    account.config["events"] = "all"
    account.fake.orders.append(order(3))
    events = account.check()

    assert [(e["event"], e["order_id"]) for e in events] == [("placed", "3")]
    assert events[0]["summary"].startswith("[DEMO] New order: order 3, ")
    assert account.check() == []
    assert account.state["symbols"]["BTCUSDT"]["open"] == {"2": "0.00000000", "3": "0.00000000"}


def test_a_take_profit_fill_names_the_stop_loss_the_exchange_ended_with_it(account):
    take = order(5, side="SELL", type="LIMIT_MAKER", price="52000.00000000", orderListId=7,
                 clientOrderId="nym-tp-0123456789abcdef0123")
    stop = order(6, side="SELL", type="STOP_LOSS", price="0.00000000", stopPrice="44000.00000000", orderListId=7,
                 clientOrderId="nym-sl-0123456789abcdef0123")
    account.started_with(take, stop)

    filled(take, quote="520.00000000")
    stop.update(status="EXPIRED")
    events = account.check()

    assert [(e["event"], e["role"], e["order_list_id"]) for e in events] == [("filled", "take profit", "7")]
    assert events[0]["summary"].startswith("[DEMO] Take profit filled: order 5, ")
    assert events[0]["summary"].endswith(" Its paired stop loss (order 6) was ended by the exchange (EXPIRED).")


def test_with_cancels_included_the_ended_partner_fires_its_own_event_too(account):
    account.config["events"] = "fills_and_cancels"
    take = order(5, side="SELL", type="LIMIT_MAKER", price="52000.00000000", orderListId=7)
    stop = order(6, side="SELL", type="STOP_LOSS", price="0.00000000", stopPrice="44000.00000000", orderListId=7)
    account.started_with(take, stop)

    filled(stop, quote="439.00000000")
    take.update(status="EXPIRED")
    events = account.check()

    assert [(e["event"], e["order_id"]) for e in events] == [("expired", "5"), ("filled", "6")]
    assert events[0]["summary"].startswith("[DEMO] Order expired: order 5, ")
    assert events[0]["summary"].endswith(" The exchange ended it because its paired stop loss (order 6) filled.")
    assert events[1]["summary"].endswith(" Its paired order (order 5) was ended by the exchange (EXPIRED).")


def test_an_order_that_ended_on_its_own_is_not_blamed_on_a_partner(account):
    account.config["events"] = "fills_and_cancels"
    take = order(5, side="SELL", type="LIMIT_MAKER", price="52000.00000000", orderListId=7)
    stop = order(6, side="SELL", type="STOP_LOSS", price="0.00000000", stopPrice="44000.00000000", orderListId=7)
    account.started_with(take, stop)

    take.update(status="CANCELED")
    stop.update(status="CANCELED")
    events = account.check()

    assert [e["event"] for e in events] == ["canceled", "canceled"]
    assert all("paired" not in e["summary"] for e in events)


def test_an_unrelated_order_ending_in_the_same_check_is_not_called_a_partner(account):
    take = order(5, side="SELL", type="LIMIT_MAKER", price="52000.00000000", orderListId=7)
    other_list = order(8, side="SELL", type="STOP_LOSS", price="0.00000000", stopPrice="44000.00000000", orderListId=9)
    loose = order(10)
    account.started_with(take, other_list, loose)

    filled(take, quote="520.00000000")
    other_list.update(status="EXPIRED")
    loose.update(status="CANCELED")
    events = account.check()

    assert [e["order_id"] for e in events] == ["5"]
    assert "paired" not in events[0]["summary"]


def test_two_plain_orders_changing_in_the_same_check_are_not_called_a_pair(account):
    # Orders outside any order list all carry list id -1: that is not a pair.
    account.config["events"] = "fills_and_cancels"
    buy, other = order(2), order(3)
    account.started_with(buy, other)

    filled(buy)
    other.update(status="CANCELED")
    events = account.check()

    assert [(e["event"], e["order_id"], e["order_list_id"]) for e in events] == [
        ("filled", "2", ""), ("canceled", "3", "")
    ]
    assert all("paired" not in e["summary"] for e in events)


def test_an_entry_fill_does_not_claim_its_waiting_exits_were_ended(account):
    entry = order(5, orderListId=7, clientOrderId="nym-entry-0123456789abcdef0123")
    stop = order(6, side="SELL", type="STOP_LOSS", price="0.00000000", stopPrice="44000.00000000", orderListId=7,
                 status="PENDING_NEW", origQty=None, clientOrderId="nym-sl-0123456789abcdef0123")
    account.started_with(entry, stop)

    filled(entry)
    stop.update(status="NEW", origQty="0.00999000")
    events = account.check()

    assert [(e["event"], e["role"]) for e in events] == [("filled", "entry")]
    assert "paired" not in events[0]["summary"]
    assert account.state["symbols"]["BTCUSDT"]["open"] == {"6": "0.00000000"}


# -- several symbols ----------------------------------------------------------


def test_each_symbol_is_tracked_on_its_own(account):
    account.config["symbols"] = "BTCUSDT, eth/usdt"
    btc, eth = order(2), order(9, symbol="ETHUSDT", price="3000.00000000", origQty="1.00000000")
    account.started_with(btc, eth)
    assert set(account.state["symbols"]) == {"BTCUSDT", "ETHUSDT"}

    filled(eth, quantity="1.00000000", quote="3000.00000000")
    events = account.check()

    assert [(e["symbol"], e["order_id"], e["average_price"]) for e in events] == [("ETHUSDT", "9", "3000")]
    assert account.state["symbols"]["BTCUSDT"]["open"] == {"2": "0.00000000"}
    assert {call.params["symbol"] for call in account.fake.calls if call.path == OPEN} == {"BTCUSDT", "ETHUSDT"}


def test_a_symbol_added_to_the_settings_starts_from_a_baseline_not_from_history(account):
    account.started_with(order(2))

    account.config["symbols"] = "BTCUSDT,ETHUSDT"
    account.fake.orders.append(order(9, symbol="ETHUSDT", status="FILLED", executedQty="1.00000000"))

    assert account.check() == []


def _eth_delisted(account):
    real = account.fake._default

    def answer(call):
        if call.params.get("symbol") == "ETHUSDT":
            return 400, {"code": -1121, "msg": "Invalid symbol."}
        return real(call)

    for path in (OPEN, ALL, ONE):
        account.fake.on("GET", path, answer)


def test_a_symbol_binance_stopped_listing_does_not_silence_the_others(account):
    account.config["symbols"] = "ETHUSDT,BTCUSDT"
    btc = order(2)
    account.started_with(btc, order(9, symbol="ETHUSDT"))
    eth_before = copy.deepcopy(account.state["symbols"]["ETHUSDT"])
    _eth_delisted(account)

    filled(btc)
    events = account.check()

    # The owner is told once, by an event (even under "fills"), and the
    # other symbol's fill arrives with it.
    assert [(e["symbol"], e["event"], e["order_id"]) for e in events] == [
        ("ETHUSDT", "symbol_unavailable", ""), ("BTCUSDT", "filled", "2")
    ]
    assert events[0]["summary"] == (
        '[DEMO] Binance no longer lists ETHUSDT (it answers "invalid symbol"), so this trigger cannot watch '
        "its orders any more. Its other symbols are still watched. Remove ETHUSDT from the trigger's symbols."
    )
    assert set(events[0]) == set(account.source.template_variables)
    # The dead symbol keeps its place, and the checks stay healthy: a
    # failing trigger is polled one time in ten, which would delay BTCUSDT.
    assert account.state["symbols"]["ETHUSDT"] == {**eth_before, "unlisted": True}
    later = order(3)
    account.fake.orders.append(later)
    assert account.check() == []
    filled(later)
    assert [(e["symbol"], e["event"], e["order_id"]) for e in account.check()] == [("BTCUSDT", "filled", "3")]
    assert account.source.describe_state(account.config, account.state) == (
        "watching ETHUSDT, BTCUSDT on the demo account: 1 open order tracked; Binance no longer lists "
        "ETHUSDT, so it is not watched (remove it from symbols)"
    )

    # Listed again: watched again from where it stood, with no second notice.
    account.fake.routes.clear()
    assert account.check() == []
    assert account.state["symbols"]["ETHUSDT"] == eth_before


def test_a_symbol_unlisted_before_its_first_check_starts_from_a_baseline_when_it_returns(account):
    account.config["symbols"] = "ETHUSDT,BTCUSDT"
    _eth_delisted(account)
    account.fake.orders = [order(9, symbol="ETHUSDT", status="FILLED", executedQty="1.00000000")]
    assert [e["event"] for e in account.check()] == ["symbol_unavailable"]

    account.fake.routes.clear()

    assert account.check() == []  # its history is not replayed
    assert account.state["symbols"]["ETHUSDT"] == {"next_id": 10, "open": {}}


def test_a_trigger_whose_every_symbol_is_unlisted_fails_and_says_which(account):
    account.config["symbols"] = "ETHUSDT"
    account.started_with(order(9, symbol="ETHUSDT"))
    before = copy.deepcopy(account.state)
    _eth_delisted(account)

    with pytest.raises(Exception, match="Binance no longer lists ETHUSDT on the demo exchange"):
        account.check()
    assert account.state == before


def test_a_wiped_testnet_with_nothing_resting_is_noticed_on_a_quiet_check(tmp_path, monkeypatch):
    # After the monthly wipe, market orders fill at once under ids below the
    # saved marker: without this the trigger would stay silent for good.
    fake, repo = setup(tmp_path, monkeypatch)
    save_credential(repo, provider="binance_testnet")
    source, state, config = get_source("binance_orders"), {}, {"account": "testnet", "symbols": "BTCUSDT"}
    fake.orders = [order(500, status="FILLED")]
    assert source.check(config, state, "alice") == []
    assert source.check(config, state, "alice") == []  # quiet and unchanged: nothing starts over
    assert state["symbols"]["BTCUSDT"]["next_id"] == 501

    fake.orders = [order(1, status="FILLED", executedQty="0.01000000")]  # wiped, then one market fill
    assert source.check(config, state, "alice") == []
    assert state["symbols"]["BTCUSDT"] == {"next_id": 2, "open": {}}

    fake.orders.append(order(2, status="FILLED", executedQty="0.01000000", cummulativeQuoteQty="450.00000000"))
    assert [(e["event"], e["order_id"]) for e in source.check(config, state, "alice")] == [("filled", "2")]


def test_a_wiped_testnet_with_no_orders_at_all_starts_again_from_nothing(tmp_path, monkeypatch):
    fake, repo = setup(tmp_path, monkeypatch)
    save_credential(repo, provider="binance_testnet")
    source, state, config = get_source("binance_orders"), {}, {"account": "testnet", "symbols": "BTCUSDT"}
    fake.orders = [order(500, status="FILLED")]
    assert source.check(config, state, "alice") == []

    fake.orders = []
    assert source.check(config, state, "alice") == []
    assert state["symbols"]["BTCUSDT"] == {"next_id": 0, "open": {}}


def test_on_the_testnet_a_resting_order_that_fills_on_a_quiet_check_is_still_reported(tmp_path, monkeypatch):
    # The wipe check must not mistake an ordinary quiet check for a wipe.
    fake, repo = setup(tmp_path, monkeypatch)
    save_credential(repo, provider="binance_testnet")
    source, state, config = get_source("binance_orders"), {}, {"account": "testnet", "symbols": "BTCUSDT"}
    resting = order(500)
    fake.orders = [resting]
    assert source.check(config, state, "alice") == []

    filled(resting)

    assert [(e["event"], e["order_id"]) for e in source.check(config, state, "alice")] == [("filled", "500")]


def test_the_extra_read_that_notices_a_wipe_is_made_on_the_testnet_only(account):
    account.started_with(order(500, status="FILLED"))
    account.fake.calls.clear()

    account.check()

    assert [call.params.get("limit") for call in account.fake.sent("GET", ALL)] == ["1000"]


def test_order_ids_starting_over_on_the_exchange_start_the_symbol_again(account):
    # The testnet is wiped about monthly and its order ids begin again. An
    # open order below the marker that was never seen is the sign.
    account.started_with(order(500, status="FILLED"), order(501))
    assert account.state["symbols"]["BTCUSDT"] == {"next_id": 502, "open": {"501": "0.00000000"}}

    fresh = order(3)
    account.fake.orders = [order(2, status="FILLED", executedQty="0.01000000"), fresh]

    assert account.check() == []
    assert account.state["symbols"]["BTCUSDT"] == {"next_id": 4, "open": {"3": "0.00000000"}}

    filled(fresh)
    assert [(e["event"], e["order_id"]) for e in account.check()] == [("filled", "3")]


def test_the_trigger_systems_own_state_keys_survive_a_check(account):
    account.state["trigger_id"] = "abc12345"
    resting = order(2)
    account.started_with(resting)

    filled(resting)
    assert len(account.check()) == 1

    assert account.state["trigger_id"] == "abc12345"
    assert set(account.state) == {"trigger_id", "account", "symbols"}


# -- where "from now on" starts -------------------------------------------------


def test_the_starting_point_taken_at_creation_reports_a_fill_before_the_first_poll(account):
    resting = order(2)
    account.fake.orders = [order(1, status="FILLED"), resting]

    account.state = account.source.initial_state(account.config, user_id="alice")

    assert account.state == {
        "account": "demo", "symbols": {"BTCUSDT": {"next_id": 3, "open": {"2": "0.00000000"}}}
    }
    filled(resting)
    account.fake.orders.append(order(3, status="FILLED", executedQty="0.01000000"))
    assert [(e["event"], e["order_id"]) for e in account.check()] == [("filled", "2"), ("filled", "3")]


def test_creation_is_refused_with_what_to_save_when_no_key_is_saved(tmp_path, monkeypatch):
    from nymeria.triggers.sources import SourceSetupRefused

    fake, _repo = setup(tmp_path, monkeypatch)

    with pytest.raises(SourceSetupRefused, match='provider "binance_demo"'):
        get_source("binance_orders").initial_state(dict(CONFIG), user_id="alice")
    assert fake.calls == []


def test_creation_is_refused_when_binance_rejects_the_key(account):
    from nymeria.triggers.sources import SourceSetupRefused

    account.fake.on("GET", ALL, (401, {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}))

    with pytest.raises(SourceSetupRefused) as refusal:
        account.source.initial_state(account.config, user_id="alice")

    assert "Binance refused a read of your demo account's orders, so this trigger would never fire" in str(refusal.value)
    assert "Binance rejected the key" in str(refusal.value)


@pytest.mark.parametrize(
    "answer",
    [
        (429, {"code": -1003, "msg": "Too many requests."}),
        (503, {"code": -1001, "msg": "Internal error; unable to process your request."}),
        (400, {"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."}),
        (503, "Service Unavailable"),
    ],
)
def test_a_passing_binance_error_at_creation_is_not_a_refusal(account, answer):
    # Only a key problem means "this trigger would never fire".
    account.fake.on("GET", ALL, answer)

    assert account.source.initial_state(account.config, user_id="alice") == {}


@pytest.mark.parametrize("code", [-2015, -2014, -1022, -1002])
def test_every_key_problem_binance_can_answer_refuses_creation(account, code):
    from nymeria.triggers.sources import SourceSetupRefused

    account.fake.on("GET", ALL, (401, {"code": code, "msg": "Key problem."}))

    with pytest.raises(SourceSetupRefused, match="so this trigger would never fire"):
        account.source.initial_state(account.config, user_id="alice")


def test_creation_judges_the_key_as_saved_now_and_keeps_no_copy_of_it(account):
    # Creation runs in the API process, which in the Docker shape never
    # polls: a credential cached there would only sit in memory.
    account.source.initial_state(account.config, user_id="alice")
    (record,) = account.repo.list_credentials(owner_user_id="alice")
    account.repo.delete_credential(record.id, actor_user_id="alice")

    with pytest.raises(Exception, match="No usable Binance demo credential is saved"):
        account.check()


def test_a_private_key_that_is_not_a_key_refuses_creation_with_what_to_save(tmp_path, monkeypatch):
    from nymeria.triggers.sources import SourceSetupRefused

    fake, repo = setup(tmp_path, monkeypatch)
    save_credential(repo, fields={"api_key": "test-api-key", "private_key": "not a pem at all"})

    with pytest.raises(SourceSetupRefused, match="could not be read as a PEM private key"):
        get_source("binance_orders").initial_state(dict(CONFIG), user_id="alice")
    assert fake.sent("GET", ALL) == []


def test_a_cached_key_is_forgotten_once_its_five_minutes_are_up(account, monkeypatch):
    import time as real_time

    account.started_with(order(2))
    assert list(orders_source._CREDENTIALS) == [("alice", "demo")]
    now = real_time.monotonic()
    monkeypatch.setattr(orders_source.time, "monotonic", lambda: now + 301)

    with pytest.raises(Exception, match="no user identity"):
        account.check(user="")  # any later use of the cache

    assert orders_source._CREDENTIALS == {}


def test_a_key_fixed_after_a_refused_creation_works_on_the_next_try(account):
    from nymeria.triggers.sources import SourceSetupRefused

    account.fake.secret = "new-api-secret"  # the saved secret is wrong
    with pytest.raises(SourceSetupRefused, match="Signature rejected"):
        account.source.initial_state(account.config, user_id="alice")

    (old,) = account.repo.list_credentials(owner_user_id="alice")
    account.repo.delete_credential(old.id, actor_user_id="alice")
    save_credential(account.repo, fields={"api_key": "new-api-key", "api_secret": "new-api-secret"})

    assert account.source.initial_state(account.config, user_id="alice")["account"] == "demo"


def test_binance_being_unreachable_at_creation_leaves_the_starting_point_to_the_first_poll(account):
    account.fake.on("GET", ALL, (503, "Service Unavailable"))

    assert account.source.initial_state(account.config, user_id="alice") == {}

    account.fake.routes.clear()
    account.fake.orders = [order(1, status="FILLED", executedQty="0.01000000")]
    assert account.check() == []
    assert account.state["symbols"]["BTCUSDT"]["next_id"] == 2


# -- failures lose nothing ----------------------------------------------------


def test_a_failed_check_changes_nothing_and_the_next_one_reports_everything_since(account):
    resting = order(2)
    account.started_with(resting)
    before = copy.deepcopy(account.state)
    filled(resting)
    account.fake.on("GET", ALL, (400, {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}))

    with pytest.raises(Exception, match="Binance rejected the key"):
        account.check()
    assert account.state == before

    account.fake.routes.clear()
    account.fake.orders.append(order(3, status="FILLED", executedQty="0.01000000", cummulativeQuoteQty="460.00000000"))
    assert [(e["event"], e["order_id"]) for e in account.check()] == [("filled", "2"), ("filled", "3")]


def test_a_failure_on_the_second_symbol_keeps_the_first_symbols_events_for_the_next_check(account):
    account.config["symbols"] = "BTCUSDT,ETHUSDT"
    btc = order(2)
    account.started_with(btc, order(9, symbol="ETHUSDT"))
    before = copy.deepcopy(account.state)
    filled(btc)
    real = account.fake._default

    def eth_down(call):
        if call.params.get("symbol") == "ETHUSDT":
            return 503, "Service Unavailable"
        return real(call)

    account.fake.on("GET", OPEN, eth_down)
    with pytest.raises(Exception, match="Binance HTTP 503"):
        account.check()
    assert account.state == before

    account.fake.routes.clear()
    assert [(e["symbol"], e["event"]) for e in account.check()] == [("BTCUSDT", "filled")]


def test_a_failed_lookup_of_an_order_that_stopped_being_open_fails_the_check(account):
    resting = order(2)
    account.started_with(resting)
    before = copy.deepcopy(account.state)
    filled(resting)
    account.fake.on("GET", ONE, (503, "Service Unavailable"))

    with pytest.raises(Exception, match="Binance HTTP 503"):
        account.check()
    assert account.state == before

    account.fake.routes.clear()
    assert [(e["event"], e["order_id"]) for e in account.check()] == [("filled", "2")]


def test_when_the_two_reads_disagree_the_later_history_read_wins(account):
    # The open-orders read is taken first; the order fills before the history
    # read. Believing the first read would keep a filled order "open" a poll
    # longer and, worse, hide the fill of an order new in this very check.
    account.started_with(order(1, status="FILLED"))
    done = order(2, status="FILLED", executedQty="0.01000000", cummulativeQuoteQty="450.00000000")
    account.fake.orders.append(done)
    account.fake.on("GET", OPEN, [order(2)])  # the stale first read: still NEW

    events = account.check()

    assert [(e["event"], e["order_id"]) for e in events] == [("filled", "2")]
    assert account.state["symbols"]["BTCUSDT"]["open"] == {}


def test_many_orders_ending_at_once_are_reported_over_several_checks_none_lost_or_repeated(account):
    resting = [order(number) for number in range(1, 26)]
    account.started_with(*resting)
    for row in resting:
        filled(row)

    first = account.check()
    second = account.check()

    assert [e["order_id"] for e in first] == [str(number) for number in range(1, 21)]
    assert [e["order_id"] for e in second] == [str(number) for number in range(21, 26)]
    assert len(account.fake.sent("GET", ONE)) == 25
    assert account.check() == []


def test_more_new_orders_than_one_read_returns_are_picked_up_by_the_next_check(account, monkeypatch):
    monkeypatch.setattr(orders_source, "_PAGE_SIZE", 2)
    account.started_with(order(1, status="FILLED"))
    account.fake.orders += [order(number, status="FILLED", executedQty="0.01000000") for number in (2, 3, 4)]

    assert [e["order_id"] for e in account.check()] == ["2", "3"]
    assert [e["order_id"] for e in account.check()] == ["4"]
    assert account.check() == []


def test_an_order_binance_no_longer_knows_is_dropped_without_an_event(account):
    account.config["events"] = "fills_and_cancels"
    gone, resting = order(2), order(3)
    account.started_with(gone, resting)

    account.fake.orders.remove(gone)
    resting.update(status="CANCELED")

    assert [(e["event"], e["order_id"]) for e in account.check()] == [("canceled", "3")]
    assert account.state["symbols"]["BTCUSDT"]["open"] == {}


def test_an_open_order_newer_than_the_baseline_marker_is_not_announced_as_new(account):
    # Placed between the baseline's two reads: open, but past the marker.
    account.config["events"] = "all"
    account.fake.orders = [order(1, status="FILLED")]
    late = order(2)
    real = account.fake._default

    def open_orders(call):
        if late not in account.fake.orders:
            account.fake.orders.append(late)
        return real(call)

    account.fake.on("GET", OPEN, open_orders)
    assert account.check() == []
    assert account.state["symbols"]["BTCUSDT"] == {"next_id": 2, "open": {"2": "0.00000000"}}

    assert account.check() == []
    filled(late)
    assert [(e["event"], e["order_id"]) for e in account.check()] == [("filled", "2")]


# -- whose key ----------------------------------------------------------------


def test_the_check_uses_the_trigger_owners_own_key_for_that_account(account):
    save_credential(account.repo, provider="binance_live", fields={"api_key": "live-key", "api_secret": "s"})
    account.fake.secret = ""  # two keys in play: do not verify signatures here

    account.started_with(order(1, status="FILLED"))
    assert account.source.describe_state(account.config, account.state).startswith("watching BTCUSDT on the demo")
    account.config["account"] = "live"
    # Another account is another order history: what was tracked on demo
    # says nothing about it, so the first live check is a baseline again.
    assert account.source.describe_state(account.config, account.state) == "not checked yet"
    account.fake.orders.append(order(2, status="FILLED", executedQty="0.01000000"))
    assert account.check() == []

    by_host = {call.host: call.headers.get("x-mbx-apikey") for call in account.fake.calls if call.path == OPEN}
    assert by_host == {DEMO_HOST: "test-api-key", LIVE_HOST: "live-key"}
    assert account.state["account"] == "live"


def test_a_key_granted_to_named_tools_serves_the_trigger_only_through_the_orders_grant(tmp_path, monkeypatch):
    fake, repo = setup(tmp_path, monkeypatch)

    def save(name: str, target: str) -> None:
        repo.create_credential(
            owner_type="user", owner_user_id="alice", name=name, provider="binance_demo", kind="api_key",
            allowed_targets=[target], secret_fields={"api_key": "test-api-key", "api_secret": "test-api-secret"},
            created_by_user_id="alice",
        )

    save("Trading only", "native_tool:binance_spot_order")
    with pytest.raises(Exception, match="No usable Binance demo credential is saved"):
        get_source("binance_orders").check(dict(CONFIG), {}, "alice")
    assert fake.calls == []

    save("Order reads", "native_tool:binance_orders")
    assert get_source("binance_orders").check(dict(CONFIG), {}, "alice") == []
    assert fake.sent("GET", OPEN)


def test_with_no_credential_saved_the_check_fails_with_what_to_save(tmp_path, monkeypatch):
    fake, _repo = setup(tmp_path, monkeypatch)

    with pytest.raises(Exception, match='provider "binance_demo"'):
        get_source("binance_orders").check(dict(CONFIG), {}, "alice")
    assert fake.calls == []


def test_another_users_key_is_never_used(tmp_path, monkeypatch):
    from nymeria.core.accounts import AccountsRepo

    fake, repo = setup(tmp_path, monkeypatch)
    AccountsRepo(repo.db_path).create_user("bob", "bob@example.com", "Bob")
    save_credential(repo, owner="bob")

    with pytest.raises(Exception, match="No usable Binance demo credential is saved"):
        get_source("binance_orders").check(dict(CONFIG), {}, "alice")
    assert fake.calls == []


def test_a_shared_key_is_never_used(tmp_path, monkeypatch):
    fake, repo = setup(tmp_path, monkeypatch)
    save_credential(repo, owner=None, name="Shared")

    with pytest.raises(Exception, match="only ever used for the user who owns it"):
        get_source("binance_orders").check(dict(CONFIG), {}, "alice")
    assert fake.calls == []


def _audit_rows(repo) -> int:
    import sqlite3

    with sqlite3.connect(repo.db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM credential_audit_events").fetchone()[0]


def test_the_vault_is_read_once_for_many_checks_and_again_after_five_minutes(account, monkeypatch):
    # Every vault read writes audit rows; a poll every 30 seconds must not.
    import time as real_time

    account.started_with(order(2))
    after_first = _audit_rows(account.repo)
    for _ in range(5):
        assert account.check() == []
    assert _audit_rows(account.repo) == after_first

    now = real_time.monotonic()
    monkeypatch.setattr(orders_source.time, "monotonic", lambda: now + 299)
    account.check()
    assert _audit_rows(account.repo) == after_first
    monkeypatch.setattr(orders_source.time, "monotonic", lambda: now + 301)
    account.check()
    assert _audit_rows(account.repo) > after_first


def test_a_failed_check_makes_the_next_one_read_the_key_afresh(account):
    # The owner replaced the key: Binance refuses the old one, and the very
    # next check must sign with the new one, not wait out the five minutes.
    account.started_with(order(2))
    (old,) = account.repo.list_credentials(owner_user_id="alice")
    account.repo.delete_credential(old.id, actor_user_id="alice")
    save_credential(account.repo, fields={"api_key": "new-api-key", "api_secret": "new-api-secret"})
    account.fake.secret = "new-api-secret"  # the exchange now knows only the new pair
    with pytest.raises(Exception, match="Signature rejected"):
        account.check()

    account.fake.calls.clear()
    assert account.check() == []

    assert {call.headers["x-mbx-apikey"] for call in account.fake.sent("GET", OPEN)} == {"new-api-key"}


def test_one_users_cached_key_never_serves_another_users_trigger(account):
    from nymeria.core.accounts import AccountsRepo

    account.started_with(order(2))
    AccountsRepo(account.repo.db_path).create_user("bob", "bob@example.com", "Bob")
    account.fake.calls.clear()

    with pytest.raises(Exception, match="No usable Binance demo credential is saved"):
        account.source.check(dict(CONFIG), {}, "bob")
    assert account.fake.calls == []


def test_a_check_with_no_owner_is_refused(account):
    account.started_with()  # alice's key is now cached
    account.fake.calls.clear()

    with pytest.raises(Exception, match="no user identity"):
        account.check(user="")
    assert account.fake.calls == []


# -- saving a trigger ---------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        {"account": "demo", "symbols": "BTCUSDT"},
        {"account": "LIVE", "symbols": "btcusdt, BTC/USDT", "events": "all"},
        {"account": "testnet", "symbols": ["BTCUSDT"], "events": "fills_and_cancels"},
    ],
)
def test_valid_order_trigger_settings_are_accepted(account, config):
    assert account.source.validate_config(config) == (True, "ok")


@pytest.mark.parametrize(
    "config, complaint",
    [
        ({"symbols": "BTCUSDT"}, "account must be one of live, demo, testnet, got nothing"),
        ({"account": "paper", "symbols": "BTCUSDT"}, "account must be one of"),
        ({"account": "demo"}, "symbols is required"),
        ({"account": "demo", "symbols": " , "}, "symbols is required"),
        ({"account": "demo", "symbols": 5}, "symbols is required"),
        ({"account": "demo", "symbols": "A,B,C,D,E,F".replace(",", "USDT,") + "USDT"}, "at most 5 symbols"),
        ({"account": "demo", "symbols": "BTCUSDT", "events": "everything"}, "events must be one of fills, fills_and_cancels, all"),
        ({"account": "demo", "symbols": "BTCUSDT", "symbol": "ETHUSDT"}, "Unknown setting: symbol"),
        ({"account": "demo", "symbols": "BTCUSDT,NOPEUSDT"}, "NOPEUSDT is not a spot symbol"),
    ],
)
def test_invalid_order_trigger_settings_are_refused_with_the_reason(account, config, complaint):
    ok, message = account.source.validate_config(config)

    assert ok is False
    assert complaint in message


def test_a_symbol_named_twice_is_watched_once(account):
    account.config["symbols"] = "BTCUSDT, btc/usdt"

    account.started_with(order(2))

    assert len(account.fake.sent("GET", OPEN)) == 1


# -- what a reader is told ----------------------------------------------------


def test_the_source_listing_states_the_polling_delay_and_whose_key_it_uses():
    from nymeria.tools.triggers import _trigger_sources_info

    section = _trigger_sources_info().split("## binance_orders", 1)[1].split("\n## ", 1)[0]

    assert "about every 30 seconds" in section
    assert "up to about 30 seconds after" in section
    assert "is triggered on Binance the moment its price is reached" in section
    assert "Requires: Binance API key authentication" in section
    assert "[one of: live, demo, testnet]" in section
    assert "[one of: fills, fills_and_cancels, all]" in section


def test_the_state_line_says_what_is_being_tracked(account):
    assert account.source.describe_state(account.config, {}) == "not checked yet"

    account.started_with(order(2), order(3))

    assert account.source.describe_state(account.config, account.state) == (
        "watching BTCUSDT on the demo account: 2 open orders tracked"
    )


def test_an_agent_prompt_action_needs_no_template_and_the_sample_matches_a_real_event(account):
    from nymeria.tools.triggers import _action_config_error

    assert _action_config_error("agent_prompt", {}, "binance_orders") is None
    resting = order(2)
    account.started_with(resting)
    filled(resting)
    event = account.check()[0]

    rendered = account.source.default_prompt_template.format(**event)

    assert rendered.startswith("[Binance order event] [DEMO] Order filled: order 2, ")
    assert "about every 30 seconds" in rendered
    assert set(account.source.get_sample_event(CONFIG)) == set(event) == set(account.source.template_variables)
