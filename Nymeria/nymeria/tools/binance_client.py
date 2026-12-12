"""Binance REST client shared by the ``binance_*`` tools and trigger sources.

Not a tool module: it registers no ``ToolGroup``. It owns everything the tool
families have in common, so each of them stays a thin description of one job:

* the HOST TABLE. Three accounts (``live``, ``demo``, ``testnet``) map to
  module-constant Binance hosts. No argument, credential field or setting can
  name a host, so a request cannot be steered off Binance and a paper-money
  call cannot reach the production exchange (or the reverse).
* credentials. One vault provider per account, every field from ONE record,
  and only a record the calling user OWNS. There is deliberately no settings
  or environment fallback and no system-owned record: on a shared instance an
  operator-wide exchange key would let any user who binds the tools trade the
  operator's account.
* signing (HMAC-SHA256 and Ed25519). Binance verifies the percent-encoded
  payload, so the string that is signed is byte-for-byte the query string on
  the wire.
* the unknown-outcome rule. A timeout or a 5xx on an order placement does not
  mean the order failed. ``BinanceError.unknown_outcome`` marks those, and
  callers resolve them by looking the order up by its client order id; nothing
  here retries a request that may already have executed.
* exchange rules. Tick size, step size and minimum order value per symbol,
  cached, with Decimal arithmetic throughout (a float cannot hold 0.00001
  steps without drift).

Module-level caches follow the reload-survivable contract
(``registry.py::_TOOL_GROUPS``, #277): they reuse the existing dict across an
``importlib.reload`` instead of rebinding to an empty one.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import logging
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional
from urllib.parse import quote

from langchain_core.runnables import RunnableConfig

from ..core.http_policy import policy_http_client as _http_client
from .credential_registry import (
    CredentialFieldGroup,
    ProviderCredentialSpec,
    register_provider_spec,
)
from .service_integration_base import request_with_policy as _request_with_policy

logger = logging.getLogger(__name__)

ACCOUNTS = ("live", "demo", "testnet")
MARKETS = ("spot", "futures")

# The only hosts a Binance request can go to. ``testnet`` is the Spot Testnet
# (independent order books, wiped about monthly); it has no futures.
_HOSTS: dict[str, dict[str, str]] = {
    "live": {
        "spot": "https://api.binance.com",
        "futures": "https://fapi.binance.com",
    },
    "demo": {
        "spot": "https://demo-api.binance.com",
        "futures": "https://demo-fapi.binance.com",
    },
    "testnet": {
        "spot": "https://testnet.binance.vision",
    },
}

_TIME_PATH = {"spot": "/api/v3/time", "futures": "/fapi/v1/time"}
_EXCHANGE_INFO_PATH = {"spot": "/api/v3/exchangeInfo", "futures": "/fapi/v1/exchangeInfo"}

_HTTP_TIMEOUT = 15.0
_RULES_TTL_SECONDS = 600.0
_SYMBOL_LIST_TTL_SECONDS = 3600.0
_TIME_OFFSET_TTL_SECONDS = 600.0

_cache_lock = globals().get("_cache_lock") or threading.Lock()
_RULES_CACHE: dict[tuple[str, str, str], tuple["SymbolRules", float]] = globals().get(
    "_RULES_CACHE", {}
)
_SYMBOL_LIST_CACHE: dict[tuple[str, str], tuple[list[dict[str, str]], float]] = globals().get(
    "_SYMBOL_LIST_CACHE", {}
)
_TIME_OFFSETS: dict[str, tuple[int, float]] = globals().get("_TIME_OFFSETS", {})
# host -> monotonic time before which Binance told this server not to call it.
_COOLDOWNS: dict[str, float] = globals().get("_COOLDOWNS", {})
# Without a Retry-After header: long enough to stop a loop, short enough to
# cost little if Binance simply forgot the header.
_DEFAULT_COOLDOWN_SECONDS = {429: 10, 418: 120}
_now = time.monotonic


#: The tools that sign requests, so need a credential. The live provider
#: claims them by name; the market-data tools are public and claim nothing,
#: which is what keeps "needs a credential" hints off them. A new signed
#: Binance tool must be added here (tests/test_binance_client.py gates it).
SIGNED_TOOL_NAMES = (
    "binance_account",
    "binance_orders",
    "binance_trades",
    "binance_spot_order",
    "binance_cancel_orders",
    "binance_modify_order",
)


def _account_spec(
    account: str, provider: str, display_name: str, aliases: tuple[str, ...]
) -> ProviderCredentialSpec:
    # The live provider owns the tools; demo and testnet are its account
    # variants, selected by the call's ``account`` argument, so credential
    # guidance names the account a failing call actually used.
    live = account == "live"
    return register_provider_spec(
        ProviderCredentialSpec(
            provider=provider,
            aliases=aliases,
            tools=SIGNED_TOOL_NAMES if live else (),
            variant_of="" if live else "binance_live",
            variant_arg=() if live else ("account", account),
            groups=(
                CredentialFieldGroup(role="api_key", names=("api_key", "apiKey", "key")),
                # One of the two below authenticates: api_secret for an HMAC
                # key, private_key (PEM) for an Ed25519 key. Neither alone is
                # required, so both are optional and resolve_credential checks
                # that one is present.
                CredentialFieldGroup(
                    role="api_secret",
                    names=("api_secret", "secret_key", "apiSecret", "secret"),
                    required=False,
                ),
                CredentialFieldGroup(
                    role="private_key",
                    names=("private_key", "private_key_pem", "ed25519_private_key"),
                    required=False,
                ),
            ),
            hint_fields=("api_key", "api_secret"),
            display_name=display_name,
        )
    )


_SPECS: dict[str, ProviderCredentialSpec] = {
    "live": _account_spec("live", "binance_live", "Binance (live, real money)", ("binance",)),
    "demo": _account_spec("demo", "binance_demo", "Binance Demo Trading (paper money)", ("binance_paper",)),
    "testnet": _account_spec("testnet", "binance_testnet", "Binance Spot Testnet (paper money)", ()),
}

_KEY_SOURCE = {
    "live": (
        "Create the key in Binance API Management with trading enabled and "
        "withdrawals DISABLED."
    ),
    "demo": (
        "Create the key at demo.binance.com (API Management). Demo keys are "
        "separate from live keys and hold paper money only."
    ),
    "testnet": (
        "Create the key at testnet.binance.vision (GitHub login). Testnet "
        "prices are not real market prices and balances are wiped about monthly."
    ),
}


def account_stamp(account: str) -> str:
    """The marker every signed tool result starts with: which money it touched."""
    return f"[{account.upper()}]"


def tool_errors(fn: Callable[..., str]) -> Callable[..., str]:
    """The shared fail-soft envelope for every ``binance_*`` tool body.

    Sits directly under ``@tool`` (innermost), so LangChain still reads the
    wrapped function's signature and docstring. Every failure becomes an
    ``[Error]:`` string; when the call named an ``account``, the stamp follows
    so a refusal is as unambiguous about which money it concerned as a success.
    Expected refusals (a local order check, a missing credential, an exchange
    rejection) carry their own complete message and are not logged as faults.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> str:
        account = str(kwargs.get("account") or "").strip().lower()
        prefix = f"[Error]: {account_stamp(account)} " if account in ACCOUNTS else "[Error]: "
        try:
            return fn(*args, **kwargs)
        except (OrderRefused, BinanceSetupError, BinanceError) as exc:
            return f"{prefix}{exc}"
        except Exception as exc:
            logger.exception("%s failed", fn.__name__)
            return f"{prefix}{fn.__name__} failed: {exc}"

    return wrapper


class BinanceSetupError(LookupError):
    """No usable credential for the account (the message says what to save)."""


class OrderRefused(ValueError):
    """An order failed a local check, so nothing was sent (the message names the rule)."""


class BinanceError(Exception):
    """A Binance request that did not return a result.

    ``unknown_outcome`` is the field callers must not ignore: True means the
    request may have been processed (timeout, connection loss, 5xx, -1007), so
    a state-changing call has to be looked up, never repeated.
    """

    def __init__(
        self,
        message: str,
        *,
        code: Optional[int] = None,
        status: Optional[int] = None,
        unknown_outcome: bool = False,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.unknown_outcome = unknown_outcome
        #: The error body's ``data`` object, when Binance sends one. A failed
        #: cancel-replace reports there which half (cancel, new order) failed.
        self.data = data


# What to do about the errors a user can actually fix. Binance's own message is
# always shown first; these add the cause it does not spell out.
_ERROR_HINTS: dict[int, str] = {
    -1003: "Rate limit hit. Wait before calling again; repeated calls while limited lead to an IP ban.",
    -1013: "The order broke one of the symbol's trading rules. binance_symbol_info shows them.",
    -1021: "The request timestamp was outside Binance's accepted window (clock drift on this server).",
    -1022: "Signature rejected: the saved api_secret or private_key does not belong to the saved api_key.",
    -1121: 'Unknown symbol. Symbols are written without a separator, for example "BTCUSDT"; binance_symbol_info(search=...) finds them.',
    -2010: "The exchange rejected the order (the message above is its reason).",
    -2011: "Nothing to cancel: the order is unknown, already filled, or already cancelled.",
    -2013: "No such order on this symbol for this account.",
    -2014: "The saved api_key is malformed.",
    -2015: (
        "Binance rejected the key. Usual causes: the key is for a different account type "
        "(live keys do not work on demo or testnet, and the reverse); the key lacks the "
        "permission for this action; or the key is IP-restricted and this server's address "
        "is not on its list."
    ),
}


def _error_from_response(status: int, body: Any, text: str) -> BinanceError:
    code: Optional[int] = None
    message = ""
    if isinstance(body, dict):
        raw_code = body.get("code")
        if isinstance(raw_code, int):
            code = raw_code
        message = str(body.get("msg") or "")
    if not message:
        message = text.strip()[:300] or f"HTTP {status}"
    parts = [f"Binance error {code}: {message}" if code is not None else f"Binance HTTP {status}: {message}"]
    if status == 451:
        parts.append("Binance does not serve this API to this server's location or this account's region.")
    elif status in (418, 429):
        parts.append(_ERROR_HINTS[-1003])
    elif code in _ERROR_HINTS:
        parts.append(_ERROR_HINTS[code])
    # 5xx, -1006 ("execution status unknown") and -1007 (backend timeout) mean
    # "the request reached Binance and its fate is unknown", whatever the status.
    unknown = status >= 500 or code in (-1006, -1007)
    if unknown:
        parts.append("The outcome is UNKNOWN: the request may have been processed.")
    data = body.get("data") if isinstance(body, dict) else None
    return BinanceError(" ".join(parts), code=code, status=status, unknown_outcome=unknown, data=data)


@dataclass(frozen=True)
class BinanceCredential:
    api_key: str
    api_secret: str = ""
    private_key_pem: str = ""

    def sign(self, payload: str) -> str:
        """The ``signature`` value for ``payload``, ready to append to the query."""
        if self.private_key_pem:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

            try:
                key = serialization.load_pem_private_key(self.private_key_pem.encode(), password=None)
            except (TypeError, ValueError):
                # The library's own message is about ASN.1; say what to save.
                raise BinanceSetupError(
                    "The saved private_key could not be read as a PEM private key. Save an Ed25519 "
                    "private key in PEM form (unencrypted), or use api_secret for an HMAC key."
                ) from None
            if not isinstance(key, Ed25519PrivateKey):
                raise BinanceSetupError(
                    "The saved private_key is not an Ed25519 key. Save an Ed25519 private "
                    "key in PEM form, or use api_secret for an HMAC key."
                )
            return quote(base64.b64encode(key.sign(payload.encode())).decode(), safe="")
        return hmac.new(self.api_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _setup_hint(account: str) -> str:
    spec = _SPECS[account]
    return (
        f'In Settings > Connections save a credential with provider "{spec.provider}", '
        'fields "api_key" and "api_secret" (or "private_key" holding the PEM of an Ed25519 '
        f'key instead of api_secret), and allowed target "native_tool:*". {_KEY_SOURCE[account]}'
    )


def resolve_credential(
    account: str, *, tool_name: str, config: Optional[RunnableConfig]
) -> BinanceCredential:
    """The calling user's own credential for ``account``, every field from one record.

    One record is CHOSEN first, among records the caller owns, and every field
    is then read from it. The generic per-field lookup is deliberately not
    used here: it re-ranks candidates on every call (by last use), so two
    records for one account made the key and the secret come from different
    records on alternate calls, and it lets a shared (system-owned) record
    outrank the caller's own. For a credential that moves money the choice
    has to be the same every time, and never a matter of which was read last.

    Raises :class:`BinanceSetupError` when the call carries no user identity,
    when nothing usable is saved, when the only match is system-owned (see
    the module docstring for why a shared key is refused), or when two of the
    caller's records could equally serve the call.
    """
    from ..core.credential_vault import (
        CredentialAccessDenied,
        CredentialSecretUnavailable,
        get_credential_vault_repo,
    )
    from .native_credentials import NATIVE_TOOL_TARGET_TYPE, _target_score, provider_candidates

    spec = _SPECS[account]
    # Not get_user_id(): that reads a missing identity as "default", the
    # owner account on most instances. An unidentified call trades nobody's.
    user_id = str(((config or {}).get("configurable") or {}).get("user_id") or "").strip()
    if not user_id:
        raise BinanceSetupError(
            "This call carries no user identity, so no Binance credential can be chosen for it."
        )
    repo = get_credential_vault_repo()
    providers = provider_candidates(spec.provider, spec.aliases)
    matching = [
        record
        for record in repo.list_credentials(owner_user_id=user_id, include_system=True)
        if record.provider in providers and record.status == "active"
    ]
    bound_ids = {
        str(row["credential_id"])
        for row in repo.list_bindings()
        if row.get("target_type") == NATIVE_TOOL_TARGET_TYPE and row.get("target_id") in {tool_name, "*"}
    }
    key_names, secret_names, pem_names = (spec.group(role) for role in ("api_key", "api_secret", "private_key"))

    def usable(record: Any) -> bool:
        held = set(record.secret_fields or ())
        return bool(
            held & set(key_names)
            and held & (set(secret_names) | set(pem_names))
            and _target_score(record, tool_name, bound_ids) < 100
        )

    owned = [
        record
        for record in matching
        if record.owner_type == "user" and record.owner_user_id == user_id and usable(record)
    ]
    if not owned:
        if any(record.owner_type != "user" for record in matching):
            raise BinanceSetupError(
                f'The saved "{spec.provider}" credential is shared (system-owned), and an exchange key '
                "is only ever used for the user who owns it. Save the key as your own credential "
                "in Settings > Connections."
            )
        raise BinanceSetupError(f"No usable Binance {account} credential is saved. {_setup_hint(account)}")
    # The most specific grant wins (a binding, then this tool by name, then
    # the wildcard), which is what lets a read-only key serve the read tools
    # and a trading key the order tools. A tie is refused, never broken.
    best = min(_target_score(record, tool_name, bound_ids) for record in owned)
    chosen = [record for record in owned if _target_score(record, tool_name, bound_ids) == best]
    if len(chosen) > 1:
        names = ", ".join(f'"{record.name}"' for record in chosen)
        raise BinanceSetupError(
            f'{len(chosen)} saved "{spec.provider}" records could each serve this call ({names}). '
            "Keep one active (disable or delete the others in Settings > Connections): an order "
            "must never go to an account picked by chance."
        )
    record = chosen[0]

    def read(names: tuple[str, ...]) -> str:
        for field_name in names:
            if field_name not in (record.secret_fields or ()):
                continue
            try:
                value = repo.get_secret_field(
                    record.id,
                    field_name,
                    actor=user_id,
                    target_type=NATIVE_TOOL_TARGET_TYPE,
                    target_id=tool_name,
                )
            except (CredentialAccessDenied, CredentialSecretUnavailable):
                continue
            if value:
                return value
        return ""

    api_key, api_secret, private_key = read(key_names).strip(), read(secret_names).strip(), read(pem_names)
    if not api_key or not (api_secret or private_key):
        raise BinanceSetupError(f"No usable Binance {account} credential is saved. {_setup_hint(account)}")
    return BinanceCredential(api_key=api_key, api_secret=api_secret, private_key_pem=private_key)


def _wire(value: Any) -> str:
    """One parameter value as Binance expects it on the wire."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Decimal):
        return fmt(value)
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, separators=(",", ":"))
    return str(value)


def encode_params(params: Optional[dict[str, Any]]) -> str:
    """Percent-encoded query string, skipping unset values, in insertion order."""
    return "&".join(
        f"{quote(str(key), safe='')}={quote(_wire(value), safe='')}"
        for key, value in (params or {}).items()
        if value is not None and value != ""
    )


_ROLE_LABELS = {"entry": "entry", "tp": "take profit", "sl": "stop loss", "order": ""}


def new_client_order_id(role: str = "order") -> str:
    """A client order id of ours, carrying the order's role in its bracket.

    It does two jobs. It is the handle that resolves an unknown outcome (look
    the order up by this id instead of re-sending it), and its role segment is
    how a later read or a trigger event says "the stop loss filled" without
    guessing from the order type.
    """
    if role not in _ROLE_LABELS:
        raise ValueError(f"unknown order role {role!r}")
    return f"nym-{role}-{uuid.uuid4().hex[:20]}"


def order_role_key(order: dict[str, Any]) -> str:
    """The role segment of one of our client order ids, else "order".

    ``origClientOrderId`` is read first: a cancel report and an amended order
    carry the order's own id there, and a fresh id Binance minted for the
    cancel or amend in ``clientOrderId``.
    """
    for field in ("origClientOrderId", "clientOrderId"):
        parts = str(order.get(field) or "").split("-")
        if len(parts) == 3 and parts[0] == "nym" and parts[1] in _ROLE_LABELS:
            return parts[1]
    return "order"


def order_role(order: dict[str, Any]) -> str:
    """"entry", "take profit", "stop loss" or "" for an order Binance returned.

    Our own client order id is authoritative. For a SELL placed elsewhere (the
    Binance app), the type is the best available signal. A BUY that waits for
    a price is an entry on spot (a breakout or a dip buy), so its type says
    nothing about being an exit.
    """
    key = order_role_key(order)
    if key != "order":
        return _ROLE_LABELS[key]
    if str(order.get("side") or "").upper() != "SELL":
        return ""
    kind = str(order.get("type") or order.get("origType") or "")
    if kind.startswith("STOP"):
        return "stop loss"
    if kind.startswith("TAKE_PROFIT"):
        return "take profit"
    return ""


def _cooldown_left(host: str) -> int:
    """Whole seconds this server must still wait before calling ``host`` (0 when free)."""
    with _cache_lock:
        until = _COOLDOWNS.get(host, 0.0)
    left = until - _now()
    return math.ceil(left) if left > 0 else 0


def _start_cooldown(host: str, status: int, retry_after: Optional[str]) -> int:
    """Record a 429 or 418 from ``host`` and return how many seconds to wait."""
    try:
        seconds = max(1, int(float(retry_after))) if retry_after else _DEFAULT_COOLDOWN_SECONDS[status]
    except (TypeError, ValueError):
        seconds = _DEFAULT_COOLDOWN_SECONDS[status]
    with _cache_lock:
        _COOLDOWNS[host] = max(_COOLDOWNS.get(host, 0.0), _now() + seconds)
    return seconds


def _duration(seconds: int) -> str:
    return f"{seconds} seconds" if seconds < 120 else f"about {round(seconds / 60)} minutes"


class BinanceClient:
    """Requests against one account's hosts. Cheap to build; holds no connection."""

    def __init__(self, account: str, credential: Optional[BinanceCredential] = None) -> None:
        if account not in _HOSTS:
            raise BinanceError(f'account must be one of {", ".join(ACCOUNTS)}, got {account!r}.')
        self.account = account
        self.credential = credential

    def host(self, market: str) -> str:
        hosts = _HOSTS[self.account]
        if market not in hosts:
            if market in MARKETS:
                raise BinanceError(
                    f'The {self.account} account has no {market} market. Paper-money '
                    f'{market} trading is on account="demo".'
                )
            raise BinanceError(f'market must be one of {", ".join(MARKETS)}, got {market!r}.')
        return hosts[market]

    # -- transport ---------------------------------------------------------

    def _send(self, method: str, url: str, headers: Optional[dict[str, str]] = None) -> Any:
        import httpx

        host = url.split("://", 1)[-1].split("/", 1)[0]
        wait = _cooldown_left(host)
        if wait > 0:
            # Binance bans an address that keeps calling after a 429, and
            # every user of this server shares the address.
            raise BinanceError(
                f"Binance told this server to stop calling {host} (rate limit): {_duration(wait)} left "
                "to wait. Nothing was sent. Calling sooner can get the server's address banned."
            )
        try:
            with _http_client(timeout=_HTTP_TIMEOUT) as client:
                response = _request_with_policy(client, method, url, headers=headers)
        except httpx.HTTPError as exc:
            # No response arrived, so for anything but a read we cannot know
            # whether Binance acted on the request.
            raise BinanceError(
                f"No response from Binance ({type(exc).__name__}). "
                + ("" if method == "GET" else "The outcome is UNKNOWN: the request may have been processed."),
                unknown_outcome=method != "GET",
            ) from exc
        except RuntimeError as exc:  # egress policy refusal, never sent
            # The policy's message quotes the URL, which for a signed request
            # carries the signature. Name the host and the reason only.
            reason = re.search(r"\(([a-z_]+)\)", str(exc))
            raise BinanceError(
                f"The request to {host} was not sent: this server's network policy refused it"
                + (f" ({reason.group(1)})." if reason else ".")
            ) from exc
        try:
            body: Any = response.json()
        except ValueError:
            body = None
        if response.status_code in _DEFAULT_COOLDOWN_SECONDS:
            wait = _start_cooldown(host, response.status_code, response.headers.get("Retry-After"))
            error = _error_from_response(response.status_code, body, response.text)
            raise BinanceError(
                f"{error} Wait {_duration(wait)} before calling Binance again.",
                code=error.code,
                status=error.status,
            )
        if response.status_code >= 400:
            raise _error_from_response(response.status_code, body, response.text)
        if body is None:
            raise BinanceError(
                f"Binance returned a non-JSON answer (HTTP {response.status_code})."
                + ("" if method == "GET" else " The outcome is UNKNOWN: the request may have been processed."),
                status=response.status_code,
                unknown_outcome=method != "GET",
            )
        return body

    def public(self, market: str, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        """An unsigned market-data GET."""
        query = encode_params(params)
        url = f"{self.host(market)}{path}" + (f"?{query}" if query else "")
        return self._send("GET", url)

    def _timestamp(self, market: str, *, refresh: bool = False) -> int:
        host = self.host(market)
        now = time.monotonic()
        with _cache_lock:
            cached = _TIME_OFFSETS.get(host)
        if refresh or cached is None or now - cached[1] > _TIME_OFFSET_TTL_SECONDS:
            # A failed sync keeps the offset already known (the local clock
            # only when there is none): a good offset must not be thrown away
            # because one time request was rate limited.
            offset = cached[0] if cached is not None else 0
            try:
                sent = time.time()
                server = int(self.public(market, _TIME_PATH[market])["serverTime"])
                received = time.time()
                offset = server - int((sent + received) / 2 * 1000)
            except (BinanceError, KeyError, TypeError, ValueError):
                logger.debug("Binance time sync failed for %s; keeping the previous offset", host)
            with _cache_lock:
                _TIME_OFFSETS[host] = (offset, now)
            cached = (offset, now)
        return int(time.time() * 1000) + cached[0]

    def signed(
        self, method: str, market: str, path: str, params: Optional[dict[str, Any]] = None
    ) -> Any:
        """A signed request. Parameters always travel in the query string.

        A ``-1021`` (timestamp outside the window) is a definitive rejection:
        Binance did not process the request. So it is safe, for orders too, to
        resynchronise the clock offset and send once more.
        """
        if self.credential is None:
            raise BinanceSetupError(f"No Binance {self.account} credential. {_setup_hint(self.account)}")
        base = f"{self.host(market)}{path}"
        headers = {"X-MBX-APIKEY": self.credential.api_key}
        for attempt in (0, 1):
            payload = encode_params({**(params or {}), "timestamp": self._timestamp(market, refresh=attempt == 1)})
            url = f"{base}?{payload}&signature={self.credential.sign(payload)}"
            try:
                return self._send(method, url, headers)
            except BinanceError as exc:
                if exc.code == -1021 and attempt == 0:
                    continue
                raise
        raise AssertionError("unreachable")  # pragma: no cover

    # -- exchange rules ----------------------------------------------------

    def rules(self, market: str, symbol: str) -> "SymbolRules":
        """Trading rules for ``symbol`` (cached about ten minutes)."""
        symbol = normalize_symbol(symbol)
        key = (self.account, market, symbol)
        now = time.monotonic()
        with _cache_lock:
            cached = _RULES_CACHE.get(key)
        if cached is not None and now - cached[1] < _RULES_TTL_SECONDS:
            return cached[0]
        if market == "spot":
            # permissionSets is a ~260-entry list per symbol that nothing here reads.
            info = self.public(
                market, _EXCHANGE_INFO_PATH[market], {"symbol": symbol, "showPermissionSets": "false"}
            )
            entries = info.get("symbols") or []
        else:
            # The futures endpoint takes no symbol filter, so this is the
            # whole list; cache every symbol from the one answer.
            entries = self.public(market, _EXCHANGE_INFO_PATH[market]).get("symbols") or []
        parsed = {entry["symbol"]: SymbolRules.from_exchange_info(entry, market) for entry in entries}
        with _cache_lock:
            for name, rules in parsed.items():
                _RULES_CACHE[(self.account, market, name)] = (rules, now)
        if symbol not in parsed:
            raise BinanceError(f"{symbol} is not a {market} symbol on Binance. {_ERROR_HINTS[-1121]}", code=-1121)
        return parsed[symbol]

    def symbol_list(self, market: str) -> list[dict[str, str]]:
        """Every symbol's name, assets and status (cached about an hour)."""
        key = (self.account, market)
        now = time.monotonic()
        with _cache_lock:
            cached = _SYMBOL_LIST_CACHE.get(key)
        if cached is not None and now - cached[1] < _SYMBOL_LIST_TTL_SECONDS:
            return cached[0]
        # Spot: 18 MB unfiltered, 2.6 MB with these two flags. The futures
        # endpoint takes neither.
        params = {"showPermissionSets": "false", "symbolStatus": "TRADING"} if market == "spot" else None
        entries = self.public(market, _EXCHANGE_INFO_PATH[market], params).get("symbols") or []
        listing = [
            {
                "symbol": str(entry.get("symbol", "")),
                "base": str(entry.get("baseAsset", "")),
                "quote": str(entry.get("quoteAsset", "")),
                "status": str(entry.get("status", "")),
                # Futures only: "PERPETUAL" or a dated delivery contract.
                "contract": str(entry.get("contractType", "")),
            }
            for entry in entries
        ]
        with _cache_lock:
            _SYMBOL_LIST_CACHE[key] = (listing, now)
        return listing


def client_for(
    account: str, *, tool_name: str, config: Optional[RunnableConfig], signed: bool = True
) -> BinanceClient:
    """A client for ``account``; with ``signed`` it carries the caller's credential."""
    account = str(account or "").strip().lower()
    if account not in _HOSTS:
        raise BinanceError(f'account must be one of {", ".join(ACCOUNTS)}, got {account!r}.')
    credential = resolve_credential(account, tool_name=tool_name, config=config) if signed else None
    return BinanceClient(account, credential)


# -- numbers ---------------------------------------------------------------


def normalize_symbol(symbol: str) -> str:
    """``"btc/usdt"``, ``"BTC-USDT"`` and ``"btcusdt"`` all mean ``BTCUSDT``."""
    cleaned = "".join(ch for ch in str(symbol or "").upper() if ch.isalnum())
    if not cleaned:
        raise OrderRefused('symbol is required, for example "BTCUSDT".')
    return cleaned


def to_decimal(value: Any, name: str) -> Decimal:
    """Parse a positive decimal argument, refusing anything else by name."""
    text = str(value if value is not None else "").strip()
    if "," in text:
        # "0,5" is half a coin to much of the world and "1,000" is a thousand
        # to the rest. Guessing either way can size an order ten or a thousand
        # times over, so neither is accepted.
        raise OrderRefused(
            f'{name} must use a dot for decimals and no thousands separators, such as "1250.5"; got {value!r}.'
        )
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        raise OrderRefused(f'{name} must be a number such as "0.5", got {value!r}.') from None
    if not number.is_finite() or number <= 0:
        raise OrderRefused(f"{name} must be greater than zero, got {value!r}.")
    # A Decimal happily holds 1e999999999, and step arithmetic on it would
    # allocate without bound. No price or quantity on an exchange is outside
    # this range.
    if number.adjusted() > 15 or number.adjusted() < -18:
        raise OrderRefused(f"{name} must be a number of ordinary size, got {value!r}.")
    # Decimal arithmetic keeps 28 significant digits; a longer number would be
    # rounded, possibly up, by the first division it meets.
    if len(number.as_tuple().digits) > 24:
        raise OrderRefused(f"{name} has more digits than any exchange uses, got {value!r}.")
    return number


def fmt(number: Any) -> str:
    """A decimal as plain digits: no exponent, no trailing zeros."""
    value = number if isinstance(number, Decimal) else Decimal(str(number))
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    """``value`` rounded DOWN to a multiple of ``step``. Exact: no division to round."""
    if step <= 0:
        return value
    return value - (value % step)


def _dec(raw: Any) -> Decimal:
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def _int(raw: Any) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class SymbolRules:
    """One symbol's trading rules, as the order checks need them."""

    symbol: str
    market: str
    status: str
    base: str
    quote: str
    tick_size: Decimal
    min_price: Decimal
    max_price: Decimal
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    market_step_size: Decimal
    market_max_qty: Decimal
    min_notional: Decimal
    min_notional_applies_to_market: bool
    order_types: frozenset[str]
    oco_allowed: bool
    oto_allowed: bool
    opo_allowed: bool
    quote_qty_market_allowed: bool
    trailing_allowed: bool
    cancel_replace_allowed: bool
    amend_allowed: bool
    #: (min, max) trailing distance in hundredths of a percent, for trigger
    #: orders that sit above the market and for those below it. (0, 0): none.
    trailing_above: tuple[int, int] = (0, 0)
    trailing_below: tuple[int, int] = (0, 0)
    #: Open-order caps per account on this symbol (0: not stated).
    max_orders: int = 0
    max_algo_orders: int = 0
    max_order_lists: int = 0
    max_amends: int = 0
    #: (lowest, highest) limit price as a multiple of the recent average price.
    buy_price_band: tuple[Decimal, Decimal] = (Decimal(0), Decimal(0))
    sell_price_band: tuple[Decimal, Decimal] = (Decimal(0), Decimal(0))
    average_price_minutes: int = 0

    @classmethod
    def from_exchange_info(cls, entry: dict[str, Any], market: str) -> "SymbolRules":
        filters = {f.get("filterType"): f for f in entry.get("filters") or [] if isinstance(f, dict)}
        price = filters.get("PRICE_FILTER", {})
        lot = filters.get("LOT_SIZE", {})
        market_lot = filters.get("MARKET_LOT_SIZE", {})
        trailing = filters.get("TRAILING_DELTA", {})
        # Spot calls it NOTIONAL (older symbols: MIN_NOTIONAL with
        # applyToMarket); futures calls it MIN_NOTIONAL with the value under
        # "notional" and applies it to every order type.
        notional = filters.get("NOTIONAL") or filters.get("MIN_NOTIONAL") or {}
        applies = notional.get("applyMinToMarket", notional.get("applyToMarket", True))
        band = filters.get("PERCENT_PRICE_BY_SIDE", {})

        def cap(filter_type: str, key: str) -> int:
            return _int(filters.get(filter_type, {}).get(key))

        return cls(
            symbol=str(entry.get("symbol", "")),
            market=market,
            status=str(entry.get("status", "")),
            base=str(entry.get("baseAsset", "")),
            quote=str(entry.get("quoteAsset", "")),
            tick_size=_dec(price.get("tickSize", 0)),
            min_price=_dec(price.get("minPrice", 0)),
            max_price=_dec(price.get("maxPrice", 0)),
            step_size=_dec(lot.get("stepSize", 0)),
            min_qty=_dec(lot.get("minQty", 0)),
            max_qty=_dec(lot.get("maxQty", 0)),
            market_step_size=_dec(market_lot.get("stepSize", 0)),
            market_max_qty=_dec(market_lot.get("maxQty", 0)),
            min_notional=_dec(notional.get("minNotional", notional.get("notional", 0))),
            min_notional_applies_to_market=bool(applies),
            order_types=frozenset(str(t) for t in entry.get("orderTypes") or ()),
            oco_allowed=bool(entry.get("ocoAllowed")),
            oto_allowed=bool(entry.get("otoAllowed")),
            opo_allowed=bool(entry.get("opoAllowed")),
            quote_qty_market_allowed=bool(entry.get("quoteOrderQtyMarketAllowed")),
            trailing_allowed=bool(entry.get("allowTrailingStop")),
            cancel_replace_allowed=bool(entry.get("cancelReplaceAllowed")),
            amend_allowed=bool(entry.get("amendAllowed")),
            trailing_above=(_int(trailing.get("minTrailingAboveDelta")), _int(trailing.get("maxTrailingAboveDelta"))),
            trailing_below=(_int(trailing.get("minTrailingBelowDelta")), _int(trailing.get("maxTrailingBelowDelta"))),
            max_orders=cap("MAX_NUM_ORDERS", "maxNumOrders"),
            max_algo_orders=cap("MAX_NUM_ALGO_ORDERS", "maxNumAlgoOrders"),
            max_order_lists=cap("MAX_NUM_ORDER_LISTS", "maxNumOrderLists"),
            max_amends=cap("MAX_NUM_ORDER_AMENDS", "maxNumOrderAmends"),
            buy_price_band=(_dec(band.get("bidMultiplierDown", 0)), _dec(band.get("bidMultiplierUp", 0))),
            sell_price_band=(_dec(band.get("askMultiplierDown", 0)), _dec(band.get("askMultiplierUp", 0))),
            average_price_minutes=_int(band.get("avgPriceMins")),
        )

    def trailing_range(self, side: str, kind: str) -> tuple[int, int]:
        """(min, max) trailing distance for a trailing order of ``kind`` on ``side``.

        Binance keeps one range for orders that sit above the market (a buy
        stop, a sell take profit) and another for those below it.
        """
        above = (side == "BUY") == kind.startswith("STOP_LOSS")
        return self.trailing_above if above else self.trailing_below

    # -- order checks: each refuses with the rule and the nearest valid value --

    def require_trading(self) -> None:
        if self.status != "TRADING":
            raise OrderRefused(f"{self.symbol} is not trading right now (status {self.status}).")

    def check_price(self, price: Decimal, name: str = "price") -> Decimal:
        """``price`` if it sits on the tick grid and inside the price range."""
        if self.tick_size > 0 and price % self.tick_size != 0:
            lower = floor_to_step(price, self.tick_size)
            raise OrderRefused(
                f"{name} {fmt(price)} is not a multiple of {self.symbol}'s tick size "
                f"{fmt(self.tick_size)}. Nearest valid prices: {fmt(lower)} or "
                f"{fmt(lower + self.tick_size)}."
            )
        if self.min_price > 0 and price < self.min_price:
            raise OrderRefused(f"{name} {fmt(price)} is below {self.symbol}'s minimum price {fmt(self.min_price)}.")
        if self.max_price > 0 and price > self.max_price:
            raise OrderRefused(f"{name} {fmt(price)} is above {self.symbol}'s maximum price {fmt(self.max_price)}.")
        return price

    def fit_quantity(self, quantity: Decimal, *, market_order: bool = False) -> Decimal:
        """``quantity`` rounded DOWN to the step size, refused when out of range."""
        step = self.step_size
        if market_order and self.market_step_size > 0:
            step = self.market_step_size
        fitted = floor_to_step(quantity, step)
        if fitted <= 0 or (self.min_qty > 0 and fitted < self.min_qty):
            raise OrderRefused(
                f"quantity {fmt(quantity)} is below {self.symbol}'s minimum order quantity "
                f"{fmt(self.min_qty)} {self.base} (step {fmt(step)})."
            )
        ceiling = self.max_qty
        if market_order and self.market_max_qty > 0:
            ceiling = self.market_max_qty
        if ceiling > 0 and fitted > ceiling:
            raise OrderRefused(
                f"quantity {fmt(fitted)} is above {self.symbol}'s maximum order quantity "
                f"{fmt(ceiling)} {self.base}; split it into smaller orders."
            )
        return fitted

    def check_notional(self, quantity: Decimal, price: Decimal, *, market_order: bool = False) -> None:
        """Refuse an order worth less than the symbol's minimum order value."""
        if self.min_notional <= 0 or price <= 0:
            return
        if market_order and not self.min_notional_applies_to_market:
            return
        if quantity * price < self.min_notional:
            raise OrderRefused(
                f"The order is worth about {fmt((quantity * price).quantize(Decimal('0.01')))} "
                f"{self.quote}, under {self.symbol}'s minimum order value of "
                f"{fmt(self.min_notional)} {self.quote}."
            )


# -- shared rendering ------------------------------------------------------


def utc_minute(ms: Any) -> str:
    """A millisecond timestamp as ``YYYY-MM-DD HH:MM`` UTC ("" when unset)."""
    from datetime import datetime, timezone

    try:
        stamp = int(ms)
    except (TypeError, ValueError):
        return ""
    if stamp <= 0:
        return ""
    return datetime.fromtimestamp(stamp / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def describe_order(order: dict[str, Any]) -> str:
    """One spot order as a single line: what it is, how far it has filled, its role."""
    # An amended order spells two fields differently from every other payload.
    quantity = _dec(order.get("origQty", order.get("qty", 0)))
    filled = _dec(order.get("executedQty", 0))
    spent = _dec(order.get("cummulativeQuoteQty", order.get("cumulativeQuoteQty", 0)))
    # An exit leg waiting on a buy entry has no size yet: Binance sets it from
    # what the entry delivers. Cancelled before that, it never had one.
    list_id = order.get("orderListId")
    in_list = isinstance(list_id, int) and list_id >= 0
    if quantity == 0 and order.get("status") == "PENDING_NEW":
        size = "quantity set when the entry fills"
    elif quantity == 0 and in_list and order.get("status") in ("CANCELED", "EXPIRED"):
        size = "no quantity (its entry never filled)"
    else:
        size = f"quantity {fmt(quantity)}"
    parts = [
        f"order {order.get('orderId')}",
        f"{order.get('symbol')} {order.get('side')} {order.get('type')}",
        size,
    ]
    price = _dec(order.get("price", 0))
    if price > 0:
        parts.append(f"price {fmt(price)}")
    trigger = _dec(order.get("stopPrice", 0))
    if trigger > 0:
        parts.append(f"trigger {fmt(trigger)}")
    if order.get("trailingDelta"):
        parts.append(f"trailing {fmt(Decimal(str(order['trailingDelta'])) / 100)}%")
    if filled > 0:
        average = f" at average {fmt((spent / filled).quantize(Decimal('0.00000001')))}" if spent > 0 else ""
        parts.append(f"filled {fmt(filled)}{average}")
    parts.append(f"status {order.get('status')}")
    role = order_role(order)
    if in_list:
        parts.append(f"order list {list_id}" + (f" ({role} leg)" if role else ""))
    elif role:
        parts.append(role)
    placed = utc_minute(order.get("time") or order.get("transactTime") or order.get("workingTime"))
    if placed:
        parts.append(f"placed {placed} UTC")
    return ", ".join(parts)
