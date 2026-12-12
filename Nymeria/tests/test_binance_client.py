"""The shared Binance client: hosts, credentials, signing, outcomes, order rules.

Derived from the expected-behaviors list in the Binance tools plan (B1 to B7),
not from the implementation. Edges deliberately not covered here: RSA keys
(unsupported by design), and rate-limit backoff timing (the client does not
retry on a rate limit; it reports it).
"""

from __future__ import annotations

import base64
import time
from decimal import Decimal
from urllib.parse import unquote

import httpx
import pytest

from _binance_fake import (  # type: ignore[import-not-found]
    ALICE,
    API_KEY,
    API_SECRET,
    DEMO_FUTURES_HOST,
    DEMO_HOST,
    LIVE_HOST,
    TESTNET_HOST,
    save_credential,
    seq,
    setup,
    symbol_entry,
)

from nymeria.tools import binance_client as bc

# A complete order: the fake rejects a placement missing a mandatory parameter,
# as Binance does, before the route under test gets to answer.
ORDER_PARAMS = {"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "1"}


@pytest.fixture
def exchange(tmp_path, monkeypatch):
    return setup(tmp_path, monkeypatch)


def _client(account: str = "demo") -> bc.BinanceClient:
    return bc.client_for(account, tool_name="binance_account", config=ALICE)


# -- hosts (B2) --------------------------------------------------------------


@pytest.mark.parametrize(
    "account, provider, host",
    [("live", "binance_live", LIVE_HOST), ("demo", "binance_demo", DEMO_HOST), ("testnet", "binance_testnet", TESTNET_HOST)],
)
def test_each_account_talks_only_to_its_own_host(exchange, account, provider, host):
    fake, repo = exchange
    save_credential(repo, provider=provider)

    _client(account).signed("GET", "spot", "/api/v3/account")

    assert {call.host for call in fake.calls} == {host}


def test_demo_futures_goes_to_the_demo_futures_host(exchange):
    fake, _ = exchange
    fake.on("GET", "/fapi/v1/ping", {})

    bc.BinanceClient("demo").public("futures", "/fapi/v1/ping")

    assert [call.host for call in fake.calls] == [DEMO_FUTURES_HOST]


def test_testnet_has_no_futures_and_sends_nothing(exchange):
    fake, _ = exchange

    with pytest.raises(bc.BinanceError, match='account="demo"'):
        bc.BinanceClient("testnet").public("futures", "/fapi/v1/ping")

    assert fake.calls == []


def test_an_unknown_account_is_refused_before_any_request(exchange):
    fake, _ = exchange

    with pytest.raises(bc.BinanceError, match="live, demo, testnet"):
        bc.client_for("production", tool_name="binance_account", config=ALICE)

    assert fake.calls == []


# -- credentials (B1, B4) ----------------------------------------------------


def test_a_demo_key_does_not_serve_a_live_call(exchange):
    fake, repo = exchange
    save_credential(repo, provider="binance_demo")

    with pytest.raises(bc.BinanceSetupError) as refused:
        _client("live")

    assert 'provider "binance_live"' in str(refused.value)
    assert "withdrawals DISABLED" in str(refused.value)
    assert fake.calls == []


def test_a_live_key_saved_under_the_plain_binance_name_is_found(exchange):
    fake, repo = exchange
    save_credential(repo, provider="binance")

    _client("live").signed("GET", "spot", "/api/v3/account")

    assert {call.host for call in fake.calls} == {LIVE_HOST}
    # The alias reaches live only: it is no back door onto a paper account.
    with pytest.raises(bc.BinanceSetupError):
        _client("demo")


# -- which credential a tool needs, as the rest of the platform sees it -------


def _binance_tools() -> dict:
    from nymeria import tools as T

    return {name: tool for name, tool in T.static_tool_catalog().items() if name.startswith("binance_")}


def test_every_tool_that_takes_a_required_account_is_claimed_as_signed():
    """A new signed tool missing from SIGNED_TOOL_NAMES would get no credential hints at all."""
    required_account = {
        name
        for name, tool in _binance_tools().items()
        if "account" in tool.args and "default" not in tool.args["account"]
    }

    assert required_account == set(bc.SIGNED_TOOL_NAMES)
    assert len(_binance_tools()) > len(bc.SIGNED_TOOL_NAMES)  # the public market tools exist too


def test_the_family_stays_inside_its_schema_budget():
    """A ratchet against sprawl, not a target: trim a description before raising a cap.

    Measured the way the trigger family's ratchet is (name + description +
    argument schema). The ten tools are catalog-only, so the cost is paid by a
    thread that binds them. binance_spot_order carries most of it because it is
    one tool for six order types on purpose: six narrower tools would cost more
    in total and leave the model choosing between them.
    """
    import json

    sizes = {
        name: len(name) + len(tool.description or "") + len(json.dumps(tool.args, sort_keys=True))
        for name, tool in _binance_tools().items()
    }

    assert sizes["binance_spot_order"] < 4600
    assert max(size for name, size in sizes.items() if name != "binance_spot_order") < 1700
    assert sum(sizes.values()) < 14500


def test_market_data_tools_are_not_flagged_as_needing_a_credential():
    from nymeria.tools.credential_registry import spec_for_tool

    public = set(_binance_tools()) - set(bc.SIGNED_TOOL_NAMES)

    assert public and all(spec_for_tool(name) is None for name in public)
    assert all(spec_for_tool(name, {"account": "demo"}) is None for name in public)


@pytest.mark.parametrize(
    "args, provider",
    [
        (None, "binance_live"),
        ({"account": "live"}, "binance_live"),
        ({"account": "demo"}, "binance_demo"),
        ({"account": "testnet"}, "binance_testnet"),
    ],
)
def test_a_signed_tool_resolves_to_the_provider_of_the_account_it_was_called_with(args, provider):
    from nymeria.tools.credential_registry import spec_for_tool

    for name in bc.SIGNED_TOOL_NAMES:
        spec = spec_for_tool(name, args)
        assert spec is not None and spec.provider == provider


def test_another_users_key_is_never_used(exchange):
    fake, repo = exchange
    from nymeria.core.accounts import AccountsRepo

    AccountsRepo(repo.db_path).create_user("bob", "bob@example.com", "Bob")
    save_credential(repo, provider="binance_demo", owner="bob")

    with pytest.raises(bc.BinanceSetupError, match="No usable Binance demo credential"):
        _client("demo")

    assert fake.calls == []


def test_a_system_owned_key_is_refused(exchange):
    fake, repo = exchange
    save_credential(repo, provider="binance_demo", owner=None)

    with pytest.raises(bc.BinanceSetupError, match="only ever used for the user who owns it"):
        _client("demo")

    assert fake.calls == []


def test_an_environment_key_is_not_a_credential(exchange, monkeypatch):
    fake, _ = exchange
    monkeypatch.setenv("BINANCE_API_KEY", "env-key")
    monkeypatch.setenv("BINANCE_API_SECRET", "env-secret")

    with pytest.raises(bc.BinanceSetupError):
        _client("live")

    assert fake.calls == []


def test_a_key_and_secret_split_across_two_records_are_not_stitched(exchange):
    fake, repo = exchange
    save_credential(repo, fields={"api_key": API_KEY}, name="key only")
    save_credential(repo, fields={"api_secret": "other-secret"}, name="secret only")

    # Neither record can sign a request alone, and the two are never combined.
    with pytest.raises(bc.BinanceSetupError, match="No usable Binance demo credential"):
        _client("demo")

    assert fake.calls == []


def test_a_key_with_no_secret_is_not_usable(exchange):
    _, repo = exchange
    save_credential(repo, fields={"api_key": API_KEY})

    with pytest.raises(bc.BinanceSetupError, match="No usable Binance demo credential"):
        _client("demo")


# -- signing (B5) ------------------------------------------------------------


def test_hmac_signature_covers_the_percent_encoded_wire_string(exchange):
    """The fake recomputes the HMAC over the raw query it received and answers
    -1022 on a mismatch, so a 200 here IS the proof. The parameter values force
    percent-encoding (brackets, quotes, a space, a non-ASCII symbol)."""
    fake, repo = exchange
    save_credential(repo)
    fake.on("GET", "/api/v3/openOrders", [])

    _client().signed("GET", "spot", "/api/v3/openOrders", {"symbols": ["BTCUSDT", "ETHUSDT"], "note": "a b", "symbol": "测试USDT"})

    call = fake.sent("GET", "/api/v3/openOrders")[0]
    assert call.params["symbols"] == '["BTCUSDT","ETHUSDT"]'
    assert call.params["note"] == "a b"
    assert call.params["symbol"] == "测试USDT"
    assert call.headers["x-mbx-apikey"] == API_KEY


def test_a_wrong_secret_is_rejected_with_the_signature_hint(exchange):
    fake, repo = exchange
    save_credential(repo, fields={"api_key": API_KEY, "api_secret": "not-the-secret"})

    with pytest.raises(bc.BinanceError) as rejected:
        _client().signed("GET", "spot", "/api/v3/account")

    assert rejected.value.code == -1022
    assert "does not belong to the saved api_key" in str(rejected.value)


#: The base64 Ed25519 signature of ``_ED25519_PAYLOAD`` under the key built from
#: bytes 0..31, percent-encoded. Ed25519 is deterministic, so this never varies;
#: the timestamp was chosen because the raw form holds "+", "/" and "=", which
#: must all travel encoded (a bare "+" reaches Binance as a space).
_ED25519_PAYLOAD = "symbols=%5B%22BTCUSDT%22%5D&timestamp=1765497600000"
_ED25519_WIRE_SIGNATURE = (
    "VfCKRC7Dj7dIJ%2BkwIpqambd7UH2Jdq%2B6wuL5IvPk41WBbOPuEUXK6jn3Yo5vJp%2Fa3FAJw3HZuKoWzHFd8VWtDQ%3D%3D"
)


def test_ed25519_key_signs_the_wire_string(exchange, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    fake, repo = exchange
    fake.secret = ""  # the fake's HMAC check does not apply to an Ed25519 key
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    save_credential(repo, fields={"api_key": API_KEY, "private_key": pem})
    # Local clock and server clock agree, so the timestamp is exactly this instant.
    monkeypatch.setattr(bc.time, "time", lambda: 1_765_497_600.0)
    fake.on("GET", "/api/v3/time", {"serverTime": 1_765_497_600_000})
    fake.on("GET", "/api/v3/account", {})
    wire: list[tuple[str, str]] = []
    answer = fake.handler

    def record(request: httpx.Request) -> httpx.Response:
        wire.append((request.url.path, request.url.query.decode()))
        return answer(request)

    monkeypatch.setattr(fake, "handler", record)

    _client().signed("GET", "spot", "/api/v3/account", {"symbols": ["BTCUSDT"]})

    assert [query for path, query in wire if path == "/api/v3/account"] == [
        f"{_ED25519_PAYLOAD}&signature={_ED25519_WIRE_SIGNATURE}"
    ]
    # What the server decodes from the query must verify, as Binance checks it.
    received = fake.sent("GET", "/api/v3/account")[0].params["signature"]
    key.public_key().verify(base64.b64decode(received), _ED25519_PAYLOAD.encode())  # raises InvalidSignature


def test_a_non_ed25519_private_key_is_refused_with_guidance(exchange):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    _, repo = exchange
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    save_credential(repo, fields={"api_key": API_KEY, "private_key": pem})

    with pytest.raises(bc.BinanceSetupError, match="not an Ed25519 key"):
        _client().signed("GET", "spot", "/api/v3/account")


def test_a_private_key_that_is_not_pem_is_refused_with_what_to_save_not_a_parser_error(exchange):
    fake, repo = exchange
    save_credential(repo, fields={"api_key": API_KEY, "private_key": "-----BEGIN PRIVATE KEY-----\nnope\n-----END PRIVATE KEY-----"})

    with pytest.raises(bc.BinanceSetupError, match="could not be read as a PEM private key") as refusal:
        _client().signed("GET", "spot", "/api/v3/account")

    assert "nope" not in str(refusal.value)
    assert fake.sent("GET", "/api/v3/account") == []


def test_encode_params_spells_values_the_way_binance_reads_them():
    encoded = bc.encode_params(
        {"a": True, "b": Decimal("0.00000001"), "c": None, "d": "", "e": Decimal("1500.00"), "f": 0}
    )

    assert encoded == "a=true&b=0.00000001&e=1500&f=0"


# -- clock (B6) --------------------------------------------------------------


def test_a_timestamp_rejection_resyncs_and_sends_once_more(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on("GET", "/api/v3/account", seq((400, {"code": -1021, "msg": "Timestamp outside recvWindow."}), {"balances": []}))

    assert _client().signed("GET", "spot", "/api/v3/account") == {"balances": []}
    assert len(fake.sent("GET", "/api/v3/account")) == 2
    assert len(fake.sent("GET", "/api/v3/time")) == 2  # the initial sync, then the forced resync


def test_a_persistent_timestamp_rejection_stops_after_one_retry(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on("POST", "/api/v3/order", (400, {"code": -1021, "msg": "Timestamp outside recvWindow."}))

    with pytest.raises(bc.BinanceError) as rejected:
        _client().signed("POST", "spot", "/api/v3/order", ORDER_PARAMS)

    assert rejected.value.code == -1021
    assert rejected.value.unknown_outcome is False
    assert len(fake.sent("POST", "/api/v3/order")) == 2


def test_the_clock_offset_is_applied_to_the_timestamp(exchange, monkeypatch):
    fake, repo = exchange
    save_credential(repo)
    monkeypatch.setattr(bc.time, "time", lambda: 1_000_000.0)
    fake.on("GET", "/api/v3/time", {"serverTime": 1_000_000_000 + 4_200})

    _client().signed("GET", "spot", "/api/v3/account")

    assert fake.sent("GET", "/api/v3/account")[0].params["timestamp"] == str(1_000_000_000 + 4_200)


# -- outcomes ----------------------------------------------------------------


@pytest.mark.parametrize(
    "response, unknown",
    [
        ((503, {"code": -1001, "msg": "Internal error."}), True),
        ((400, {"code": -1007, "msg": "Timeout waiting for response from backend server."}), True),
        ((400, {"code": -2010, "msg": "Account has insufficient balance for requested action."}), False),
        ((429, {"code": -1003, "msg": "Too many requests."}), False),
    ],
)
def test_only_ambiguous_failures_are_marked_unknown(exchange, response, unknown):
    fake, repo = exchange
    save_credential(repo)
    fake.on("POST", "/api/v3/order", response)

    with pytest.raises(bc.BinanceError) as failed:
        _client().signed("POST", "spot", "/api/v3/order", ORDER_PARAMS)

    assert failed.value.unknown_outcome is unknown
    assert ("UNKNOWN" in str(failed.value)) is unknown


def test_a_dropped_connection_is_unknown_for_a_write_but_not_a_read(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on("POST", "/api/v3/order", httpx.ReadTimeout("timed out"))
    fake.on("GET", "/api/v3/openOrders", httpx.ReadTimeout("timed out"))
    client = _client()

    with pytest.raises(bc.BinanceError) as write:
        client.signed("POST", "spot", "/api/v3/order", ORDER_PARAMS)
    with pytest.raises(bc.BinanceError) as read:
        client.signed("GET", "spot", "/api/v3/openOrders")

    assert write.value.unknown_outcome is True
    assert read.value.unknown_outcome is False


def test_errors_name_the_likely_cause(exchange):
    fake, repo = exchange
    save_credential(repo)
    fake.on("GET", "/api/v3/account", (401, {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}))
    fake.on("GET", "/api/v3/openOrders", (451, "Service unavailable from a restricted location"))
    client = _client()

    with pytest.raises(bc.BinanceError) as key_error:
        client.signed("GET", "spot", "/api/v3/account")
    with pytest.raises(bc.BinanceError) as region_error:
        client.signed("GET", "spot", "/api/v3/openOrders")

    assert "live keys do not work on demo or testnet" in str(key_error.value)
    assert "IP-restricted" in str(key_error.value)
    assert "this account's region" in str(region_error.value)
    assert "restricted location" in str(region_error.value)


def test_the_error_envelope_stamps_the_account_and_never_raises():
    @bc.tool_errors
    def body(account: str = "", fail: str = "") -> str:
        if fail == "refused":
            raise bc.OrderRefused("price is off the grid")
        if fail == "crash":
            raise KeyError("boom")
        return "fine"

    assert body(account="live", fail="refused") == "[Error]: [LIVE] price is off the grid"
    assert body(account="demo", fail="crash").startswith("[Error]: [DEMO] body failed:")
    assert body(fail="refused") == "[Error]: price is off the grid"
    assert body(account="demo") == "fine"


# -- exchange rules (B7) -----------------------------------------------------


def _rules(**overrides) -> bc.SymbolRules:
    return bc.SymbolRules.from_exchange_info(symbol_entry(**overrides), "spot")


def test_an_off_tick_price_is_refused_naming_both_neighbours():
    with pytest.raises(bc.OrderRefused) as refused:
        _rules().check_price(Decimal("50000.005"))

    assert "tick size 0.01" in str(refused.value)
    assert "50000 or 50000.01" in str(refused.value)


def test_a_price_on_the_grid_passes_and_range_ends_are_enforced():
    rules = _rules()

    assert rules.check_price(Decimal("50000.01")) == Decimal("50000.01")
    with pytest.raises(bc.OrderRefused, match="above BTCUSDT's maximum price 1000000"):
        rules.check_price(Decimal("1000000.01"))


def test_quantity_rounds_down_never_up():
    rules = _rules()

    assert rules.fit_quantity(Decimal("0.123456789")) == Decimal("0.12345")
    assert rules.fit_quantity(Decimal("0.00001")) == Decimal("0.00001")


def test_a_quantity_below_the_minimum_is_refused_not_rounded_to_zero():
    with pytest.raises(bc.OrderRefused, match="minimum order quantity 0.00001 BTC"):
        _rules().fit_quantity(Decimal("0.000009"))


def test_a_market_order_uses_the_market_quantity_ceiling():
    rules = _rules()

    assert rules.fit_quantity(Decimal("150")) == Decimal("150")  # under the limit-order maximum
    with pytest.raises(bc.OrderRefused, match="maximum order quantity 100 BTC"):
        rules.fit_quantity(Decimal("150"), market_order=True)


def test_an_order_under_the_minimum_value_is_refused():
    rules = _rules()

    rules.check_notional(Decimal("0.0001"), Decimal("50000"))  # exactly 5 USDT: allowed
    with pytest.raises(bc.OrderRefused, match="minimum order value of 5 USDT"):
        rules.check_notional(Decimal("0.00009"), Decimal("50000"))


def test_minimum_value_can_be_exempt_for_market_orders():
    entry = _entry_with_filter(filterType="NOTIONAL", minNotional="5.00000000", applyMinToMarket=False)
    rules = bc.SymbolRules.from_exchange_info(entry, "spot")

    rules.check_notional(Decimal("0.00001"), Decimal("50000"), market_order=True)
    with pytest.raises(bc.OrderRefused):
        rules.check_notional(Decimal("0.00001"), Decimal("50000"))


def test_futures_minimum_value_is_read_from_its_own_field():
    entry = _entry_with_filter(filterType="NOTIONAL")  # dropped below: futures has only MIN_NOTIONAL
    entry["filters"][-1] = {"filterType": "MIN_NOTIONAL", "notional": "20"}

    assert bc.SymbolRules.from_exchange_info(entry, "futures").min_notional == Decimal("20")


def test_a_symbol_that_is_not_trading_is_refused():
    with pytest.raises(bc.OrderRefused, match="status BREAK"):
        _rules(status="BREAK").require_trading()


def test_rules_are_fetched_once_and_cached(exchange):
    fake, _ = exchange
    client = bc.BinanceClient("demo")

    first = client.rules("spot", "btc/usdt")
    second = client.rules("spot", "BTCUSDT")

    assert first is second
    assert first.tick_size == Decimal("0.01")
    assert len(fake.sent("GET", "/api/v3/exchangeInfo")) == 1


def test_rules_are_cached_per_account(exchange):
    fake, _ = exchange

    bc.BinanceClient("demo").rules("spot", "BTCUSDT")
    bc.BinanceClient("live").rules("spot", "BTCUSDT")

    assert sorted(call.host for call in fake.sent("GET", "/api/v3/exchangeInfo")) == [LIVE_HOST, DEMO_HOST]


def test_an_unknown_symbol_points_at_the_search(exchange):
    with pytest.raises(bc.BinanceError) as missing:
        bc.BinanceClient("demo").rules("spot", "NOPEUSDT")

    assert missing.value.code == -1121
    assert "binance_symbol_info(search=...)" in str(missing.value)


def test_a_symbol_missing_from_the_futures_list_points_at_the_search(exchange):
    """Futures has no per-symbol lookup: the whole list comes back, so "unknown" is ours to say."""
    fake, _ = exchange
    fake.on("GET", "/fapi/v1/exchangeInfo", {"symbols": []})

    with pytest.raises(bc.BinanceError) as missing:
        bc.BinanceClient("demo").rules("futures", "NOPEUSDT")

    assert missing.value.code == -1121
    assert "NOPEUSDT is not a futures symbol on Binance" in str(missing.value)
    assert "binance_symbol_info(search=...)" in str(missing.value)


# -- numbers and ids ---------------------------------------------------------


@pytest.mark.parametrize("bad", ["abc", "", None, "-1", "0", "NaN", "Infinity", "1e999999999", "1e-999999999"])
def test_to_decimal_refuses_anything_that_is_not_a_positive_number(bad):
    with pytest.raises(bc.OrderRefused, match="quantity must be"):
        bc.to_decimal(bad, "quantity")


def test_to_decimal_accepts_padding():
    assert bc.to_decimal(" 1250.50 ", "price") == Decimal("1250.50")


@pytest.mark.parametrize(
    "value, text",
    [(Decimal("1E-8"), "0.00000001"), (Decimal("1500.00"), "1500"), ("0.10", "0.1"), (Decimal("0E-8"), "0"), (0.1, "0.1")],
)
def test_fmt_never_uses_an_exponent(value, text):
    assert bc.fmt(value) == text


@pytest.mark.parametrize("role, label", [("entry", "entry"), ("tp", "take profit"), ("sl", "stop loss"), ("order", "")])
def test_a_client_order_id_carries_its_role(role, label):
    client_id = bc.new_client_order_id(role)

    assert len(client_id) <= 36
    assert bc.order_role({"clientOrderId": client_id, "type": "LIMIT"}) == label
    assert bc.order_role_key({"clientOrderId": client_id}) == role


def test_a_foreign_sell_order_falls_back_to_its_type_for_the_role():
    assert bc.order_role({"clientOrderId": "web_abc123", "side": "SELL", "type": "STOP_LOSS_LIMIT"}) == "stop loss"
    assert bc.order_role({"clientOrderId": "web_abc123", "side": "SELL", "type": "TAKE_PROFIT"}) == "take profit"
    assert bc.order_role({"clientOrderId": "nym-bogus-1", "side": "SELL", "type": "LIMIT"}) == ""


@pytest.mark.parametrize("kind", ["STOP_LOSS", "STOP_LOSS_LIMIT", "TAKE_PROFIT", "TAKE_PROFIT_LIMIT"])
def test_a_buy_trigger_order_is_not_called_an_exit_from_its_type(kind):
    # On spot a buy that waits for a price is an entry (a breakout or a dip
    # buy), so the type alone must not label it a stop loss or take profit.
    assert bc.order_role({"clientOrderId": "web_abc123", "side": "BUY", "type": kind}) == ""
    assert bc.order_role({"clientOrderId": "nym-order-0123456789abcdef0123", "side": "BUY", "type": kind}) == ""
    # Our own label still wins: the buy-back legs of a sell entry are exits.
    assert bc.order_role({"clientOrderId": "nym-sl-0123456789abcdef0123", "side": "BUY", "type": kind}) == "stop loss"


def test_a_cancel_report_is_labelled_from_the_orders_own_client_id():
    report = {"origClientOrderId": "nym-tp-0123456789abcdef0123", "clientOrderId": "Xk3cancel", "side": "SELL", "type": "LIMIT_MAKER"}
    assert bc.order_role_key(report) == "tp"
    assert bc.order_role(report) == "take profit"


def test_an_exit_leg_waiting_on_its_entry_does_not_claim_a_zero_quantity():
    pending = {
        "symbol": "BTCUSDT", "orderId": 7, "orderListId": 3, "clientOrderId": "nym-sl-0123456789abcdef0123",
        "origQty": "0.00000000", "executedQty": "0.00000000", "cummulativeQuoteQty": "0.00000000",
        "status": "PENDING_NEW", "type": "STOP_LOSS", "side": "SELL", "stopPrice": "40199.00000000",
    }
    line = bc.describe_order(pending)
    assert "quantity set when the entry fills" in line and "quantity 0" not in line
    # A pending leg with a fixed size, and any live order, still says its number.
    assert "quantity 0.0005," in bc.describe_order({**pending, "origQty": "0.00050000"})
    assert "quantity 0," in bc.describe_order({**pending, "status": "NEW"})


def test_symbols_are_normalised_and_an_empty_one_is_refused():
    assert bc.normalize_symbol(" btc/usdt ") == "BTCUSDT"
    assert bc.normalize_symbol("BTC-USDT") == "BTCUSDT"
    with pytest.raises(bc.OrderRefused):
        bc.normalize_symbol(" / ")


def test_the_signature_is_the_last_parameter_on_the_wire(exchange):
    """Binance verifies everything before ``&signature=``; a parameter after it
    would be unsigned."""
    fake, repo = exchange
    save_credential(repo)
    raw = {}

    def capture(call):
        raw["keys"] = list(call.params)
        return {}

    fake.on("GET", "/api/v3/account", capture)
    _client().signed("GET", "spot", "/api/v3/account", {"omitZeroBalances": True})

    assert raw["keys"] == ["omitZeroBalances", "timestamp", "signature"]
    assert unquote(raw["keys"][-1]) == "signature"


# -- review round: numbers ----------------------------------------------------


@pytest.mark.parametrize("text", ["0,5", "100,50", "1,25", "45,000", "1,2,3", "1,000.50"])
def test_a_comma_is_refused_never_guessed_at(text):
    """ "0,5" is half a coin to most of Europe and five coins to a parser that strips commas."""
    with pytest.raises(bc.OrderRefused, match="dot"):
        bc.to_decimal(text, "quantity")


def test_rounding_to_the_step_never_goes_up_however_many_digits_arrive():
    just_under_two_steps = Decimal("0.00001" + "9" * 22)

    assert bc.floor_to_step(just_under_two_steps, Decimal("0.00001")) == Decimal("0.00001")
    assert bc.floor_to_step(Decimal("123.456"), Decimal("0.01")) == Decimal("123.45")
    with pytest.raises(bc.OrderRefused, match="digits"):
        bc.to_decimal("0.00001" + "9" * 30, "quantity")


# -- review round: one record, owned by the caller ----------------------------


def test_two_usable_records_for_one_account_are_refused_every_time(exchange):
    """Never pick an account by chance: which record wins must not depend on which was read last."""
    fake, repo = exchange
    save_credential(repo, name="first key")
    save_credential(repo, name="second key")

    for _ in range(3):
        with pytest.raises(bc.BinanceSetupError, match="2 saved"):
            _client("demo")
    assert fake.calls == []


def test_a_system_record_never_shadows_the_users_own_key(exchange):
    fake, repo = exchange
    save_credential(repo)
    repo.create_credential(
        owner_type="system", owner_user_id=None, name="operator key", provider="binance_demo", kind="api_key",
        allowed_targets=["native_tool:binance_account"],  # narrower than the user's, so it used to outrank it
        secret_fields={"api_key": "operator-key", "api_secret": "operator-secret"}, created_by_user_id="alice",
    )

    assert _client("demo").credential.api_key == API_KEY


def test_a_record_scoped_to_one_tool_serves_that_tool_and_no_other(exchange):
    """A read-only key for the reads and a trading key for orders is a setup worth supporting."""
    fake, repo = exchange

    def scoped(tool: str, key: str) -> None:
        repo.create_credential(
            owner_type="user", owner_user_id="alice", name=key, provider="binance_demo", kind="api_key",
            allowed_targets=[f"native_tool:{tool}"], secret_fields={"api_key": key, "api_secret": API_SECRET},
            created_by_user_id="alice",
        )

    scoped("binance_account", "read-key")
    scoped("binance_spot_order", "trade-key")

    assert bc.client_for("demo", tool_name="binance_account", config=ALICE).credential.api_key == "read-key"
    assert bc.client_for("demo", tool_name="binance_spot_order", config=ALICE).credential.api_key == "trade-key"
    with pytest.raises(bc.BinanceSetupError, match="No usable Binance demo credential"):
        bc.client_for("demo", tool_name="binance_trades", config=ALICE)


def test_a_record_granted_to_the_tool_by_name_wins_over_a_catch_all_record(exchange):
    """The most specific grant is chosen, so a general key beside a trading key is not a tie."""
    fake, repo = exchange
    save_credential(repo, name="general key")
    repo.create_credential(
        owner_type="user", owner_user_id="alice", name="trading key", provider="binance_demo", kind="api_key",
        allowed_targets=["native_tool:binance_spot_order"],
        secret_fields={"api_key": "trade-key", "api_secret": API_SECRET}, created_by_user_id="alice",
    )

    assert bc.client_for("demo", tool_name="binance_spot_order", config=ALICE).credential.api_key == "trade-key"
    assert bc.client_for("demo", tool_name="binance_account", config=ALICE).credential.api_key == API_KEY


@pytest.mark.parametrize("config", [None, {}, {"configurable": {}}, {"configurable": {"user_id": "  "}}])
def test_a_call_with_no_user_identity_never_falls_back_to_the_operator(exchange, config):
    fake, repo = exchange
    from nymeria.core.accounts import AccountsRepo

    AccountsRepo(repo.db_path).create_user("default", "owner@example.com", "Owner")
    save_credential(repo, owner="default")

    with pytest.raises(bc.BinanceSetupError, match="no user"):
        bc.client_for("demo", tool_name="binance_account", config=config)
    assert fake.calls == []


# -- review round: outcomes, leaks, clock, rate limits -------------------------


@pytest.mark.parametrize(
    "method, response, unknown",
    [
        ("POST", (400, {"code": -1006, "msg": "An unexpected response was received from the message bus. Execution status unknown."}), True),
        ("POST", (200, "<html>gateway</html>"), True),
        ("GET", (200, "<html>gateway</html>"), False),
        ("POST", (502, "<html>bad gateway</html>"), True),
        ("POST", (418, {"code": -1003, "msg": "Way too many requests; IP banned."}), False),
    ],
)
def test_what_counts_as_an_unknown_outcome(exchange, method, response, unknown):
    fake, repo = exchange
    save_credential(repo)
    fake.on(method, "/api/v3/order", response)

    with pytest.raises(bc.BinanceError) as failed:
        _client().signed(method, "spot", "/api/v3/order", ORDER_PARAMS)

    assert failed.value.unknown_outcome is unknown
    assert ("UNKNOWN" in str(failed.value)) is unknown


def test_a_request_the_egress_policy_refuses_does_not_echo_its_signature(exchange, monkeypatch):
    fake, repo = exchange
    save_credential(repo)

    def refuse(client, method, url, **kwargs):
        raise RuntimeError(f"HTTP request not sent: URL not sent (dns_resolution_failed): {url}")

    monkeypatch.setattr(bc, "_request_with_policy", refuse)

    with pytest.raises(bc.BinanceError) as failed:
        _client().signed("POST", "spot", "/api/v3/order", ORDER_PARAMS)

    text = str(failed.value)
    assert "signature" not in text and "timestamp=" not in text
    assert DEMO_HOST in text and "dns_resolution_failed" in text
    assert failed.value.unknown_outcome is False  # refused before anything left the server


def test_a_failed_clock_resync_keeps_the_offset_it_already_had(exchange):
    fake, _ = exchange
    client = bc.BinanceClient("demo")
    fake.on("GET", "/api/v3/time", seq({"serverTime": int(time.time() * 1000) + 60_000}, (503, {"code": -1001, "msg": "down"})))

    first = client._timestamp("spot")
    second = client._timestamp("spot", refresh=True)

    assert first - int(time.time() * 1000) > 50_000
    assert second - int(time.time() * 1000) > 50_000  # not thrown back to the local clock


def test_a_rate_limit_answer_is_obeyed_before_binance_bans_the_server(exchange, monkeypatch):
    """Binance bans an IP that keeps calling after a 429, and every user of this server shares that IP."""
    fake, _ = exchange
    client = bc.BinanceClient("demo")
    clock = [1000.0]
    monkeypatch.setattr(bc, "_now", lambda: clock[0])
    limited = (429, {"code": -1003, "msg": "Too many requests."}, {"Retry-After": "7"})
    fake.on("GET", "/api/v3/ticker/price", lambda call: limited if call.host == DEMO_HOST else [])

    with pytest.raises(bc.BinanceError, match="7 seconds"):
        client.public("spot", "/api/v3/ticker/price")
    sent = len(fake.calls)

    clock[0] += 3
    with pytest.raises(bc.BinanceError, match="4 seconds left") as held:
        client.public("spot", "/api/v3/klines")
    assert len(fake.calls) == sent  # refused here, nothing reached Binance
    assert held.value.unknown_outcome is False
    # A different exchange is a different limit.
    bc.BinanceClient("live").public("spot", "/api/v3/ticker/price")
    assert fake.calls[-1].host == LIVE_HOST

    clock[0] += 5
    fake.on("GET", "/api/v3/ticker/price", [])
    assert client.public("spot", "/api/v3/ticker/price") == []


def test_symbol_lists_ask_binance_for_the_small_answer(exchange):
    """The unfiltered spot list is 18 MB; these two documented flags make it 2.6 MB."""
    fake, _ = exchange
    client = bc.BinanceClient("demo")

    client.symbol_list("spot")
    client.rules("spot", "BTCUSDT")

    listing, one = fake.sent("GET", "/api/v3/exchangeInfo")
    assert listing.params == {"showPermissionSets": "false", "symbolStatus": "TRADING"}
    assert one.params == {"symbol": "BTCUSDT", "showPermissionSets": "false"}


def _entry_with_filter(**replacement):
    entry = symbol_entry()
    entry["filters"] = [f for f in entry["filters"] if f["filterType"] != replacement["filterType"]] + [replacement]
    return entry


@pytest.mark.parametrize(
    "side, kind, expected",
    [
        ("SELL", "STOP_LOSS", (50, 1000)),  # sits below the market
        ("BUY", "TAKE_PROFIT", (50, 1000)),
        ("BUY", "STOP_LOSS", (10, 2000)),  # sits above the market
        ("SELL", "TAKE_PROFIT_LIMIT", (10, 2000)),
    ],
)
def test_trailing_distance_limits_are_kept_per_direction(side, kind, expected):
    """Binance sets one range for orders above the market and another for orders below it."""
    rules = bc.SymbolRules.from_exchange_info(
        _entry_with_filter(
            filterType="TRAILING_DELTA",
            minTrailingAboveDelta=10, maxTrailingAboveDelta=2000,
            minTrailingBelowDelta=50, maxTrailingBelowDelta=1000,
        ),
        "spot",
    )

    assert rules.trailing_range(side, kind) == expected


def test_the_open_order_caps_and_the_price_band_are_read_from_the_symbol():
    rules = bc.SymbolRules.from_exchange_info(symbol_entry(), "spot")

    assert (rules.max_orders, rules.max_algo_orders, rules.max_order_lists, rules.max_amends) == (200, 5, 20, 10)
    assert rules.buy_price_band == (Decimal("0.5"), Decimal("1.2"))
    assert rules.sell_price_band == (Decimal("0.8"), Decimal("2"))
    assert rules.average_price_minutes == 5


def test_a_symbol_without_those_filters_reads_as_no_cap():
    entry = symbol_entry()
    entry["filters"] = [f for f in entry["filters"] if not f["filterType"].startswith(("MAX_NUM", "PERCENT", "TRAILING"))]

    rules = bc.SymbolRules.from_exchange_info(entry, "spot")

    assert (rules.max_orders, rules.max_algo_orders, rules.max_order_lists, rules.max_amends) == (0, 0, 0, 0)
    assert rules.buy_price_band == rules.sell_price_band == (Decimal(0), Decimal(0))
    assert rules.trailing_range("SELL", "STOP_LOSS") == (0, 0)


def test_a_cancelled_exit_leg_that_never_got_a_size_does_not_read_as_quantity_zero():
    """Seen on the demo exchange: cancelling a list before its entry fills returns the exits with origQty 0."""
    leg = {
        "symbol": "BTCUSDT", "orderId": 12, "orderListId": 31, "origClientOrderId": "nym-sl-0123456789abcdef0123",
        "price": "0.00000000", "origQty": "0.00000000", "executedQty": "0.00000000", "cummulativeQuoteQty": "0.00000000",
        "status": "CANCELED", "type": "STOP_LOSS", "side": "SELL", "stopPrice": "40318.00000000",
    }

    line = bc.describe_order(leg)

    assert "quantity 0" not in line
    assert "no quantity (its entry never filled), trigger 40318, status CANCELED, order list 31 (stop loss leg)" in line
    # An order outside a list that reports zero is shown as it is.
    assert "quantity 0," in bc.describe_order({**leg, "orderListId": -1})
