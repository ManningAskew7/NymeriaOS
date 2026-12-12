"""The Binance trigger sources as the trigger system runs them.

The source files' own tests call ``check()`` directly. These go through the
agent's trigger tools and ``TriggerManager.check_triggers``, where a trigger's
state is saved, its health is scored, and its owner's identity is supplied.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from _binance_fake import save_credential, setup  # type: ignore[import-not-found]

from nymeria.core.trigger_manager import TriggerManager
from nymeria.tools import triggers as trigger_tools
from nymeria.triggers.sources import binance_price_source as price_source

ALICE = {"configurable": {"user_id": "alice", "thread_id": "thread-1"}}
MINUTE = 60_000
T0 = 1_797_072_000_000
PRICE = {"symbol": "BTCUSDT", "condition": "crosses_above", "price": 50000}


def candle(minute: int, high: str, low: str, close: str) -> list:
    start = T0 + minute * MINUTE
    return [start, close, high, low, close, "1.0", start + MINUTE - 1]


class Rig:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.fake, self.repo = setup(tmp_path, monkeypatch)
        self.store_dir = tmp_path / "triggers"
        self.manager = TriggerManager(self.store_dir)
        monkeypatch.setattr(trigger_tools, "_get_trigger_manager", lambda: self.manager)
        self.now = T0
        monkeypatch.setattr(price_source, "_now_ms", lambda: self.now)

    def create(self, source_type: str, source_config: dict, **extra) -> str:
        return trigger_tools.trigger_config.invoke(
            {
                "action": "create",
                "name": "Watch",
                "source_type": source_type,
                "source_config": source_config,
                "action_type": "agent_prompt",
                "action_config": {},
                **extra,
            },
            config=ALICE,
        )

    def only_trigger(self):
        (trigger,) = self.manager.get_triggers("alice")
        return trigger

    def poll(self, minute: float = 0.0, *candles: list):
        self.now = T0 + int(minute * MINUTE)
        if candles:
            self.fake.candles = list(candles)
        return self.manager.check_triggers("alice")

    def detail(self) -> str:
        return trigger_tools.trigger_info.invoke(
            {"action": "detail", "trigger_id": self.only_trigger().id}, config=ALICE
        )


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


def test_creating_a_price_alert_tells_the_agent_about_the_polling_delay(rig):
    reply = rig.create("binance_price", PRICE)

    assert reply.startswith("[Success]: Created trigger 'Watch'")
    assert "Note: Checked about every 30 seconds, so an event is reported up to about 30 seconds after" in reply
    assert "is triggered on Binance the moment its price is reached" in reply
    assert "One-time by default: the alert fires once and is then finished (repeat=true keeps it firing" in reply


def test_creating_an_orders_trigger_carries_the_same_note(rig):
    save_credential(rig.repo)
    reply = rig.create("binance_orders", {"account": "demo", "symbols": "BTCUSDT"})

    assert reply.startswith("[Success]")
    assert "Note: Checked about every 30 seconds" in reply
    assert "One-time" not in reply


def test_creating_a_trigger_of_another_source_carries_no_note(rig):
    reply = rig.create("webhook", {"secret": "s3cret-value"}, action_config={"prompt_template": "Got {message}"})

    assert reply.startswith("[Success]")
    assert "Note:" not in reply


def test_a_mistyped_symbol_is_refused_when_the_trigger_is_created(rig):
    reply = rig.create("binance_price", {**PRICE, "symbol": "BTCUSD"})

    assert reply.startswith("[Error]: Invalid source config for 'binance_price': BTCUSD is not a spot symbol")
    assert rig.manager.get_triggers("alice") == []


def test_a_poll_fires_the_alert_and_saves_its_state_with_the_trigger(rig):
    rig.create("binance_price", PRICE)
    assert rig.poll(0.2, candle(0, "49950", "49880", "49900")) == []
    assert "Watching: armed: BTCUSDT last seen at 49900, waiting for 50000 or above" in rig.detail()

    fired = rig.poll(0.7, candle(0, "50020", "49880", "50010"))

    assert [(trigger.name, [event["summary"] for event in events]) for trigger, events in fired] == [
        ("Watch", ["BTCUSDT crossed above 50000: last price 50010."])
    ]
    saved = rig.only_trigger()
    assert saved.state["spent"] is True
    assert saved.fire_count == 1
    assert "Watching: finished: fired once at 2026-12-12 10:40 UTC" in rig.detail()
    # A fresh manager reads the same store: the finished alert stays finished.
    assert TriggerManager(rig.store_dir).check_triggers("alice") == []


def test_a_failed_poll_counts_against_the_source_and_keeps_the_state(rig):
    rig.create("binance_price", {**PRICE, "repeat": True})
    rig.poll(0.2, candle(0, "49950", "49880", "49900"))
    state_before = dict(rig.only_trigger().state)
    rig.fake.on("GET", "/api/v3/klines", (503, "Service Unavailable"))

    assert rig.poll(1.2) == []

    failed = rig.only_trigger()
    assert (failed.consecutive_errors, failed.last_error_kind) == (1, "source")
    assert "Binance HTTP 503" in (failed.last_error or "")
    assert failed.state == state_before

    rig.fake.routes.clear()
    fired = rig.poll(2.2, candle(1, "50030", "49800", "49850"), candle(2, "49900", "49820", "49860"))
    assert [event["high"] for _trigger, events in fired for event in events] == ["50030"]
    assert rig.only_trigger().consecutive_errors == 0


def test_an_order_trigger_polls_with_its_owners_key_and_reports_a_fill(rig):
    save_credential(rig.repo)
    resting = {
        "symbol": "BTCUSDT", "orderId": 2, "orderListId": -1, "clientOrderId": "nym-tp-0123456789abcdef0123",
        "price": "52000.00000000", "origQty": "0.01000000", "executedQty": "0.00000000",
        "cummulativeQuoteQty": "0.00000000", "status": "NEW", "type": "LIMIT", "side": "SELL",
        "stopPrice": "0.00000000", "time": T0, "updateTime": T0,
    }
    rig.fake.orders = [resting]
    rig.create("binance_orders", {"account": "demo", "symbols": "BTCUSDT"})
    assert rig.poll() == []
    assert "Watching: watching BTCUSDT on the demo account: 1 open order tracked" in rig.detail()

    resting.update(status="FILLED", executedQty="0.01000000", cummulativeQuoteQty="520.00000000")
    fired = rig.poll()

    assert [(event["event"], event["role"]) for _trigger, events in fired for event in events] == [
        ("filled", "take profit")
    ]
    assert rig.only_trigger().health_status == "healthy"


RESTING = {
    "symbol": "BTCUSDT", "orderId": 2, "orderListId": -1, "clientOrderId": "web_abc",
    "price": "45000.00000000", "origQty": "0.01000000", "executedQty": "0.00000000",
    "cummulativeQuoteQty": "0.00000000", "status": "NEW", "type": "LIMIT", "side": "BUY",
    "stopPrice": "0.00000000", "time": T0, "updateTime": T0,
}
ORDERS = {"account": "demo", "symbols": "BTCUSDT"}


def test_an_order_that_fills_between_creating_the_trigger_and_its_first_poll_is_reported(rig):
    # A limit order just under the market fills within a second (measured on
    # the demo exchange): the first poll must not take that as the baseline.
    save_credential(rig.repo)
    resting = dict(RESTING)
    rig.fake.orders = [resting]
    assert rig.create("binance_orders", ORDERS).startswith("[Success]")
    assert rig.only_trigger().state["trigger_id"] == rig.only_trigger().id

    resting.update(status="FILLED", executedQty="0.01000000", cummulativeQuoteQty="450.00000000")
    fired = rig.poll()

    assert [(event["event"], event["order_id"]) for _trigger, events in fired for event in events] == [
        ("filled", "2")
    ]


def test_creating_an_order_trigger_with_no_saved_key_is_refused_with_what_to_save(rig):
    reply = rig.create("binance_orders", ORDERS)

    assert reply.startswith("[Error]: No usable Binance demo credential is saved")
    assert 'provider "binance_demo"' in reply
    assert rig.manager.get_triggers("alice") == []


def test_an_order_trigger_whose_key_was_removed_later_shows_the_setup_hint_as_its_error(rig):
    record = save_credential(rig.repo)
    rig.create("binance_orders", ORDERS)
    rig.repo.delete_credential(record.id, actor_user_id="alice")
    from nymeria.triggers.sources import binance_orders_source

    binance_orders_source._CREDENTIALS.clear()  # as after the five minutes a read is reused

    assert rig.poll() == []

    trigger = rig.only_trigger()
    assert trigger.consecutive_errors == 1
    assert 'provider "binance_demo"' in (trigger.last_error or "")
    assert "Last error" in rig.detail()


def test_a_create_the_trigger_limit_refuses_asks_binance_nothing(rig):
    from nymeria.core.trigger_manager import TriggerAction

    save_credential(rig.repo)
    for number in range(50):
        assert rig.manager.add_trigger(
            "alice", f"Hook {number}", "webhook", {"secret": f"s3cret-value-{number}"},
            TriggerAction(type="notify", config={"message_template": "x"}),
        )
    rig.fake.calls.clear()

    reply = rig.create("binance_orders", ORDERS)

    assert reply.startswith("[Error]: Failed to create trigger (at trigger limit")
    assert rig.fake.sent("GET", "/api/v3/allOrders") == [] and rig.fake.sent("GET", "/api/v3/openOrders") == []


def test_a_source_whose_starting_state_breaks_still_gets_its_trigger_created(rig, monkeypatch):
    from nymeria.triggers.sources import binance_orders_source

    save_credential(rig.repo)

    def boom(self, config, user_id="", thread_id=None):
        raise RuntimeError("bug in a source")

    monkeypatch.setattr(binance_orders_source.BinanceOrdersSource, "initial_state", boom)

    assert rig.create("binance_orders", ORDERS).startswith("[Success]")
    assert rig.only_trigger().state == {"trigger_id": rig.only_trigger().id}
    assert rig.poll() == []
    assert rig.only_trigger().consecutive_errors == 0


# -- the REST door (both setup wizards save through it) ------------------------


def _rest(tmp_path, api_client_builder, monkeypatch):
    from types import SimpleNamespace

    from nymeria.core.accounts import AccountsRepo
    from nymeria.triggers import trigger_api

    settings = api_client_builder.settings(tmp_path)
    settings.nymeria_service_token = None
    monkeypatch.setattr(trigger_api, "get_settings", lambda: settings)
    agent = SimpleNamespace(
        accounts_repo=AccountsRepo(tmp_path / "accounts.db"),
        thread_metadata_manager=SimpleNamespace(
            upsert_thread=lambda *args, **kwargs: None, delete_thread=lambda *args, **kwargs: None
        ),
        sync_agent_tools=lambda: None,
    )
    client = api_client_builder.client(agent, settings)
    agent.accounts_repo.create_user("owner", "owner@example.com", "Owner")
    return client, api_client_builder.auth(agent.accounts_repo.issue_token("owner"))


def _body(source_config: dict) -> dict:
    return {
        "name": "BTC alert",
        "source_type": "binance_price",
        "source_config": source_config,
        "action_type": "notify",
        "action_config": {"message_template": "{summary}"},
    }


def test_saving_over_rest_refuses_a_mistyped_symbol_and_says_why(tmp_path, api_client_builder, monkeypatch):
    setup(tmp_path, monkeypatch)
    client, auth = _rest(tmp_path, api_client_builder, monkeypatch)

    refused = client.post("/triggers", json=_body({**PRICE, "symbol": "BTCUSD"}), headers=auth)
    accepted = client.post("/triggers", json=_body(PRICE), headers=auth)

    assert refused.status_code == 400, refused.text
    assert "BTCUSD is not a spot symbol" in refused.json()["detail"]
    assert accepted.status_code == 201, accepted.text
    trigger_id = accepted.json()["id"]

    changed = client.patch(
        f"/triggers/{trigger_id}", json={"source_config": {**PRICE, "condition": "sideways"}}, headers=auth
    )
    assert changed.status_code == 400, changed.text
    assert "condition must be one of" in changed.json()["detail"]


def test_rest_validation_asks_the_exchange_off_the_event_loop(tmp_path, api_client_builder, monkeypatch):
    # A slow exchange must stall one request, not every request the API serves.
    import asyncio

    setup(tmp_path, monkeypatch)
    client, auth = _rest(tmp_path, api_client_builder, monkeypatch)
    on_the_loop: list[bool] = []
    real = price_source.BinancePriceSource.validate_config

    def watched(self, config):
        try:
            asyncio.get_running_loop()
            on_the_loop.append(True)
        except RuntimeError:
            on_the_loop.append(False)
        return real(self, config)

    monkeypatch.setattr(price_source.BinancePriceSource, "validate_config", watched)

    created = client.post("/triggers", json=_body(PRICE), headers=auth)
    assert created.status_code == 201, created.text
    during_create = list(on_the_loop)
    on_the_loop.clear()
    patched = client.patch(
        f"/triggers/{created.json()['id']}", json={"source_config": {**PRICE, "price": 51000}}, headers=auth
    )

    assert patched.status_code == 200, patched.text
    assert during_create and not any(during_create)
    assert on_the_loop and not any(on_the_loop)


def _orders_body(**extra) -> dict:
    return {
        "name": "Fills",
        "source_type": "binance_orders",
        "source_config": ORDERS,
        "action_type": "notify",
        "action_config": {"message_template": "{summary}"},
        **extra,
    }


def test_saving_an_order_trigger_over_rest_with_no_key_is_refused_with_what_to_save(
    tmp_path, api_client_builder, monkeypatch
):
    fake, repo = setup(tmp_path, monkeypatch)
    client, auth = _rest(tmp_path, api_client_builder, monkeypatch)

    refused = client.post("/triggers", json=_orders_body(), headers=auth)

    assert refused.status_code == 400, refused.text
    assert 'provider "binance_demo"' in refused.json()["detail"]
    assert client.get("/triggers", headers=auth).json() in ([], {"triggers": []})


def test_an_order_trigger_saved_switched_off_reads_nothing_until_it_is_polled(
    tmp_path, api_client_builder, monkeypatch
):
    # Its starting point is the first poll after it is switched on, so
    # enabling it later does not replay everything since it was saved.
    fake, repo = setup(tmp_path, monkeypatch)
    client, auth = _rest(tmp_path, api_client_builder, monkeypatch)
    save_credential(repo, owner="owner")

    saved = client.post("/triggers", json=_orders_body(enabled=False), headers=auth)

    assert saved.status_code == 201, saved.text
    assert fake.sent("GET", "/api/v3/allOrders") == [] and fake.sent("GET", "/api/v3/openOrders") == []
