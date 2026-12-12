"""The ``binance_price`` trigger source: price alerts polled by the ticker.

Every test drives ``check()`` the way the ticker does (config, the saved state
dict, the owner) against the in-memory exchange, with the clock pinned, and
asserts on the events returned and the requests that arrived.

Edges not covered: a symbol with missing minutes in its candle history (spot
candles are continuous), and the websocket path (not built, backlog #689).
"""

from __future__ import annotations

import copy

import pytest

from _binance_fake import (  # type: ignore[import-not-found]
    DEMO_FUTURES_HOST,
    DEMO_HOST,
    LIVE_FUTURES_HOST,
    LIVE_HOST,
    install,
)

from nymeria.triggers.sources import binance_price_source as price_source
from nymeria.triggers.sources import get_source

MINUTE = 60_000
T0 = 1_797_072_000_000  # a whole minute
KLINES = "/api/v3/klines"


def candle(minute: int, high: str, low: str, close: str, open_: str | None = None) -> list:
    start = T0 + minute * MINUTE
    return [start, open_ or close, high, low, close, "1.0", start + MINUTE - 1]


class Market:
    """The fake exchange plus a clock the source reads."""

    def __init__(self, monkeypatch) -> None:
        self.fake = install(monkeypatch)
        self.now = T0
        monkeypatch.setattr(price_source, "_now_ms", lambda: self.now)
        self.source = get_source("binance_price")
        self.state: dict = {}

    def at(self, minute: float, *candles: list) -> list[dict]:
        """Set this server's clock, replace the candle history, and run one check."""
        self.now = T0 + int(minute * MINUTE)
        if candles:
            self.fake.candles = list(candles)
        return self.source.check(self.config, self.state, "alice")

    config: dict = {}


@pytest.fixture
def market(monkeypatch):
    return Market(monkeypatch)


ABOVE = {"symbol": "BTCUSDT", "condition": "crosses_above", "price": 50000, "repeat": True}
BELOW = {"symbol": "BTCUSDT", "condition": "crosses_below", "price": 50000, "repeat": True}


# -- crossing a level ---------------------------------------------------------


def test_a_price_moving_from_below_to_above_the_level_fires_one_event(market):
    market.config = ABOVE
    assert market.at(0.2, candle(0, "49950", "49880", "49900")) == []

    events = market.at(0.7, candle(0, "50020", "49880", "50010"))

    assert len(events) == 1
    event = events[0]
    assert event["symbol"] == "BTCUSDT"
    assert event["condition"] == "crosses_above"
    assert event["target"] == "50000"
    assert event["level"] == "50000"
    assert event["price"] == "50010"
    assert event["high"] == "50020"
    assert event["market"] == "spot"
    assert event["account"] == "live"
    assert event["summary"] == "BTCUSDT crossed above 50000: last price 50010."


def test_this_servers_clock_being_wrong_changes_nothing(market):
    # Candles carry the exchange's time; the server's clock is only a label.
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))

    events = market.at(-600, candle(0, "50020", "49880", "50010"))

    assert [event["price"] for event in events] == ["50010"]


def test_a_price_exactly_at_the_level_counts_as_reached(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))

    events = market.at(0.7, candle(0, "50000", "49880", "50000"))

    assert [event["price"] for event in events] == ["50000"]


def test_a_price_falling_exactly_to_the_level_counts_as_reached(market):
    market.config = BELOW
    market.at(0.2, candle(0, "50200", "50050", "50100"))

    events = market.at(0.7, candle(0, "50200", "50000", "50000"))

    assert [event["price"] for event in events] == ["50000"]


def test_a_spike_between_two_checks_fires_even_though_the_price_came_back(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))

    events = market.at(1.2, candle(0, "49950", "49880", "49900"), candle(1, "50030", "49800", "49850"))

    assert len(events) == 1
    assert events[0]["price"] == "49850"
    assert events[0]["high"] == "50030"
    assert events[0]["summary"] == (
        "BTCUSDT touched 50000 since the last check (high 50030) and is now at 49850."
    )


def test_the_same_spike_is_not_reported_twice(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))
    history = (candle(0, "49950", "49880", "49900"), candle(1, "50030", "49800", "49850"))
    assert len(market.at(1.2, *history)) == 1

    assert market.at(1.7, *history) == []


def test_a_second_higher_spike_in_the_same_minute_is_a_new_event(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))
    market.at(1.2, candle(0, "49950", "49880", "49900"), candle(1, "50030", "49800", "49850"))

    events = market.at(1.7, candle(0, "49950", "49880", "49900"), candle(1, "50080", "49800", "49870"))

    assert [event["high"] for event in events] == ["50080"]


def test_the_lowest_low_of_several_minutes_is_the_one_that_counts(market):
    market.config = BELOW
    market.at(0.2, candle(0, "50200", "50050", "50100"))

    # Two minutes pass between checks: the dip was in the first of them.
    events = market.at(
        2.2, candle(0, "50200", "50050", "50100"), candle(1, "50150", "49950", "50120"),
        candle(2, "50180", "50100", "50150"),
    )

    assert [(event["low"], event["price"]) for event in events] == [("49950", "50150")]


def test_a_rise_past_the_level_with_no_new_high_in_the_minute_still_fires(market):
    # Armed late in a minute whose high (before the alert existed) was already
    # past the level. The price then climbs back over it without a new high.
    market.config = ABOVE
    assert market.at(0.8, candle(0, "50040", "49880", "49900")) == []

    events = market.at(0.9, candle(0, "50040", "49880", "50010"))

    assert [event["summary"] for event in events] == ["BTCUSDT crossed above 50000: last price 50010."]


def test_a_spike_seen_before_the_alert_was_armed_is_not_reported(market):
    # The first check falls late in a minute whose high already touched the
    # level. That touch happened before the alert existed.
    market.config = ABOVE
    assert market.at(0.8, candle(0, "50040", "49880", "49900")) == []

    assert market.at(1.3, candle(0, "50040", "49880", "49900"), candle(1, "49950", "49890", "49920")) == []


def test_nothing_fires_again_while_the_price_stays_above(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))
    assert len(market.at(1.2, candle(0, "49950", "49880", "49900"), candle(1, "50100", "49900", "50080"))) == 1

    later = (candle(1, "50100", "49900", "50080"), candle(2, "50200", "50050", "50150"))
    assert market.at(2.2, *later) == []
    assert market.at(2.7, *later) == []


def test_with_repeat_a_new_crossing_after_falling_back_fires_again(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))
    market.at(1.2, candle(1, "50100", "49900", "50080"))
    assert market.at(2.2, candle(1, "50100", "49900", "50080"), candle(2, "50090", "49700", "49750")) == []

    events = market.at(3.2, candle(2, "50090", "49700", "49750"), candle(3, "50060", "49740", "50050"))

    assert [event["price"] for event in events] == ["50050"]


def test_a_dip_below_and_back_between_two_checks_is_a_new_crossing(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))
    market.at(1.2, candle(1, "50100", "49900", "50080"))

    # Above at both checks, but the minute in between went under the level.
    events = market.at(2.2, candle(1, "50100", "49900", "50080"), candle(2, "50120", "49940", "50110"))

    assert len(events) == 1
    assert events[0]["low"] == "49940"
    assert events[0]["summary"] == "BTCUSDT crossed above 50000: last price 50110."


def test_crossing_below_mirrors_crossing_above(market):
    market.config = BELOW
    assert market.at(0.2, candle(0, "50200", "50050", "50100")) == []

    events = market.at(0.7, candle(0, "50200", "49980", "49990"))

    assert len(events) == 1
    assert events[0]["condition"] == "crosses_below"
    assert events[0]["low"] == "49980"
    assert events[0]["summary"] == "BTCUSDT crossed below 50000: last price 49990."
    # Still below: silent. Back above, then a dip that recovers: one event.
    assert market.at(1.2, candle(0, "50200", "49980", "49990"), candle(1, "49995", "49900", "49950")) == []
    assert market.at(2.2, candle(1, "49995", "49900", "49950"), candle(2, "50300", "49940", "50250")) == []
    events = market.at(3.2, candle(2, "50300", "49940", "50250"), candle(3, "50260", "49970", "50200"))
    assert [event["summary"] for event in events] == [
        "BTCUSDT touched 50000 since the last check (low 49970) and is now at 50200."
    ]


# -- one-time alerts ----------------------------------------------------------


def test_by_default_an_alert_fires_once_and_then_stops_asking_the_exchange(market):
    market.config = {"symbol": "BTCUSDT", "condition": "crosses_above", "price": "50000"}
    market.at(0.2, candle(0, "49950", "49880", "49900"))
    events = market.at(1.2, candle(1, "50100", "49900", "50080"))
    assert len(events) == 1
    assert events[0]["note"].startswith("This was a one-time alert and is now finished.")
    assert "saving the same settings again does not re-arm it" in events[0]["note"]
    requests_so_far = len(market.fake.calls)

    # It falls back and crosses again: a repeating alert would fire here.
    assert market.at(2.2, candle(2, "50090", "49700", "49750")) == []
    assert market.at(3.2, candle(3, "50060", "49740", "50050")) == []

    assert len(market.fake.calls) == requests_so_far
    assert market.source.describe_state(market.config, market.state).startswith("finished: fired once")


def test_a_repeating_alert_carries_no_finished_note(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))

    events = market.at(1.2, candle(1, "50100", "49900", "50080"))

    assert events[0]["note"] == ""


def test_changing_the_settings_of_a_finished_alert_arms_it_again(market):
    market.config = {"symbol": "BTCUSDT", "condition": "crosses_above", "price": "50000"}
    market.at(0.2, candle(0, "49950", "49880", "49900"))
    assert len(market.at(1.2, candle(1, "50100", "49900", "50080"))) == 1

    market.config = {"symbol": "BTCUSDT", "condition": "crosses_above", "price": "51000"}
    assert market.source.describe_state(market.config, market.state) == "not checked yet"
    assert market.at(2.2, candle(2, "50200", "50000", "50150")) == []
    events = market.at(3.2, candle(2, "50200", "50000", "50150"), candle(3, "51050", "50100", "51020"))

    assert [event["target"] for event in events] == ["51000"]


def test_switching_repeat_on_arms_a_finished_alert_again(market):
    market.config = {"symbol": "BTCUSDT", "condition": "crosses_above", "price": "50000"}
    market.at(0.2, candle(0, "49950", "49880", "49900"))
    market.at(1.2, candle(1, "50100", "49900", "50080"))

    market.config = {**market.config, "repeat": True}
    market.at(2.2, candle(2, "50090", "49700", "49750"))  # the settings changed: a fresh start, below the level
    events = market.at(3.2, candle(2, "50090", "49700", "49750"), candle(3, "50060", "49740", "50050"))

    assert [event["price"] for event in events] == ["50050"]


def test_an_alert_created_with_the_price_already_past_its_level_fires_at_once_and_says_so(market):
    market.config = {"symbol": "BTCUSDT", "condition": "crosses_below", "price": "45000"}

    events = market.at(0.2, candle(0, "44950", "44880", "44900"))

    assert len(events) == 1
    assert events[0]["summary"] == (
        "BTCUSDT was already at or below 45000 when this alert started watching: last price 44900."
    )
    # Nothing has been watched yet, so there is no "since the last check" range.
    assert (events[0]["high"], events[0]["low"]) == ("44900", "44900")


def test_the_state_line_says_whether_a_watching_alert_is_armed(market):
    market.config = ABOVE
    assert market.source.describe_state(market.config, {}) == "not checked yet"
    market.at(0.2, candle(0, "49950", "49880", "49900"))

    assert market.source.describe_state(market.config, market.state) == (
        "armed: BTCUSDT last seen at 49900, waiting for 50000 or above"
    )

    market.at(1.2, candle(1, "50100", "49900", "50080"))
    assert market.source.describe_state(market.config, market.state) == (
        "BTCUSDT last seen at 50080, at or above 50000: fires again after the price has been back below it"
    )


# -- percentage moves ---------------------------------------------------------


def _hour_back(reference_open: str) -> list:
    return candle(-60, reference_open, reference_open, reference_open, open_=reference_open)


def test_a_rise_of_the_given_percent_within_the_window_fires_once_per_entry(market):
    market.config = {
        "symbol": "BTCUSDT", "condition": "rises_by_percent", "percent": 5, "window_minutes": 60, "repeat": True,
    }
    # 60 minutes ago the price was 40000, so the alert level is 42000.
    assert market.at(0.2, _hour_back("40000"), candle(0, "41000", "40900", "40950")) == []

    events = market.at(0.7, _hour_back("40000"), candle(0, "42100", "40900", "42080"))

    assert len(events) == 1
    event = events[0]
    assert event["condition"] == "rises_by_percent"
    assert event["target"] == "5"
    assert event["level"] == "42000"
    assert event["change_percent"] == "5.2"
    assert event["summary"] == (
        "BTCUSDT rose 5.2% in 60 minutes: from 40000 to 42080 (alert at 5%)."
    )
    assert market.at(1.2, candle(-59, "40000", "40000", "40000"), candle(0, "42100", "40900", "42080"),
                     candle(1, "42300", "42050", "42200")) == []


def test_a_percent_move_reached_only_by_a_spike_between_checks_fires(market):
    market.config = {
        "symbol": "BTCUSDT", "condition": "rises_by_percent", "percent": 5, "window_minutes": 60, "repeat": True,
    }
    market.at(0.2, _hour_back("40000"), candle(0, "41000", "40900", "40950"))

    events = market.at(1.2, candle(-59, "40000", "40000", "40000"), candle(0, "41000", "40900", "40950"),
                       candle(1, "42100", "40900", "41000"))

    assert len(events) == 1
    assert events[0]["summary"] == (
        "BTCUSDT was up 5.25% over 60 minutes at its high since the last check (42100, measured from "
        "40000) and is now at 41000 (alert at 5%)."
    )
    assert events[0]["change_percent"] == "2.5"
    # Still armed: the next real entry into the move fires again.
    again = market.at(2.2, candle(-58, "40000", "40000", "40000"), candle(1, "42100", "40900", "41000"),
                      candle(2, "42300", "41000", "42250"))
    assert [event["price"] for event in again] == ["42250"]


def test_a_percent_alert_created_inside_the_move_says_so_and_its_state_line_reads_right(market):
    market.config = {"symbol": "BTCUSDT", "condition": "falls_by_percent", "percent": 2, "window_minutes": 15,
                     "repeat": True}

    events = market.at(0.2, candle(-15, "50000", "50000", "50000"), candle(0, "48600", "48400", "48500"))

    assert [event["summary"] for event in events] == [
        "BTCUSDT was already down 3% over 15 minutes when this alert started watching: from 50000 to 48500 "
        "(alert at 2%)."
    ]
    assert market.source.describe_state(market.config, market.state) == (
        "BTCUSDT last seen at 48500, already past a fall of 2% within 15 minutes: fires again after the "
        "move has eased off"
    )
    market.at(1.2, candle(-14, "49000", "49000", "49000"), candle(0, "48600", "48400", "48500"),
              candle(1, "48900", "48500", "48800"))
    assert market.source.describe_state(market.config, market.state) == (
        "armed: BTCUSDT last seen at 48800, waiting for a fall of 2% within 15 minutes"
    )


@pytest.mark.parametrize(
    "change",
    [{"account": "demo"}, {"market": "futures"}, {"window_minutes": 30}, {"percent": 4}, {"symbol": "ETHUSDT"}],
)
def test_changing_any_setting_that_changes_what_is_watched_starts_the_alert_over(market, change):
    market.config = {
        "symbol": "BTCUSDT", "condition": "rises_by_percent", "percent": 5, "window_minutes": 60,
    }
    history = [candle(minute, "42100", "40900", "42080", open_="40000") for minute in range(-60, 1)]
    assert len(market.at(0.2, *history)) == 1  # already past: fired and finished
    assert market.at(0.7, *history) == []

    market.config = {**market.config, **change}

    assert market.source.describe_state(market.config, market.state) == "not checked yet"
    assert len(market.at(1.2, *history)) == 1


def test_the_trigger_managers_own_state_keys_are_left_alone(market):
    market.config = ABOVE
    market.state["trigger_id"] = "abc12345"

    market.at(0.2, candle(0, "49950", "49880", "49900"))
    market.at(0.7, candle(0, "50020", "49880", "50010"))

    assert market.state["trigger_id"] == "abc12345"


def test_the_reference_is_the_price_one_window_ago_not_an_older_or_newer_one(market):
    market.config = {
        "symbol": "BTCUSDT", "condition": "falls_by_percent", "percent": "10", "window_minutes": 30, "repeat": True,
    }
    history = (
        candle(-60, "60000", "60000", "60000"),  # an hour ago: outside the window
        candle(-30, "50900", "49900", "50500", open_="50000"),  # the window's start: it opened at 50000
        candle(0, "46000", "45500", "45800"),
    )
    assert market.at(0.2, *history) == []  # down 8.4% over 30 minutes

    events = market.at(0.7, *history[:2], candle(0, "46000", "44900", "44950"))

    assert [event["change_percent"] for event in events] == ["-10.1"]
    assert events[0]["summary"] == "BTCUSDT fell 10.1% in 30 minutes: from 50000 to 44950 (alert at 10%)."
    reference_reads = [call for call in market.fake.sent("GET", KLINES) if "startTime" in call.params]
    assert len(reference_reads) == 2
    assert {call.params["startTime"] for call in reference_reads} == {str(T0 - 30 * MINUTE)}


# -- failures and gaps --------------------------------------------------------


def test_a_failed_check_changes_nothing_and_the_next_one_still_reports_the_crossing(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))
    before = copy.deepcopy(market.state)
    market.fake.on("GET", KLINES, (429, {"code": -1003, "msg": "Too many requests."}, {"Retry-After": "1"}))

    with pytest.raises(Exception, match="Rate limit hit"):
        market.at(1.2, candle(1, "50030", "49800", "49850"))
    assert market.state == before

    market.fake.routes.clear()
    price_source_client_cooldowns_cleared(market)
    events = market.at(2.2, candle(1, "50030", "49800", "49850"), candle(2, "49900", "49820", "49860"))
    assert [event["high"] for event in events] == ["50030"]


def price_source_client_cooldowns_cleared(_market) -> None:
    from nymeria.tools import binance_client

    binance_client._COOLDOWNS.clear()


def _quiet_half_hour(spike_minute: int) -> list[list]:
    history = [candle(minute, "49960", "49900", "49940") for minute in range(0, 31)]
    history[spike_minute] = candle(spike_minute, "50500", "49900", "49950")
    return history


def test_after_a_long_silence_an_old_spike_is_not_reported(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))

    # Half an hour later (the trigger was off). A spike 12 minutes ago: one
    # minute older than the candles a check reads.
    history = _quiet_half_hour(spike_minute=18)
    assert market.at(30.2, *history) == []

    assert market.state["minute"] == T0 + 30 * MINUTE
    # Back in step: the next minute is watched as usual.
    assert len(market.at(31.2, *history, candle(31, "50010", "49930", "50005"))) == 1


def test_after_a_long_silence_a_spike_within_the_candles_read_is_reported(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))

    events = market.at(30.2, *_quiet_half_hour(spike_minute=19))

    assert [event["high"] for event in events] == ["50500"]
    assert len(market.fake.calls) == 2 and market.fake.calls[-1].params["limit"] == "12"


def test_after_a_long_silence_a_crossing_that_still_holds_is_reported(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))

    history = [candle(minute, "50460", "50400", "50440") for minute in range(1, 31)]
    events = market.at(30.2, candle(0, "49950", "49880", "49900"), *history)

    assert [event["summary"] for event in events] == ["BTCUSDT crossed above 50000: last price 50440."]


def test_a_short_silence_still_catches_the_spike(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))

    history = [candle(minute, "49960", "49900", "49940") for minute in range(0, 11)]
    history[4] = candle(4, "50500", "49900", "49950")
    events = market.at(10.2, *history)

    assert [event["high"] for event in events] == ["50500"]


def test_an_exchange_answer_with_no_candles_is_a_failure_not_a_silent_pass(market):
    market.config = ABOVE
    market.fake.candles = []

    with pytest.raises(Exception, match="no price"):
        market.source.check(market.config, market.state, "alice")
    assert market.state == {}


# -- which exchange -----------------------------------------------------------


@pytest.mark.parametrize(
    "extra, host, path",
    [
        ({}, LIVE_HOST, "/api/v3/klines"),
        ({"account": "demo"}, DEMO_HOST, "/api/v3/klines"),
        ({"market": "futures"}, LIVE_FUTURES_HOST, "/fapi/v1/klines"),
        ({"market": "futures", "account": "demo"}, DEMO_FUTURES_HOST, "/fapi/v1/klines"),
    ],
)
def test_prices_are_read_from_the_exchange_the_settings_name(market, extra, host, path):
    market.config = {**ABOVE, **extra}

    market.at(0.2, candle(0, "49950", "49880", "49900"))

    assert {(call.host, call.path) for call in market.fake.calls} == {(host, path)}
    assert all(call.params["symbol"] == "BTCUSDT" and call.params["interval"] == "1m" for call in market.fake.calls)
    assert all("signature" not in call.params and "x-mbx-apikey" not in call.headers for call in market.fake.calls)


def test_the_event_names_the_market_and_account_it_read(market):
    market.config = {**ABOVE, "market": "futures", "account": "demo", "symbol": "btc/usdt"}
    market.at(0.2, candle(0, "49950", "49880", "49900"))

    events = market.at(0.7, candle(0, "50020", "49880", "50010"))

    assert (events[0]["symbol"], events[0]["market"], events[0]["account"]) == ("BTCUSDT", "futures", "demo")


# -- saving an alert ----------------------------------------------------------


@pytest.fixture
def source(monkeypatch):
    install(monkeypatch)
    return get_source("binance_price")


def test_the_setup_wizards_payload_for_a_percent_alert_is_accepted(source):
    # Both wizards prefill the example's price, and a number box that was
    # cleared sends 0. Neither may stop a percent alert from being saved.
    prefilled = {"symbol": "BTCUSDT", "condition": "rises_by_percent", "price": 45000, "percent": 5}
    cleared = {**prefilled, "price": 0}
    crossing_with_a_cleared_percent = {
        "symbol": "BTCUSDT", "condition": "crosses_above", "price": 45000, "percent": 0, "window_minutes": 0,
    }

    for config in (prefilled, cleared, crossing_with_a_cleared_percent):
        assert source.validate_config(config) == (True, "ok"), config


def test_a_stray_price_on_a_percent_alert_is_not_taken_for_its_target(market):
    # The wizards prefill the example's price (45000) on every alert.
    market.config = {
        "symbol": "BTCUSDT", "condition": "rises_by_percent", "percent": 5, "price": 45000, "window_minutes": 60,
    }

    events = market.at(0.2, candle(-60, "40000", "40000", "40000"), candle(0, "42100", "40900", "42080"))

    assert [(event["target"], event["level"], event["change_percent"]) for event in events] == [("5", "42000", "5.2")]


def test_the_other_conditions_field_does_not_change_what_the_alert_watches(market):
    market.config = {**ABOVE, "percent": 0, "window_minutes": 0}
    market.at(0.2, candle(0, "49950", "49880", "49900"))

    events = market.at(0.7, candle(0, "50020", "49880", "50010"))

    assert [(event["condition"], event["target"]) for event in events] == [("crosses_above", "50000")]


@pytest.mark.parametrize(
    "config",
    [
        {"symbol": "BTCUSDT", "condition": "crosses_above", "price": 50000},
        {"symbol": "BTCUSDT", "condition": "crosses_below", "price": "50000.5", "repeat": True},
        {"symbol": "btcusdt", "condition": "rises_by_percent", "percent": 2.5},
        {"symbol": "BTCUSDT", "condition": "falls_by_percent", "percent": "3", "window_minutes": 1440},
        {"symbol": "BTCUSDT", "condition": "crosses_above", "price": 50000, "account": "demo"},
    ],
)
def test_valid_alert_settings_are_accepted(source, config):
    assert source.validate_config(config) == (True, "ok")


@pytest.mark.parametrize(
    "config, complaint",
    [
        ({"condition": "crosses_above", "price": 1}, "symbol is required"),
        ({"symbol": "BTCUSDT", "price": 1}, "condition must be one of crosses_above, crosses_below"),
        ({"symbol": "BTCUSDT", "condition": "above", "price": 1}, "condition must be one of"),
        ({"symbol": "BTCUSDT", "condition": "crosses_above"}, "price is required"),
        ({"symbol": "BTCUSDT", "condition": "crosses_above", "price": 0}, "price must be greater than zero"),
        ({"symbol": "BTCUSDT", "condition": "crosses_above", "price": "50,000"}, "price must use a dot"),
        ({"symbol": "BTCUSDT", "condition": "rises_by_percent"}, "percent is required"),
        ({"symbol": "BTCUSDT", "condition": "falls_by_percent", "percent": 100}, "percent must be below 100"),
        ({"symbol": "BTCUSDT", "condition": "rises_by_percent", "percent": 5, "window_minutes": 0}, "window_minutes"),
        ({"symbol": "BTCUSDT", "condition": "rises_by_percent", "percent": 5, "window_minutes": 1441}, "window_minutes"),
        ({"symbol": "BTCUSDT", "condition": "rises_by_percent", "percent": 5, "window_minutes": "60"}, "window_minutes"),
        ({"symbol": "BTCUSDT", "condition": "rises_by_percent", "percent": 5, "window_minutes": True}, "window_minutes"),
        ({"symbol": "BTCUSDT", "condition": "crosses_above", "price": 1, "repeat": "yes"}, "repeat must be true or false"),
        ({"symbol": "BTCUSDT", "condition": "crosses_above", "price": 1, "market": "margin"}, "market must be one of"),
        ({"symbol": "BTCUSDT", "condition": "crosses_above", "price": 1, "account": "paper"}, "account must be one of"),
        ({"symbol": "BTCUSDT", "condition": "crosses_above", "price": 1, "market": "futures", "account": "testnet"},
         "testnet account has no futures market"),
        ({"symbol": "BTCUSDT", "condition": "crosses_above", "price": 1, "level": 2}, "Unknown setting: level"),
        ({"symbol": "NOPEUSDT", "condition": "crosses_above", "price": 1}, "NOPEUSDT is not a spot symbol"),
        ({"symbol": "NOPEUSDT", "condition": "crosses_above", "price": 1}, "binance_symbol_info(search=...) finds them"),
    ],
)
def test_invalid_alert_settings_are_refused_with_the_reason(source, config, complaint):
    ok, message = source.validate_config(config)

    assert ok is False
    assert complaint in message


def test_a_futures_alert_is_checked_against_the_futures_symbol_list(monkeypatch):
    fake = install(monkeypatch)
    fake.symbols = []  # nothing on spot
    fake.on(
        "GET", "/fapi/v1/exchangeInfo",
        {"symbols": [{"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING",
                      "contractType": "PERPETUAL", "filters": []}]},
    )
    source = get_source("binance_price")
    alert = {"condition": "crosses_above", "price": 50000, "market": "futures"}

    assert source.validate_config({**alert, "symbol": "BTCUSDT"}) == (True, "ok")
    ok, message = source.validate_config({**alert, "symbol": "NOPEUSDT"})
    assert ok is False
    assert "NOPEUSDT is not a futures symbol on the Binance live exchange" in message


def test_an_exchange_outage_does_not_block_saving_an_alert(monkeypatch):
    fake = install(monkeypatch)
    fake.on("GET", "/api/v3/exchangeInfo", (503, "Service Unavailable"))

    ok, _ = get_source("binance_price").validate_config(
        {"symbol": "BTCUSDT", "condition": "crosses_above", "price": 50000}
    )

    assert ok is True


def test_a_check_with_settings_that_no_longer_validate_fails_instead_of_guessing(market):
    market.config = {"symbol": "BTCUSDT", "condition": "crosses_above"}

    with pytest.raises(ValueError, match="price is required"):
        market.at(0.2, candle(0, "49950", "49880", "49900"))


# -- what an agent setting one up is told -------------------------------------


def test_the_source_listing_states_the_polling_delay_and_that_orders_are_not_delayed():
    from nymeria.tools.triggers import _trigger_sources_info

    listing = _trigger_sources_info()
    section = listing.split("## binance_price", 1)[1].split("\n## ", 1)[0]

    assert "about every 30 seconds" in section
    assert "up to about 30 seconds after" in section
    assert "is triggered on Binance the moment its price is reached" in section
    assert "[one of: crosses_above, crosses_below, rises_by_percent, falls_by_percent]" in section


def test_an_agent_prompt_action_needs_no_template(market):
    from nymeria.tools.triggers import _action_config_error

    assert _action_config_error("agent_prompt", {}, "binance_price") is None
    template = market.source.default_prompt_template
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))
    event = market.at(0.7, candle(0, "50020", "49880", "50010"))[0]

    rendered = template.format(**event)

    assert rendered.startswith("[Binance price alert] BTCUSDT crossed above 50000: last price 50010.")
    assert "about every 30 seconds" in rendered
    assert "is triggered there the moment its price is reached and does not wait for this message" in rendered


def test_the_sample_event_has_exactly_the_fields_a_real_event_has(market):
    market.config = ABOVE
    market.at(0.2, candle(0, "49950", "49880", "49900"))
    real = market.at(0.7, candle(0, "50020", "49880", "50010"))[0]

    sample = market.source.get_sample_event(ABOVE)

    assert set(sample) == set(real) == set(market.source.template_variables)
