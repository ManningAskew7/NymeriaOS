"""How an MCP server that needs an API key gets it through the agent tools.

The ``mcp-management`` and ``credential-management`` kits teach these routes,
so each one is driven end to end through the real tools (``manage_mcp``,
``request_credential`` plus the one save path every surface uses,
``auth_bindings``) against a fake remote MCP server that accepts exactly one
bearer key. The payoff asserts are on what that SERVER was sent, never on a
call the code under test made.

Routes that work today:
- the reference route: request the credential, install a source that names it
  as ``${credential:<id>.value}``, bind it to the server (secret never in chat);
- the user typed the key: ``config_values`` at install or on retry;
- a draft whose pending record the user filled in Settings > Connections:
  ``discover`` then ``enable``.

Two ``xfail(strict=True)`` tests pin the defects the kits now route around:
the request-and-bind handoff never reaches the server, and a ``retry`` with no
values cannot complete a draft whose record has since been filled.

Also here because no other file drives ``manage_mcp`` as a non-admin: the
per-action admin gate.

Shared fakes and isolation: ``test_mcp_oauth_fakes``. Skipped: stdio launches
(nothing here spawns a process; the stdio case stops at the child environment
the launcher would get), the risky-install approval turns
(``test_mcp_install_approval.py``), and the delivery surfaces of a credential
request (``test_credential_requests.py``).
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

import nymeria
import nymeria.core.mcp_auth_bridge  # noqa: F401  (bound get_settings at import; pinned by build_env)
import nymeria.core.mcp_runtime  # noqa: F401
from test_mcp_oauth_fakes import (  # type: ignore[import-not-found]
    MCP_URL,
    FakeMCPServer,
    build_env,
)

from nymeria.core import agent as agent_mod
from nymeria.core.accounts import AccountsRepo
from nymeria.core.auth_prompt_coordinator import get_auth_prompt_coordinator
from nymeria.core.credential_requests import submit_request_fields
from nymeria.skills import load_skill_directory
from nymeria.tools.auth_manager import auth_bindings
from nymeria.tools.credential_prompt import request_credential
from nymeria.tools.search_mcp import mcp_manage

API_KEY = "nk-live-0123456789abcdef"
SERVER_ID = "keyed"
PENDING_RECORD = "cred_mcp_keyed_header_Authorization"


def _source(header_value: str = "Bearer YOUR_API_KEY") -> str:
    return json.dumps(
        {"mcpServers": {SERVER_ID: {"url": MCP_URL, "headers": {"Authorization": header_value}}}}
    )


def _config(user: str = "admin") -> dict:
    return {"configurable": {"user_id": user, "thread_id": f"t-{user}"}}


class _Agent:
    """What the MCP tools read off the current agent: the accounts repo (the
    admin gate) and the tool-reload hook."""

    def __init__(self, data_dir: Path) -> None:
        self.accounts_repo = AccountsRepo(data_dir / "accounts.db")

    def reload_mcp_server_tools(self) -> None:
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    built = build_env(tmp_path, monkeypatch)
    monkeypatch.setattr(agent_mod, "_current_agent", _Agent(tmp_path))
    built.extras["server"] = FakeMCPServer(built.net, tokens={API_KEY: "admin"})
    yield built
    built.manager.shutdown_all()


def manage(action: str, *, user: str = "admin", **kwargs: Any) -> Any:
    return mcp_manage.func(action=action, tool_call_id="tc-1", config=_config(user), **kwargs)


def _install(**kwargs: Any) -> str:
    # auto_enable_thread=False: binding discovered tools to a thread needs the
    # live tool registry, which is not what these tests are about.
    return manage("install", auto_enable_thread=False, **kwargs)


def _bearers_seen(env) -> set[str]:
    return {request["token"] for request in env.extras["server"].requests}


def _server(env):
    return env.registry.get_server(SERVER_ID)


def _request_and_save(env, **args: Any) -> dict:
    """``request_credential`` as the agent calls it, then the user's answer
    through the save path the panel, the hosted form and ``/auth set`` share."""

    async def run() -> dict:
        raw = await request_credential.ainvoke(
            {"provider": "notes-api", "kind": "api_key", "resume": False, **args},
            config=_config(),
        )
        dispatched = json.loads(raw)
        assert dispatched["status"] == "dispatched", dispatched
        prompt = get_auth_prompt_coordinator().get(dispatched["prompt_id"])
        outcome = await submit_request_fields(
            prompt,
            secret_fields={"value": API_KEY},
            account_label=None,
            user_message=None,
            actor_user_id="admin",
            repo=env.repo,
            settings=env.settings,
            via="command",
        )
        assert outcome.ok is True
        return dispatched

    return asyncio.run(run())


def _bind_to_server(credential_id: str, server_id: str = SERVER_ID) -> dict:
    return json.loads(
        auth_bindings.invoke(
            {
                "operation": "bind",
                "credential_id": credential_id,
                "target_type": "mcp_server",
                "target_id": server_id,
            },
            config=_config(),
        )
    )


def _fill_in_settings(env, credential_id: str) -> None:
    """What ``PATCH /credentials/{id}`` writes when Settings > Connections
    saves a value into a pending record."""
    current = env.repo.get_credential(credential_id)
    env.repo.upsert_credential(
        credential_id=credential_id,
        owner_type=current.owner_type,
        owner_user_id=current.owner_user_id,
        name=current.name,
        provider=current.provider,
        kind=current.kind,
        metadata=current.metadata,
        scopes=current.scopes,
        allowed_targets=current.allowed_targets,
        status="active",
        secret_fields={"value": API_KEY},
        actor_user_id="admin",
    )


# ---------------------------------------------------------------------------
# The keyless install: what the model has to go on
# ---------------------------------------------------------------------------


def test_install_without_the_key_saves_a_draft_whose_inspect_names_the_pending_record(env):
    text = _install(source=_source())

    assert text.startswith(f"[draft] MCP server id={SERVER_ID} was saved disabled")
    assert "missing required MCP configuration" in text
    server = json.loads(manage("inspect", server_id=SERVER_ID))["servers"][0]
    assert (server["install_status"], server["enabled"]) == ("needs_config", False)
    assert [(f["name"], f["credential_id"]) for f in server["missing_config"]] == [
        ("Authorization", PENDING_RECORD)
    ]
    pending = env.repo.get_credential(PENDING_RECORD)
    assert (pending.status, pending.secret_fields, pending.allowed_targets) == (
        "pending_setup",
        [],
        [f"mcp_server:{SERVER_ID}"],
    )
    assert _bearers_seen(env) == set()


def test_preview_shows_the_required_secret_before_anything_is_installed(env):
    preview = json.loads(manage("preview", source=_source()))

    assert preview["server"]["id"] == SERVER_ID
    assert [(f["name"], f["sensitive"]) for f in preview["plan"]["required_config"]] == [
        ("Authorization", True)
    ]
    assert env.registry.get_all_servers() == []
    assert env.repo.list_credentials(owner_user_id="admin") == []


# ---------------------------------------------------------------------------
# The reference route (the secret never enters the conversation)
# ---------------------------------------------------------------------------


def test_reference_route_preview_bind_install_delivers_the_requested_key(env):
    credential_id = _request_and_save(env)["credential_id"]
    reference = f"Bearer ${{credential:{credential_id}.value}}"

    preview = json.loads(manage("preview", source=_source(reference)))
    assert preview["plan"]["required_config"] == []
    assert _bind_to_server(credential_id, preview["server"]["id"])["ok"] is True
    text = _install(preview_token=preview["preview_token"])

    assert text.startswith(f"Installed MCP server id={SERVER_ID}")
    assert _bearers_seen(env) == {API_KEY}
    server = _server(env)
    assert (server.install_status, server.enabled) == ("ready", True)
    # The definition holds the reference, never the value.
    assert server.headers == {"Authorization": reference}
    assert API_KEY not in server.model_dump_json()


def test_reference_route_without_the_bind_is_refused_then_bind_and_retry_completes_it(env):
    credential_id = _request_and_save(env)["credential_id"]
    reference = f"Bearer ${{credential:{credential_id}.value}}"

    text = _install(source=_source(reference))

    # A requested key is not MCP-readable until it is bound to the server.
    assert text.startswith(f"[draft] MCP server id={SERVER_ID} was saved disabled")
    assert f"Credential {credential_id} is not allowed for mcp_server:{SERVER_ID}" in text
    assert _bearers_seen(env) == set()

    assert _bind_to_server(credential_id)["ok"] is True
    retried = json.loads(manage("retry", server_id=SERVER_ID))

    assert (retried["status"], retried["tool_names"]) == ("ok", ["mcp__keyed__search_notes"])
    assert _bearers_seen(env) == {API_KEY}
    assert (_server(env).install_status, _server(env).enabled) == ("ready", True)


def test_reference_survives_a_stdio_plan_and_resolves_in_the_child_environment(env):
    from nymeria.core.credential_vault import CredentialAccessDenied
    from nymeria.core.mcp_manager import _build_stdio_env
    from nymeria.core.mcp_runtime import apply_config_values, plan_text_source
    from nymeria.tools.definitions.mcp_schema import MCPToolConfig

    credential_id = _request_and_save(env)["credential_id"]
    reference = f"${{credential:{credential_id}.value}}"
    source = json.dumps(
        {"mcpServers": {"local": {"command": "node", "args": ["server.js"], "env": {"NOTES_API_KEY": reference}}}}
    )

    defn, plan = plan_text_source(source)
    defn, missing = apply_config_values(defn, plan, user_id="admin")
    assert (plan.required_config, missing) == ([], [])
    assert defn.env_vars == {"NOTES_API_KEY": reference}

    def child_env() -> dict:
        return _build_stdio_env(
            MCPToolConfig(
                transport="stdio",
                server_command=defn.server_command,
                server_args=defn.server_args,
                tool_name="__discovery__",
                server_id=defn.id,
                env_vars=defn.env_vars,
            )
        )

    with pytest.raises(CredentialAccessDenied):
        child_env()
    assert _bind_to_server(credential_id, defn.id)["ok"] is True
    assert child_env()["NOTES_API_KEY"] == API_KEY


# ---------------------------------------------------------------------------
# The user typed the key in chat: config_values
# ---------------------------------------------------------------------------


def test_key_in_config_values_at_install_reaches_the_server_and_is_vaulted(env):
    text = _install(source=_source(), config_values={"Authorization": API_KEY})

    assert text.startswith(f"Installed MCP server id={SERVER_ID}")
    assert _bearers_seen(env) == {API_KEY}
    server = _server(env)
    assert server.headers == {"Authorization": f"Bearer ${{credential:{PENDING_RECORD}.value}}"}
    assert API_KEY not in server.model_dump_json()
    record = env.repo.get_credential(PENDING_RECORD)
    assert (record.status, record.secret_fields) == ("active", ["value"])


def test_retry_with_the_key_completes_a_keyless_draft(env):
    _install(source=_source())

    retried = json.loads(manage("retry", server_id=SERVER_ID, config_values={"Authorization": API_KEY}))

    assert (retried["status"], retried["tool_names"]) == ("ok", ["mcp__keyed__search_notes"])
    assert _bearers_seen(env) == {API_KEY}
    assert (_server(env).install_status, _server(env).enabled) == ("ready", True)


# ---------------------------------------------------------------------------
# The user filled the pending record in Settings > Connections
# ---------------------------------------------------------------------------


def test_a_settings_filled_draft_is_completed_by_discover_then_enable(env):
    _install(source=_source())
    _fill_in_settings(env, PENDING_RECORD)

    discovered = json.loads(manage("discover", server_id=SERVER_ID))

    assert (discovered["status"], discovered["tool_names"]) == ("ok", ["mcp__keyed__search_notes"])
    assert _bearers_seen(env) == {API_KEY}
    # discover leaves the draft disabled; enabling is its own step.
    assert (_server(env).install_status, _server(env).enabled) == ("ready", False)
    assert json.loads(manage("enable", server_id=SERVER_ID))["enabled"] is True
    assert _server(env).enabled is True


@pytest.mark.xfail(
    strict=True,
    reason=(
        "retry re-runs the required-config pass with no values, so "
        "mcp_runtime._apply_required_field re-marks the filled cred_mcp_* record "
        "pending_setup and prepare_runtime raises 'missing required MCP "
        "configuration' before the server is contacted. Kits teach discover + "
        "enable instead. Fix: treat a required sensitive field as satisfied "
        "when its referenced record already holds a readable value."
    ),
)
def test_retry_without_values_completes_a_draft_whose_record_was_filled(env):
    _install(source=_source())
    _fill_in_settings(env, PENDING_RECORD)

    retried = json.loads(manage("retry", server_id=SERVER_ID))

    assert retried["status"] == "ok"
    assert _bearers_seen(env) == {API_KEY}
    assert env.repo.get_credential(PENDING_RECORD).status == "active"


# ---------------------------------------------------------------------------
# The handoff both kits used to teach
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "request_credential(bind_target='mcp_server:<id>') saves the key in a "
        "NEW record and credential_requests.apply_bind_target only grants, "
        "binds and restarts; the server's header still references its own "
        "empty cred_mcp_* record and no agent path rewrites that reference, so "
        "the retry fails 'missing required MCP configuration' and the server "
        "is never sent the key. Kits teach the reference route instead. Fix: "
        "let the bind (or a manage_mcp credential_bindings argument) point the "
        "server's missing field at the saved credential, then re-run setup."
    ),
)
def test_requested_key_bound_to_a_draft_server_reaches_it_on_retry(env):
    _install(source=_source())

    _request_and_save(env, bind_target=f"mcp_server:{SERVER_ID}")
    retried = json.loads(manage("retry", server_id=SERVER_ID))

    assert retried["status"] == "ok"
    assert _bearers_seen(env) == {API_KEY}


def test_a_bind_target_on_a_request_adds_a_reader_and_keeps_the_defaults(env):
    # What that bind does do: widen the saved record. (auth_write's
    # bind_target narrows instead; test_auth_manager.py pins that side.)
    _install(source=_source())

    credential_id = _request_and_save(env, bind_target=f"mcp_server:{SERVER_ID}")["credential_id"]

    record = env.repo.get_credential(credential_id)
    assert f"mcp_server:{SERVER_ID}" in record.allowed_targets
    assert "native_tool:*" in record.allowed_targets
    assert [(b["target_type"], b["target_id"]) for b in env.repo.list_bindings(credential_id)] == [
        ("mcp_server", SERVER_ID)
    ]


# ---------------------------------------------------------------------------
# The admin gate, per action
# ---------------------------------------------------------------------------

ADMIN_ONLY_ACTIONS = [
    "install",
    "test",
    "discover",
    "rediscover",
    "retry",
    "enable",
    "disable",
    "delete",
    "configure_credentials",
    "logs",
]


def _fail_the_server(env, body: str) -> None:
    """Leave the installed server failed, with an upstream body in its error."""
    server = _server(env)
    server.install_status = "failed"
    server.last_error = f"HTTP 401: {body}"
    server.missing_config = [{"name": "Authorization", "secret": True}]
    server.install_logs = [f"POST /mcp -> 401 {body}"]
    env.registry.save_server(server)


@pytest.mark.parametrize("action", ["inspect", "status", "list"])
def test_a_non_admin_inspect_leaves_out_the_setup_details(env, action):
    """#543: a server's last error carries raw upstream text, and the REST
    twin of this listing is admin-only. A non-admin's agent still learns
    which servers exist and whether they are ready, and is told that the
    details are withheld (so a missing last_error is not read as "no error")."""
    _install(source=_source(), config_values={"Authorization": API_KEY})
    _fail_the_server(env, "upstream-secret-detail")

    raw = manage(action, user="alice")
    result = json.loads(raw)

    assert "upstream-secret-detail" not in raw
    (entry,) = result["servers"]
    assert entry["id"] == SERVER_ID
    assert entry["install_status"] == "failed"
    for field in ("last_error", "risk_level", "missing_config", "credential_requirements"):
        assert field not in entry
        assert field in result["admin_only"]


def test_an_admin_inspect_still_shows_the_setup_details(env):
    _install(source=_source(), config_values={"Authorization": API_KEY})
    _fail_the_server(env, "upstream-secret-detail")

    result = json.loads(manage("inspect"))

    (entry,) = result["servers"]
    assert entry["last_error"] == "HTTP 401: upstream-secret-detail"
    assert entry["missing_config"] == [{"name": "Authorization", "secret": True}]
    assert "credential_requirements" in entry and "risk_level" in entry
    assert "admin_only" not in result


def test_an_admin_can_still_read_the_install_logs(env):
    _install(source=_source(), config_values={"Authorization": API_KEY})
    _fail_the_server(env, "upstream-secret-detail")

    result = json.loads(manage("logs", server_id=SERVER_ID))

    assert result["install_logs"] == ["POST /mcp -> 401 upstream-secret-detail"]


@pytest.mark.parametrize("action", ADMIN_ONLY_ACTIONS)
def test_a_non_admin_is_refused_every_action_that_installs_runs_or_changes_a_server(env, action):
    _install(source=_source(), config_values={"Authorization": API_KEY})
    on_disk = (env.registry.servers_dir / f"{SERVER_ID}.json").read_text(encoding="utf-8")
    requests_before = len(env.extras["server"].requests)

    result = json.loads(
        manage(
            action,
            user="alice",
            server_id=SERVER_ID,
            source=_source().replace(SERVER_ID, "second"),
            config_values={"Authorization": "nk-from-a-non-admin"},
        )
    )

    assert result == {"error": "manage_mcp lifecycle actions require admin role"}
    assert [s.id for s in env.registry.get_all_servers()] == [SERVER_ID]
    assert (env.registry.servers_dir / f"{SERVER_ID}.json").read_text(encoding="utf-8") == on_disk
    assert len(env.extras["server"].requests) == requests_before
    assert env.repo.get_secret_field(
        PENDING_RECORD, "value", actor="admin", target_type="mcp_server", target_id=SERVER_ID
    ) == API_KEY


OPEN_ACTIONS = ["search", "preview", "inspect", "logs"]


def unstated_actions(text: str) -> list[str]:
    """Actions missing from the paragraph of ``text`` that says who may do what."""
    paragraph = next(
        (p for p in re.split(r"\n\s*\n", text) if re.search(r"\badmin\b", p, flags=re.I)), ""
    )
    stated = set(re.findall(r"[a-z_]+", paragraph))
    # rediscover is an alias of discover, not a separate action to teach.
    return sorted(set(ADMIN_ONLY_ACTIONS + OPEN_ACTIONS) - {"rediscover"} - stated)


def test_the_tool_description_and_the_kit_state_the_gate_the_code_enforces():
    # The gate is proven per action above; this is that the two texts a model
    # reads name every gated action and every open one where they say who may
    # do what, so a non-admin is told up front rather than after a refusal.
    kit = Path(nymeria.__file__).resolve().parent / "skills_bundled" / "mcp-management"
    body = load_skill_directory(kit, "bundled").body

    assert unstated_actions(mcp_manage.description) == []
    assert unstated_actions(body) == []


def test_a_non_admin_can_search_preview_and_inspect(env, monkeypatch):
    from nymeria.core import mcp_registry_client

    monkeypatch.setattr(mcp_registry_client, "search_registries", lambda query: [])
    _install(source=_source(), config_values={"Authorization": API_KEY})

    assert json.loads(manage("search", user="alice", query="notes")) == {"count": 0, "results": []}
    preview = json.loads(manage("preview", user="alice", source=_source().replace(SERVER_ID, "second")))
    assert preview["server"]["id"] == "second"
    inspected = json.loads(manage("inspect", user="alice", server_id=SERVER_ID))
    assert [s["install_status"] for s in inspected["servers"]] == ["ready"]
    # Install logs quote setup commands and raw upstream output: admin only
    # since #543 (covered with the other refusals above).
    # Reading never installs: the previewed server exists nowhere.
    assert [s.id for s in env.registry.get_all_servers()] == [SERVER_ID]
