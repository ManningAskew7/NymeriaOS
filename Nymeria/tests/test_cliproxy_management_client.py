"""CLIProxyManagementClient behavior against a scripted httpx.MockTransport.

Covers the error taxonomy (unreachable / auth / unsupported), the OAuth
session shapes, the no-retry-on-401 guarantee (the proxy IP-bans after 5
consecutive auth failures, so a bad key must fail fast and the probe must
short-circuit), and the tool_prefix_disabled fixup paths (fields PATCH on
current binaries, download -> inject -> re-upload on older ones).
"""

from __future__ import annotations

import json
import time

import httpx
import pytest

from nymeria.cliproxy import management_client
from nymeria.cliproxy.catalog import (
    CLIPROXY_PROVIDERS,
    CLIProxyProviderSpec,
    get_cliproxy_provider,
)
from nymeria.cliproxy.management_client import (
    CLIProxyAuthError,
    CLIProxyConflict,
    CLIProxyManagementClient,
    CLIProxyManagementError,
    CLIProxyNotFound,
    CLIProxyUnreachable,
    CLIProxyUnsupported,
    active_login_entry,
    present_login_entry,
    auth_entry_matches_spec,
    confirm_login_landed,
)

BASE = "http://proxy.test:8317"


@pytest.fixture(autouse=True)
def _clear_oauth_session_ledger():
    management_client._oauth_session_ledger.clear()
    yield
    management_client._oauth_session_ledger.clear()


class Recorder:
    """MockTransport handler that records requests and scripts responses."""

    def __init__(self, respond):
        self.requests: list[httpx.Request] = []
        self._respond = respond

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._respond(request)


def make_client(respond) -> tuple[CLIProxyManagementClient, Recorder]:
    recorder = Recorder(respond)
    client = CLIProxyManagementClient(
        BASE, "cpm-test-secret", transport=httpx.MockTransport(recorder)
    )
    return client, recorder


@pytest.mark.asyncio
async def test_start_oauth_returns_url_and_state_and_sends_bearer():
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer cpm-test-secret"
        if request.url.path == "/v0/management/auth-files":
            # The pre-existing-login snapshot for the session ledger.
            return httpx.Response(200, json=[])
        assert request.url.path == "/v0/management/anthropic-auth-url"
        return httpx.Response(
            200, json={"status": "ok", "url": "https://claude.ai/x", "state": "s1"}
        )

    client, _ = make_client(respond)
    spec = get_cliproxy_provider("claude")
    assert spec is not None
    result = await client.start_oauth(spec)
    assert result == {
        "url": "https://claude.ai/x",
        "state": "s1",
        "flow": "browser",
        "user_code": "",
        "expires_in": None,
    }


def _start_responder(endpoint: str, payload: dict):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/management/auth-files":
            return httpx.Response(200, json=[])
        assert request.url.path == f"/v0/management/{endpoint}-auth-url"
        return httpx.Response(200, json=payload)

    return respond


@pytest.mark.asyncio
async def test_start_oauth_reads_a_v72_xai_device_answer():
    """S3, the wire shape of v8.0.29 RequestXAIToken: flow, user_code and
    expires_in ride beside url/state and must reach the caller."""
    client, _ = make_client(
        _start_responder(
            "xai",
            {
                "status": "ok",
                "url": "https://accounts.x.ai/device?user_code=WXYZ-1234",
                "state": "xai-1700000000",
                "flow": "device",
                "user_code": " WXYZ-1234 ",
                "expires_in": 1800,
            },
        )
    )
    grok = get_cliproxy_provider("grok")
    assert grok is not None
    result = await client.start_oauth(grok)
    assert result == {
        "url": "https://accounts.x.ai/device?user_code=WXYZ-1234",
        "state": "xai-1700000000",
        "flow": "device",
        "user_code": "WXYZ-1234",
        "expires_in": 1800,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spec_id", "endpoint", "announced", "expected"),
    [
        # v7.1 served grok as a browser PKCE flow with no announcement; the
        # catalog's device default must not hide the paste path there.
        ("grok", "xai", None, "browser"),
        # v7.1 kimi: a device flow that never announced itself.
        ("kimi", "kimi", None, "device"),
        ("claude", "anthropic", None, "browser"),
        ("kimi", "kimi", "DEVICE", "device"),
        ("grok", "xai", "device", "device"),
        ("grok", "xai", "browser", "browser"),
        # Garbage reads as unannounced, never as a third flow.
        ("grok", "xai", "carrier-pigeon", "browser"),
    ],
)
async def test_start_oauth_flow_is_the_proxys_answer(
    spec_id, endpoint, announced, expected
):
    payload: dict = {"url": "https://x", "state": "s1"}
    if announced is not None:
        payload["flow"] = announced
    client, _ = make_client(_start_responder(endpoint, payload))
    spec = get_cliproxy_provider(spec_id)
    assert spec is not None
    result = await client.start_oauth(spec)
    assert result["flow"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (900, 900),
        (900.0, 900),
        (0, None),
        (-5, None),
        (True, None),
        ("1800", None),
        (None, None),
    ],
)
async def test_start_oauth_expires_in_is_a_positive_number_or_none(raw, expected):
    payload: dict = {"url": "https://x", "state": "s1", "flow": "device"}
    if raw is not None:
        payload["expires_in"] = raw
    client, _ = make_client(_start_responder("kimi", payload))
    kimi = get_cliproxy_provider("kimi")
    assert kimi is not None
    result = await client.start_oauth(kimi)
    assert result["expires_in"] == expected
    assert result["user_code"] == ""


@pytest.mark.asyncio
async def test_start_oauth_maps_404_to_unsupported():
    client, _ = make_client(lambda request: httpx.Response(404, text="404 page not found"))
    spec = get_cliproxy_provider("grok")
    assert spec is not None
    with pytest.raises(CLIProxyUnsupported):
        await client.start_oauth(spec)


@pytest.mark.asyncio
async def test_probe_marks_404_unsupported_and_caches():
    supported_endpoints = {"anthropic", "codex"}

    def respond(request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.split("/")[-1].removesuffix("-auth-url")
        if endpoint in supported_endpoints:
            return httpx.Response(200, json={"url": "u", "state": "s"})
        return httpx.Response(404, text="404 page not found")

    client, recorder = make_client(respond)
    probed = await client.probe_providers()
    assert probed["claude"] is True
    assert probed["codex"] is True
    assert probed["grok"] is False
    assert probed["kimi"] is False
    first_count = len(recorder.requests)
    assert first_count == len(CLIPROXY_PROVIDERS)

    # Cached: a second call makes no further requests.
    again = await client.probe_providers()
    assert again == probed
    assert len(recorder.requests) == first_count


@pytest.mark.asyncio
async def test_probe_keeps_a_route_that_fails_upstream_supported():
    """v7.2+ device starts (xai, kimi) call the provider before answering,
    so a provider outage is a 500 on that one route: it still proves the
    route exists and must neither hide the target nor sink the probe. A 404
    (gemini-cli, removed upstream in v7.2.20) stays unsupported."""

    def respond(request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.split("/")[-1].removesuffix("-auth-url")
        if endpoint == "xai":
            return httpx.Response(
                500, json={"error": "failed to start device authorization flow"}
            )
        if endpoint == "gemini-cli":
            return httpx.Response(404, text="404 page not found")
        return httpx.Response(200, json={"url": "u", "state": "s"})

    client, recorder = make_client(respond)
    probed = await client.probe_providers()
    assert probed == {
        "claude": True,
        "codex": True,
        "antigravity": True,
        "gemini-cli": False,
        "kimi": True,
        "grok": True,
    }
    assert len(recorder.requests) == len(CLIPROXY_PROVIDERS)


@pytest.mark.asyncio
async def test_probe_still_raises_when_the_proxy_is_unreachable():
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client, recorder = make_client(respond)
    with pytest.raises(CLIProxyUnreachable):
        await client.probe_providers()
    assert len(recorder.requests) == 1


@pytest.mark.asyncio
async def test_auth_error_short_circuits_probe_and_is_not_retried():
    client, recorder = make_client(
        lambda request: httpx.Response(401, json={"error": "unauthorized"})
    )
    with pytest.raises(CLIProxyAuthError):
        await client.probe_providers()
    # One request only: never burn the proxy's 5-failure ban budget.
    assert len(recorder.requests) == 1


@pytest.mark.asyncio
async def test_connect_error_maps_to_unreachable():
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client, _ = make_client(respond)
    with pytest.raises(CLIProxyUnreachable):
        await client.auth_status("s1")


@pytest.mark.asyncio
async def test_oauth_callback_sends_normalizer_provider_and_redirect_url():
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v0/management/oauth-callback"
        body = json.loads(request.content)
        assert body == {
            "provider": "xai",
            "redirect_url": "http://127.0.0.1:56121/callback?code=c&state=s",
        }
        return httpx.Response(200, json={"status": "ok"})

    client, recorder = make_client(respond)
    spec = get_cliproxy_provider("grok")
    assert spec is not None
    await client.oauth_callback(
        spec, redirect_url="http://127.0.0.1:56121/callback?code=c&state=s"
    )
    assert len(recorder.requests) == 1


@pytest.mark.asyncio
async def test_oauth_callback_rejected_for_device_flow():
    client, recorder = make_client(lambda request: httpx.Response(200, json={}))
    spec = get_cliproxy_provider("kimi")
    assert spec is not None
    with pytest.raises(CLIProxyConflict):
        await client.oauth_callback(spec, redirect_url="http://x/callback")
    assert recorder.requests == []


@pytest.mark.asyncio
async def test_auth_status_unwraps_status_field():
    client, _ = make_client(
        lambda request: httpx.Response(200, json={"status": "wait"})
    )
    assert await client.auth_status("s1") == "wait"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"status": "error", "error": " unknown or expired state "},
         ("error", "unknown or expired state")),
        ({"status": "ok"}, ("ok", "")),
        ({"status": "wait"}, ("wait", "")),
        # Anything but the three statuses reads as error, never as wait.
        ({"status": "pending", "error": "x"}, ("error", "x")),
        ({"status": "error", "error": 42}, ("error", "")),
        ({}, ("error", "")),
        (["not", "a", "dict"], ("error", "")),
    ],
)
async def test_auth_status_detail_carries_the_proxys_error_text(body, expected):
    client, _ = make_client(lambda request: httpx.Response(200, json=body))
    assert await client.auth_status_detail("s1") == expected


@pytest.mark.asyncio
async def test_list_auth_files_accepts_both_response_shapes():
    files = [{"name": "claude-a.json", "provider": "claude"}]
    client, _ = make_client(lambda request: httpx.Response(200, json={"files": files}))
    assert await client.list_auth_files() == files
    client, _ = make_client(lambda request: httpx.Response(200, json=files))
    assert await client.list_auth_files() == files


# ── auth-entry provider matching ────────────────────────────────────────────
# The listed spelling is proxy-version-dependent: the pinned v7.1.61 binary
# reports the gemini entry as provider "gemini-cli" (observed live
# 2026-08-02, which made a completed Gemini login read as logged out) while
# the catalog field, the auth file's own type field, and older binaries say
# "gemini". Matching must accept the union per target.

GEMINI_SPEC = get_cliproxy_provider("gemini-cli")
GROK_SPEC = get_cliproxy_provider("grok")
assert GEMINI_SPEC is not None and GROK_SPEC is not None


def _entry(**fields):
    return {"disabled": False, "unavailable": False, **fields}


def test_active_login_entry_accepts_the_v7_listing_spelling():
    entry = _entry(name="gemini-a.json", provider="gemini-cli")
    assert active_login_entry([entry], GEMINI_SPEC) is entry


def test_active_login_entry_accepts_the_catalog_spelling():
    entry = _entry(name="gemini-a.json", provider="gemini")
    assert active_login_entry([entry], GEMINI_SPEC) is entry


def test_auth_entry_match_falls_back_to_type_when_provider_is_missing():
    # Defensive: real v7 listings set provider and type together, but the
    # auth file's own JSON carries only "type", so a file-shaped dict (or a
    # binary that lists without provider) must still resolve.
    entry = _entry(name="gemini-a.json", type="gemini")
    assert active_login_entry([entry], GEMINI_SPEC) is entry


def test_present_login_entry_keeps_backoff_and_prefers_available():
    """Presence vs availability (dogfood 2026-08-05): an error-backoff
    entry is still a login; an available sibling wins when both exist;
    disabled stays a hard no for both predicates."""
    backoff = _entry(
        name="gemini-a.json", provider="gemini-cli", unavailable=True
    )
    available = _entry(name="gemini-b.json", provider="gemini")
    assert present_login_entry([backoff, available], GEMINI_SPEC) is available
    assert present_login_entry([backoff], GEMINI_SPEC) is backoff
    # The strict predicate keeps refusing the backoff entry.
    assert active_login_entry([backoff], GEMINI_SPEC) is None
    disabled = _entry(name="gemini-c.json", provider="gemini", disabled=True)
    assert present_login_entry([disabled], GEMINI_SPEC) is None


def test_auth_entry_match_never_crosses_providers():
    claude = _entry(name="claude-a.json", provider="claude")
    assert active_login_entry([claude], GEMINI_SPEC) is None
    assert auth_entry_matches_spec(claude, GEMINI_SPEC) is False
    assert auth_entry_matches_spec(_entry(name="x.json"), GEMINI_SPEC) is False


def test_auth_entry_match_accepts_both_grok_spellings():
    # grok diverges by design (id "grok", file provider "xai"); both listed
    # spellings must resolve to the grok target and to nothing else.
    for spelling in ("xai", "grok"):
        entry = _entry(name="xai-a.json", provider=spelling)
        assert auth_entry_matches_spec(entry, GROK_SPEC) is True
        assert auth_entry_matches_spec(entry, GEMINI_SPEC) is False


def test_active_login_entry_still_skips_disabled_and_unavailable():
    files = [
        _entry(name="gemini-a.json", provider="gemini-cli", disabled=True),
        _entry(name="gemini-b.json", provider="gemini-cli", unavailable=True),
    ]
    assert active_login_entry(files, GEMINI_SPEC) is None


@pytest.mark.asyncio
async def test_ensure_tool_prefix_disabled_prefers_fields_patch():
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "PATCH"
        assert request.url.path == "/v0/management/auth-files/fields"
        body = json.loads(request.content)
        assert body == {"name": "claude-a.json", "tool_prefix_disabled": True}
        return httpx.Response(200, json={"status": "ok"})

    client, recorder = make_client(respond)
    await client.ensure_tool_prefix_disabled("claude-a.json")
    assert len(recorder.requests) == 1


@pytest.mark.asyncio
async def test_ensure_tool_prefix_disabled_falls_back_to_reupload():
    auth_json = {"type": "claude", "access_token": "redacted"}

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v0/management/auth-files/fields":
            return httpx.Response(404, json={"error": "not found"})
        if path == "/v0/management/auth-files/download":
            return httpx.Response(200, content=json.dumps(auth_json).encode())
        if path == "/v0/management/auth-files" and request.method == "POST":
            return httpx.Response(200, json={"status": "ok"})
        raise AssertionError(f"unexpected request: {request.method} {path}")

    client, recorder = make_client(respond)
    await client.ensure_tool_prefix_disabled("claude-a.json")

    upload = recorder.requests[-1]
    assert upload.method == "POST"
    assert b'"tool_prefix_disabled": true' in upload.content


@pytest.mark.asyncio
async def test_config_knobs_skip_routes_the_binary_does_not_serve():
    def respond(request: httpx.Request) -> httpx.Response:
        # Live v7 binaries wrap each knob in {<last path segment>: value}.
        if request.url.path.endswith("/request-retry"):
            return httpx.Response(200, json={"request-retry": 3})
        if request.url.path.endswith("/api-keys"):
            return httpx.Response(200, json={"api-keys": ["cpx-a"]})
        if request.url.path.endswith("/strategy"):
            return httpx.Response(200, json={"strategy": "round-robin"})
        return httpx.Response(404, text="404 page not found")

    client, _ = make_client(respond)
    knobs = await client.get_config_knobs()
    assert knobs["request-retry"] == 3
    assert knobs["api-keys"] == ["cpx-a"]
    assert knobs["routing/strategy"] == "round-robin"
    assert "oauth-model-alias" not in knobs


@pytest.mark.asyncio
async def test_set_config_knob_wraps_by_kind_and_rejects_unknown():
    bodies: dict[str, object] = {}

    def respond(request: httpx.Request) -> httpx.Response:
        bodies[request.url.path] = json.loads(request.content)
        return httpx.Response(200, json={"status": "ok"})

    client, _ = make_client(respond)
    await client.set_config_knob("request-retry", 5)
    await client.set_config_knob("api-keys", ["cpx-a", "cpx-b"])
    await client.set_config_knob("oauth-excluded-models", {"claude": ["m1"]})
    assert bodies["/v0/management/request-retry"] == {"value": 5}
    assert bodies["/v0/management/api-keys"] == {"items": ["cpx-a", "cpx-b"]}
    assert bodies["/v0/management/oauth-excluded-models"] == {"claude": ["m1"]}
    with pytest.raises(ValueError):
        await client.set_config_knob("debug", True)


@pytest.mark.asyncio
async def test_generic_http_error_carries_proxy_message():
    client, _ = make_client(
        lambda request: httpx.Response(500, json={"error": "disk full"})
    )
    with pytest.raises(CLIProxyManagementError, match="disk full"):
        await client.auth_status("s1")


@pytest.mark.asyncio
async def test_not_found_on_named_resource_maps_to_not_found():
    client, _ = make_client(
        lambda request: httpx.Response(404, json={"error": "auth file not found"})
    )
    with pytest.raises(CLIProxyNotFound):
        await client.delete_auth_file("missing.json")

@pytest.mark.asyncio
async def test_resolve_or_mint_gatekeeper_reuses_first_configured_key():
    from nymeria.cliproxy.management_client import resolve_or_mint_gatekeeper

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v0/management/api-keys"
        return httpx.Response(200, json={"api-keys": ["cpx-first", "cpx-second"]})

    client, recorder = make_client(respond)
    assert await resolve_or_mint_gatekeeper(client) == "cpx-first"
    assert len(recorder.requests) == 1  # read only, no write


@pytest.mark.asyncio
async def test_resolve_or_mint_gatekeeper_mints_when_proxy_has_none():
    from nymeria.cliproxy.management_client import resolve_or_mint_gatekeeper

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"api-keys": []})
        assert request.method == "PUT"
        assert request.url.path == "/v0/management/api-keys"
        return httpx.Response(200, json={"status": "ok"})

    client, recorder = make_client(respond)
    minted = await resolve_or_mint_gatekeeper(client)
    assert minted.startswith("cpx-nymeria-")
    put = recorder.requests[-1]
    assert json.loads(put.content) == {"items": [minted]}


# ── OAuth session ledger + the stale-session guard ──────────────────────────
#
# The relogin trap: the proxy answers ok for a session it no longer knows
# (expired, ~10 min TTL), and confirm-on-ok then blesses a PRE-EXISTING auth
# file. The ledger is stamped inside start_oauth/oauth_callback so every
# surface (wizard, headless, REST routes, command facade) shares the one
# predicate in confirm_login_landed. Advisory + fail-open by design.

CLAUDE_AUTH_FILE = {
    "name": "claude-alice.json",
    "provider": "claude",
    "account": "alice@example.com",
}


def _confirm_responder(status: str = "ok"):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/management/get-auth-status":
            return httpx.Response(200, json={"status": status})
        if request.url.path == "/v0/management/auth-files":
            return httpx.Response(200, json=[dict(CLAUDE_AUTH_FILE)])
        if request.url.path.endswith("-auth-url"):
            return httpx.Response(200, json={"url": "https://x", "state": "s1"})
        if request.url.path == "/v0/management/oauth-callback":
            return httpx.Response(200, json={"status": "ok"})
        raise AssertionError(f"unexpected path {request.url.path}")

    return respond


def _backdate_session(state: str, age_seconds: float) -> None:
    started, delivered, preexisting = management_client._oauth_session_ledger[
        state
    ]
    management_client._oauth_session_ledger[state] = (
        time.monotonic() - age_seconds,
        delivered,
        preexisting,
    )


@pytest.mark.asyncio
async def test_confirm_ok_trusted_within_the_session_window():
    client, _ = make_client(_confirm_responder())
    spec = get_cliproxy_provider("claude")
    assert spec is not None
    await client.start_oauth(spec)
    status, detail = await confirm_login_landed(client, "s1", spec)
    assert status == "ok"
    assert detail == "alice@example.com"


@pytest.mark.asyncio
async def test_confirm_ok_refused_for_old_pasteless_relogin_session():
    """The responder lists an active Claude login at start_oauth time, so
    this is a RELOGIN: the pre-existing file could bless a stale ok."""
    client, _ = make_client(_confirm_responder())
    spec = get_cliproxy_provider("claude")
    assert spec is not None
    await client.start_oauth(spec)
    _backdate_session("s1", management_client.SESSION_OK_GUARD_SECONDS + 60)

    status, detail = await confirm_login_landed(client, "s1", spec)
    assert status == "error"
    assert "stale-session" in detail
    assert "restart the login" in detail


@pytest.mark.asyncio
async def test_confirm_ok_trusted_for_old_first_login_with_no_prior_file():
    """The relogin trap NEEDS a pre-existing active login to bless the
    stale ok; with none at start (a slow first login, e.g. a device flow
    approved late), the auth-file confirm alone is decisive and the guard
    must not refuse it."""
    landed = {"value": False}

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/management/get-auth-status":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v0/management/auth-files":
            files = [dict(CLAUDE_AUTH_FILE)] if landed["value"] else []
            return httpx.Response(200, json=files)
        if request.url.path.endswith("-auth-url"):
            return httpx.Response(200, json={"url": "https://x", "state": "s1"})
        raise AssertionError(f"unexpected path {request.url.path}")

    client, _ = make_client(respond)
    spec = get_cliproxy_provider("claude")
    assert spec is not None
    await client.start_oauth(spec)
    landed["value"] = True
    _backdate_session("s1", management_client.SESSION_OK_GUARD_SECONDS + 60)

    status, detail = await confirm_login_landed(client, "s1", spec)
    assert status == "ok"
    assert detail == "alice@example.com"


@pytest.mark.asyncio
async def test_confirm_ok_trusted_after_delivered_callback_even_when_old():
    """A callback the proxy ACCEPTED proves the session was alive, so an
    old ok stays trustworthy (a delivery to a dead session errors)."""
    client, _ = make_client(_confirm_responder())
    spec = get_cliproxy_provider("claude")
    assert spec is not None
    await client.start_oauth(spec)
    await client.oauth_callback(
        spec, redirect_url="http://127.0.0.1:54545/callback?code=c&state=s1"
    )
    _backdate_session("s1", management_client.SESSION_OK_GUARD_SECONDS + 60)

    status, detail = await confirm_login_landed(client, "s1", spec)
    assert status == "ok"
    assert detail == "alice@example.com"


@pytest.mark.asyncio
async def test_confirm_ok_fails_open_for_a_session_this_process_never_saw():
    """No stamp = no guard (e.g. an API restart mid-login): the guard is
    advisory, so an unknown state falls through to the auth-file confirm
    instead of refusing a legitimate long poll."""
    client, _ = make_client(_confirm_responder())
    spec = get_cliproxy_provider("claude")
    assert spec is not None

    status, detail = await confirm_login_landed(client, "unknown-state", spec)
    assert status == "ok"
    assert detail == "alice@example.com"


@pytest.mark.asyncio
async def test_oauth_callback_with_explicit_state_marks_delivery():
    client, _ = make_client(_confirm_responder())
    spec = get_cliproxy_provider("claude")
    assert spec is not None
    await client.start_oauth(spec)
    await client.oauth_callback(spec, code="c", state="s1")
    assert management_client._oauth_session_ledger["s1"][1] is True


@pytest.mark.asyncio
async def test_ledger_prunes_expired_sessions_on_stamp():
    client, _ = make_client(_confirm_responder())
    spec = get_cliproxy_provider("claude")
    assert spec is not None
    management_client._oauth_session_ledger["old"] = (
        time.monotonic() - management_client._LEDGER_TTL_SECONDS - 1,
        False,
        False,
    )
    await client.start_oauth(spec)
    assert "old" not in management_client._oauth_session_ledger
    assert "s1" in management_client._oauth_session_ledger


# ── get-auth-status across proxy generations (S2) ───────────────────────────
#
# v7.1: 10-minute sessions, a completed session is deleted, an unknown state
# answers ok. v7.2+ (the v8.0.29 pin): 30-minute sessions, a completed one
# answers ok for 60 s more, an unknown or expired state answers error
# "unknown or expired state" (source: oauth_sessions.go + GetAuthStatus in
# both trees). FakeProxy answers like either generation for any state it is
# not told about, so the confirm sees exactly the wire each one produces.


class FakeProxy:
    def __init__(self, *, generation: str, preexisting: bool) -> None:
        assert generation in ("v7.1", "v7.2")
        self.generation = generation
        self.files: list[dict] = [dict(CLAUDE_AUTH_FILE)] if preexisting else []
        self.answers: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []

    def land(self, account: str = "bob@example.com") -> None:
        self.files.append(
            {"name": f"claude-{account}.json", "provider": "claude", "account": account}
        )

    def status_paths(self) -> list[str]:
        return [
            str(request.url.params.get("state"))
            for request in self.requests
            if request.url.path == "/v0/management/get-auth-status"
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v0/management/anthropic-auth-url":
            return httpx.Response(200, json={"url": "https://x", "state": "s1"})
        if path == "/v0/management/auth-files":
            return httpx.Response(200, json=[dict(entry) for entry in self.files])
        if path == "/v0/management/oauth-callback":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/v0/management/get-auth-status":
            state = str(request.url.params.get("state"))
            if state in self.answers:
                return httpx.Response(200, json=self.answers[state])
            if self.generation == "v7.1":
                return httpx.Response(200, json={"status": "ok"})
            return httpx.Response(
                200, json={"status": "error", "error": "unknown or expired state"}
            )
        raise AssertionError(f"unexpected path {path}")


async def _started(proxy: FakeProxy) -> CLIProxyManagementClient:
    client = CLIProxyManagementClient(
        BASE, "cpm-test-secret", transport=httpx.MockTransport(proxy)
    )
    await client.start_oauth(CLAUDE_SPEC)
    return client


def _claude_spec() -> CLIProxyProviderSpec:
    spec = get_cliproxy_provider("claude")
    assert spec is not None
    return spec


CLAUDE_SPEC = _claude_spec()


@pytest.mark.asyncio
async def test_v72_unknown_state_with_a_landed_file_is_a_completed_login():
    """The S2 headline: a login polled more than a minute after it landed
    reads as "unknown or expired state" on v7.2+. That must report the
    login, not "Login failed"."""
    proxy = FakeProxy(generation="v7.2", preexisting=False)
    client = await _started(proxy)
    proxy.land()
    assert await confirm_login_landed(client, "s1", CLAUDE_SPEC) == (
        "ok",
        "bob@example.com",
    )


@pytest.mark.asyncio
async def test_v72_unknown_state_without_a_file_names_the_proxys_answer():
    proxy = FakeProxy(generation="v7.2", preexisting=False)
    client = await _started(proxy)
    status, detail = await confirm_login_landed(client, "s1", CLAUDE_SPEC)
    assert status == "error"
    assert "(unknown or expired state)" in detail
    assert "no active Claude" in detail
    assert "restart the login" in detail


@pytest.mark.asyncio
async def test_v72_unknown_state_relogin_inside_the_session_ttl_is_trusted():
    """Inside v7.2+'s 30-minute TTL an unknown state can only be a session
    that completed (or was cancelled), so the auth files decide even on a
    relogin. 20 minutes is past the old v7.1 window (540 s): a guard still
    on that window would refuse a login that landed."""
    proxy = FakeProxy(generation="v7.2", preexisting=True)
    client = await _started(proxy)
    _backdate_session("s1", 1200)
    assert 1200 > management_client.SESSION_OK_GUARD_SECONDS
    status, detail = await confirm_login_landed(client, "s1", CLAUDE_SPEC)
    assert (status, detail) == ("ok", "alice@example.com")


@pytest.mark.asyncio
async def test_v72_unknown_state_relogin_past_the_ttl_is_refused():
    """The relogin trap, v7.2+ shape: past the TTL an unknown state may be a
    session that expired unused, and the pre-existing file must not bless
    it as a new login."""
    proxy = FakeProxy(generation="v7.2", preexisting=True)
    client = await _started(proxy)
    _backdate_session("s1", management_client.SESSION_EXPIRY_GUARD_SECONDS + 60)
    status, detail = await confirm_login_landed(client, "s1", CLAUDE_SPEC)
    assert status == "error"
    assert "no longer knows this login session" in detail
    assert "check the provider's login list" in detail


@pytest.mark.asyncio
async def test_v72_unknown_state_past_the_ttl_is_trusted_when_safe():
    """The guard keeps its three exemptions on the new path: a first login
    (nothing to bless), a delivered callback (the session was alive), and a
    state this process never stamped (fail-open)."""
    first = FakeProxy(generation="v7.2", preexisting=False)
    client = await _started(first)
    first.land()
    _backdate_session("s1", management_client.SESSION_EXPIRY_GUARD_SECONDS + 60)
    assert await confirm_login_landed(client, "s1", CLAUDE_SPEC) == (
        "ok",
        "bob@example.com",
    )

    management_client._oauth_session_ledger.clear()
    delivered = FakeProxy(generation="v7.2", preexisting=True)
    client = await _started(delivered)
    await client.oauth_callback(
        CLAUDE_SPEC, redirect_url="http://127.0.0.1:54545/callback?code=c&state=s1"
    )
    _backdate_session("s1", management_client.SESSION_EXPIRY_GUARD_SECONDS + 60)
    assert (await confirm_login_landed(client, "s1", CLAUDE_SPEC))[0] == "ok"

    unstamped = FakeProxy(generation="v7.2", preexisting=True)
    client = CLIProxyManagementClient(
        BASE, "cpm-test-secret", transport=httpx.MockTransport(unstamped)
    )
    assert (await confirm_login_landed(client, "never-seen", CLAUDE_SPEC))[0] == "ok"


@pytest.mark.asyncio
async def test_a_later_start_does_not_prune_a_session_the_expiry_guard_covers():
    """The ledger must outlive the expiry window: a pruned entry fails open,
    so with a TTL near 30 minutes another login starting would erase the
    old session's stamp and reopen the trap for it."""
    proxy = FakeProxy(generation="v7.2", preexisting=True)
    client = await _started(proxy)
    _backdate_session("s1", management_client.SESSION_EXPIRY_GUARD_SECONDS + 120)
    # Another login starting stamps the ledger, which prunes old entries.
    management_client._ledger_stamp_start("s2", preexisting_active=True)
    assert "s1" in management_client._oauth_session_ledger
    status, detail = await confirm_login_landed(client, "s1", CLAUDE_SPEC)
    assert status == "error"
    assert "no longer knows this login session" in detail


@pytest.mark.asyncio
async def test_a_real_failure_reports_the_proxys_text_and_never_borrows_a_file():
    """Any error but the unknown-state answer is the proxy saying the login
    failed: its text is the detail, and the auth-file list is not consulted
    (a pre-existing login must not turn a failure into a success)."""
    proxy = FakeProxy(generation="v7.2", preexisting=True)
    client = await _started(proxy)
    proxy.answers["s1"] = {
        "status": "error",
        "error": "Authentication failed: access_denied\n",
    }
    before = len(proxy.requests)
    status, detail = await confirm_login_landed(client, "s1", CLAUDE_SPEC)
    assert (status, detail) == (
        "error",
        "The proxy reported: Authentication failed: access_denied.",
    )
    after = [request.url.path for request in proxy.requests[before:]]
    assert after == ["/v0/management/get-auth-status"]

    proxy.answers["s1"] = {"status": "error"}
    assert await confirm_login_landed(client, "s1", CLAUDE_SPEC) == ("error", "")

    proxy.answers["s1"] = {"status": "error", "error": "x" * 1000}
    _status, detail = await confirm_login_landed(client, "s1", CLAUDE_SPEC)
    assert len(detail) < 400 and detail.endswith("x...")


@pytest.mark.asyncio
async def test_wait_never_touches_the_auth_files():
    proxy = FakeProxy(generation="v7.2", preexisting=True)
    client = await _started(proxy)
    proxy.answers["s1"] = {"status": "wait"}
    before = len(proxy.requests)
    assert await confirm_login_landed(client, "s1", CLAUDE_SPEC) == ("wait", "")
    assert [r.url.path for r in proxy.requests[before:]] == [
        "/v0/management/get-auth-status"
    ]


@pytest.mark.asyncio
async def test_an_old_ok_is_trusted_on_v72_and_refused_on_v71():
    """The ok-guard exists for v7.1's unknown-state ok. On v7.2+ an ok is a
    real completion at any age (an xAI device code runs 30 minutes), so the
    guard first asks the proxy how it answers a state nobody owns."""
    for generation, expected in (("v7.2", "ok"), ("v7.1", "error")):
        management_client._oauth_session_ledger.clear()
        proxy = FakeProxy(generation=generation, preexisting=True)
        client = await _started(proxy)
        proxy.answers["s1"] = {"status": "ok"}
        _backdate_session("s1", management_client.SESSION_OK_GUARD_SECONDS + 60)
        status, detail = await confirm_login_landed(client, "s1", CLAUDE_SPEC)
        assert status == expected, generation
        if expected == "error":
            assert "stale-session" in detail
        probed = [state for state in proxy.status_paths() if state != "s1"]
        assert len(probed) == 1, generation
        assert probed[0].startswith("nymeria-probe-")


@pytest.mark.asyncio
async def test_a_young_ok_never_runs_the_generation_probe():
    proxy = FakeProxy(generation="v7.1", preexisting=True)
    client = await _started(proxy)
    assert await confirm_login_landed(client, "s1", CLAUDE_SPEC) == (
        "ok",
        "alice@example.com",
    )
    assert proxy.status_paths() == ["s1"]


@pytest.mark.asyncio
async def test_unknown_state_probe_caches_definite_answers_only():
    for generation, expected in (("v7.1", True), ("v7.2", False)):
        proxy = FakeProxy(generation=generation, preexisting=False)
        client = CLIProxyManagementClient(
            BASE, "cpm-test-secret", transport=httpx.MockTransport(proxy)
        )
        assert await client.unknown_state_answers_ok() is expected
        assert await client.unknown_state_answers_ok() is expected
        assert len(proxy.status_paths()) == 1, generation
        state = proxy.status_paths()[0]
        # A state the proxy's validator accepts (ValidateOAuthState: <=128
        # chars of [A-Za-z0-9._-], no "..").
        assert len(state) <= 128 and ".." not in state
        assert all(ch.isalnum() or ch in "-_." for ch in state)

    # A failed or odd probe is the conservative True, and is retried later.
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("refused", request=request)
        if calls["n"] == 2:
            return httpx.Response(200, json={"status": "wait"})
        return httpx.Response(
            200, json={"status": "error", "error": "unknown or expired state"}
        )

    client, _ = make_client(flaky)
    assert await client.unknown_state_answers_ok() is True
    assert await client.unknown_state_answers_ok() is True
    assert await client.unknown_state_answers_ok() is False
    assert await client.unknown_state_answers_ok() is False
    assert calls["n"] == 3
