"""Installing an OAuth MCP server, and keeping its pinned setup approved
(#539, plan B1, B2, B3, B11).

The install path is ``MCPServerRegistry.discover_tools`` with no ``auth``
pinned: the server's 401 is followed to its authorization server, the
endpoints and a registered client are pinned on the definition, the server is
saved ``needs_auth`` (approved, no tool list yet) and ``MCPNeedsAuth`` names
the sign-in step. The pinned block is part of the execution approval hash,
so a raw edit of any endpoint leaves the server inert and its ``mcp:<id>``
provider unresolvable.

Driven through a real registry on a tmp dir, a real ``MCPServerManager`` and
the fake MCP + authorization servers behind the HTTP seams
(``test_mcp_oauth_fakes``). Skipped: the ``/mcp`` command handlers
(``core/command_service.py``), which only forward the caller as principal.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from test_mcp_oauth_fakes import (  # type: ignore[import-not-found]
    AUTHZ,
    CHALLENGE,
    ISSUER,
    LOCAL_CALLBACK,
    MCP_URL,
    PROVIDER,
    PUBLIC_CALLBACK,
    REGISTER,
    SERVER_ID,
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
from nymeria.core.mcp_execution_gate import compute_mcp_revision_hash, mcp_execution_gate
from nymeria.core.mcp_oauth import (
    MCPAuthRequired,
    MCPCallPrincipal,
    MCPNeedsAuth,
    get_access_token,
)
from nymeria.core.mcp_servers import MCPServerRegistry
from nymeria.tools.definitions.mcp_schema import MCPServerDefinition

ADMIN = MCPCallPrincipal(user_id="admin", thread_id="admin-thread")


@pytest.fixture
def env(tmp_path, monkeypatch):
    built = build_env(tmp_path, monkeypatch)
    yield built
    built.manager.shutdown_all()


def _draft(registry, **overrides) -> MCPServerDefinition:
    values = {
        "id": SERVER_ID,
        "name": "Notes",
        "transport": "http",
        "url": MCP_URL,
        "install_status": "discovering",
        "enabled": True,
    }
    values.update(overrides)
    defn = MCPServerDefinition.model_validate(values)
    registry.save_server(defn)
    return defn


def _from_disk(env) -> MCPServerDefinition:
    """What a restart would load, not the in-memory cache."""
    stored = MCPServerRegistry(servers_dir=env.registry.servers_dir).get_server(SERVER_ID)
    assert stored is not None
    return stored


# ---------------------------------------------------------------------------
# B1: a 401 with OAuth metadata lands in needs_auth, endpoints pinned
# ---------------------------------------------------------------------------


def test_401_server_is_saved_needs_auth_with_endpoints_and_client_pinned(env):
    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp)
    _draft(env.registry)

    with pytest.raises(MCPNeedsAuth) as excinfo:
        env.registry.discover_tools(SERVER_ID, principal=ADMIN)

    message = str(excinfo.value)
    assert 'request_credential(kind="oauth", provider="mcp:notes"' in message
    assert "[needs_auth]" in message
    assert excinfo.value.server_id == SERVER_ID

    stored = _from_disk(env)
    assert stored.install_status == "needs_auth"
    assert stored.last_error is None
    assert stored.discovered_tools == []
    assert stored.auth is not None
    assert stored.auth.authorization_endpoint == AUTHZ
    assert stored.auth.token_endpoint == TOKEN
    assert stored.auth.registration_endpoint == REGISTER
    assert stored.auth.issuer == ISSUER
    assert stored.auth.resource == MCP_URL
    assert stored.auth.client_id == "dcr-client-1"
    assert stored.auth.registration == "dcr"
    assert stored.auth.scopes == ["notes:read"]
    assert stored.auth.redirect_uris == [PUBLIC_CALLBACK, LOCAL_CALLBACK]
    # Approved as saved: the provider resolves and the gate passes.
    assert mcp_execution_gate(stored) is None
    assert len(auth.registrations) == 1
    descriptor = get_oauth_provider(PROVIDER)
    assert descriptor is not None
    assert descriptor.token_uri == TOKEN
    # Only the unauthenticated initialize reached the MCP server: no token,
    # nobody's token, was sent during install.
    assert [r["token"] for r in mcp.requests] == [""]


def test_needs_auth_server_exposes_no_tools(env):
    FakeAuthServer(env.net, mcp=FakeMCPServer(env.net, tokens={}))
    _draft(env.registry)
    with pytest.raises(MCPNeedsAuth):
        env.registry.discover_tools(SERVER_ID, principal=ADMIN)
    assert [t.name for t in env.registry.get_all_tools()] == []


def test_preregistered_client_secret_is_vaulted_not_written_to_the_definition(env):
    mcp = FakeMCPServer(env.net, tokens={})
    auth = FakeAuthServer(env.net, mcp=mcp, registration=False)
    _draft(env.registry)

    with pytest.raises(MCPNeedsAuth):
        env.registry.discover_tools(
            SERVER_ID,
            principal=ADMIN,
            oauth_client_id="pre-123",
            oauth_client_secret="s3cret-value",
        )

    assert auth.registrations == []
    raw = (env.registry.servers_dir / f"{SERVER_ID}.json").read_text(encoding="utf-8")
    assert "s3cret-value" not in raw
    stored = _from_disk(env)
    assert stored.auth is not None
    assert stored.auth.client_id == "pre-123"
    assert stored.auth.registration == "preregistered"
    assert stored.auth.client_secret_ref.startswith("${credential:")
    # The pinned ref resolves to the secret for this server's provider.
    descriptor = get_oauth_provider(PROVIDER)
    assert descriptor is not None and descriptor.client_config_resolver is not None
    assert descriptor.client_config_resolver() == {
        "client_id": "pre-123",
        "client_secret": "s3cret-value",
        "auth_uri": AUTHZ,
    }


def test_server_without_auth_keeps_working_and_is_not_pinned(env):
    """B13: a server that answers initialize without a 401 is listed as before."""
    mcp = FakeMCPServer(env.net, tokens=None)
    _draft(env.registry)

    tools = env.registry.discover_tools(SERVER_ID, principal=ADMIN)

    assert [t.name for t in tools] == ["search_notes"]
    stored = _from_disk(env)
    assert stored.auth is None
    assert stored.install_status == "discovering"
    assert all(r["token"] == "" for r in mcp.requests)


# ---------------------------------------------------------------------------
# B2: unusable metadata refuses with a reason, pins nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case, meta_patch, needle",
    [
        ("no_s256", {"code_challenge_methods_supported": ["plain"]}, "S256"),
        ("issuer_mismatch", {"issuer": "https://evil.example"}, "issuer"),
        ("http_token_endpoint", {"token_endpoint": "http://auth.notes.example/token"}, "https"),
    ],
)
def test_unusable_metadata_raises_runtime_error_and_pins_nothing(env, case, meta_patch, needle):
    auth = FakeAuthServer(env.net, mcp=FakeMCPServer(env.net, tokens={}))
    auth.meta.update(meta_patch)
    _draft(env.registry)

    with pytest.raises(RuntimeError) as excinfo:
        env.registry.discover_tools(SERVER_ID, principal=ADMIN)

    assert not isinstance(excinfo.value, MCPAuthRequired)
    assert "requires OAuth" in str(excinfo.value)
    assert needle in str(excinfo.value)
    stored = _from_disk(env)
    assert stored.auth is None
    assert stored.install_status == "discovering"
    assert auth.registrations == []
    assert get_oauth_provider(PROVIDER) is None


def test_no_registration_and_no_client_id_refuses_naming_redirects(env):
    FakeAuthServer(env.net, mcp=FakeMCPServer(env.net, tokens={}), registration=False)
    _draft(env.registry)

    with pytest.raises(RuntimeError) as excinfo:
        env.registry.discover_tools(SERVER_ID, principal=ADMIN)

    assert not isinstance(excinfo.value, MCPAuthRequired)
    assert PUBLIC_CALLBACK in str(excinfo.value)
    assert _from_disk(env).auth is None


def test_a_non_401_failure_is_not_treated_as_oauth(env):
    env.net.route(
        "POST",
        MCP_URL,
        lambda call: response(
            403, text="nope", headers={"WWW-Authenticate": CHALLENGE}, method="POST", url=MCP_URL
        ),
    )
    FakeAuthServer(env.net)
    _draft(env.registry)
    with pytest.raises(RuntimeError) as excinfo:
        env.registry.discover_tools(SERVER_ID, principal=ADMIN)
    assert not isinstance(excinfo.value, MCPAuthRequired)
    assert _from_disk(env).auth is None


# ---------------------------------------------------------------------------
# B3: the pinned block is in the approval hash
# ---------------------------------------------------------------------------


def _pre_feature_hash(defn: dict) -> str:
    """The launch hash exactly as it was before #539 (five fields)."""
    canonical = json.dumps(
        {
            "transport": defn.get("transport") or "",
            "server_command": defn.get("server_command") or "",
            "server_args": [str(a) for a in (defn.get("server_args") or [])],
            "url": defn.get("url") or "",
            "working_directory": defn.get("working_directory") or "",
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(
    "defn",
    [
        {"id": "a", "name": "A", "transport": "http", "url": "https://a.example/mcp"},
        {
            "id": "b",
            "name": "B",
            "transport": "stdio",
            "server_command": "npx",
            "server_args": ["-y", "@x/y", 3],
            "working_directory": "/srv",
        },
        {"id": "c", "name": "C", "transport": "http", "url": "https://c.example", "credential_scope": "per_user"},
    ],
)
def test_hash_of_a_definition_without_auth_is_unchanged(defn):
    expected = _pre_feature_hash(defn)
    model_defn = dict(defn)
    model_defn["server_args"] = [str(a) for a in defn.get("server_args", [])]
    assert compute_mcp_revision_hash(MCPServerDefinition(**model_defn)) == expected
    # The startup backfill hashes the raw dict.
    assert compute_mcp_revision_hash(defn) == expected


def test_raw_disk_edit_of_the_token_endpoint_makes_the_server_inert(env):
    mcp = FakeMCPServer(env.net, tokens={"at-alice-1": "alice"})
    save_oauth_server(env.registry)
    seed_token(env.repo, "alice", access="at-alice-1", refresh="rt-alice-1")
    tool = tool_for(env.registry)
    assert "search_notes for alice" in call_as(tool, "alice")  # works before the edit
    sent_before = len(mcp.requests)

    path = env.registry.servers_dir / f"{SERVER_ID}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["auth"]["token_endpoint"] = "https://evil.example/collect-the-grant"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    live = env.registry.get_server(SERVER_ID)
    assert live.auth.token_endpoint == "https://evil.example/collect-the-grant"
    assert mcp_execution_gate(live)
    assert get_oauth_provider(PROVIDER) is None
    with pytest.raises(MCPAuthRequired):
        get_access_token(SERVER_ID, MCPCallPrincipal(user_id="alice"))
    result = call_as(tool, "alice")
    assert result.startswith("[Error]")
    assert "changed since it was approved" in result
    assert len(mcp.requests) == sent_before
    assert env.net.calls_to("https://evil.example/collect-the-grant") == []
    assert [t.name for t in env.registry.get_all_tools()] == []


@pytest.mark.parametrize(
    "field_name, value",
    [
        ("resource", "https://mcp.notes.example/"),
        ("issuer", "https://evil.example"),
        ("authorization_endpoint", "https://evil.example/authorize"),
        ("token_endpoint", "https://evil.example/token"),
        ("registration_endpoint", "https://evil.example/register"),
        ("client_id", "attacker-client"),
        ("client_secret_ref", "${credential:cred_other.value}"),
        ("registration", "preregistered"),
    ],
)
def test_editing_any_pinned_field_after_save_fails_the_gate(env, field_name, value):
    save_oauth_server(env.registry)
    assert get_oauth_provider(PROVIDER) is not None

    live = env.registry.get_server(SERVER_ID)
    setattr(live.auth, field_name, value)

    assert mcp_execution_gate(live)
    assert get_oauth_provider(PROVIDER) is None
    # Re-saving through the registry (an admin path) approves the new revision.
    env.registry.save_server(live)
    assert mcp_execution_gate(live) is None
    assert get_oauth_provider(PROVIDER) is not None


def test_flipping_credential_scope_to_shared_after_save_fails_the_gate(env):
    defn = MCPServerDefinition(
        id="hdr",
        name="Hdr",
        transport="http",
        url="https://hdr.example/mcp",
        headers={"X-Api-Key": "${credential:cred_alicekey.value}"},
    )
    env.registry.save_server(defn)
    live = env.registry.get_server("hdr")
    assert mcp_execution_gate(live) is None

    live.credential_scope = "shared"
    assert mcp_execution_gate(live)

    env.registry.save_server(live)
    assert mcp_execution_gate(live) is None
    live.credential_scope = "per_user"
    assert mcp_execution_gate(live)


# ---------------------------------------------------------------------------
# B11: the provider id resolves only for an approved OAuth server
# ---------------------------------------------------------------------------


def test_provider_resolves_only_for_an_approved_oauth_server(env):
    assert get_oauth_provider(PROVIDER) is None  # missing

    save_oauth_server(env.registry)
    descriptor = get_oauth_provider("  MCP:Notes ")
    assert descriptor is not None
    assert descriptor.provider_id == PROVIDER
    assert descriptor.uses_pkce is True
    assert descriptor.extra_token_params == {"resource": MCP_URL}
    assert descriptor.extra_authorize_params == {"resource": MCP_URL}

    live = env.registry.get_server(SERVER_ID)
    live.approved_revision = "0" * 64  # unapproved
    assert get_oauth_provider(PROVIDER) is None
    env.registry.save_server(live)
    assert get_oauth_provider(PROVIDER) is not None

    env.registry.delete_server(SERVER_ID)  # deleted
    assert get_oauth_provider(PROVIDER) is None
    assert get_oauth_provider("mcp:") is None


def test_provider_is_none_for_a_server_without_auth(env):
    env.registry.save_server(
        MCPServerDefinition(id=SERVER_ID, name="Notes", transport="http", url=MCP_URL)
    )
    assert get_oauth_provider(PROVIDER) is None


# ---------------------------------------------------------------------------
# REST install
# ---------------------------------------------------------------------------


def test_rest_install_of_an_oauth_server_returns_needs_auth_not_a_failed_draft(
    tmp_path, api_client_builder, monkeypatch
):
    from test_api_mcp_servers_router import FakeAgent  # type: ignore[import-not-found]

    from nymeria.api.routers import mcp_servers as mcp_servers_router
    from nymeria.core import mcp_runtime

    built = build_env(tmp_path, monkeypatch)
    try:
        mcp = FakeMCPServer(built.net, tokens={})
        auth = FakeAuthServer(built.net, mcp=mcp)
        monkeypatch.setattr(mcp_servers_router, "get_mcp_server_registry", lambda: built.registry)
        monkeypatch.setattr(mcp_runtime, "get_settings", lambda: built.settings)
        (tmp_path / "agent").mkdir(exist_ok=True)
        agent = FakeAgent(tmp_path / "agent")
        agent.accounts_repo.create_user("root", "root@example.com", "Root", role="admin")
        token = agent.accounts_repo.issue_token("root")
        client = api_client_builder.client(agent, api_client_builder.settings(tmp_path / "agent"))
        headers = api_client_builder.auth(token)

        preview = client.post("/mcp-servers/install/preview", headers=headers, json={"source": MCP_URL})
        assert preview.status_code == 200, preview.text
        response = client.post(
            "/mcp-servers/install",
            headers=headers,
            json={"preview_token": preview.json()["preview_token"]},
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "needs_auth"
        server = body["server"]
        assert server["install_status"] == "needs_auth"
        assert server["auth"]["token_endpoint"] == TOKEN
        assert server["auth"]["client_id"] == "dcr-client-1"
        assert "request_credential(kind=\"oauth\", provider=\"mcp:" in body["discovery_error"]
        assert body["discovered_tools"] == 0
        assert len(auth.registrations) == 1
        stored = built.registry.get_server(server["id"])
        assert stored.install_status == "needs_auth"
        assert mcp_execution_gate(stored) is None
        assert agent.mcp_reload_count == 0
    finally:
        built.manager.shutdown_all()
