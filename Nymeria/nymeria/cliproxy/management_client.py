"""Async client for CLIProxy's /v0/management API.

Drives subscription OAuth logins, auth-file management, and the small set of
proxy config knobs Nymeria surfaces (the "essentials + key knobs" scope; the
proxy's own /management.html panel covers the rest).

Auth: every request sends the plaintext remote-management secret as a Bearer
token (the proxy stores a bcrypt hash at rest and compares). The proxy bans an
IP for ~30 minutes after 5 consecutive auth failures, so this client NEVER
retries a 401/403; a bad key fails fast with that hint instead.

OAuth model (uniform across providers): GET /{endpoint}-auth-url returns
{url, state} and the proxy waits server-side; browser flows are completed by
POSTing the user's pasted redirect URL (or code+state) to /oauth-callback,
device flows complete on their own once the user approves (v7.2+ device
starts also carry flow "device", user_code and expires_in); either way the
caller polls GET /get-auth-status?state= until ok/error.

get-auth-status changed meaning at v7.2 (source-checked against v7.1.61 and
v8.0.29, `oauth_sessions.go` + `GetAuthStatus`):

- v7.1.x: sessions live 10 minutes, a completed session is DELETED, and an
  unknown or expired state answers ok. A bare ok therefore proves nothing.
- v7.2+ (the v8.0.29 pin): sessions live 30 minutes (device codes run that
  long), a completed session answers ok for only 60 seconds more, and an
  unknown or expired state answers error "unknown or expired state". So a
  login that LANDED reads as that error to anyone who polls a minute late.

confirm_login_landed reconciles both: every ok and every unknown-state error
falls through to the auth-file list, behind the relogin guard below.
"""

from __future__ import annotations

import json
import logging
import math
import secrets
import time
from typing import Any, Literal, Optional, Sequence, TypedDict
from urllib.parse import parse_qs, urlparse

import httpx

from .catalog import CLIPROXY_PROVIDERS, CLIProxyProviderSpec, OAuthFlow

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 10.0

# Just under v7.1's 10-minute OAuth session TTL: past this, a polled ok with
# no callback delivered through this process may be v7.1's unknown-session
# ok (the stale-session trap, see confirm_login_landed). Only applied once
# the proxy is shown to answer ok for an unknown state (v7.2+ never does).
SESSION_OK_GUARD_SECONDS = 540.0

# Just under v7.2+'s 30-minute OAuth session TTL: within it, an
# "unknown or expired state" answer can only mean the session completed more
# than 60 seconds ago (or was cancelled, or the proxy restarted), so the
# auth-file list decides; past it the session may have expired unused, and a
# relogin's pre-existing auth file must not bless it. The one-minute margin
# covers the gap between the proxy registering the session and start_oauth
# stamping the ledger. Known residual (same hole as v7.1's 540 s window, now
# wider): a proxy restart during an unapproved relogin drops the session, and
# within this window the pre-existing auth file still blesses it; the guard
# is advisory by design.
SESSION_EXPIRY_GUARD_SECONDS = 1740.0

# The error text v7.2+ answers on get-auth-status for a state it does not
# hold (auth_files_provider_oauth.go GetAuthStatus; identical on v7.2.159,
# v7.3.20 and v8.0.29). Matched exactly: any other error text is the proxy
# reporting a real login failure.
UNKNOWN_STATE_ERROR = "unknown or expired state"

# Longest proxy error text carried into a user-facing detail.
_PROXY_ERROR_MAX_CHARS = 300

# Statuses the proxy answers on /oauth-callback once it has STOPPED waiting on a
# state: 404 "unknown or expired state", 409 "oauth flow is not pending". A
# successful login is one of the ways that happens (the proxy deletes the
# session, and wipes sibling sessions for the provider), so neither can be read
# as a delivery failure without checking the auth files first. Proxy-domain
# knowledge, kept here rather than in the callers that react to it.
DELIVERY_SETTLED_STATUSES: tuple[int, ...] = (404, 409)

# In-process OAuth session ledger: state -> (started_at_monotonic,
# callback_delivered, preexisting_active_login). Stamped inside
# start_oauth/oauth_callback so EVERY surface that drives OAuth through
# this client (wizard, headless console, REST route bodies, the command
# facade) records its sessions with no caller cooperation. ADVISORY, not a
# security boundary: it exists to stop a confusing false "login complete"
# (the relogin trap), so an unknown state fails OPEN (no stamp = no guard;
# e.g. an API restart mid-login), and nobody should "harden" it into
# persisted or authenticated state. The preexisting flag scopes the guard
# to relogins: the trap NEEDS a pre-existing active auth file to bless the
# stale ok, so a first login on a clean host is never refused however slow
# (matters most for device flows, which have no callback to deliver).
# The TTL must comfortably exceed BOTH guard windows: a pruned entry fails
# open, so a TTL near SESSION_EXPIRY_GUARD_SECONDS would leave that guard
# almost no time to act.
_LEDGER_TTL_SECONDS = 7200.0
_LEDGER_MAX_ENTRIES = 64
_oauth_session_ledger: dict[str, tuple[float, bool, bool]] = {}


def _ledger_prune(now: float) -> None:
    expired = [
        state
        for state, (started, _delivered, _preexisting) in _oauth_session_ledger.items()
        if now - started > _LEDGER_TTL_SECONDS
    ]
    for state in expired:
        _oauth_session_ledger.pop(state, None)
    if len(_oauth_session_ledger) > _LEDGER_MAX_ENTRIES:
        # Runaway bound (admin-only flows never approach this): crude
        # clear, matching the router probe-cache idiom; the guard simply
        # fails open for the dropped sessions.
        _oauth_session_ledger.clear()


def _ledger_stamp_start(state: str, *, preexisting_active: bool) -> None:
    if not state:
        return
    now = time.monotonic()
    _ledger_prune(now)
    _oauth_session_ledger[state] = (now, False, preexisting_active)


def _ledger_mark_delivered(state: str) -> None:
    """Record a successfully delivered callback for this session.

    A callback the proxy ACCEPTED proves the session was alive, so a later
    ok is trusted; an unknown state is added fresh (delivered) for the
    same reason.
    """
    if not state:
        return
    now = time.monotonic()
    _ledger_prune(now)
    started, _delivered, preexisting = _oauth_session_ledger.get(
        state, (now, False, False)
    )
    _oauth_session_ledger[state] = (started, True, preexisting)


def _session_guard_engaged(state: str, window_seconds: float) -> bool:
    """Whether the relogin guard refuses to let an auth file vouch for
    this session past ``window_seconds`` of age.

    False (trust the auth-file list) for an unknown state (fail-open), a
    delivered callback, a session still inside the window, or a session
    that started with no active login for the provider (with no prior auth
    file there is nothing to bless a stale answer, so the auth-file confirm
    alone is decisive; refusing would fail slow first logins, notably
    paste-less device flows).
    """
    entry = _oauth_session_ledger.get(state)
    if entry is None:
        return False
    started, delivered, preexisting = entry
    if delivered or not preexisting:
        return False
    return time.monotonic() - started > window_seconds


def stale_session_refusal(state: str) -> str:
    """A refusal detail when a polled ok cannot be trusted for this session
    (v7.1 semantics: an unknown or expired state answers ok); "" otherwise.
    """
    if not _session_guard_engaged(state, SESSION_OK_GUARD_SECONDS):
        return ""
    return (
        "The proxy answered ok, but this login session is old enough to"
        " have expired, no callback was delivered, and an earlier login"
        " already exists for this provider, so the ok cannot be told apart"
        " from a stale-session answer blessing that earlier login. If you"
        " did just approve the login, check the provider's login list;"
        " otherwise restart the login."
    )


def expired_session_refusal(state: str) -> str:
    """A refusal detail when a v7.2+ "unknown or expired state" answer
    cannot be read as a completed login for this session; "" otherwise.
    """
    if not _session_guard_engaged(state, SESSION_EXPIRY_GUARD_SECONDS):
        return ""
    return (
        "The proxy no longer knows this login session and it is old enough"
        " to have expired unused; no callback was delivered and an earlier"
        " login already exists for this provider, so that earlier login"
        " cannot be told apart from a new one. If you did just approve the"
        " login, check the provider's login list; otherwise restart the"
        " login."
    )


def is_unknown_state_error(error: str) -> bool:
    """Whether a get-auth-status error is v7.2+'s "no such session" answer
    (which a login that landed more than a minute ago also gets) rather
    than the proxy reporting a failed login."""
    return error.strip().casefold() == UNKNOWN_STATE_ERROR


def _proxy_failure_detail(error: str) -> str:
    """The proxy's own login-failure text as a user-facing detail."""
    text = " ".join(error.split()).rstrip(".")
    if not text:
        return ""
    if len(text) > _PROXY_ERROR_MAX_CHARS:
        return f"The proxy reported: {text[: _PROXY_ERROR_MAX_CHARS - 3].rstrip()}..."
    return f"The proxy reported: {text}."


def mint_gatekeeper_key() -> str:
    """A fresh cpx- data-plane key in the proxy's api-keys list format."""
    return "cpx-nymeria-" + secrets.token_urlsafe(24)


def auth_entry_matches_spec(
    entry: dict[str, Any], spec: CLIProxyProviderSpec
) -> bool:
    """Whether a listed auth-file entry belongs to this catalog target.

    THE one provider-spelling comparison (consumers: login detection, the
    two auth-file list filters, the import wrong-provider check, the
    status badges). The listed spelling is version-dependent: v7 listings
    report the target id ("gemini-cli") where the catalog field, the
    file's own type, and older binaries say "gemini", so match against
    the spec's accepted set and fall back to the entry's `type` when a
    listing carries no `provider`.
    """
    provider = str(entry.get("provider") or entry.get("type") or "").lower()
    return provider in spec.auth_file_providers


def active_login_entry(
    files: Sequence[dict[str, Any]], spec: CLIProxyProviderSpec
) -> Optional[dict[str, Any]]:
    """The first enabled, available auth-file entry for this provider, or None.

    The auth-file list is the ground truth for "logged in": the proxy's
    `/get-auth-status` answers ok for unknown or expired sessions on v7.1
    and forgets a completed one after a minute on v7.2+, so every login
    must be confirmed against this before it is trusted.
    """
    for entry in files:
        if (
            auth_entry_matches_spec(entry, spec)
            and not entry.get("disabled")
            and not entry.get("unavailable")
        ):
            return entry
    return None


def present_login_entry(
    files: Sequence[dict[str, Any]], spec: CLIProxyProviderSpec
) -> Optional[dict[str, Any]]:
    """The first enabled entry for this provider, INCLUDING one the proxy
    reports unavailable (error backoff); an available entry wins when both
    exist. None only when no enabled entry matches at all.

    Presence and availability are different questions. The listing's
    entry-level `unavailable` aggregates per-model error states, and those
    states exist only for models that have errored, so ONE suspended model
    can flag a whole login unavailable (observed 2026-08-05: a single
    upstream not_found on a Gemini model read a valid login as logged out
    and the target step offered only a fresh OAuth, which a re-login would
    not even fix). Use this where the question is "does a login exist"
    (the target step, badges); keep `active_login_entry` where the login
    must actually be SERVING (the confirm ladder, the headless preflight).
    """
    available = active_login_entry(files, spec)
    if available is not None:
        return available
    for entry in files:
        if auth_entry_matches_spec(entry, spec) and not entry.get("disabled"):
            return entry
    return None


def login_account_label(entry: dict[str, Any]) -> str:
    """Best-effort account identity from an auth-file entry ("" when unknown)."""
    return str(entry.get("account") or entry.get("email") or "")


def oauth_state_from_redirect_url(redirect_url: str) -> str:
    """The state parameter inside a pasted redirect URL ("" when absent)."""
    try:
        query = parse_qs(urlparse(redirect_url).query)
    except ValueError:
        return ""
    return str((query.get("state") or [""])[0])


# Knobs surfaced through GET/PATCH /cliproxy/config. Path -> JSON kind.
CONFIG_KNOB_PATHS: dict[str, str] = {
    "api-keys": "list",
    "request-retry": "scalar",
    "max-retry-interval": "scalar",
    "routing/strategy": "scalar",
    "oauth-model-alias": "map",
    "oauth-excluded-models": "map",
    "quota-exceeded/switch-project": "scalar",
    "quota-exceeded/switch-preview-model": "scalar",
}


class CLIProxyManagementError(RuntimeError):
    """Base error for management API failures."""


class CLIProxyUnreachable(CLIProxyManagementError):
    """The proxy did not answer (connect error or timeout)."""


class CLIProxyAuthError(CLIProxyManagementError):
    """The management key was rejected (401/403). Never retried."""


class CLIProxyNotFound(CLIProxyManagementError):
    """A route or named resource does not exist (404)."""


class CLIProxyUnsupported(CLIProxyManagementError):
    """The pinned proxy binary does not serve this provider's OAuth flow."""


class CLIProxyConflict(CLIProxyManagementError):
    """The proxy rejected the call for state reasons (409)."""


class OAuthStart(TypedDict):
    """A started login, as start_oauth returns it.

    ``url`` is the page to open (for a device flow the provider's
    verification page, which may already embed the code). ``flow`` is the
    flow THIS proxy runs for the target (see start_oauth). ``user_code`` is
    the device code to show the user ("" for browser flows and for v7.1
    device starts, which do not return one); ``expires_in`` is the code's
    lifetime in seconds when the proxy reports it, else None.
    """

    url: str
    state: str
    flow: OAuthFlow
    user_code: str
    expires_in: Optional[int]


def _positive_int(value: Any) -> Optional[int]:
    """A JSON number as a positive int, else None (bools are not numbers;
    ``json.loads`` also yields inf/nan, which ``int()`` cannot take)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    number = int(value)
    return number if number > 0 else None


def device_code_instruction(user_code: Optional[str]) -> str:
    """The line telling the user which device code to enter ("" without
    one; ``start_oauth``'s ``user_code``). Shared by the wizard, the
    headless login and the ``/provider cliproxy`` chain."""
    code = (user_code or "").strip()
    if not code:
        return ""
    return f"Code to enter if the page asks for one: {code}"


class CLIProxyManagementClient:
    """Thin async wrapper over /v0/management with a typed error taxonomy."""

    def __init__(
        self,
        base_url: str,
        secret: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self._secret = (secret or "").strip()
        self._timeout = timeout
        self._transport = transport
        self._probe_cache: Optional[dict[str, bool]] = None
        self._unknown_state_ok: Optional[bool] = None

    @property
    def management_html_url(self) -> str:
        """The proxy's bundled control panel (link-out for exotic knobs)."""
        return f"{self.base_url}/management.html"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: Optional[dict[str, Any]] = None,
        files: Any = None,
        expect_json: bool = True,
    ) -> Any:
        url = f"{self.base_url}/v0/management{path}"
        headers = {"Authorization": f"Bearer {self._secret}"}
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.request(
                    method,
                    url,
                    headers=headers,
                    json=json_body,
                    params=params,
                    files=files,
                )
        except httpx.TransportError as exc:
            raise CLIProxyUnreachable(
                f"CLIProxy management API unreachable at {self.base_url}: {exc}"
            ) from exc
        if response.status_code in (401, 403):
            raise CLIProxyAuthError(
                "CLIProxy rejected the management key (the proxy bans an IP "
                "for ~30 minutes after 5 consecutive failures, so this is "
                "not retried); check CLIPROXY_MANAGEMENT_KEY"
            )
        if response.status_code == 404:
            raise CLIProxyNotFound(f"{method} {path} not found on this proxy")
        if response.status_code == 409:
            raise CLIProxyConflict(_error_message(response))
        if response.status_code >= 400:
            raise CLIProxyManagementError(
                f"{method} {path} failed with HTTP "
                f"{response.status_code}: {_error_message(response)}"
            )
        if not expect_json:
            return response.content
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise CLIProxyManagementError(
                f"{method} {path} returned non-JSON output"
            ) from exc

    # --- OAuth -----------------------------------------------------------

    async def probe_providers(self, *, refresh: bool = False) -> dict[str, bool]:
        """Map catalog id -> whether this binary serves its OAuth endpoint.

        Each probe is a real auth-url request (it registers a short-lived
        pending session server-side, which is harmless and expires), so the
        result is cached for the client's lifetime; pass refresh=True after
        repointing or upgrading the proxy. A bad management key raises on the
        first endpoint instead of burning the failure budget on all of them.

        Only a 404 means unsupported (gemini-cli on v7.2.20+). Any other
        failure on one endpoint still proves the binary serves the route:
        device starts (kimi, and grok from v7.2) call the provider upstream
        before answering, so a provider outage answers 500 there, and that
        must neither hide the target nor fail the whole probe. Auth and
        transport failures still raise.
        """
        if self._probe_cache is not None and not refresh:
            return dict(self._probe_cache)
        supported: dict[str, bool] = {}
        for spec in CLIPROXY_PROVIDERS:
            try:
                await self._request("GET", f"/{spec.oauth_endpoint}-auth-url")
            except CLIProxyNotFound:
                supported[spec.id] = False
            except (CLIProxyAuthError, CLIProxyUnreachable):
                raise
            except CLIProxyManagementError as exc:
                logger.info(
                    "CLIProxy %s auth-url answered an error while probing"
                    " (route served, so supported): %s",
                    spec.id,
                    exc,
                )
                supported[spec.id] = True
            else:
                supported[spec.id] = True
        self._probe_cache = dict(supported)
        return supported

    async def start_oauth(
        self,
        spec: CLIProxyProviderSpec,
        *,
        project_id: Optional[str] = None,
    ) -> OAuthStart:
        """Begin a login (see OAuthStart for the returned fields).

        For device flows the url is the provider's verification page; the
        proxy completes the login server-side once the user approves there.

        The returned ``flow`` is the one THIS proxy runs, which can differ
        from ``spec.flow`` across proxy versions (grok: browser on v7.1,
        device on v7.2+). A v7.2+ device start announces itself
        (``flow: "device"``); an unannounced start is a browser flow when the
        target has a callback name and a device flow otherwise (v7.1 kimi).
        Callers decide paste-versus-poll from this, never from the catalog.
        """
        params: dict[str, Any] = {}
        if project_id:
            params["project_id"] = project_id
        try:
            payload = await self._request(
                "GET",
                f"/{spec.oauth_endpoint}-auth-url",
                params=params or None,
            )
        except CLIProxyNotFound as exc:
            raise CLIProxyUnsupported(
                f"the pinned CLIProxy binary does not support {spec.id} OAuth"
            ) from exc
        body = payload if isinstance(payload, dict) else {}
        url = str(body.get("url") or "")
        state = str(body.get("state") or "")
        if not url or not state:
            raise CLIProxyManagementError(
                f"{spec.id} auth-url returned no url/state"
            )
        announced = str(body.get("flow") or "").strip().lower()
        flow: OAuthFlow
        if announced == "device":
            flow = "device"
        elif announced == "browser":
            flow = "browser"
        else:
            flow = "browser" if spec.callback_provider else "device"
        user_code = str(body.get("user_code") or "").strip()
        expires_in = _positive_int(body.get("expires_in"))
        # Snapshot whether an active login already exists for this provider:
        # taken at start because by confirm time a genuinely landed login is
        # indistinguishable from a pre-existing one. Best-effort (the guard
        # fails open when the list cannot be read).
        preexisting_active = False
        try:
            preexisting_active = (
                active_login_entry(await self.list_auth_files(), spec)
                is not None
            )
        except CLIProxyManagementError:
            # Snapshot unavailable: leave False so the guard fails open
            # (never refuse a login over a failed advisory read).
            pass
        _ledger_stamp_start(state, preexisting_active=preexisting_active)
        return {
            "url": url,
            "state": state,
            "flow": flow,
            "user_code": user_code,
            "expires_in": expires_in,
        }

    async def oauth_callback(
        self,
        spec: CLIProxyProviderSpec,
        *,
        redirect_url: Optional[str] = None,
        code: Optional[str] = None,
        state: Optional[str] = None,
    ) -> None:
        """Deliver a browser-flow callback (the headless paste path)."""
        if spec.callback_provider is None:
            raise CLIProxyConflict(
                f"{spec.id} uses a device flow; approve it in the browser and "
                "poll the login status instead of delivering a callback"
            )
        body: dict[str, str] = {"provider": spec.callback_provider}
        session_state = (state or "").strip()
        if redirect_url:
            body["redirect_url"] = redirect_url.strip()
            if not session_state:
                session_state = oauth_state_from_redirect_url(redirect_url)
        elif code and state:
            body["code"] = code.strip()
            body["state"] = session_state
        else:
            raise ValueError("oauth_callback needs redirect_url or code+state")
        # A 404/409 here does NOT mark the session delivered, deliberately. The
        # proxy stops knowing a state both when the login SUCCEEDED (it deletes
        # the session, and wipes sibling sessions for the provider) and when the
        # session simply EXPIRED, and the two are indistinguishable from the
        # status alone. Marking delivered would satisfy stale_session_refusal and
        # reopen the relogin trap: an expired relogin session would then let an
        # unknown-state ok bless the PRE-EXISTING auth file and report a login
        # that never happened. Leaving it undelivered keeps that guard armed; the
        # cost is that a relogin past the guard window (SESSION_OK_GUARD_SECONDS
        # on v7.1, SESSION_EXPIRY_GUARD_SECONDS on v7.2+) gets a conservative
        # refusal telling the user to check the login list, which is
        # recoverable, whereas a false "logged in" is not.
        await self._request("POST", "/oauth-callback", json_body=body)
        _ledger_mark_delivered(session_state)

    async def auth_status(self, state: str) -> str:
        """Poll a pending login; returns 'wait', 'ok', or 'error'."""
        status, _error = await self.auth_status_detail(state)
        return status

    async def auth_status_detail(self, state: str) -> tuple[str, str]:
        """Poll a pending login: ``(status, error)``.

        ``status`` is 'wait', 'ok' or 'error' (anything else reads as
        error); ``error`` is the proxy's own text for an error answer ("" when
        it gave none), which may be UNKNOWN_STATE_ERROR (see the module
        docstring) rather than a real failure.
        """
        payload = await self._request(
            "GET", "/get-auth-status", params={"state": state}
        )
        body = payload if isinstance(payload, dict) else {}
        status = str(body.get("status") or "error")
        if status not in ("wait", "ok", "error"):
            status = "error"
        error = body.get("error")
        return status, error.strip() if isinstance(error, str) else ""

    async def unknown_state_answers_ok(self) -> bool:
        """Whether this proxy answers ok for a state it does not hold (v7.1
        semantics, the relogin trap), probed once per client by polling a
        fresh random state no session can own.

        v7.2+ answers error "unknown or expired state" there. A failed or
        unexpected probe reads as True, the conservative answer: the caller
        then refuses an old ok rather than risk blessing a stale one. Only a
        definite answer is cached.
        """
        if self._unknown_state_ok is not None:
            return self._unknown_state_ok
        probe_state = "nymeria-probe-" + secrets.token_hex(8)
        try:
            status, error = await self.auth_status_detail(probe_state)
        except CLIProxyManagementError as exc:
            logger.info("CLIProxy unknown-state probe failed: %s", exc)
            return True
        if status == "ok":
            self._unknown_state_ok = True
        elif status == "error" and is_unknown_state_error(error):
            self._unknown_state_ok = False
        else:
            return True
        return self._unknown_state_ok

    # --- Auth files --------------------------------------------------------

    async def list_auth_files(self) -> list[dict[str, Any]]:
        payload = await self._request("GET", "/auth-files")
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            files = payload.get("files")
            if isinstance(files, list):
                return files
        return []

    async def download_auth_file(self, name: str) -> bytes:
        content = await self._request(
            "GET", "/auth-files/download", params={"name": name}, expect_json=False
        )
        return bytes(content or b"")

    async def upload_auth_file(self, name: str, content: bytes) -> None:
        await self._request(
            "POST",
            "/auth-files",
            files={"file": (name, content, "application/json")},
        )

    async def delete_auth_file(self, name: str) -> None:
        await self._request("DELETE", "/auth-files", params={"name": name})

    async def set_auth_file_disabled(self, name: str, *, disabled: bool) -> None:
        await self._request(
            "PATCH",
            "/auth-files/status",
            json_body={"name": name, "disabled": disabled},
        )

    async def set_auth_file_fields(self, name: str, fields: dict[str, Any]) -> None:
        """Patch metadata fields (priority, prefix, proxy_url, ...) by name."""
        if not fields:
            return
        await self._request(
            "PATCH",
            "/auth-files/fields",
            json_body={"name": name, **fields},
        )

    async def ensure_tool_prefix_disabled(self, name: str) -> None:
        """Make sure a Claude auth file carries tool_prefix_disabled: true.

        Inert on v7 and v8 binaries (claudeToolPrefix is empty there) but kept
        true for rollback compatibility with v6.9.36, where the proxy otherwise
        prepends proxy_ to tool names and breaks tool-call parsing. Prefers
        the fields PATCH (current binaries persist arbitrary metadata); falls
        back to download -> inject -> re-upload for older ones.
        """
        try:
            await self.set_auth_file_fields(name, {"tool_prefix_disabled": True})
            return
        except CLIProxyManagementError as exc:
            if isinstance(exc, (CLIProxyAuthError, CLIProxyUnreachable)):
                raise
            logger.info(
                "fields PATCH could not set tool_prefix_disabled on %s (%s); "
                "falling back to download/re-upload",
                name,
                exc,
            )
        raw = await self.download_auth_file(name)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise CLIProxyManagementError(
                f"auth file {name} is not valid JSON"
            ) from exc
        if data.get("tool_prefix_disabled") is True:
            return
        data["tool_prefix_disabled"] = True
        await self.upload_auth_file(
            name, json.dumps(data, indent=2).encode("utf-8")
        )

    # --- Config knobs -------------------------------------------------------

    async def get_config_knobs(
        self, paths: Sequence[str] = tuple(CONFIG_KNOB_PATHS)
    ) -> dict[str, Any]:
        """Read the surfaced knob subset; missing routes are skipped.

        Keys are the knob paths (e.g. 'request-retry'); a knob the pinned
        binary does not serve is simply absent from the result.
        """
        knobs: dict[str, Any] = {}
        for path in paths:
            try:
                knobs[path] = _unwrap_value(
                    await self._request("GET", f"/{path}"), path
                )
            except CLIProxyNotFound:
                continue
        return knobs

    async def set_config_knob(self, path: str, value: Any) -> None:
        """Write one knob via PUT, wrapping scalars/lists the way the API expects."""
        if path not in CONFIG_KNOB_PATHS:
            raise ValueError(f"unsupported config knob: {path}")
        kind = CONFIG_KNOB_PATHS[path]
        if kind == "list":
            body: Any = {"items": list(value or [])}
        elif kind == "map":
            body = dict(value or {})
        else:
            body = {"value": value}
        await self._request("PUT", f"/{path}", json_body=body)


async def configured_gatekeeper_keys(
    client: CLIProxyManagementClient,
) -> list[str]:
    """The proxy's configured api-keys, READ-ONLY (never mints/writes).

    Any gatekeeper key unlocks every data-plane route (they are not
    provider-scoped). Read paths (model listing, validation) use this;
    mutating resolution belongs to :func:`resolve_or_mint_gatekeeper`,
    which only apply-route may call: writing the api-keys knob flips a
    key-less proxy from an OPEN data plane to key-required, which must
    never happen as a side effect of a read.
    """
    knobs = await client.get_config_knobs(["api-keys"])
    return [
        key
        for key in (knobs.get("api-keys") or [])
        if isinstance(key, str) and key
    ]


async def resolve_or_mint_gatekeeper(client: CLIProxyManagementClient) -> str:
    """First configured api-key, minting one when the proxy has none.

    The mint APPENDS to whatever the knob currently holds (the PUT replaces
    the list, so the raw entries are written back alongside the new key;
    a non-string entry the string filter skips is preserved, never wiped).
    Mutating: only the apply-route path should call this (see
    :func:`configured_gatekeeper_keys`).
    """
    knobs = await client.get_config_knobs(["api-keys"])
    raw = list(knobs.get("api-keys") or [])
    keys = [key for key in raw if isinstance(key, str) and key]
    if keys:
        return keys[0]
    minted = mint_gatekeeper_key()
    await client.set_config_knob("api-keys", raw + [minted])
    return minted


async def confirm_login_landed(
    client: CLIProxyManagementClient,
    state: str,
    spec: CLIProxyProviderSpec,
) -> tuple[str, str]:
    """(status, detail) for a pending login, with confirm-on-ok.

    THE one implementation of the confirm-on-ok invariant (recorded in the
    maintainer's CLIProxy notes). The status endpoint alone never proves a
    login (module docstring: v7.1 answers ok for unknown or expired
    sessions; v7.2+ answers error "unknown or expired state" for those AND
    for a login that completed more than a minute ago), so both of those
    answers fall through to the auth-file list: success needs an active
    auth file for the provider, and a confirmed ok carries the account
    label as detail.

    On a RE-login a prior auth file exists and would bless an expired
    session (the relogin trap), so the session ledger's age guard runs
    first, with the window of whichever answer arrived: an ok past
    SESSION_OK_GUARD_SECONDS is refused once the proxy is shown to answer
    ok for unknown states (v7.1; a v7.2+ ok is a real completion), and an
    unknown-state error past SESSION_EXPIRY_GUARD_SECONDS is refused. Both
    are fail-open for sessions this process never stamped. Any other error
    is the proxy reporting a failed login and is returned with the proxy's
    own text. Callers own any post-login side effects (e.g. the Claude
    tool_prefix_disabled fixup).
    """
    status, proxy_error = await client.auth_status_detail(state)
    if status == "wait":
        return "wait", ""
    if status == "ok":
        refusal = stale_session_refusal(state)
        if refusal and await client.unknown_state_answers_ok():
            return "error", refusal
        missing = (
            f"The proxy reported the login complete but lists no active"
            f" {spec.label} auth file (older proxies answer ok for unknown or"
            " expired sessions); restart the login."
        )
    elif is_unknown_state_error(proxy_error):
        refusal = expired_session_refusal(state)
        if refusal:
            return "error", refusal
        missing = (
            f"The proxy no longer knows this login session ({proxy_error})"
            f" and lists no active {spec.label} auth file, so the login did"
            " not land before the session ended; restart the login."
        )
    else:
        return "error", _proxy_failure_detail(proxy_error)
    entry = active_login_entry(await client.list_auth_files(), spec)
    if entry is None:
        return "error", missing
    return "ok", login_account_label(entry)


async def import_auth_file(
    client: CLIProxyManagementClient,
    spec: CLIProxyProviderSpec,
    name: str,
    content: str | bytes,
) -> tuple[Literal["ok", "inactive"], str, str]:
    """Upload an auths/*.json document and confirm it landed as an active
    login: (status, detail, account) with status "ok" or "inactive".

    THE one implementation of the import trust ladder (shared by the REST
    route and the headless --cliproxy-auth-file branch; callers own name
    hygiene and user-facing rendering). The confirm matches the entry the
    proxy lists under the UPLOADED name (upload filenames round-trip
    verbatim into the list), never merely an active login for the
    provider, so an accepted-but-dead file or a wrong-provider pick can
    never borrow a pre-existing login's success. Raises ValueError for
    content that is not UTF-8-encodable JSON and CLIProxyManagementError
    for transport/proxy failures.
    """
    not_json = (
        "The file is not valid JSON; auth files are the proxy's"
        " auths/*.json documents"
    )
    if isinstance(content, bytes):
        raw = content
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(not_json) from None
    else:
        text = content
        try:
            raw = content.encode("utf-8")
        except UnicodeEncodeError:
            # json.loads accepts lone surrogates that cannot encode.
            raise ValueError(not_json) from None
    try:
        json.loads(text)
    except ValueError:
        raise ValueError(not_json) from None
    await client.upload_auth_file(name, raw)
    files = await client.list_auth_files()
    entry = next(
        (item for item in files if str(item.get("name") or "") == name), None
    )
    if entry is None:
        return (
            "inactive",
            f"The proxy accepted {name} but does not list a file under"
            " that name; check the proxy's own management panel.",
            "",
        )
    if not auth_entry_matches_spec(entry, spec):
        listed_provider = str(
            entry.get("provider") or entry.get("type") or ""
        ).lower()
        return (
            "inactive",
            f"The proxy accepted {name} but parsed it as"
            f" a {listed_provider or 'unknown'} auth file, not"
            f" {spec.label}; pick the matching provider or a different"
            " file.",
            "",
        )
    if entry.get("disabled") or entry.get("unavailable"):
        state_word = "disabled" if entry.get("disabled") else "unavailable"
        return (
            "inactive",
            f"The proxy accepted {name} but lists it as {state_word},"
            " not an active login; the file may be expired or revoked.",
            "",
        )
    if spec.id == "claude":
        # Keep tool_prefix_disabled on the imported file (inert on v7
        # binaries, required on a v6.9.36 rollback). Best-effort: a
        # failure must not fail a confirmed import.
        try:
            await client.ensure_tool_prefix_disabled(name)
        except CLIProxyManagementError as error:
            logger.warning(
                "Claude tool_prefix_disabled fixup failed for %s: %s",
                name,
                error,
            )
    return "ok", "", login_account_label(entry)


def _error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return (response.text or "")[:200]
    if isinstance(payload, dict):
        for key in ("message", "error"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
    return str(payload)[:200]


def _unwrap_value(payload: Any, path: str) -> Any:
    """Unwrap the knob GET envelope.

    Live binaries answer `{<last path segment>: value}` (e.g.
    `{"strategy": "round-robin"}` for routing/strategy); older docs show
    `{"value": ...}` / `{"items": ...}`. Bare values pass through.
    """
    if isinstance(payload, dict):
        segment = path.rsplit("/", 1)[-1]
        if set(payload.keys()) == {segment}:
            return payload[segment]
        if set(payload.keys()) <= {"value"}:
            return payload.get("value")
        if set(payload.keys()) <= {"items"}:
            return payload.get("items")
    return payload


__all__ = [
    "CLIProxyAuthError",
    "CLIProxyConflict",
    "CLIProxyManagementClient",
    "CLIProxyManagementError",
    "CLIProxyNotFound",
    "CLIProxyUnreachable",
    "CONFIG_KNOB_PATHS",
    "DEFAULT_TIMEOUT_SECONDS",
    "OAuthStart",
    "SESSION_EXPIRY_GUARD_SECONDS",
    "SESSION_OK_GUARD_SECONDS",
    "UNKNOWN_STATE_ERROR",
    "active_login_entry",
    "auth_entry_matches_spec",
    "configured_gatekeeper_keys",
    "confirm_login_landed",
    "expired_session_refusal",
    "import_auth_file",
    "is_unknown_state_error",
    "login_account_label",
    "mint_gatekeeper_key",
    "oauth_state_from_redirect_url",
    "resolve_or_mint_gatekeeper",
    "stale_session_refusal",
]
