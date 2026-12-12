"""An in-memory Binance for the ``binance_*`` tool tests.

It stands in at the network boundary: the tools' real client code builds and
signs each request, and this answers it. Tests assert on what arrived (host,
path, parameters) and on what the tool returned, never on client internals.

The fake verifies every signed request the way Binance does: it recomputes the
HMAC over the raw query string exactly as it came off the wire, and answers
``-1022`` when it does not match. So a signing bug fails every signed test
instead of hiding behind a permissive stub.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qsl

import httpx

API_KEY = "test-api-key"
API_SECRET = "test-api-secret"
ALICE = {"configurable": {"user_id": "alice"}}

LIVE_HOST = "api.binance.com"
DEMO_HOST = "demo-api.binance.com"
TESTNET_HOST = "testnet.binance.vision"
LIVE_FUTURES_HOST = "fapi.binance.com"
DEMO_FUTURES_HOST = "demo-fapi.binance.com"


def symbol_entry(symbol: str = "BTCUSDT", base: str = "BTC", quote: str = "USDT", **overrides: Any) -> dict[str, Any]:
    """One spot ``exchangeInfo`` symbol, shaped like the live BTCUSDT entry."""
    entry: dict[str, Any] = {
        "symbol": symbol,
        "status": "TRADING",
        "baseAsset": base,
        "quoteAsset": quote,
        "orderTypes": [
            "LIMIT", "LIMIT_MAKER", "MARKET", "STOP_LOSS", "STOP_LOSS_LIMIT", "TAKE_PROFIT", "TAKE_PROFIT_LIMIT",
        ],
        "ocoAllowed": True,
        "otoAllowed": True,
        "opoAllowed": True,
        "quoteOrderQtyMarketAllowed": True,
        "allowTrailingStop": True,
        "cancelReplaceAllowed": True,
        "amendAllowed": True,
        "filters": [
            {"filterType": "PRICE_FILTER", "minPrice": "0.01000000", "maxPrice": "1000000.00000000", "tickSize": "0.01000000"},
            {"filterType": "LOT_SIZE", "minQty": "0.00001000", "maxQty": "9000.00000000", "stepSize": "0.00001000"},
            {"filterType": "MARKET_LOT_SIZE", "minQty": "0.00000000", "maxQty": "100.00000000", "stepSize": "0.00000000"},
            {
                "filterType": "TRAILING_DELTA",
                "minTrailingAboveDelta": 10, "maxTrailingAboveDelta": 2000,
                "minTrailingBelowDelta": 10, "maxTrailingBelowDelta": 2000,
            },
            {
                "filterType": "PERCENT_PRICE_BY_SIDE",
                "bidMultiplierUp": "1.2", "bidMultiplierDown": "0.5",
                "askMultiplierUp": "2", "askMultiplierDown": "0.8", "avgPriceMins": 5,
            },
            {"filterType": "NOTIONAL", "minNotional": "5.00000000", "applyMinToMarket": True, "maxNotional": "9000000.00000000"},
            {"filterType": "MAX_NUM_ORDERS", "maxNumOrders": 200},
            {"filterType": "MAX_NUM_ORDER_LISTS", "maxNumOrderLists": 20},
            {"filterType": "MAX_NUM_ALGO_ORDERS", "maxNumAlgoOrders": 5},
            {"filterType": "MAX_NUM_ORDER_AMENDS", "maxNumOrderAmends": 10},
        ],
    }
    entry.update(overrides)
    return entry


_PRICED = ("LIMIT", "LIMIT_MAKER", "STOP_LOSS_LIMIT", "TAKE_PROFIT_LIMIT")
_TIMED = ("LIMIT", "STOP_LOSS_LIMIT", "TAKE_PROFIT_LIMIT")
_WORKING = ("NEW", "PARTIALLY_FILLED", "PENDING_NEW", "PENDING_CANCEL")
_ORDER_PATHS = ("/api/v3/order", "/api/v3/order/test", "/api/v3/order/cancelReplace")


def _leg_problem(params: dict[str, str], prefix: str, kind: str) -> Optional[tuple[int, str]]:
    """Binance's per-type parameter rules for one order, or one leg of a list."""

    def name(base: str) -> str:
        return f"{prefix}{base[0].upper()}{base[1:]}" if prefix else base

    def missing(parameter: str) -> tuple[int, str]:
        return -1102, f"Mandatory parameter '{parameter}' was not sent, was empty/null, or malformed."

    def unwanted(parameter: str) -> tuple[int, str]:
        return -1106, f"Parameter '{parameter}' sent when not required."

    if kind in _PRICED and name("price") not in params:
        return missing(name("price"))
    if kind not in _PRICED and name("price") in params:
        return unwanted(name("price"))
    if kind in _TIMED and name("timeInForce") not in params:
        return missing(name("timeInForce"))
    if kind not in _TIMED and name("timeInForce") in params:
        return unwanted(name("timeInForce"))
    triggered = kind.startswith(("STOP_LOSS", "TAKE_PROFIT"))
    if triggered and name("stopPrice") not in params and name("trailingDelta") not in params:
        return missing(name("stopPrice"))
    if not triggered and name("stopPrice") in params:
        return unwanted(name("stopPrice"))
    return None


def parameter_problem(method: str, path: str, params: dict[str, str]) -> Optional[tuple[int, str]]:
    """What Binance rejects before it looks at the order: a missing or surplus parameter.

    Without this every placement test would pass with a mandatory parameter
    dropped, because a route that answers "accepted" accepts anything.
    """
    if method != "POST":
        return None

    def first_missing(*names: str) -> Optional[tuple[int, str]]:
        for parameter in names:
            if parameter not in params:
                return -1102, f"Mandatory parameter '{parameter}' was not sent, was empty/null, or malformed."
        return None

    if path in _ORDER_PATHS:
        problem = first_missing("symbol", "side", "type")
        if problem is None and path.endswith("cancelReplace"):
            problem = first_missing("cancelReplaceMode")
            if problem is None and "cancelOrderId" not in params and "cancelOrigClientOrderId" not in params:
                problem = first_missing("cancelOrderId")
        if problem:
            return problem
        kind = params["type"]
        if kind == "MARKET":
            return first_missing("quantity") if "quoteOrderQty" not in params else _leg_problem(params, "", kind)
        return first_missing("quantity") or _leg_problem(params, "", kind)
    if path == "/api/v3/orderList/oco":
        return (
            first_missing("symbol", "side", "quantity", "aboveType", "belowType")
            or _leg_problem(params, "above", params["aboveType"])
            or _leg_problem(params, "below", params["belowType"])
        )
    if path.startswith("/api/v3/orderList/"):
        shape = path.rsplit("/", 1)[-1]  # oto, otoco, opo, opoco
        problem = first_missing("symbol", "workingType", "workingSide", "workingPrice", "workingQuantity", "pendingSide")
        if problem is None and shape in ("oto", "otoco"):
            problem = first_missing("pendingQuantity")
        if problem is None and params["workingType"] == "LIMIT":
            problem = first_missing("workingTimeInForce")
        if problem:
            return problem
        if shape in ("oto", "opo"):
            return first_missing("pendingType") or _leg_problem(params, "pending", params["pendingType"])
        return (
            first_missing("pendingAboveType")
            or _leg_problem(params, "pendingAbove", params["pendingAboveType"])
            or ("pendingBelowType" in params and _leg_problem(params, "pendingBelow", params["pendingBelowType"]))
            or None
        )
    return None


class seq(list):
    """Route responses to hand out in order; the last one repeats.

    A distinct type because a plain list is a legitimate JSON body (an empty
    open-orders answer is ``[]``).
    """

    def __init__(self, *responses: Any) -> None:
        super().__init__(responses)


@dataclass
class Call:
    method: str
    host: str
    path: str
    params: dict[str, str]
    headers: dict[str, str]


@dataclass
class FakeBinance:
    """Routes are keyed by (METHOD, path). A route value is a JSON body, a
    ``(status, body)`` pair or ``(status, body, headers)`` triple (a ``str``
    body is sent as plain text), an exception to raise as a transport failure, a
    callable taking the :class:`Call`, or a :class:`seq` of those consumed in
    order."""

    secret: str = API_SECRET
    last_price: str = "50000.00"
    symbols: list[dict[str, Any]] = field(default_factory=lambda: [symbol_entry()])
    calls: list[Call] = field(default_factory=list)
    routes: dict[tuple[str, str], Any] = field(default_factory=dict)
    balances: list[dict[str, str]] = field(
        default_factory=lambda: [
            {"asset": "USDT", "free": "1000.00000000", "locked": "0.00000000"},
            {"asset": "BTC", "free": "0.12345678", "locked": "0.01000000"},
        ]
    )
    #: One-minute candles as Binance rows ``[open_time_ms, open, high, low,
    #: close, ...]``, oldest first, served on the spot and futures klines paths.
    candles: list[list[Any]] = field(default_factory=list)
    #: The account's orders, any status, oldest first. When set, the three
    #: order-reading routes answer from it the way Binance does.
    orders: list[dict[str, Any]] = field(default_factory=list)

    def on(self, method: str, path: str, response: Any) -> None:
        self.routes[(method, path)] = response

    def sent(self, method: Optional[str] = None, path: Optional[str] = None) -> list[Call]:
        return [
            call
            for call in self.calls
            if (method is None or call.method == method) and (path is None or call.path == path)
        ]

    # -- defaults: enough of Binance for an order tool to get to its POST --

    def _default(self, call: Call) -> Any:
        if call.path in ("/api/v3/time", "/fapi/v1/time"):
            import time

            return {"serverTime": int(time.time() * 1000)}
        if call.path == "/api/v3/exchangeInfo":
            wanted = call.params.get("symbol")
            found = [entry for entry in self.symbols if wanted in (None, entry["symbol"])]
            if wanted and not found:
                return 400, {"code": -1121, "msg": "Invalid symbol."}
            return {"symbols": found}
        if call.path == "/api/v3/ticker/price":
            if "symbol" in call.params:
                return {"symbol": call.params["symbol"], "price": self.last_price}
            return [{"symbol": entry["symbol"], "price": self.last_price} for entry in self.symbols]
        if call.path == "/api/v3/avgPrice":
            return {"mins": 5, "price": self.last_price}
        if call.path == "/api/v3/account":
            return {
                "canTrade": True,
                "commissionRates": {"maker": "0.00100000", "taker": "0.00100000"},
                "balances": self.balances,
            }
        if call.path in ("/api/v3/klines", "/fapi/v1/klines"):
            # Binance's rule, which a caller must not get wrong: startTime
            # selects candles that OPEN at or after it and the answer is the
            # first ``limit`` of those; with no startTime it is the latest.
            limit = int(call.params.get("limit", 500))
            if "startTime" in call.params:
                start = int(call.params["startTime"])
                return [row for row in self.candles if int(row[0]) >= start][:limit]
            return self.candles[-limit:]
        if call.method == "GET" and call.path in ("/api/v3/openOrders", "/api/v3/allOrders", "/api/v3/order"):
            mine = [order for order in self.orders if order["symbol"] == call.params.get("symbol", order["symbol"])]
            if call.path == "/api/v3/openOrders":
                return [order for order in mine if order["status"] in _WORKING]
            if call.path == "/api/v3/order":
                found = [order for order in mine if str(order["orderId"]) == call.params.get("orderId")]
                return found[0] if found else (400, {"code": -2013, "msg": "Order does not exist."})
            limit = int(call.params.get("limit", 500))
            if "orderId" in call.params:
                return [order for order in mine if order["orderId"] >= int(call.params["orderId"])][:limit]
            return mine[-limit:]
        return 404, {"code": -1, "msg": f"no fake route for {call.method} {call.path}"}

    def _resolve(self, call: Call) -> Any:
        route = self.routes.get((call.method, call.path))
        if route is None:
            return self._default(call)
        if isinstance(route, seq):
            route = route.pop(0) if len(route) > 1 else route[0]
        if callable(route):
            route = route(call)
        return route

    def handler(self, request: httpx.Request) -> httpx.Response:
        raw_query = request.url.query.decode()
        params = dict(parse_qsl(raw_query, keep_blank_values=True))
        call = Call(
            method=request.method,
            host=request.url.host,
            path=request.url.path,
            params=params,
            headers={key.lower(): value for key, value in request.headers.items()},
        )
        self.calls.append(call)
        if "signature" in params:
            payload, _, signature = raw_query.rpartition("&signature=")
            expected = hmac.new(self.secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
            if self.secret and signature != expected:
                return httpx.Response(400, json={"code": -1022, "msg": "Signature for this request is not valid."})
        problem = parameter_problem(call.method, call.path, params)
        if problem is not None:
            return httpx.Response(400, json={"code": problem[0], "msg": problem[1]})
        outcome = self._resolve(call)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, tuple):
            status, body, *rest = outcome
            headers = rest[0] if rest else None
            if isinstance(body, (dict, list)):
                return httpx.Response(status, json=body, headers=headers)
            return httpx.Response(status, text=str(body), headers=headers)
        return httpx.Response(200, content=json.dumps(outcome), headers={"content-type": "application/json"})


def install(monkeypatch, fake: Optional[FakeBinance] = None) -> FakeBinance:
    """Point the Binance client at ``fake`` and start from empty caches."""
    from nymeria.tools import binance_client

    fake = fake or FakeBinance()

    def build_client(**_kwargs: Any) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(fake.handler))

    def send(client: httpx.Client, method: str, url: str, **kwargs: Any) -> httpx.Response:
        return client.request(method, url, **kwargs)

    monkeypatch.setattr(binance_client, "_http_client", build_client)
    monkeypatch.setattr(binance_client, "_request_with_policy", send)
    for name in ("_RULES_CACHE", "_SYMBOL_LIST_CACHE", "_TIME_OFFSETS", "_COOLDOWNS"):
        monkeypatch.setattr(binance_client, name, {})
    # The order-events trigger source keeps a resolved credential for a few
    # minutes; one test's key must not serve the next test's check.
    from nymeria.triggers.sources import binance_orders_source

    monkeypatch.setattr(binance_orders_source, "_CREDENTIALS", {})
    return fake


def setup(tmp_path, monkeypatch) -> tuple[FakeBinance, Any]:
    """A fake exchange plus an empty vault holding the ``alice`` account."""
    from _service_integration_helpers import bind_vault_repo, make_vault_repo  # type: ignore[import-not-found]

    repo = make_vault_repo(tmp_path, monkeypatch)
    bind_vault_repo(monkeypatch, repo)
    return install(monkeypatch), repo


def save_credential(
    repo: Any,
    *,
    provider: str = "binance_demo",
    owner: Optional[str] = "alice",
    fields: Optional[dict[str, str]] = None,
    name: str = "Binance",
) -> Any:
    """Save a Binance credential. ``owner=None`` makes it system-owned."""
    return repo.create_credential(
        owner_type="user" if owner else "system",
        owner_user_id=owner,
        name=name,
        provider=provider,
        kind="api_key",
        allowed_targets=["native_tool:*"],
        secret_fields=fields if fields is not None else {"api_key": API_KEY, "api_secret": API_SECRET},
        created_by_user_id=owner or "alice",
    )

