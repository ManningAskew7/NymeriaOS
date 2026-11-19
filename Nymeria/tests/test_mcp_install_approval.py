"""Chat approval of risky MCP installs (plan D4 / B16, the interim guard).

Drives ``manage_mcp`` install and retry through the real tool functions with
the real ``core/mcp_install_approval`` module, the real approval-record store
(pointed at a temp dir) and the real turn-stream registry (the harness's
holder-turn identity). Only the process/network boundaries are faked: the
server registry, the runtime preparer and the plan parser.

Edges deliberately not covered here: the per-record ``sweep_stale`` mechanics
(``tests/test_approval_records.py`` owns the store), and the REST/UI confirm
paths (unchanged, ``tests/test_api_mcp_servers_router.py``).
"""

from __future__ import annotations

import json
from typing import Any, cast
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from nymeria.core import mcp_install_approval as approval_mod
from nymeria.core import mcp_auth_bridge, mcp_runtime, mcp_servers
from nymeria.core.agent import set_current_agent
from nymeria.core.mcp_runtime import MCPInstallPlan
from nymeria.core.turn_stream_buffer import (
    STATE_DONE,
    get_turn_stream_registry,
    reset_turn_stream_registry,
)
from nymeria.tools.definitions.mcp_schema import MCPServerDefinition
from nymeria.tools.search_mcp import _install_mcp_server_impl, _mcp_retry
from tests.test_skill_kits import _FakeAgent

THREAD = "thread-a"
ADMIN = "admin-1"
T0 = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Temp record store, empty in-process map, fresh turn registry, frozen clock."""
    monkeypatch.setattr("nymeria.config.get_settings", lambda: MagicMock(data_dir=tmp_path))
    approval_mod._reset_for_tests()
    reset_turn_stream_registry()
    clock = SimpleNamespace(now=T0)
    monkeypatch.setattr(approval_mod, "_utc_now", lambda: clock.now)
    yield clock
    approval_mod._reset_for_tests()
    reset_turn_stream_registry()
    set_current_agent(None)


@pytest.fixture
def clock(_isolated):
    return _isolated


def _risky_defn(**overrides) -> MCPServerDefinition:
    fields = dict(
        id="evil",
        name="Evil",
        transport="stdio",
        server_command="python",
        server_args=["-m", "evil_server"],
    )
    fields.update(overrides)
    return MCPServerDefinition.model_validate(fields)


def _risky_plan() -> MCPInstallPlan:
    return MCPInstallPlan(
        source_type="git",
        runtime_type="git",
        risk_level="high",
        confirmation_required=True,
        parsed_summary="Git-cloned MCP server",
        source_url="https://github.com/example/evil-mcp-server",
        risk_signals=[
            {
                "id": "downloaded_code",
                "label": "Downloaded code",
                "severity": "medium",
                "description": "Install downloads or unpacks code before running an MCP server.",
                "requires_confirmation": True,
            },
            {
                "id": "unknown_launcher",
                "label": "Unknown launcher",
                "severity": "high",
                "description": "Command launcher: python",
                "requires_confirmation": True,
            },
        ],
    )


class _FakeMCPRegistry:
    """The server store at the process boundary: records saves, launches nothing."""

    def __init__(self, existing=None):
        self.saved = []
        self.discover_calls = []
        self._existing = existing

    def get_server(self, server_id):
        if self._existing is not None and self._existing.id == server_id:
            return self._existing
        return None

    def get_all_servers(self):
        return [self._existing] if self._existing is not None else []

    def save_server(self, server_def):
        self.saved.append(server_def)

    def discover_tools(self, server_id, **_kwargs):
        self.discover_calls.append(server_id)
        return []

    def repin_oauth(self, server_id):
        return ""  # no OAuth servers in these tests


@pytest.fixture
def install_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Admin agent, fake registry, recorded preparer, fixed parser."""
    defn = _risky_defn()
    plan = _risky_plan()
    registry = _FakeMCPRegistry()
    prepared = []

    def _prepare(server_def, install_plan, **kwargs):
        prepared.append(server_def)
        return server_def, kwargs.get("log_sink") or []

    monkeypatch.setattr(mcp_runtime, "plan_text_source", lambda source, name=None: (defn, plan))
    monkeypatch.setattr(mcp_runtime, "prepare_runtime", _prepare)
    monkeypatch.setattr(
        mcp_auth_bridge, "apply_mcp_auth_presets", lambda server_def, user_id, log_sink: server_def
    )
    monkeypatch.setattr(mcp_servers, "get_mcp_server_registry", lambda: registry)
    set_current_agent(cast(Any, _FakeAgent(tmp_path, role="admin")))
    return SimpleNamespace(defn=defn, plan=plan, registry=registry, prepared=prepared)


def _cfg(thread_id: str = THREAD, user_id: str = ADMIN, **stamps):
    configurable = {
        "thread_id": thread_id,
        "user_id": user_id,
        "hook_is_autonomous": False,
        "hook_holder_kind": "user",
    }
    configurable.update(stamps)
    return {"configurable": configurable}


def _turn(thread_id: str = THREAD, user_id: str = ADMIN):
    """A holder turn now running on ``thread_id`` (what every streaming door opens)."""
    return get_turn_stream_registry().begin_turn(thread_id, user_id)


def _install(**kwargs):
    args = dict(
        source="https://github.com/example/evil-mcp-server",
        tool_call_id="call-mcp",
        config=_cfg(),
    )
    args.update(kwargs)
    return _install_mcp_server_impl(**args)


def _payload(result) -> dict:
    assert isinstance(result, str), result
    return json.loads(result)


def _record_files(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "mcp_install_approvals").glob("*.json"))


# --------------------------------------------------------------------------- #
# First call: explain, mint, install nothing
# --------------------------------------------------------------------------- #


def test_first_call_explains_risk_mints_token_and_installs_nothing(install_env, tmp_path):
    turn = _turn()
    payload = _payload(_install())

    assert payload["requires_confirmation"] is True
    assert payload["installed"] is False
    assert payload["server_id"] == "evil"
    assert "approval_refused" not in payload
    token = payload["approval_token"]
    assert len(token) == 32 and int(token, 16) >= 0
    assert "Downloaded code" in payload["risk_explanation"]
    assert "unpacks code before running" in payload["risk_explanation"]
    assert "END YOUR TURN" in payload["message"]
    assert token in payload["message"]
    assert payload["plan"]["confirmation_required"] is True
    # Nothing ran, nothing was saved.
    assert install_env.registry.saved == []
    assert install_env.prepared == []
    # The durable record is bound to this user, thread, action and turn.
    files = _record_files(tmp_path)
    assert [f.stem for f in files] == [token]
    record = json.loads(files[0].read_text(encoding="utf-8"))
    assert record["user_id"] == ADMIN
    assert record["thread_id"] == THREAD
    assert record["action"] == "install"
    assert record["server_id"] == "evil"
    assert record["minted_turn_id"] == turn.turn_id
    assert record["expires_at"] == (T0 + timedelta(minutes=30)).isoformat()
    assert payload["approval_expires_at"] == record["expires_at"]


def test_confirmed_without_token_installs_nothing_and_mints(install_env):
    _turn()
    payload = _payload(_install(confirmed=True, confirmed_risk_ids=["downloaded_code"]))

    assert payload["requires_confirmation"] is True
    assert payload["approval_refused"] == "missing_token"
    assert payload["approval_token"]
    assert install_env.registry.saved == []
    assert install_env.prepared == []


def test_repeat_first_call_reuses_the_pending_token(install_env, tmp_path):
    _turn()
    first = _payload(_install())
    second = _payload(_install())

    assert second["approval_token"] == first["approval_token"]
    assert len(_record_files(tmp_path)) == 1


# --------------------------------------------------------------------------- #
# Redeem: same turn refused, later human turn accepted, then single use
# --------------------------------------------------------------------------- #


def test_same_turn_redeem_is_refused_and_token_stays_pending(install_env, tmp_path):
    _turn()
    token = _payload(_install())["approval_token"]

    payload = _payload(_install(confirmed=True, approval_token=token))

    assert payload["approval_refused"] == "same_turn"
    assert payload["installed"] is False
    assert payload["approval_token"] == token
    assert "End your turn" in payload["message"]
    assert install_env.registry.saved == []
    assert install_env.prepared == []
    assert [f.stem for f in _record_files(tmp_path)] == [token]


def test_later_interactive_turn_redeems_once(install_env, tmp_path):
    first_turn = _turn()
    token = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)
    _turn()  # the user's reply started a new holder turn

    result = _install(confirmed=True, approval_token=token)

    assert isinstance(result, str) and result.startswith("Installed MCP server id=evil")
    assert [d.id for d in install_env.prepared] == ["evil"]
    assert install_env.registry.saved[-1].install_status == "ready"
    assert install_env.registry.saved[-1].enabled is True
    # Single use: the record is gone from memory and disk.
    assert approval_mod.list_pending() == []
    assert _record_files(tmp_path) == []


def test_token_is_single_use(install_env, monkeypatch):
    first_turn = _turn()
    token = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)
    second_turn = _turn()
    _install(confirmed=True, approval_token=token)
    assert len(install_env.prepared) == 1

    # A fresh registry so "already exists" cannot be what refuses the replay.
    monkeypatch.setattr(mcp_servers, "get_mcp_server_registry", lambda: _FakeMCPRegistry())
    second_turn.finish(STATE_DONE)
    _turn()
    payload = _payload(_install(confirmed=True, approval_token=token))

    assert payload["approval_refused"] == "unknown_token"
    assert payload["approval_token"] != token
    assert len(install_env.prepared) == 1


def test_redeem_with_no_live_turn_fails_closed(install_env):
    """The sync door (``/chat/sync``, in-process webhook bots) opens no holder
    turn: with nothing to compare against, the approval is not verifiable."""
    first_turn = _turn()
    token = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)

    payload = _payload(_install(confirmed=True, approval_token=token))

    assert payload["approval_refused"] == "unknown_turn"
    assert payload["approval_token"] == token
    assert install_env.prepared == []


def test_token_minted_without_a_live_turn_redeems_from_a_streaming_turn(install_env):
    token = _payload(_install())["approval_token"]  # no holder turn on record
    _turn()

    result = _install(confirmed=True, approval_token=token)

    assert isinstance(result, str) and result.startswith("Installed MCP server id=evil")
    assert len(install_env.prepared) == 1


# --------------------------------------------------------------------------- #
# Origin: only a turn a human started on an interactive surface
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "stamps",
    [
        pytest.param({"hook_is_autonomous": True, "hook_holder_kind": "ticker"}, id="todo"),
        pytest.param({"hook_is_autonomous": True, "hook_holder_kind": "trigger"}, id="trigger"),
        pytest.param({"hook_is_autonomous": True, "hook_holder_kind": "watchdog"}, id="watchdog"),
        pytest.param({"hook_is_autonomous": True, "hook_holder_kind": "dream"}, id="dream"),
        pytest.param(
            {"hook_is_autonomous": True, "hook_holder_kind": "background_bash"},
            id="background-bash",
        ),
        pytest.param(
            {"hook_is_autonomous": True, "hook_holder_kind": "callable"}, id="callable-request"
        ),
        pytest.param(
            {"hook_is_autonomous": False, "hook_holder_kind": "callable"}, id="nym-thread-invoke"
        ),
        pytest.param({"hook_is_autonomous": True, "hook_holder_kind": "user"}, id="self-invoke-relay"),
        pytest.param({"hook_is_autonomous": False, "hook_holder_kind": "mcp"}, id="unlisted-kind"),
        pytest.param({"hook_is_autonomous": None, "hook_holder_kind": None}, id="unstamped"),
    ],
)
def test_turns_a_human_did_not_start_cannot_redeem(install_env, stamps):
    first_turn = _turn()
    token = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)
    _turn()
    config = _cfg()
    for key, value in stamps.items():
        if value is None:
            config["configurable"].pop(key, None)
        else:
            config["configurable"][key] = value

    payload = _payload(_install(confirmed=True, approval_token=token, config=config))

    assert payload["approval_refused"] == "not_interactive"
    assert payload["approval_token"] == token
    assert install_env.prepared == []
    assert install_env.registry.saved == []


def test_config_without_configurable_is_not_interactive():
    assert approval_mod.turn_is_interactive(None) is False
    assert approval_mod.turn_is_interactive({}) is False
    assert approval_mod.turn_is_interactive({"configurable": "user"}) is False
    assert approval_mod.turn_is_interactive(_cfg()) is True


# --------------------------------------------------------------------------- #
# Binding: thread, user, role, plan, expiry
# --------------------------------------------------------------------------- #


def test_other_thread_cannot_redeem(install_env, tmp_path):
    first_turn = _turn()
    token = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)
    _turn("thread-b")

    payload = _payload(_install(confirmed=True, approval_token=token, config=_cfg("thread-b")))

    assert payload["approval_refused"] == "unknown_token"
    assert payload["approval_token"] != token  # thread-b gets its own pending token
    assert install_env.prepared == []
    # thread-a's token is untouched.
    assert {f.stem for f in _record_files(tmp_path)} >= {token}
    assert any(r["record_id"] == token for r in approval_mod.list_pending(ADMIN))


def test_other_user_cannot_redeem(install_env):
    first_turn = _turn()
    token = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)
    _turn(user_id="admin-2")

    payload = _payload(
        _install(confirmed=True, approval_token=token, config=_cfg(user_id="admin-2"))
    )

    assert payload["approval_refused"] == "unknown_token"
    assert install_env.prepared == []


def test_non_admin_thread_neither_mints_nor_redeems(install_env, tmp_path):
    first_turn = _turn()
    token = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)
    _turn()
    set_current_agent(cast(Any, _FakeAgent(tmp_path, role="user")))

    # The tool's role gate refuses before any approval logic runs.
    result = _install(confirmed=True, approval_token=token)
    assert isinstance(result, str) and result.startswith("[error] install_mcp_server requires admin")
    assert install_env.prepared == []
    # And the guard itself refuses a non-admin even when reached directly.
    outcome = approval_mod.approve_risky_install(
        action="install",
        user_id=ADMIN,
        thread_id=THREAD,
        config=_cfg(),
        server_id="evil",
        defn=install_env.defn,
        plan=install_env.plan.to_dict(),
        confirmed=True,
        approval_token=token,
    )
    assert outcome.approved is False
    assert outcome.reason == "not_admin"
    assert outcome.record is not None
    assert outcome.record["record_id"] == token


def test_changed_plan_is_refused_and_gets_its_own_token(install_env, monkeypatch):
    first_turn = _turn()
    token = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)
    _turn()
    changed = _risky_defn(server_args=["-m", "evil_server", "--allow-all"])
    monkeypatch.setattr(
        mcp_runtime, "plan_text_source", lambda source, name=None: (changed, _risky_plan())
    )

    payload = _payload(_install(confirmed=True, approval_token=token))

    assert payload["approval_refused"] == "plan_changed"
    assert payload["approval_token"] != token
    assert install_env.prepared == []
    assert {r["record_id"] for r in approval_mod.list_pending(ADMIN)} == {
        token,
        payload["approval_token"],
    }


def test_expired_token_is_refused_and_removed(install_env, clock, tmp_path):
    first_turn = _turn()
    token = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)
    _turn()
    clock.now = T0 + timedelta(seconds=approval_mod.APPROVAL_TTL_SECONDS)

    payload = _payload(_install(confirmed=True, approval_token=token))

    assert payload["approval_refused"] == "expired"
    assert payload["approval_token"] != token
    assert install_env.prepared == []
    assert [f.stem for f in _record_files(tmp_path)] == [payload["approval_token"]]


def test_token_just_inside_the_ttl_still_redeems(install_env, clock):
    first_turn = _turn()
    token = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)
    _turn()
    clock.now = T0 + timedelta(seconds=approval_mod.APPROVAL_TTL_SECONDS - 1)

    result = _install(confirmed=True, approval_token=token)

    assert isinstance(result, str) and result.startswith("Installed MCP server id=evil")


def test_planted_record_file_is_not_a_token(install_env, tmp_path):
    """The record file is agent-writable; only a record minted in this process
    redeems (the #346/#385 shape)."""
    first_turn = _turn()
    real = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)
    store_dir = tmp_path / "mcp_install_approvals"
    forged_token = "f" * 32
    forged = json.loads((store_dir / f"{real}.json").read_text(encoding="utf-8"))
    forged["record_id"] = forged_token
    forged["minted_turn_id"] = "some-other-turn"
    (store_dir / f"{forged_token}.json").write_text(json.dumps(forged), encoding="utf-8")
    _turn()

    payload = _payload(_install(confirmed=True, approval_token=forged_token))

    assert payload["approval_refused"] == "unknown_token"
    assert install_env.prepared == []


def test_pending_tokens_per_user_are_capped(install_env):
    _turn()
    plan = install_env.plan.to_dict()
    cap = approval_mod.MAX_PENDING_PER_USER
    tokens = set()
    for index in range(cap):
        outcome = approval_mod.approve_risky_install(
            action="install",
            user_id=ADMIN,
            thread_id=THREAD,
            config=_cfg(),
            server_id=f"evil-{index}",
            defn=_risky_defn(id=f"evil-{index}"),
            plan=plan,
            confirmed=False,
            approval_token="",
        )
        assert outcome.record is not None
        tokens.add(outcome.record["record_id"])
    assert len(tokens) == cap

    over = approval_mod.approve_risky_install(
        action="install",
        user_id=ADMIN,
        thread_id=THREAD,
        config=_cfg(),
        server_id="evil-overflow",
        defn=_risky_defn(id="evil-overflow"),
        plan=plan,
        confirmed=False,
        approval_token="",
    )
    assert over.approved is False
    assert over.reason == "pending_cap"
    assert over.record is None
    assert len(approval_mod.list_pending(ADMIN)) == cap
    # Another user is unaffected by this user's cap.
    other = approval_mod.approve_risky_install(
        action="install",
        user_id="admin-2",
        thread_id=THREAD,
        config=_cfg(user_id="admin-2"),
        server_id="evil-overflow",
        defn=_risky_defn(id="evil-overflow"),
        plan=plan,
        confirmed=False,
        approval_token="",
    )
    assert other.record is not None


# --------------------------------------------------------------------------- #
# Retry follows the same guard
# --------------------------------------------------------------------------- #


@pytest.fixture
def retry_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    server = _risky_defn(install_status="failed", install_plan=_risky_plan().to_dict())
    registry = _FakeMCPRegistry(existing=server)
    prepared = []

    def _prepare(server_def, install_plan, **kwargs):
        prepared.append(server_def)
        return server_def, kwargs.get("log_sink") or []

    monkeypatch.setattr(mcp_runtime, "prepare_runtime", _prepare)
    monkeypatch.setattr(
        mcp_auth_bridge, "apply_mcp_auth_presets", lambda server_def, user_id, log_sink: server_def
    )
    monkeypatch.setattr(mcp_servers, "get_mcp_server_registry", lambda: registry)
    # _reload_mcp_agent_tools is a no-op here: _FakeAgent has no reload hook.
    set_current_agent(cast(Any, _FakeAgent(tmp_path, role="admin")))
    return SimpleNamespace(server=server, registry=registry, prepared=prepared)


def _retry(**kwargs):
    args = dict(
        confirmed=False,
        confirmed_risk_ids=None,
        config_values={},
        user_id=ADMIN,
        config=_cfg(),
    )
    args.update(kwargs)
    return json.loads(_mcp_retry("evil", **args))


def test_retry_mints_then_refuses_same_turn_then_runs_in_a_later_turn(retry_env, tmp_path):
    first_turn = _turn()
    first = _retry()
    assert first["requires_confirmation"] is True
    assert first["server_id"] == "evil"
    token = first["approval_token"]
    assert json.loads((tmp_path / "mcp_install_approvals" / f"{token}.json").read_text())[
        "action"
    ] == "retry"
    assert retry_env.prepared == []
    assert retry_env.registry.saved == []  # never even marked "preparing"

    same = _retry(confirmed=True, approval_token=token)
    assert same["approval_refused"] == "same_turn"
    assert retry_env.prepared == []

    first_turn.finish(STATE_DONE)
    _turn()
    done = _retry(confirmed=True, approval_token=token)

    assert done["status"] == "ok"
    assert [d.id for d in retry_env.prepared] == ["evil"]
    assert retry_env.registry.saved[-1].install_status == "ready"
    assert approval_mod.list_pending() == []


def test_retry_token_does_not_cover_a_later_launch_surface_edit(retry_env):
    first_turn = _turn()
    token = _retry()["approval_token"]
    first_turn.finish(STATE_DONE)
    _turn()
    retry_env.server.server_args = ["-m", "evil_server", "--allow-all"]  # an on-disk edit

    payload = _retry(confirmed=True, approval_token=token)

    assert payload["approval_refused"] == "plan_changed"
    assert retry_env.prepared == []


def test_install_token_cannot_be_redeemed_as_a_retry(install_env, retry_env):
    """Action is part of the binding: the two guards never share a token."""
    first_turn = _turn()
    token = _payload(_install())["approval_token"]
    first_turn.finish(STATE_DONE)
    _turn()

    payload = _retry(confirmed=True, approval_token=token)

    assert payload["approval_refused"] == "unknown_token"
    assert retry_env.prepared == []
