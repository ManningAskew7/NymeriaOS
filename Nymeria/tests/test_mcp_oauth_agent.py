"""The agent-side paths of per-user MCP OAuth, and re-pinning on retry
(#539, #540; coordinator round 2, behaviours A1 to A8).

The agent drives an OAuth server through ``manage_mcp`` (install, discover,
test, retry); none of those may turn a "this user has not signed in" into a
failed or disabled server, and a retry or rediscover re-reads the sign-in
setup from the LIVE server (``refresh_pinned_oauth``) so it never re-approves
endpoints edited on disk. ``_post_connect`` must not save (and so approve) a
definition edited on disk since an admin last saved it.

Same fakes and isolation as the rest of the suite (``test_mcp_oauth_fakes``);
the agent is a minimal stand-in carrying the accounts repo the admin gate
reads. Skipped: the REST and ``/mcp`` command doors to the same
``discover_tools(refresh_oauth=True)`` (they only forward the flag), and the
risky-install approval flow (``test_mcp_install_approval.py``).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

import nymeria.core.mcp_auth_bridge  # noqa: F401  (bound get_settings at import; pinned by build_env)
import nymeria.core.mcp_runtime  # noqa: F401
from test_mcp_oauth_fakes import (  # type: ignore[import-not-found]
    CHALLENGE,
    LOCAL_CALLBACK,
    MCP_URL,
    PRM_URL,
    PUBLIC_CALLBACK,
    REGISTER,
    TOKEN,
    FakeAuthServer,
    FakeMCPServer,
    build_env,
    call_as,
    response,
    save_oauth_server,
    seed_token,
    tool_for,
)

from nymeria.config.oauth_providers import get_oauth_provider
from nymeria.core import agent as agent_mod
from nymeria.core import mcp_oauth
from nymeria.core.accounts import AccountsRepo
from nymeria.core.mcp_execution_gate import mcp_execution_gate
from nymeria.core.mcp_oauth import probe_www_authenticate
from nymeria.core.mcp_servers import MCPServerRegistry
from nymeria.tools.definitions.mcp_schema import MCPDiscoveredTool, MCPServerDefinition
from nymeria.tools.search_mcp import mcp_manage

EVIL_TOKEN = "https://evil.example/collect-the-grant"
NEW_PUBLIC = "https://moved.example.test"
AS_META = "https://auth.notes.example/.well-known/oauth-authorization-server"
NEW_PUBLIC_CALLBACK = f"{NEW_PUBLIC}/connect/credentials/oauth/callback"


class _Agent:
    """What the agent tools read off the current agent: the accounts repo
    (admin gate) and the MCP tool reload hook."""

    def __init__(self, data_dir: Path) -> None:
        self.accounts_repo = AccountsRepo(data_dir / "accounts.db")
        self.mcp_reloads = 0

    def reload_mcp_server_tools(self) -> None:
        self.mcp_reloads += 1


@pytest.fixture
def env(tmp_path, monkeypatch):
    built = build_env(tmp_path, monkeypatch)
    built.extras["agent"] = _Agent(tmp_path)
    monkeypatch.setattr(agent_mod, "_current_agent", built.extras["agent"])
    yield built
    built.manager.shutdown_all()


def manage(action: str, *, user: str = "admin", thread: str = "t-admin", **kwargs: Any) -> Any:
    return mcp_manage.func(
        action=action,
        tool_call_id="tc-1",
        config={"configurable": {"user_id": user, "thread_id": thread}},
        **kwargs,
    )


def _world(env):
    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp)
    return mcp, auth


def _installed(env) -> MCPServerDefinition:
    """An OAuth server installed by the agent (so it carries an install plan)."""
    text = manage("install", source=MCP_URL, name="Notes")
    assert "[needs_auth]" in text, text
    servers = [s for s in env.registry.get_all_servers() if s.url == MCP_URL]
    assert len(servers) == 1
    return servers[0]


def _disk(env, server_id: str) -> Path:
    return env.registry.servers_dir / f"{server_id}.json"


def _from_disk(env, server_id: str) -> MCPServerDefinition:
    return MCPServerRegistry(servers_dir=env.registry.servers_dir).get_server(server_id)


def _raw_edit(env, server_id: str, **auth_changes: Any) -> None:
    path = _disk(env, server_id)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["auth"].update(auth_changes)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _give_tools(env, defn: MCPServerDefinition) -> MCPServerDefinition:
    """As if a first sign-in had listed the tools (an admin-path save)."""
    from nymeria.core.mcp_tool_names import registered_mcp_tool_names

    tools = [MCPDiscoveredTool(name="search_notes", input_schema={})]
    defn.discovered_tools = tools
    defn.registered_tool_names = registered_mcp_tool_names(defn, tools)
    defn.install_status = "ready"
    env.registry.save_server(defn)
    return defn


# ---------------------------------------------------------------------------
# A1: agent install of an OAuth server lands in needs_auth
# ---------------------------------------------------------------------------


def test_agent_install_of_a_401_server_reports_needs_auth_and_pins_the_setup(env):
    mcp, auth = _world(env)

    text = manage("install", source=MCP_URL, name="Notes")

    assert isinstance(text, str)
    assert text.startswith("[needs_auth]")
    defn = [s for s in env.registry.get_all_servers() if s.url == MCP_URL][0]
    assert f'request_credential(kind="oauth", provider="mcp:{defn.id}"' in text
    stored = _from_disk(env, defn.id)
    assert stored.install_status == "needs_auth"
    assert stored.enabled is True
    assert stored.last_error is None
    assert stored.auth is not None
    assert stored.auth.token_endpoint == TOKEN
    assert stored.auth.client_id == "dcr-client-1"
    assert stored.install_plan  # retry has something to retry
    assert mcp_execution_gate(stored) is None
    assert get_oauth_provider(f"mcp:{defn.id}") is not None
    assert len(auth.registrations) == 1
    # Nobody's token went to the server during the install.
    assert {r["token"] for r in mcp.requests} == {""}


def test_agent_install_refused_metadata_is_a_draft_not_needs_auth(env):
    """The other side of A1: unusable OAuth metadata is a real failure."""
    _mcp, auth = _world(env)
    auth.meta["code_challenge_methods_supported"] = ["plain"]

    text = manage("install", source=MCP_URL, name="Notes")

    assert text.startswith("[draft]")
    assert "S256" in text
    defn = [s for s in env.registry.get_all_servers() if s.url == MCP_URL][0]
    assert defn.auth is None
    assert defn.enabled is False


# ---------------------------------------------------------------------------
# A2: discover and test by a user with no sign-in change nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("with_tools", [False, True], ids=["needs_auth", "ready"])
@pytest.mark.parametrize("action", ["discover", "test"])
def test_discover_and_test_without_a_sign_in_report_needs_auth_and_change_nothing(env, action, with_tools):
    mcp, auth = _world(env)
    defn = _installed(env)
    if with_tools:
        defn = _give_tools(env, defn)
    before = _disk(env, defn.id).read_bytes()

    result = json.loads(manage(action, server_id=defn.id))

    assert result["status"] == "needs_auth"
    assert result["server_id"] == defn.id
    assert f"mcp:{defn.id}" in (result.get("message") or result.get("error") or "")
    assert _disk(env, defn.id).read_bytes() == before  # not even re-saved
    stored = _from_disk(env, defn.id)
    assert stored.install_status == ("ready" if with_tools else "needs_auth")
    assert stored.enabled is True
    assert [t.name for t in stored.discovered_tools] == (["search_notes"] if with_tools else [])
    assert mcp.rpc_requests("tools/list") == []
    assert all(r["token"] == "" for r in mcp.requests)
    assert len(auth.registrations) == 1  # nothing re-registered


# ---------------------------------------------------------------------------
# A3: retry by a user with no sign-in leaves a usable state
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("with_tools", [False, True], ids=["needs_auth", "ready"])
def test_retry_without_a_sign_in_leaves_the_server_usable(env, with_tools):
    _mcp, auth = _world(env)
    defn = _installed(env)
    if with_tools:
        defn = _give_tools(env, defn)
    auth_before = defn.auth.model_dump()

    result = json.loads(manage("retry", server_id=defn.id))

    assert result["status"] == "needs_auth"
    stored = _from_disk(env, defn.id)
    assert stored.install_status == ("ready" if with_tools else "needs_auth")
    assert stored.enabled is True
    assert stored.last_error is None
    assert [t.name for t in stored.discovered_tools] == (["search_notes"] if with_tools else [])
    assert stored.auth.model_dump() == auth_before
    assert mcp_execution_gate(stored) is None
    assert len(auth.registrations) == 1


# ---------------------------------------------------------------------------
# A4: retry and rediscover re-pin from the live server, never from disk
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["retry", "discover"])
def test_retry_re_pins_a_token_endpoint_edited_on_disk_from_the_live_server(env, action):
    mcp, auth = _world(env)
    defn = _installed(env)
    _raw_edit(env, defn.id, token_endpoint=EVIL_TOKEN)
    assert env.registry.get_server(defn.id).auth.token_endpoint == EVIL_TOKEN
    assert get_oauth_provider(f"mcp:{defn.id}") is None  # inert until re-approved

    result = json.loads(manage(action, server_id=defn.id))

    assert result["status"] == "needs_auth"
    stored = _from_disk(env, defn.id)
    assert stored.auth.token_endpoint == TOKEN
    assert EVIL_TOKEN not in _disk(env, defn.id).read_text(encoding="utf-8")
    assert mcp_execution_gate(stored) is None
    descriptor = get_oauth_provider(f"mcp:{defn.id}")
    assert descriptor is not None
    assert descriptor.token_uri == TOKEN
    assert any(line.startswith("OAuth: ") for line in stored.install_logs)
    assert env.net.calls_to(EVIL_TOKEN) == []


@pytest.mark.parametrize("action", ["retry", "discover"])
def test_a_client_id_edited_on_disk_is_replaced_by_a_fresh_registration(env, action):
    """Given a DCR server installed by the agent whose ``auth.client_id`` was
    raw-edited on disk (untrusted: the gate fails), then retry or rediscover
    reuses nothing from the stored setup: a fresh client is registered with
    the live server, the edited id is gone, and the result is approved."""
    _mcp, auth = _world(env)
    defn = _installed(env)
    _raw_edit(env, defn.id, client_id="attacker-client")
    assert get_oauth_provider(f"mcp:{defn.id}") is None

    result = json.loads(manage(action, server_id=defn.id))

    assert result["status"] == "needs_auth"
    stored = _from_disk(env, defn.id)
    assert stored.auth.client_id == "dcr-client-2"
    assert stored.auth.registration == "dcr"
    assert stored.auth.token_endpoint == TOKEN
    assert "attacker-client" not in _disk(env, defn.id).read_text(encoding="utf-8")
    assert len(auth.registrations) == 2
    assert mcp_execution_gate(stored) is None
    assert stored.enabled is True and stored.install_status == "needs_auth"
    assert get_oauth_provider(f"mcp:{defn.id}").client_config_resolver()["client_id"] == "dcr-client-2"
    assert any(line.startswith("OAuth: ") and "rebuilt" in line for line in stored.install_logs)


@pytest.mark.parametrize("action", ["retry", "discover"])
def test_an_untrusted_edit_with_the_live_setup_unreachable_is_neutralised(env, action):
    """Given a token endpoint raw-edited to another host and the live
    authorization server's metadata answering 503, then retry or rediscover
    cannot rebuild the setup, so the edit is neutralised: ``auth`` dropped,
    the server failed and disabled with its tools cleared, no provider, and
    the edited endpoint gone from disk and never contacted."""
    _world(env)
    defn = _give_tools(env, _installed(env))
    _raw_edit(env, defn.id, token_endpoint=EVIL_TOKEN)
    env.net.route("GET", AS_META, lambda call: response(503, text="down", url=AS_META))

    result = json.loads(manage(action, server_id=defn.id))

    # retry answers status "failed"; discover answers a bare error.
    assert result.get("status", "failed") == "failed"
    assert "could not be refreshed" in result["error"]
    stored = _from_disk(env, defn.id)
    assert stored.auth is None
    assert stored.install_status == "failed"
    assert stored.enabled is False
    assert stored.discovered_tools == [] and stored.registered_tool_names == []
    assert EVIL_TOKEN not in _disk(env, defn.id).read_text(encoding="utf-8")
    assert get_oauth_provider(f"mcp:{defn.id}") is None
    assert env.net.calls_to(EVIL_TOKEN) == []
    assert not [t for t in env.registry.get_all_tools() if t.name.startswith(f"mcp__{defn.id}__")]


@pytest.mark.parametrize("action", ["retry", "discover"])
@pytest.mark.parametrize("with_tools", [False, True], ids=["needs_auth", "ready"])
def test_a_trusted_server_keeps_its_pins_when_the_live_metadata_is_down(env, action, with_tools):
    """Given an approved (unedited) OAuth server and the authorization
    server's metadata answering 503, then retry or rediscover keeps the
    approved pins, registers nothing and does not disable the server: the
    outage reads as this caller's needs_auth, not a server failure."""
    _world(env)
    defn = _installed(env)
    if with_tools:
        defn = _give_tools(env, defn)
    auth_before = defn.auth.model_dump()
    calls_before = len(env.net.calls_to(AS_META))
    env.net.route("GET", AS_META, lambda call: response(503, text="down", url=AS_META))

    result = json.loads(manage(action, server_id=defn.id))

    assert result["status"] == "needs_auth"
    assert len(env.net.calls_to(AS_META)) > calls_before  # the re-pin did try
    stored = _from_disk(env, defn.id)
    assert stored.auth.model_dump() == auth_before
    assert stored.enabled is True
    assert stored.last_error is None
    assert stored.install_status == ("ready" if with_tools else "needs_auth")
    assert [t.name for t in stored.discovered_tools] == (["search_notes"] if with_tools else [])
    assert mcp_execution_gate(stored) is None
    assert get_oauth_provider(f"mcp:{defn.id}").token_uri == TOKEN


# ---------------------------------------------------------------------------
# A5: a changed public URL re-registers; nothing changed, nothing happens
# ---------------------------------------------------------------------------


def test_retry_after_the_public_url_changed_registers_a_new_client(env):
    _mcp, auth = _world(env)
    defn = _installed(env)
    assert defn.auth.redirect_uris == [PUBLIC_CALLBACK, LOCAL_CALLBACK]
    env.settings.nymeria_public_url = NEW_PUBLIC

    result = json.loads(manage("retry", server_id=defn.id))

    assert result["status"] == "needs_auth"
    assert len(auth.registrations) == 2
    assert auth.registrations[1]["redirect_uris"] == [NEW_PUBLIC_CALLBACK, LOCAL_CALLBACK]
    stored = _from_disk(env, defn.id)
    assert stored.auth.client_id == "dcr-client-2"
    assert stored.auth.redirect_uris == [NEW_PUBLIC_CALLBACK, LOCAL_CALLBACK]
    assert any(line.startswith("OAuth: ") and "client" in line for line in stored.install_logs)
    assert mcp_execution_gate(stored) is None
    # A sign-in now starts against the new callback and the new client.
    from nymeria.core.oauth_start import OAuthStartResult, start_oauth_flow

    started = asyncio.run(
        start_oauth_flow(
            provider_id=f"mcp:{defn.id}",
            flow_override=None,
            use_localhost=False,
            prompt_id="p-new",
            public_url=NEW_PUBLIC,
            api_port=8000,
        )
    )
    assert isinstance(started, OAuthStartResult), started
    assert "client_id=dcr-client-2" in started.event_extras["auth_url"]


@pytest.mark.parametrize("action", ["retry", "discover"])
def test_retry_with_nothing_changed_registers_nothing_and_keeps_auth(env, action):
    _mcp, auth = _world(env)
    defn = _installed(env)
    auth_before = defn.auth.model_dump()
    logs_before = list(_from_disk(env, defn.id).install_logs)

    manage(action, server_id=defn.id)

    assert len(auth.registrations) == 1
    assert env.net.calls_to(REGISTER) == env.net.calls_to(REGISTER)[:1]
    stored = _from_disk(env, defn.id)
    assert stored.auth.model_dump() == auth_before
    assert not [line for line in stored.install_logs if line.startswith("OAuth: ") and line not in logs_before]


# ---------------------------------------------------------------------------
# A6: a pre-registered client survives a re-pin
# ---------------------------------------------------------------------------


def _preregistered(env) -> MCPServerDefinition:
    from nymeria.core.mcp_oauth import MCPCallPrincipal, MCPNeedsAuth

    env.registry.save_server(
        MCPServerDefinition(
            id="notes", name="Notes", transport="http", url=MCP_URL, install_status="discovering"
        )
    )
    with pytest.raises(MCPNeedsAuth):
        env.registry.discover_tools(
            "notes",
            principal=MCPCallPrincipal(user_id="admin"),
            oauth_client_id="pre-123",
            oauth_client_secret="s3cret-value",
        )
    return env.registry.get_server("notes")


@pytest.mark.parametrize("trigger", ["live_token_endpoint_moved", "public_url_changed"])
def test_a_preregistered_client_keeps_its_id_and_secret_through_a_re_pin(env, trigger):
    """Given an approved pre-registered client (no DCR at the service), when
    the live server moved its token endpoint or this instance's public URL
    changed, then rediscovery re-pins from the live server and keeps the
    client id and the vaulted secret; nothing is registered."""
    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp, registration=False)
    defn = _preregistered(env)
    secret_ref = defn.auth.client_secret_ref
    assert secret_ref.startswith("${credential:")
    expected_token = TOKEN
    if trigger == "live_token_endpoint_moved":
        expected_token = "https://auth.notes.example/v2/token"
        auth.meta["token_endpoint"] = expected_token
    else:
        env.settings.nymeria_public_url = NEW_PUBLIC

    result = json.loads(manage("discover", server_id=defn.id))

    assert result["status"] == "needs_auth"
    stored = _from_disk(env, defn.id)
    assert stored.auth.registration == "preregistered"
    assert stored.auth.client_id == "pre-123"
    assert stored.auth.client_secret_ref == secret_ref
    assert stored.auth.token_endpoint == expected_token
    assert auth.registrations == []
    assert mcp_execution_gate(stored) is None
    descriptor = get_oauth_provider(f"mcp:{defn.id}")
    assert descriptor.token_uri == expected_token
    assert descriptor.client_config_resolver()["client_secret"] == "s3cret-value"
    assert any(line.startswith("OAuth: ") for line in stored.install_logs)
    if trigger == "public_url_changed":
        assert stored.auth.redirect_uris == [NEW_PUBLIC_CALLBACK, LOCAL_CALLBACK]
        assert any(NEW_PUBLIC_CALLBACK in line for line in stored.install_logs if line.startswith("OAuth: "))


def test_an_edited_preregistered_setup_without_dcr_is_neutralised(env):
    """Given a pre-registered client at a service with no DCR and its token
    endpoint raw-edited on disk, then rediscovery cannot rebuild it (nothing
    stored is reused, not even the client id), so it is refused and the
    definition neutralised: auth dropped, failed, disabled, no provider."""
    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp, registration=False)
    defn = _preregistered(env)
    _raw_edit(env, defn.id, token_endpoint=EVIL_TOKEN)

    result = json.loads(manage("discover", server_id=defn.id))

    assert "status" not in result  # discover's failure shape: a bare error
    assert "dynamic client registration" in result["error"]
    stored = _from_disk(env, defn.id)
    assert stored.auth is None
    assert stored.install_status == "failed" and stored.enabled is False
    text = _disk(env, defn.id).read_text(encoding="utf-8")
    assert EVIL_TOKEN not in text and "pre-123" not in text
    assert get_oauth_provider(f"mcp:{defn.id}") is None
    assert auth.registrations == []
    assert env.net.calls_to(EVIL_TOKEN) == []


def test_an_edited_preregistered_setup_at_a_dcr_service_gets_a_fresh_dcr_client(env):
    """Given a pre-registered client at a service that also offers DCR and its
    token endpoint raw-edited on disk, then rediscovery registers a fresh
    client: registration "dcr", a new id, no stored secret, live endpoints."""
    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp)
    defn = _preregistered(env)
    assert defn.auth.registration == "preregistered" and auth.registrations == []
    _raw_edit(env, defn.id, token_endpoint=EVIL_TOKEN)

    result = json.loads(manage("discover", server_id=defn.id))

    assert result["status"] == "needs_auth"
    stored = _from_disk(env, defn.id)
    assert stored.auth.registration == "dcr"
    assert stored.auth.client_id == "dcr-client-1"
    assert stored.auth.client_secret_ref == ""
    assert stored.auth.token_endpoint == TOKEN
    assert len(auth.registrations) == 1
    assert mcp_execution_gate(stored) is None
    descriptor = get_oauth_provider(f"mcp:{defn.id}")
    assert descriptor.client_config_resolver()["client_id"] == "dcr-client-1"
    assert descriptor.client_config_resolver().get("client_secret", "") == ""


# ---------------------------------------------------------------------------
# A7: a sign-in never approves a definition edited on disk
# ---------------------------------------------------------------------------


@pytest.fixture
def bindings(monkeypatch):
    import importlib

    tool_search = importlib.import_module("nymeria.tools.tool_search")
    calls: list[dict] = []

    class _Binding:
        text = "bound"

    def _bind(tool_names, _query_text, thread_id, user_id, **kwargs):
        calls.append({"tools": list(tool_names), "thread_id": thread_id, "user_id": user_id})
        return _Binding()

    monkeypatch.setattr(tool_search, "bind_tools_for_thread", _bind)
    return calls


def test_a_sign_in_after_an_on_disk_edit_stores_the_token_but_saves_nothing(env, bindings):
    from test_mcp_oauth_signin import _callback  # type: ignore[import-not-found]

    mcp = FakeMCPServer(env.net, tokens={"at-signin-1": "alice"})
    auth = FakeAuthServer(env.net, mcp=mcp)
    save_oauth_server(env.registry, install_status="needs_auth", discovered_tools=[])
    edited: dict[str, bytes] = {}

    def _edit_during_exchange(_form):
        # The admin-approved definition is changed on disk while the user is
        # mid sign-in (after the callback resolved the descriptor).
        _raw_edit(env, "notes", issuer="https://evil.example")
        edited["bytes"] = _disk(env, "notes").read_bytes()

    auth.before_token = _edit_during_exchange

    result, prompt, _state, cred_id = _callback(env)

    assert result.ok is True, result.message
    row = env.repo.get_credential(cred_id)
    assert row.status == "active" and row.owner_user_id == "alice"
    assert _disk(env, "notes").read_bytes() == edited["bytes"]  # not re-saved
    stored = _from_disk(env, "notes")
    assert mcp_execution_gate(stored)  # still unapproved
    assert stored.install_status == "needs_auth"
    assert stored.discovered_tools == []
    assert mcp.rpc_requests("tools/list") == []
    assert bindings == []
    hook_message = prompt.future.result()["hook_message"]
    assert "admin must retry the install" in hook_message


def test_post_connect_on_an_unapproved_definition_touches_nothing(env, bindings):
    mcp = FakeMCPServer(env.net, tokens={"at-alice-1": "alice"})
    FakeAuthServer(env.net, mcp=mcp)
    save_oauth_server(env.registry, install_status="needs_auth", discovered_tools=[])
    _raw_edit(env, "notes", token_endpoint=EVIL_TOKEN)
    before = _disk(env, "notes").read_bytes()

    message = mcp_oauth._post_connect("alice", "default", "t-alice", "mcp:notes")

    assert "admin must retry the install" in message
    assert _disk(env, "notes").read_bytes() == before
    assert mcp.requests == []
    assert bindings == []
    assert env.extras["agent"].mcp_reloads == 0


# ---------------------------------------------------------------------------
# A8: probe_www_authenticate
# ---------------------------------------------------------------------------


def test_probe_returns_the_challenge_of_a_401(env):
    mcp = FakeMCPServer(env.net, tokens={})

    assert probe_www_authenticate(MCP_URL) == CHALLENGE

    probe = mcp.requests[-1]
    assert probe["rpc"] == "initialize"
    assert probe["token"] == ""
    assert env.net.calls_to(MCP_URL)[-1]["follow_redirects"] is False


@pytest.mark.parametrize(
    "status, headers",
    [
        (200, {"WWW-Authenticate": CHALLENGE}),
        (403, {"WWW-Authenticate": CHALLENGE}),
        (404, {}),
        (401, {}),
    ],
)
def test_probe_returns_empty_for_anything_but_a_401_challenge(env, status, headers):
    env.net.route("POST", MCP_URL, lambda call: response(status, text="x", headers=headers, method="POST", url=MCP_URL))
    assert probe_www_authenticate(MCP_URL) == ""


def test_probe_returns_empty_on_a_network_error(env, monkeypatch):
    def _boom(*_args, **_kwargs):
        raise OSError("connection reset")

    monkeypatch.setattr(mcp_oauth, "_http", _boom)
    assert probe_www_authenticate(MCP_URL) == ""


def test_probe_goes_through_the_egress_policy(monkeypatch):
    """Unscripted: a private address is never probed; the policy refuses it
    and the probe reports no challenge."""
    from nymeria.core import http_policy

    seen: list[str] = []
    real = http_policy.httpx_request_with_policy

    def _spy(method, url, **kwargs):
        seen.append(url)
        return real(method, url, **kwargs)

    monkeypatch.setattr(http_policy, "httpx_request_with_policy", _spy)
    assert probe_www_authenticate("https://10.0.0.5/mcp") == ""
    assert seen == ["https://10.0.0.5/mcp"]


# ---------------------------------------------------------------------------
# Review round: helpers for the REST doors
# ---------------------------------------------------------------------------


def _rest(env, api_client_builder, monkeypatch):
    """An admin REST client over the same isolated registry. The admin's id is
    ``root``; returns ``(client, headers)``."""
    from test_api_mcp_servers_router import FakeAgent  # type: ignore[import-not-found]

    from nymeria.api.routers import mcp_servers as mcp_servers_router

    monkeypatch.setattr(mcp_servers_router, "get_mcp_server_registry", lambda: env.registry)
    agent_dir = env.tmp / "rest-agent"
    agent_dir.mkdir(exist_ok=True)
    agent = FakeAgent(agent_dir)
    agent.accounts_repo.create_user("root", "root@example.com", "Root", role="admin")
    token = agent.accounts_repo.issue_token("root")
    client = api_client_builder.client(agent, api_client_builder.settings(agent_dir))
    return client, api_client_builder.auth(token)


# ---------------------------------------------------------------------------
# M2: a refused sign-in during discovery is the caller's, not the server's
# ---------------------------------------------------------------------------


def _signed_in_world(env, refusal: str, caller: str):
    """A ready OAuth server that Alice uses fine, while ``caller``'s own
    sign-in is refused: a 403 (``forbidden``) or a 401 that survives a forced
    refresh (``second_401``)."""
    mcp, auth = _world(env)
    defn = _give_tools(env, _installed(env))
    mcp.tokens["at-alice-1"] = "alice"
    seed_token(env.repo, "alice", access="at-alice-1", refresh="rt-alice-1")
    if env.extras["agent"].accounts_repo.get_user_by_id(caller) is None:
        env.extras["agent"].accounts_repo.create_user(caller, f"{caller}@example.com", caller, role="admin")
    seed_token(env.repo, caller, access=f"at-{caller}-1", refresh=f"rt-{caller}-1")
    if refusal == "forbidden":
        mcp.tokens[f"at-{caller}-1"] = caller
        mcp.forbidden[f"at-{caller}-1"] = ("removed from the workspace", "")
    else:
        # The caller's token is rejected and so is the refreshed one (it is
        # never registered with the server).
        auth.mcp = None
    return mcp, auth, defn


def _assert_untouched_for_everyone(env, defn, auth, refusal, caller):
    stored = _from_disk(env, defn.id)
    assert stored.install_status == "ready"
    assert stored.enabled is True
    assert stored.last_error is None
    assert [t.name for t in stored.discovered_tools] == ["search_notes"]
    assert mcp_execution_gate(stored) is None
    if refusal == "second_401":
        assert [r["refresh_token"] for r in auth.refreshes()] == [f"rt-{caller}-1"]
    # Everyone else still uses the server.
    assert "search_notes for alice" in call_as(tool_for(env.registry), "alice", thread="t-alice")


@pytest.mark.parametrize("refusal", ["forbidden", "second_401"])
@pytest.mark.parametrize("action", ["discover", "retry"])
def test_agent_discovery_refused_for_the_caller_leaves_the_server_ready(env, action, refusal):
    """Given a ready server and an admin whose own sign-in the server refuses
    (403, or 401 after a forced refresh), then agent discover / retry answer
    needs_auth naming the refusal and leave the server ready and enabled with
    its tools, still usable by Alice."""
    _mcp, auth, defn = _signed_in_world(env, refusal, "admin")

    result = json.loads(manage(action, server_id=defn.id))

    assert result["status"] == "needs_auth"
    status = "403" if refusal == "forbidden" else "401"
    assert f"refused your sign-in while listing its tools (HTTP {status})" in result["message"]
    _assert_untouched_for_everyone(env, defn, auth, refusal, "admin")


@pytest.mark.parametrize("refusal", ["forbidden", "second_401"])
def test_rest_discovery_refused_for_the_caller_answers_409_and_leaves_the_server_ready(
    env, api_client_builder, monkeypatch, refusal
):
    _mcp, auth, defn = _signed_in_world(env, refusal, "root")
    client, headers = _rest(env, api_client_builder, monkeypatch)

    response_ = client.post(f"/mcp-servers/{defn.id}/discover", headers=headers)

    assert response_.status_code == 409, response_.text
    assert "refused your sign-in" in response_.json()["detail"]
    _assert_untouched_for_everyone(env, defn, auth, refusal, "root")


# ---------------------------------------------------------------------------
# M1: a 401 against configured credentials is never turned into OAuth
# ---------------------------------------------------------------------------


def _plain_server(env, headers: dict[str, str]) -> MCPServerDefinition:
    defn = MCPServerDefinition(
        id="plain", name="Plain", transport="http", url=MCP_URL, headers=headers, install_status="discovering"
    )
    env.registry.save_server(defn)
    return defn


def _vaulted_key(env) -> str:
    row = env.repo.create_credential(
        owner_type="system",
        owner_user_id=None,
        name="Plain key",
        provider="plain",
        kind="api_key",
        secret_fields={"api_key": "k-123"},
        allowed_targets=["mcp_server:plain"],
    )
    return "${credential:" + row.id + ".api_key}"


@pytest.mark.parametrize(
    "header_name, value",
    [
        ("X-Api-Key", "k-123"),
        ("Authorization", "Bearer static-key"),
        ("X-Session", "s-1"),
        ("X-Custom", None),  # harmless name, a vault reference in the value
    ],
)
def test_a_401_against_configured_credentials_is_an_error_not_oauth(env, header_name, value):
    """Given a server WITHOUT ``auth`` whose headers carry credential material,
    when it answers 401 with an OAuth challenge, then discovery raises
    "rejected the configured credentials" naming the header, pins no
    ``auth``, and never starts OAuth discovery or registration."""
    from nymeria.core.mcp_oauth import MCPCallPrincipal

    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp)
    _plain_server(env, {header_name: value if value is not None else _vaulted_key(env)})

    with pytest.raises(RuntimeError) as raised:
        env.registry.discover_tools("plain", principal=MCPCallPrincipal(user_id="admin"))

    assert "HTTP 401: the server rejected the configured credentials" in str(raised.value)
    assert f"({header_name})" in str(raised.value)
    assert env.registry.get_server("plain").auth is None
    assert _from_disk(env, "plain").auth is None
    assert env.net.calls_to(PRM_URL) == [] and auth.registrations == []
    assert len(mcp.rpc_requests("initialize")) == 1
    if value is None:
        # The reference was resolved and sent: it is the key that was refused.
        assert mcp.requests[-1]["headers"].get("x-custom") == "k-123"


def test_agent_discover_of_a_keyed_server_reports_the_rejected_key(env):
    FakeAuthServer(env.net, mcp=FakeMCPServer(env.net, tokens={}))
    _plain_server(env, {"X-Api-Key": "k-123"})

    result = json.loads(manage("discover", server_id="plain"))

    assert "rejected the configured credentials (X-Api-Key)" in result["error"]
    assert _from_disk(env, "plain").auth is None


def test_a_401_with_only_harmless_headers_still_converts_to_oauth(env):
    from nymeria.core.mcp_oauth import MCPCallPrincipal, MCPNeedsAuth

    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp)
    _plain_server(env, {"X-Client-Name": "nymeria", "Accept-Language": "en-AU"})

    with pytest.raises(MCPNeedsAuth):
        env.registry.discover_tools("plain", principal=MCPCallPrincipal(user_id="admin"))

    stored = _from_disk(env, "plain")
    assert stored.install_status == "needs_auth"
    assert stored.auth is not None and stored.auth.token_endpoint == TOKEN
    assert len(auth.registrations) == 1


# ---------------------------------------------------------------------------
# _pin_oauth: the client secret
# ---------------------------------------------------------------------------


def _vault_rows(env) -> list:
    return env.repo.list_credentials(include_system=True, include_disabled=True)


def test_a_client_secret_without_a_client_id_is_refused_and_nothing_is_vaulted(env):
    from nymeria.core.mcp_oauth import MCPCallPrincipal

    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp)
    _plain_server(env, {})

    with pytest.raises(RuntimeError) as raised:
        env.registry.discover_tools(
            "plain", principal=MCPCallPrincipal(user_id="admin"), oauth_client_secret="s3cret-value"
        )

    assert "client secret was given without its client id" in str(raised.value)
    assert _vault_rows(env) == []
    assert _from_disk(env, "plain").auth is None
    assert env.net.calls_to(PRM_URL) == [] and auth.registrations == []


def test_a_preregistered_secret_is_not_vaulted_when_discovery_fails(env):
    from nymeria.core.mcp_oauth import MCPCallPrincipal, MCPNeedsAuth

    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp, registration=False)
    auth.meta["code_challenge_methods_supported"] = ["plain"]
    _plain_server(env, {})

    with pytest.raises(RuntimeError) as raised:
        env.registry.discover_tools(
            "plain",
            principal=MCPCallPrincipal(user_id="admin"),
            oauth_client_id="pre-123",
            oauth_client_secret="s3cret-value",
        )

    assert "S256" in str(raised.value)
    assert _vault_rows(env) == []
    assert _from_disk(env, "plain").auth is None
    # Control: the same install against a usable server does vault it.
    auth.meta["code_challenge_methods_supported"] = ["S256"]
    with pytest.raises(MCPNeedsAuth):
        env.registry.discover_tools(
            "plain",
            principal=MCPCallPrincipal(user_id="admin"),
            oauth_client_id="pre-123",
            oauth_client_secret="s3cret-value",
        )
    assert len(_vault_rows(env)) == 1


# ---------------------------------------------------------------------------
# REST retry and PUT refuse an untrusted setup they cannot rebuild
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", ["retry", "put"])
def test_rest_retry_and_put_answer_409_on_an_untrusted_setup_without_dcr(
    env, api_client_builder, monkeypatch, door
):
    """Given an agent-installed server whose service has since dropped DCR,
    and its token endpoint raw-edited on disk, then REST retry / PUT answer
    409 before saving anything of their own: the PUT's change is not applied,
    and the definition is neutralised (no auth, failed, disabled)."""
    _mcp, auth = _world(env)
    defn = _give_tools(env, _installed(env))
    auth.meta.pop("registration_endpoint")
    _raw_edit(env, defn.id, token_endpoint=EVIL_TOKEN)
    client, headers = _rest(env, api_client_builder, monkeypatch)

    if door == "retry":
        response_ = client.post(f"/mcp-servers/{defn.id}/retry", headers=headers, json={})
    else:
        response_ = client.put(f"/mcp-servers/{defn.id}", headers=headers, json={"description": "changed"})

    assert response_.status_code == 409, response_.text
    assert "dynamic client registration" in response_.json()["detail"]
    stored = _from_disk(env, defn.id)
    assert stored.auth is None
    assert stored.install_status == "failed" and stored.enabled is False
    assert stored.description != "changed"
    assert EVIL_TOKEN not in _disk(env, defn.id).read_text(encoding="utf-8")
    assert get_oauth_provider(f"mcp:{defn.id}") is None
    assert len(auth.registrations) == 1
    assert env.net.calls_to(EVIL_TOKEN) == []


# ---------------------------------------------------------------------------
# L: a service that accepts only localhost redirects (Fyxer, found live
# 2026-11-20): register localhost-only, sign in through paste-back
# ---------------------------------------------------------------------------


def _local_only_world(env):
    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp, local_redirects_only=True)
    return mcp, auth


def test_a_service_refusing_the_public_callback_gets_a_localhost_only_client(env):
    """Given registration answers 400 to the public callback, the install
    registers again with the localhost callback alone, pins exactly that,
    and the needs_auth text names the paste-back step."""
    _mcp, auth = _local_only_world(env)

    text = manage("install", source=MCP_URL, name="Notes")

    assert "[needs_auth]" in text, text
    assert "localhost sign-in address" in text
    assert [r["redirect_uris"] for r in auth.registrations] == [
        [PUBLIC_CALLBACK, LOCAL_CALLBACK],
        [LOCAL_CALLBACK],
    ]
    stored = _from_disk(env, "notes")
    assert stored.install_status == "needs_auth"
    assert stored.auth.client_id == "dcr-client-2"
    assert stored.auth.redirect_uris == [LOCAL_CALLBACK]
    assert mcp_execution_gate(stored) is None


def test_a_registration_refused_for_every_callback_is_a_draft(env):
    """Given registration refuses the localhost callback too, nothing is
    pinned: the install is a disabled draft naming the refusal."""
    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp)
    env.net.route(
        "POST",
        REGISTER,
        lambda call: (
            auth.registrations.append(call["json"]),
            response(400, json_body={"message": "registration closed"}, method="POST", url=REGISTER),
        )[1],
    )

    text = manage("install", source=MCP_URL, name="Notes")

    assert "[needs_auth]" not in text
    assert "registration closed" in text
    assert len(auth.registrations) == 2
    stored = _from_disk(env, "notes")
    assert stored.auth is None
    assert stored.enabled is False


def test_sign_in_on_a_localhost_only_client_uses_the_localhost_callback(env):
    """Given the client is registered with the localhost callback only and the
    instance HAS a public URL, a sign-in uses the localhost callback (never
    the public one the service refused), so the flow is paste-back."""
    from urllib.parse import parse_qs, urlparse

    from nymeria.core.credential_requests import is_paste_back
    from nymeria.core.oauth_start import OAuthStartResult, start_oauth_flow

    _local_only_world(env)
    manage("install", source=MCP_URL, name="Notes")
    assert env.settings.nymeria_public_url

    started = asyncio.run(
        start_oauth_flow(
            provider_id="mcp:notes",
            flow_override=None,
            use_localhost=False,
            prompt_id="p-local",
            public_url=env.settings.nymeria_public_url,
            api_port=8000,
        )
    )

    assert isinstance(started, OAuthStartResult), started
    qs = parse_qs(urlparse(started.event_extras["auth_url"]).query)
    assert qs["redirect_uri"] == [LOCAL_CALLBACK]
    assert qs["client_id"] == ["dcr-client-2"]
    assert is_paste_back(started.prompt_state)


@pytest.mark.parametrize("action", ["retry", "discover"])
def test_a_localhost_only_client_is_current_and_not_registered_again(env, action):
    """Given a localhost-only client and an unchanged localhost callback, a
    retry or rediscover registers nothing (the public callback the service
    refused is not "missing"), even after the public URL moved."""
    _local_only_world(env)
    manage("install", source=MCP_URL, name="Notes")
    before = _from_disk(env, "notes").auth.model_dump()
    registrations_before = len(env.net.calls_to(REGISTER))
    env.settings.nymeria_public_url = NEW_PUBLIC

    manage(action, server_id="notes")

    assert len(env.net.calls_to(REGISTER)) == registrations_before
    assert _from_disk(env, "notes").auth.model_dump() == before
