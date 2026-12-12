"""Binance market-data tools: what each returns and what each asks Binance for.

Edges not covered: the exact rendering of every numeric width (asserted on the
figures that matter, not whole blobs).
"""

from __future__ import annotations

import pytest

from _binance_fake import DEMO_FUTURES_HOST, DEMO_HOST, LIVE_HOST, setup, symbol_entry  # type: ignore[import-not-found]

from nymeria.tools import binance_market as market


@pytest.fixture
def fake(tmp_path, monkeypatch):
    exchange, _ = setup(tmp_path, monkeypatch)
    return exchange


def _stats(symbol: str, last: str = "50000.00", change: str = "1.234") -> dict:
    return {
        "symbol": symbol,
        "lastPrice": last,
        "priceChangePercent": change,
        "highPrice": "51000.00",
        "lowPrice": "49000.00",
        "bidPrice": "49999.99",
        "askPrice": "50000.01",
        "volume": "12345.6",
        "quoteVolume": "617280000",
    }


def test_ticker_needs_no_credential_and_reads_the_named_exchange(fake):
    fake.on("GET", "/api/v3/ticker/24hr", _stats("BTCUSDT"))

    result = market.binance_ticker.invoke({"symbols": "btc/usdt", "account": "demo"})

    assert result.startswith("Binance spot, demo prices:")
    assert "BTCUSDT: last 50000, 24h +1.23% (high 51000, low 49000), bid 49999.99 / ask 50000.01" in result
    assert "24h volume 12.35K (617.28M quote)" in result
    assert [call.host for call in fake.calls] == [DEMO_HOST]
    assert "x-mbx-apikey" not in fake.calls[0].headers


def test_ticker_defaults_to_the_live_exchange(fake):
    fake.on("GET", "/api/v3/ticker/24hr", _stats("BTCUSDT"))

    market.binance_ticker.invoke({"symbols": "BTCUSDT"})

    assert [call.host for call in fake.calls] == [LIVE_HOST]


def test_ticker_asks_for_several_symbols_in_one_request(fake):
    fake.on("GET", "/api/v3/ticker/24hr", [_stats("BTCUSDT"), _stats("ETHUSDT", last="2500.50", change="-0.5")])

    result = market.binance_ticker.invoke({"symbols": "BTCUSDT, ETHUSDT, BTCUSDT"})

    calls = fake.sent("GET", "/api/v3/ticker/24hr")
    assert len(calls) == 1
    assert calls[0].params == {"symbols": '["BTCUSDT","ETHUSDT"]'}
    assert "ETHUSDT: last 2500.5, 24h -0.50%" in result


def test_one_unknown_symbol_is_reported_on_its_line_not_as_a_failure(fake):
    def answer(call):
        if "symbols" in call.params or call.params.get("symbol") == "NOPEUSDT":
            return 400, {"code": -1121, "msg": "Invalid symbol."}
        return _stats(call.params["symbol"])

    fake.on("GET", "/api/v3/ticker/24hr", answer)

    result = market.binance_ticker.invoke({"symbols": "BTCUSDT,NOPEUSDT"})

    assert "BTCUSDT: last 50000" in result
    assert "NOPEUSDT: no such spot symbol on this exchange" in result
    assert not result.startswith("[Error]")


def test_a_single_unknown_symbol_is_an_error(fake):
    fake.on("GET", "/api/v3/ticker/24hr", (400, {"code": -1121, "msg": "Invalid symbol."}))

    result = market.binance_ticker.invoke({"symbols": "NOPEUSDT"})

    assert result.startswith("[Error]:")
    assert "binance_symbol_info(search=...)" in result


@pytest.mark.parametrize("symbols", ["", " , ", ",".join(f"A{i}USDT" for i in range(21))])
def test_ticker_refuses_no_symbols_and_too_many_without_a_request(fake, symbols):
    result = market.binance_ticker.invoke({"symbols": symbols})

    assert result.startswith("[Error]:")
    assert fake.calls == []


def test_futures_ticker_adds_mark_price_and_funding(fake):
    fake.on("GET", "/fapi/v1/ticker/24hr", {k: v for k, v in _stats("BTCUSDT").items() if k not in ("bidPrice", "askPrice")})
    fake.on("GET", "/fapi/v1/ticker/bookTicker", {"symbol": "BTCUSDT", "bidPrice": "49990.1", "askPrice": "49990.2"})
    fake.on(
        "GET",
        "/fapi/v1/premiumIndex",
        {"symbol": "BTCUSDT", "markPrice": "49995.50", "lastFundingRate": "0.00010000", "nextFundingTime": 1765526400000},
    )

    result = market.binance_ticker.invoke({"symbols": "BTCUSDT", "market": "futures", "account": "demo"})

    assert result.startswith("Binance futures, demo prices:")
    assert "bid 49990.1 / ask 49990.2" in result
    assert "mark 49995.5, funding +0.0100% (next 2025-12-12 08:00 UTC)" in result
    assert {call.host for call in fake.calls} == {DEMO_FUTURES_HOST}


def _futures_market(fake, listed: dict[str, tuple[str, str, str]]) -> None:
    """Futures routes that answer per symbol when asked for one, else with the whole list.

    ``listed`` maps each symbol the exchange knows to (last, bid, mark), so a
    line that pairs one symbol's stats with another's book or mark shows up.
    """

    def stats(name: str) -> dict:
        row = _stats(name, last=listed[name][0])
        del row["bidPrice"], row["askPrice"]  # the futures 24hr ticker carries no quotes
        return row

    def book(name: str) -> dict:
        bid = listed[name][1]
        return {"symbol": name, "bidPrice": bid, "askPrice": bid + "5"}

    def premium(name: str) -> dict:
        return {"symbol": name, "markPrice": listed[name][2], "lastFundingRate": "0.00010000", "nextFundingTime": 1765526400000}

    def route(row_for):
        def answer(call):
            name = call.params.get("symbol")
            if name is None:
                return [row_for(known) for known in listed]
            if name not in listed:
                return 400, {"code": -1121, "msg": "Invalid symbol."}
            return row_for(name)

        return answer

    fake.on("GET", "/fapi/v1/ticker/24hr", route(stats))
    fake.on("GET", "/fapi/v1/ticker/bookTicker", route(book))
    fake.on("GET", "/fapi/v1/premiumIndex", route(premium))


_FUTURES_PATHS = ("/fapi/v1/ticker/24hr", "/fapi/v1/premiumIndex", "/fapi/v1/ticker/bookTicker")


def test_futures_ticker_for_one_symbol_asks_for_that_symbol_only(fake):
    _futures_market(fake, {"BTCUSDT": ("50000.00", "49990.1", "49995.50"), "ETHUSDT": ("2500.00", "2499.9", "2500.10")})

    result = market.binance_ticker.invoke({"symbols": "BTCUSDT", "market": "futures"})

    for path in _FUTURES_PATHS:
        assert [call.params for call in fake.sent("GET", path)] == [{"symbol": "BTCUSDT"}], path
    assert result.splitlines() == [
        "Binance futures, live prices:",
        "BTCUSDT: last 50000, 24h +1.23% (high 51000, low 49000), bid 49990.1 / ask 49990.15, "
        "24h volume 12.35K (617.28M quote), mark 49995.5, funding +0.0100% (next 2025-12-12 08:00 UTC)",
    ]


def test_futures_ticker_for_many_symbols_reads_each_whole_list_once(fake):
    """Past a few symbols one whole-list request per endpoint beats one request per symbol.

    The list carries symbols nobody asked for (DOGEUSDT) and lacks one that was
    asked for (NOPEUSDT): the first must not be shown, the second is reported.
    """
    _futures_market(
        fake,
        {
            "BTCUSDT": ("50000.00", "49990.1", "49995.50"),
            "ETHUSDT": ("2500.00", "2499.9", "2500.10"),
            "SOLUSDT": ("150.00", "149.9", "150.02"),
            "XRPUSDT": ("2.00", "1.9", "2.01"),
            "DOGEUSDT": ("0.40", "0.3", "0.41"),
        },
    )

    result = market.binance_ticker.invoke(
        {"symbols": "BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,NOPEUSDT", "market": "futures"}
    )

    for path in _FUTURES_PATHS:
        assert [call.params for call in fake.sent("GET", path)] == [{}], path
    lines = result.splitlines()
    assert lines[0] == "Binance futures, live prices:"
    assert [line.split(":")[0] for line in lines[1:]] == ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NOPEUSDT"]
    assert lines[2].startswith("ETHUSDT: last 2500, 24h +1.23% (high 51000, low 49000), bid 2499.9 / ask 2499.95, ")
    assert lines[2].endswith(", mark 2500.1, funding +0.0100% (next 2025-12-12 08:00 UTC)")
    assert lines[4].startswith("XRPUSDT: last 2, ") and ", bid 1.9 / ask 1.95, " in lines[4] and ", mark 2.01, " in lines[4]
    assert lines[5] == "NOPEUSDT: no such futures symbol on this exchange"
    assert "DOGEUSDT" not in result


def test_ticker_accepts_exactly_the_symbol_cap_in_one_request(fake):
    names = [f"S{i:02d}USDT" for i in range(market._MAX_TICKER_SYMBOLS)]
    fake.on("GET", "/api/v3/ticker/24hr", [_stats(name) for name in names])

    result = market.binance_ticker.invoke({"symbols": ",".join(names)})

    calls = fake.sent("GET", "/api/v3/ticker/24hr")
    assert [call.params for call in calls] == [{"symbols": "[" + ",".join(f'"{name}"' for name in names) + "]"}]
    assert [line.split(":")[0] for line in result.splitlines()[1:]] == names
    assert not result.startswith("[Error]")


def test_ticker_refuses_one_symbol_over_the_cap_naming_the_limit(fake):
    over = market._MAX_TICKER_SYMBOLS + 1
    names = ",".join(f"S{i:02d}USDT" for i in range(over))

    result = market.binance_ticker.invoke({"symbols": names, "account": "demo"})

    assert result == f"[Error]: [DEMO] At most {market._MAX_TICKER_SYMBOLS} symbols per call, got {over}."
    assert fake.calls == []


def test_futures_on_the_testnet_account_is_refused(fake):
    result = market.binance_ticker.invoke({"symbols": "BTCUSDT", "market": "futures", "account": "testnet"})

    assert result.startswith("[Error]: [TESTNET]")
    assert 'account="demo"' in result
    assert fake.calls == []


def _candle(open_ms: int, close_ms: int) -> list:
    return [open_ms, "100.0", "110.50", "95.25", "105.0", "12.5000", close_ms, "0", 0, "0", "0", "0"]


def test_klines_are_csv_rows_oldest_first_with_a_forming_note(fake):
    fake.on(
        "GET",
        "/api/v3/klines",
        [_candle(1765497600000, 1765501199999), _candle(1765501200000, 4102444800000)],
    )

    result = market.binance_klines.invoke({"symbol": "BTCUSDT", "interval": "1h", "limit": 2})

    lines = result.splitlines()
    assert lines[0] == "BTCUSDT 1h candles (spot, live), 2 rows, times UTC. The last row is still forming."
    assert lines[1] == "open_time,open,high,low,close,volume"
    assert lines[2] == "2025-12-12 00:00,100,110.5,95.25,105,12.5"
    assert lines[3].startswith("2025-12-12 01:00,")


def test_closed_candles_carry_no_forming_note(fake):
    fake.on("GET", "/api/v3/klines", [_candle(1765497600000, 1765501199999)])

    assert "still forming" not in market.binance_klines.invoke({"symbol": "BTCUSDT"})


def test_klines_clamps_the_limit_and_converts_end_time_to_utc_milliseconds(fake):
    fake.on("GET", "/api/v3/klines", [])

    result = market.binance_klines.invoke(
        {"symbol": "BTCUSDT", "interval": "1d", "limit": 99999, "end_time": "2025-12-12T00:00"}
    )

    params = fake.sent("GET", "/api/v3/klines")[0].params
    assert params == {"symbol": "BTCUSDT", "interval": "1d", "limit": "500", "endTime": "1765497600000"}
    assert result == "No 1d candles for BTCUSDT (spot, live) in that range."


@pytest.mark.parametrize("limit, sent", [(0, "1"), (-5, "1"), (1, "1"), (500, "500"), (501, "500")])
def test_klines_limit_is_clamped_at_both_ends(fake, limit, sent):
    """A zero or negative count still asks for one candle; Binance would reject the raw value."""
    fake.on("GET", "/api/v3/klines", [])

    market.binance_klines.invoke({"symbol": "BTCUSDT", "limit": limit})

    assert [call.params["limit"] for call in fake.sent("GET", "/api/v3/klines")] == [sent]


@pytest.mark.parametrize("stamp", ["2025-12-12T00:00", "2025-12-12T11:00+11:00"])
def test_klines_end_time_is_read_as_utc_whatever_the_servers_own_timezone(fake, stamp):
    """A bare time means UTC. On a server set to another zone it must not shift."""
    import os
    import time

    before = os.environ.get("TZ")
    os.environ["TZ"] = "Australia/Sydney"
    time.tzset()
    try:
        fake.on("GET", "/api/v3/klines", [])
        market.binance_klines.invoke({"symbol": "BTCUSDT", "interval": "1d", "end_time": stamp})
    finally:
        if before is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = before
        time.tzset()

    assert fake.sent("GET", "/api/v3/klines")[0].params["endTime"] == "1765497600000"


@pytest.mark.parametrize("args", [{"end_time": "yesterday"}, {"symbol": "  "}])
def test_klines_refuses_bad_arguments_without_a_request(fake, args):
    result = market.binance_klines.invoke({"symbol": "BTCUSDT", **args})

    assert result.startswith("[Error]:")
    assert fake.calls == []


def test_klines_interval_is_a_closed_set_the_schema_lists(fake):
    """The candle sizes are in the schema, so a model sees them and a wrong one never reaches Binance."""
    from pydantic import ValidationError

    allowed = market.binance_klines.args["interval"]["enum"]
    assert {"1m", "1h", "1d", "1w", "1M"} <= set(allowed) and "7h" not in allowed

    with pytest.raises(ValidationError):
        market.binance_klines.invoke({"symbol": "BTCUSDT", "interval": "7h"})
    assert fake.calls == []


def test_order_book_shows_spread_and_cumulative_depth(fake):
    fake.on(
        "GET",
        "/api/v3/depth",
        {
            "bids": [["99.90", "1.5"], ["99.80", "2.0"], ["99.70", "4.0"]],
            "asks": [["100.10", "0.5"], ["100.20", "1.0"], ["100.30", "3.0"]],
        },
    )

    result = market.binance_order_book.invoke({"symbol": "BTCUSDT", "depth": 2})

    assert "best bid 99.9, best ask 100.1, spread 0.2 (0.2%)" in result
    assert "asks (price,quantity,cumulative):\n100.1,0.5,0.5\n100.2,1,1.5\nbids" in result
    assert result.endswith("bids (price,quantity,cumulative):\n99.9,1.5,1.5\n99.8,2,3.5")
    assert fake.sent("GET", "/api/v3/depth")[0].params["limit"] == "2"


def test_a_tight_spread_is_not_printed_as_zero(fake):
    """BTCUSDT's real book: one cent on forty-seven thousand dollars."""
    fake.on("GET", "/api/v3/depth", {"bids": [["47283.45", "1"]], "asks": [["47283.46", "1"]]})

    result = market.binance_order_book.invoke({"symbol": "BTCUSDT", "depth": 1})

    assert "spread 0.01 (0.000021%)" in result


def test_futures_order_book_requests_the_next_allowed_size_but_shows_what_was_asked(fake):
    levels = [[str(100 + i), "1"] for i in range(10)]
    fake.on("GET", "/fapi/v1/depth", {"bids": [[str(99 - i), "1"] for i in range(10)], "asks": levels})

    result = market.binance_order_book.invoke({"symbol": "BTCUSDT", "depth": 7, "market": "futures"})

    assert fake.sent("GET", "/fapi/v1/depth")[0].params["limit"] == "10"
    asks = result.split("asks (price,quantity,cumulative):\n")[1].split("\nbids")[0].splitlines()
    assert len(asks) == 7
    assert asks[-1] == "106,1,7"


def test_an_empty_book_side_is_reported_not_crashed_on(fake):
    fake.on("GET", "/api/v3/depth", {"bids": [], "asks": [["100", "1"]]})

    result = market.binance_order_book.invoke({"symbol": "BTCUSDT"})

    assert "empty on one side: 0 bids, 1 asks" in result


def test_symbol_info_states_the_rules_an_order_must_meet(fake):
    result = market.binance_symbol_info.invoke({"symbol": "BTCUSDT", "account": "demo"})

    assert "BTCUSDT (spot, demo): BTC priced in USDT, status TRADING" in result
    assert "price step (tick size) 0.01, allowed range 0.01 to 1000000" in result
    assert "quantity step 0.00001, min 0.00001, max 9000 BTC (market orders max 100)" in result
    assert "minimum order value 5 USDT" in result
    assert "STOP_LOSS_LIMIT" in result
    assert "OCO yes, entry with attached exits yes; trailing stop distance 0.1% to 20%" in result


def test_symbol_search_ranks_the_base_asset_first_and_hides_untradable_pairs(fake):
    fake.symbols = [
        symbol_entry("BTCSOL", "BTC", "SOL"),
        symbol_entry("RESOLVUSDT", "RESOLV", "USDT"),
        symbol_entry("SOLUSDT", "SOL", "USDT"),
        symbol_entry("SOLBTC", "SOL", "BTC"),
        symbol_entry("SOLEUR", "SOL", "EUR", status="BREAK"),
        symbol_entry("ETHUSDT", "ETH", "USDT"),
    ]

    result = market.binance_symbol_info.invoke({"search": "sol"})

    assert result.splitlines()[0] == '4 tradable spot, live symbols match "SOL":'
    assert result.splitlines()[1] == "SOLBTC, SOLUSDT, BTCSOL, RESOLVUSDT"


def test_symbol_search_with_no_match_is_an_error(fake):
    result = market.binance_symbol_info.invoke({"search": "ZZZ"})

    assert result.startswith("[Error]:")
    assert 'matches "ZZZ"' in result


@pytest.mark.parametrize("args", [{}, {"symbol": "BTCUSDT", "search": "BTC"}])
def test_symbol_info_needs_exactly_one_of_symbol_and_search(fake, args):
    result = market.binance_symbol_info.invoke(args)

    assert "exactly one of symbol" in result
    assert fake.calls == []


def test_symbol_info_shows_the_rules_that_reject_orders_after_the_basics_pass(fake):
    """Price band, open-order caps and amend count: the filters an order can fail with tick and step right."""
    result = market.binance_symbol_info.invoke({"symbol": "BTCUSDT", "account": "demo"})

    assert (
        "price band (limit and trigger prices): a buy from 0.5x to 1.2x, a sell from 0.8x to 2x of the 5-minute average price"
        in result
    )
    assert (
        "open orders allowed at once: 200, of which 5 trigger orders (stop loss, take profit, trailing stop) "
        "and 20 order lists; an order's quantity can be reduced in place 10 times"
    ) in result
    assert "trailing stop distance 0.1% to 20%" in result


def test_symbol_info_shows_both_trailing_ranges_when_they_differ(fake):
    entry = symbol_entry()
    for f in entry["filters"]:
        if f["filterType"] == "TRAILING_DELTA":
            f.update(minTrailingBelowDelta=50, maxTrailingBelowDelta=1000)
    fake.symbols = [entry]

    result = market.binance_symbol_info.invoke({"symbol": "BTCUSDT", "account": "demo"})

    assert (
        "trailing stop distance 0.5% to 10% for a sell stop or a buy take profit, "
        "0.1% to 20% for a buy stop or a sell take profit"
    ) in result


def test_futures_search_lists_perpetual_contracts_only(fake):
    """The futures list also holds dated delivery contracts, which the tools do not trade."""
    fake.on(
        "GET",
        "/fapi/v1/exchangeInfo",
        {
            "symbols": [
                {"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING", "contractType": "PERPETUAL"},
                {"symbol": "BTCUSDT_270326", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING", "contractType": "CURRENT_QUARTER"},
                {"symbol": "BTCUSDC", "baseAsset": "BTC", "quoteAsset": "USDC", "status": "TRADING", "contractType": "PERPETUAL"},
            ]
        },
    )

    result = market.binance_symbol_info.invoke({"search": "btc", "market": "futures"})

    assert result.splitlines()[1] == "BTCUSDC, BTCUSDT"


def _with_filter(entry: dict, filter_type: str, **values) -> dict:
    """``entry`` with its ``filter_type`` filter replaced by ``values`` (dropped when empty)."""
    others = [f for f in entry["filters"] if f["filterType"] != filter_type]
    entry["filters"] = others + ([{"filterType": filter_type, **values}] if values else [])
    return entry


def _line(result: str, prefix: str) -> list[str]:
    return [line for line in result.splitlines() if line.startswith(prefix)]


@pytest.mark.parametrize(
    "notional, expected",
    [
        ({"applyMinToMarket": True}, "minimum order value 5 USDT"),
        ({"applyMinToMarket": False}, "minimum order value 5 USDT (not applied to market orders)"),
        # Not stated means it applies: claiming an exemption Binance does not grant would get orders rejected.
        ({}, "minimum order value 5 USDT"),
    ],
)
def test_minimum_order_value_says_when_market_orders_are_exempt(fake, notional, expected):
    fake.symbols = [_with_filter(symbol_entry(), "NOTIONAL", minNotional="5.00000000", maxNotional="9000000", **notional)]

    result = market.binance_symbol_info.invoke({"symbol": "BTCUSDT", "account": "demo"})

    assert _line(result, "minimum order value") == [expected]


@pytest.mark.parametrize(
    "entry",
    [
        # The flag off, though the symbol still publishes distance limits.
        symbol_entry(allowTrailingStop=False),
        # The flag on, but no distance limits to place one within.
        _with_filter(symbol_entry(), "TRAILING_DELTA"),
    ],
    ids=["flag-off", "no-distance-filter"],
)
def test_trailing_stop_is_reported_not_allowed(fake, entry):
    fake.symbols = [entry]

    result = market.binance_symbol_info.invoke({"symbol": "BTCUSDT", "account": "demo"})

    assert _line(result, "order lists:") == [
        "order lists: OCO yes, entry with attached exits yes; trailing stop distance not allowed"
    ]


def _sol_listing(base_matches: int) -> list[dict]:
    """``base_matches`` symbols whose base asset is SOL, a weaker match of each other kind, and a non-match."""
    return [
        *(symbol_entry(f"SOLQ{i:03d}", "SOL", f"Q{i:03d}") for i in range(base_matches)),
        symbol_entry("BTCSOL", "BTC", "SOL"),  # SOL as the quote asset ranks below SOL as the base
        symbol_entry("RESOLVUSDT", "RESOLV", "USDT"),  # SOL only inside the name ranks last
        symbol_entry("ETHUSDT", "ETH", "USDT"),
    ]


def test_symbol_search_caps_what_it_shows_and_says_how_many_matched(fake):
    cap = market._MAX_SEARCH_RESULTS
    fake.symbols = _sol_listing(cap + 2)
    total = cap + 4

    result = market.binance_symbol_info.invoke({"search": "sol"})

    lines = result.splitlines()
    assert lines[0] == f'{total} tradable spot, live symbols match "SOL" (showing {cap} of {total}; narrow the search):'
    # The best matches are the ones kept: the two extra base matches and both weaker kinds are cut.
    assert lines[1] == ", ".join(f"SOLQ{i:03d}" for i in range(cap))


def test_symbol_search_at_exactly_the_cap_shows_everything_without_a_cut_note(fake):
    cap = market._MAX_SEARCH_RESULTS
    fake.symbols = _sol_listing(cap - 2)

    result = market.binance_symbol_info.invoke({"search": "sol"})

    lines = result.splitlines()
    assert lines[0] == f'{cap} tradable spot, live symbols match "SOL":'
    assert lines[1].split(", ") == [f"SOLQ{i:03d}" for i in range(cap - 2)] + ["BTCSOL", "RESOLVUSDT"]


def test_a_symbol_repeated_in_the_list_counts_once_toward_the_cap(fake):
    fake.on("GET", "/api/v3/ticker/24hr", _stats("BTCUSDT"))

    result = market.binance_ticker.invoke({"symbols": ",".join(["BTCUSDT"] * 25), "account": "demo"})

    assert not result.startswith("[Error]")
    assert [line.split(":")[0] for line in result.splitlines()[1:]] == ["BTCUSDT"]
