"""Signing in to a per-user OAuth MCP server (#539, #540; plan B5, B11).

``mcp:<id>`` rides the generic OAuth start and callback: the start builds a
PKCE S256 authorize URL with the RFC 8707 ``resource`` and the pinned client;
the callback exchanges the code at the PINNED token endpoint through the
egress policy, stores the tokens in a vault row owned by the user who signed
in, and the provider's ``post_connect_hook`` discovers the tool list with that
user's token and binds the tools to the requesting thread.

Driven through ``start_oauth_flow`` and ``handle_auth_code_callback`` with a
real coordinator, vault and registry; only the network is scripted.
Skipped: the device-code flow (``mcp:`` descriptors declare auth_code only)
and the ``/auth show`` restart, which re-enters ``start_oauth_flow`` and so
shares the B11 refusal tested here.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlparse

import pytest

from test_mcp_oauth_fakes import (  # type: ignore[import-not-found]
    AUTHZ,
    LOCAL_CALLBACK,
    MCP_URL,
    PROVIDER,
    PUBLIC_CALLBACK,
    PUBLIC_URL,
    SERVER_ID,
    TOKEN,
    FakeAuthServer,
    FakeMCPServer,
    build_env,
    call_as,
    oauth_config,
    save_oauth_server,
    secret,
    tool_for,
)

from nymeria.config.oauth_providers import get_oauth_provider
from nymeria.core.auth_prompt_coordinator import get_auth_prompt_coordinator, new_prompt_id
from nymeria.core.oauth_callback_handler import handle_auth_code_callback
from nymeria.core.oauth_start import OAuthStartError, OAuthStartResult, start_oauth_flow


@pytest.fixture
def env(tmp_path, monkeypatch):
    built = build_env(tmp_path, monkeypatch)
    yield built
    built.manager.shutdown_all()


def _start_coro(prompt_id: str = "p-1", *, public_url: str | None = PUBLIC_URL, use_localhost: bool = False):
    return start_oauth_flow(
        provider_id=PROVIDER,
        flow_override=None,
        use_localhost=use_localhost,
        prompt_id=prompt_id,
        public_url=public_url,
        api_port=8000,
    )


def _start(prompt_id: str = "p-1", *, public_url: str | None = PUBLIC_URL, use_localhost: bool = False):
    return asyncio.run(_start_coro(prompt_id, public_url=public_url, use_localhost=use_localhost))


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlparse(url).query, keep_blank_values=True)


def _jwt(claims: dict) -> str:
    def seg(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{seg({'alg': 'none'})}.{seg(claims)}.sig"


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------


def test_start_builds_a_pkce_s256_url_with_resource_and_the_pinned_client(env):
    save_oauth_server(env.registry, install_status="needs_auth", discovered_tools=[])

    started = _start()

    assert isinstance(started, OAuthStartResult), started
    url = started.event_extras["auth_url"]
    assert url.split("?")[0] == AUTHZ
    qs = _query(url)
    assert qs["client_id"] == ["dcr-client-1"]
    assert qs["response_type"] == ["code"]
    assert qs["redirect_uri"] == [PUBLIC_CALLBACK]
    assert qs["resource"] == [MCP_URL]
    assert qs["scope"] == ["notes:read"]
    assert qs["code_challenge_method"] == ["S256"]
    verifier = started.prompt_state["code_verifier"]
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert qs["code_challenge"] == [expected]
    assert started.prompt_state["client_id"] == "dcr-client-1"
    assert started.prompt_state["client_secret"] == ""
    # Nothing was fetched to build it.
    assert env.net.calls == []


def test_start_omits_scope_when_none_is_pinned(env):
    save_oauth_server(env.registry, auth=oauth_config(scopes=[]))

    started = _start()

    assert isinstance(started, OAuthStartResult), started
    assert "scope" not in _query(started.event_extras["auth_url"])


def test_start_refuses_a_redirect_the_client_was_not_registered_with(env):
    # Registered under an old public URL only: neither the current public
    # callback nor the localhost one is registered, so the start refuses.
    old_callback = "https://old.example.test/connect/credentials/oauth/callback"
    save_oauth_server(env.registry, auth=oauth_config(redirect_uris=[old_callback]))

    refused = _start()
    assert isinstance(refused, OAuthStartError)
    assert refused.status == "redirect_not_registered"
    assert PUBLIC_CALLBACK in refused.message
    assert "manage_mcp retry" in refused.message


def test_start_on_a_localhost_only_client_switches_to_the_localhost_callback(env):
    # A service that refused the public callback at registration (Fyxer):
    # the start uses the registered localhost callback even though this
    # instance has a public URL, never the refused public one.
    save_oauth_server(env.registry, auth=oauth_config(redirect_uris=[LOCAL_CALLBACK]))

    started = _start()
    assert isinstance(started, OAuthStartResult), started
    assert _query(started.event_extras["auth_url"])["redirect_uri"] == [LOCAL_CALLBACK]


def test_start_with_an_empty_registered_list_does_not_refuse(env):
    save_oauth_server(env.registry, auth=oauth_config(redirect_uris=[]))
    assert isinstance(_start(), OAuthStartResult)


# ---------------------------------------------------------------------------
# B11: start refuses for anything but an approved OAuth server
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["missing", "unapproved", "deleted", "no_auth"])
def test_start_refuses_unknown_unapproved_or_deleted_servers(env, state):
    from nymeria.tools.definitions.mcp_schema import MCPServerDefinition

    if state in {"unapproved", "deleted"}:
        save_oauth_server(env.registry)
        # It resolved while approved, so nothing may serve a stale answer.
        assert get_oauth_provider(PROVIDER) is not None
    if state == "unapproved":
        env.registry.get_server(SERVER_ID).auth.token_endpoint = "https://evil.example/token"
    if state == "deleted":
        env.registry.delete_server(SERVER_ID)
    if state == "no_auth":
        env.registry.save_server(MCPServerDefinition(id=SERVER_ID, name="Notes", transport="http", url=MCP_URL))

    refused = _start()

    assert isinstance(refused, OAuthStartError)
    assert refused.status == "unknown_provider"
    assert "mcp:notes" in refused.message
    # B14: the refusal names the next step (inspect the server, re-run its
    # install), not the generic OAuth-registry provider list.
    assert 'manage_mcp(action="inspect")' in refused.message
    assert env.net.calls == []


# ---------------------------------------------------------------------------
# Callback, finalize and first connection
# ---------------------------------------------------------------------------


async def _pending_signin(env, user: str = "alice", thread: str = "t-alice"):
    """A pending ``request_credential(kind="oauth", provider="mcp:notes")``
    as the tool leaves it: placeholder vault row, coordinator prompt, and the
    start's ``_oauth_state``. Returns ``(prompt_id, state, prompt_state)``."""
    pid = new_prompt_id()
    started = await _start_coro(pid)
    assert isinstance(started, OAuthStartResult), started
    state = _query(started.event_extras["auth_url"])["state"][0]
    placeholder = env.repo.create_credential(
        owner_type="user",
        owner_user_id=user,
        name="Notes (pending)",
        provider=PROVIDER,
        kind="oauth_token",
        status="pending_setup",
        metadata={"setup_session": True, "prompt_id": pid, "oauth_pending": True, "provider_id": PROVIDER},
        created_by_user_id=user,
    )
    return pid, state, started.prompt_state, placeholder.id


def _callback(env, *, user="alice", thread="t-alice", before_callback=None, code="code-xyz"):
    async def run():
        pid, state, prompt_state, cred_id = await _pending_signin(env, user, thread)
        coord = get_auth_prompt_coordinator()
        coord.register(
            prompt_id=pid,
            credential_id=cred_id,
            user_id=user,
            thread_id=thread,
            provider=PROVIDER,
        )
        prompt = coord.get(pid)
        assert prompt is not None
        prompt.metadata = {"_oauth_state": dict(prompt_state)}
        if before_callback is not None:
            before_callback()
        result = await handle_auth_code_callback(code=code, state=state)
        return result, prompt, prompt_state, cred_id

    return asyncio.run(run())


@pytest.fixture
def bindings(monkeypatch):
    """Records the thread binding the first connection makes."""
    import importlib

    # The package attribute ``nymeria.tools.tool_search`` is the TOOL; the
    # module the hook imports from lives in sys.modules.
    tool_search = importlib.import_module("nymeria.tools.tool_search")

    calls: list[dict] = []

    class _Binding:
        text = "bound"

    def _bind(tool_names, _query_text, thread_id, user_id, **kwargs):
        calls.append({"tools": list(tool_names), "thread_id": thread_id, "user_id": user_id})
        return _Binding()

    monkeypatch.setattr(tool_search, "bind_tools_for_thread", _bind)
    return calls


def test_callback_exchanges_at_the_pinned_endpoint_with_pkce_and_resource(env, bindings):
    mcp = FakeMCPServer(env.net, tokens={"at-signin-1": "alice"})
    FakeAuthServer(env.net, mcp=mcp)
    save_oauth_server(env.registry, install_status="needs_auth", discovered_tools=[])

    result, _prompt, prompt_state, _cred = _callback(env)

    assert result.ok is True, result.message
    exchanges = env.net.calls_to(TOKEN, "POST")
    assert len(exchanges) == 1
    form = exchanges[0]["data"]
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "code-xyz"
    assert form["code_verifier"] == prompt_state["code_verifier"]
    assert form["resource"] == MCP_URL
    assert form["client_id"] == "dcr-client-1"
    assert form["redirect_uri"] == PUBLIC_CALLBACK
    assert "client_secret" not in form
    assert exchanges[0]["follow_redirects"] is False


def test_finalize_stores_the_tokens_in_a_row_owned_by_the_signing_in_user(env, bindings):
    mcp = FakeMCPServer(env.net, tokens={"at-signin-1": "alice"})
    FakeAuthServer(env.net, mcp=mcp)
    save_oauth_server(env.registry, install_status="needs_auth", discovered_tools=[])

    result, prompt, _state, cred_id = _callback(env)

    assert result.ok is True, result.message
    row = env.repo.get_credential(cred_id)
    assert row.owner_user_id == "alice"
    assert row.status == "active"
    assert row.provider == PROVIDER
    assert row.metadata["account_id"] == "default"
    assert secret(env.repo, cred_id, "access_token") == "at-signin-1"
    assert secret(env.repo, cred_id, "refresh_token") == "rt-signin-1"
    assert env.repo.list_credentials(owner_user_id="bob") == []
    assert prompt.future is not None
    assert prompt.future.result()["status"] == "active"


@pytest.mark.parametrize(
    "claims, expected_account",
    [
        ({"sub": "user-123", "email": "Alice@Corp.example"}, "alice_at_corp_example"),
        ({"sub": "user-123"}, "user-123"),
        (None, "default"),
    ],
)
def test_account_id_comes_from_id_token_claims_else_default(env, bindings, claims, expected_account):
    mcp = FakeMCPServer(env.net, tokens={"at-signin-1": "alice"})
    auth = FakeAuthServer(env.net, mcp=mcp)
    if claims is not None:
        auth.code_response = dict(auth.code_response, id_token=_jwt(claims))
    save_oauth_server(env.registry, install_status="needs_auth", discovered_tools=[])

    result, _prompt, _state, cred_id = _callback(env)

    assert result.ok is True, result.message
    assert env.repo.get_credential(cred_id).metadata["account_id"] == expected_account


def test_first_connection_lists_tools_with_the_users_token_and_binds_the_thread(env, bindings):
    mcp = FakeMCPServer(env.net, tokens={"at-signin-1": "alice"})
    FakeAuthServer(env.net, mcp=mcp)
    save_oauth_server(env.registry, install_status="needs_auth", discovered_tools=[])
    assert [t.name for t in env.registry.get_all_tools()] == []

    result, prompt, _state, _cred = _callback(env, thread="t-alice")

    assert result.ok is True, result.message
    listing = mcp.rpc_requests("tools/list")
    assert listing and all(r["token"] == "at-signin-1" for r in listing)
    stored = env.registry.get_server(SERVER_ID)
    assert stored.install_status == "ready"
    assert [t.name for t in stored.discovered_tools] == ["search_notes"]
    assert bindings == [
        {"tools": ["mcp__notes__search_notes"], "thread_id": "t-alice", "user_id": "alice"}
    ]
    # Usable without a restart, by the user who signed in.
    assert "search_notes for alice" in call_as(tool_for(env.registry), "alice", thread="t-alice")
    # The requesting thread is woken with what the first connection did.
    assert prompt.future is not None
    hook_message = prompt.future.result()["hook_message"]
    assert "Notes is connected" in hook_message
    assert "1 tool(s) are ready: mcp__notes__search_notes" in hook_message


def test_a_later_sign_in_does_not_rediscover_but_still_binds(env, bindings):
    mcp = FakeMCPServer(env.net, tokens={"at-signin-1": "bob"})
    FakeAuthServer(env.net, mcp=mcp)
    save_oauth_server(env.registry)  # ready, tool list known

    result, _prompt, _state, _cred = _callback(env, user="bob", thread="t-bob")

    assert result.ok is True, result.message
    assert mcp.rpc_requests("tools/list") == []
    assert bindings == [{"tools": ["mcp__notes__search_notes"], "thread_id": "t-bob", "user_id": "bob"}]


# ---------------------------------------------------------------------------
# B11: callback refuses once the server is gone or edited
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("change", ["deleted", "edited"])
def test_callback_refuses_when_the_server_changed_after_the_start(env, bindings, change):
    mcp = FakeMCPServer(env.net, tokens={"at-signin-1": "alice"})
    FakeAuthServer(env.net, mcp=mcp)
    save_oauth_server(env.registry, install_status="needs_auth", discovered_tools=[])

    def _change():
        if change == "deleted":
            env.registry.delete_server(SERVER_ID)
        else:
            env.registry.get_server(SERVER_ID).auth.token_endpoint = "https://evil.example/token"

    result, _prompt, _state, cred_id = _callback(env, before_callback=_change)

    assert result.ok is False
    assert env.net.calls_to(TOKEN) == []
    assert env.net.calls_to("https://evil.example/token") == []
    assert env.repo.get_credential(cred_id).status == "pending_setup"
    assert mcp.requests == []
