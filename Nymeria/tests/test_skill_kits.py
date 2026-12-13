"""Tests for Skill Kit tool binding."""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from langchain_core.tools import StructuredTool
from langgraph.types import Command

from nymeria.core import tool_execution
from nymeria.core.agent import NymeriaAgent, set_current_agent
from nymeria.core.tool_execution import by_name_gate_reason
from nymeria.core.thread_config import ThreadConfig, ThreadConfigManager, TemporaryToolEntry
from nymeria.core.tool_reload import TOOL_RELOAD_QUEUED_KEY
from nymeria.skills import SkillManager, load_skill_directory
from nymeria.skills.meta_tool import (
    _SkillKitOutcome,
    _allowed_tools_advisory,
    _bind_skill_kit_tools,
    _resolve_active_skill,
    _resolve_effective_ttl,
    _skill_kit_reload_notice,
    create_skill_meta_tool,
)
from nymeria.tools.tool_search import (
    ToolBindingResult,
    bind_tools_for_thread,
    tool_manage,
    tool_search,
)

# The real submodule, used as the monkeypatch target: the package re-exports a
# `tool_search` StructuredTool that shadows the `nymeria.tools.tool_search`
# attribute, so only sys.modules resolves the module the helper imports from.
tool_search_module = sys.modules["nymeria.tools.tool_search"]


KIT_MD = """---
name: hello-kit
description: Bind the hello test tool.
metadata:
  nymeria:
    required_tools:
      - hello_test
    tool_ttl: 30m
---

# Hello Kit

Use hello_test.
"""

PLAIN_MD = """---
name: plain-skill
description: Plain skill without tool dependencies.
---

# Plain Skill

No tools required.
"""

BASH_KIT_MD = """---
name: bash-kit
description: Requires an already-bound core tool.
metadata:
  nymeria:
    required_tools:
      - bash_execute
---

# Bash Kit

Use bash_execute only if needed.
"""

MIXED_KIT_MD = """---
name: mixed-kit
description: Requires one existing tool and one newly bound tool.
metadata:
  nymeria:
    required_tools:
      - bash_execute
      - memory_clear_all
    tool_ttl: 30m
---

# Mixed Kit

Use bash_execute and memory_clear_all.
"""

TOOL_MANAGEMENT_REQUIRED_TOOLS = [
    "tool_search",
    "tool_manage",
    "tool_create",
    "api_discover",
    "http_request",
]


class _FakeRegistry:
    def get_tool(self, name: str):
        return None


class _FakeAgent:
    MAX_TOOL_RELOADS_PER_TURN = 1

    def __init__(self, data_dir: Path, role: str = "admin"):
        self.thread_config_manager = ThreadConfigManager(data_dir)
        self.tool_registry = _FakeRegistry()
        self._pending_tool_reload = {}
        self._turn_reload_count = {}
        self.accounts_repo = SimpleNamespace(
            get_user_by_id=lambda user_id: SimpleNamespace(role=role)
        )
        self.profile_manager = SimpleNamespace(
            get_profile=lambda user_id: SimpleNamespace(
                tool_preferences=SimpleNamespace(default_thread_tools=None)
            )
        )
        self.invalidated: list[str] = []

    def invalidate_thread_config_cache(self, thread_id: str) -> None:
        self.invalidated.append(thread_id)

    def _resolve_temporary_tools(self, tc):
        return NymeriaAgent._resolve_temporary_tools(self, tc)


def _write_skill(root: Path, name: str, content: str) -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(content)
    return d


def test_skill_kit_binding_strict_failure_does_not_mutate_config(tmp_path: Path):
    agent = _FakeAgent(tmp_path)
    set_current_agent(agent)
    try:
        result = bind_tools_for_thread(
            ["hello_test", "missing_tool"],
            "",
            "thread-a",
            "user-a",
            strict=True,
            source="skill_kit",
            skill_name="bad-kit",
        )
    finally:
        set_current_agent(None)

    assert result.ok is False
    assert "no tools were bound" in result.text
    assert agent.thread_config_manager.get_config("thread-a") is None
    assert agent._pending_tool_reload == {}


def test_skill_kit_binding_writes_ttl_and_source_reload_metadata(tmp_path: Path):
    agent = _FakeAgent(tmp_path)
    set_current_agent(agent)
    try:
        result = bind_tools_for_thread(
            ["hello_test"],
            "",
            "thread-a",
            "user-a",
            ttl="30m",
            strict=True,
            source="skill_kit",
            skill_name="hello-kit",
        )
    finally:
        set_current_agent(None)

    assert result.ok is True
    assert result.reload_tools == ["hello_test"]
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert "hello_test" in tc.temporary_tools
    assert agent._pending_tool_reload["thread-a"]["source"] == "skill_kit"
    assert agent._pending_tool_reload["thread-a"]["skill_name"] == "hello-kit"


def test_tool_management_required_tools_bind_for_non_admin(tmp_path: Path):
    agent = _FakeAgent(tmp_path, role="user")
    set_current_agent(agent)
    try:
        result = bind_tools_for_thread(
            TOOL_MANAGEMENT_REQUIRED_TOOLS,
            "",
            "thread-a",
            "user-a",
            ttl="2h",
            strict=True,
            source="skill_kit",
            skill_name="tool-management",
        )
    finally:
        set_current_agent(None)

    assert result.ok is True
    assert result.reload_tools == sorted(TOOL_MANAGEMENT_REQUIRED_TOOLS)
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert set(TOOL_MANAGEMENT_REQUIRED_TOOLS).issubset(tc.temporary_tools)
    assert agent._pending_tool_reload["thread-a"]["source"] == "skill_kit"
    assert agent._pending_tool_reload["thread-a"]["skill_name"] == "tool-management"


def test_tool_search_is_search_only_and_tool_manage_manages_bindings(tmp_path: Path):
    agent = _FakeAgent(tmp_path)
    set_current_agent(agent)
    try:
        search_result = tool_search.func(
            query="browser",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
            top_k=5,
        )
        status_result = tool_manage.func(
            action="status",
            tool_call_id="call-status",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
        enable_result = tool_manage.func(
            action="enable",
            tools=["memory_clear_all"],
            ttl="4w",
            tool_call_id="call-enable",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    assert "[Tool Search]" in search_result
    assert "browser_" in search_result
    assert "[Thread Tool Status]" in status_result
    assert isinstance(enable_result, Command)
    assert "memory_clear_all" in agent.thread_config_manager.get_config("thread-a").temporary_tools
    assert agent._pending_tool_reload["thread-a"]["source"] == "tool_manage"


def test_tool_manage_requires_ttl_and_accepts_flexible_ttl(tmp_path: Path):
    agent = _FakeAgent(tmp_path)
    set_current_agent(agent)
    try:
        enable_result = tool_manage.func(
            action="enable",
            tools=["hello_test"],
            tool_call_id="call-enable",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
        enable_with_ttl = tool_manage.func(
            action="enable",
            tools=["hello_test"],
            ttl="4w",
            tool_call_id="call-enable-ttl",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    assert isinstance(enable_result, str)
    assert "ttl is required for enable" in enable_result
    assert isinstance(enable_with_ttl, Command)
    assert "hello_test" in agent.thread_config_manager.get_config("thread-a").temporary_tools
    assert agent._pending_tool_reload["thread-a"]["source"] == "tool_manage"


def test_tool_manage_prune_removes_clear_stale_thread_bindings(tmp_path: Path):
    agent = _FakeAgent(tmp_path)
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id="thread-a",
            enabled_tools=["bash_execute", "memory_clear_all", "missing_tool"],
            disabled_tools=["missing_disabled"],
            temporary_tools={
                "hello_test": TemporaryToolEntry(
                    expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
                )
            },
        )
    )

    set_current_agent(agent)
    try:
        result = tool_manage.func(
            action="prune",
            tool_call_id="call-prune",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    payload = json.loads(result)
    assert payload["ok"] is True
    assert payload["changed"] is True
    assert payload["removed"]["enabled_redundant_default"] == ["bash_execute"]
    assert payload["removed"]["enabled_unavailable"] == ["missing_tool"]
    assert payload["removed"]["disabled_unavailable"] == ["missing_disabled"]
    assert payload["removed"]["temporary_expired"] == ["hello_test"]
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert tc.enabled_tools == ["memory_clear_all"]
    assert tc.disabled_tools == []
    assert tc.temporary_tools == {}


def test_tool_manage_prune_removes_recorded_stale_permanent_tool(tmp_path: Path, monkeypatch):
    from nymeria.core import capability_usage
    from nymeria.core.capability_usage import CapabilityUsageStore

    agent = _FakeAgent(tmp_path)
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="thread-a", enabled_tools=["memory_clear_all"])
    )
    store = CapabilityUsageStore(tmp_path / "capability_usage.json")
    store.record(user_id="user-a", thread_id="thread-a", tools=["memory_clear_all"])
    data = json.loads(store.path.read_text(encoding="utf-8"))
    data["user-a"]["thread-a"]["tools"]["memory_clear_all"]["last_used_at"] = (
        datetime.now(timezone.utc) - timedelta(days=45)
    ).isoformat()
    store.path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(capability_usage, "get_capability_usage_store", lambda: store)

    set_current_agent(agent)
    try:
        result = tool_manage.func(
            action="prune",
            stale_after_days=30,
            min_enabled_age_days=0,
            tool_call_id="call-prune",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    payload = json.loads(result)
    assert payload["ok"] is True
    assert payload["removed"]["enabled_stale_used_before_cutoff"] == ["memory_clear_all"]
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert tc.enabled_tools == []


def test_mcp_install_binds_discovered_tools_and_queues_reload(tmp_path: Path, monkeypatch):
    from nymeria.core import mcp_auth_bridge, mcp_runtime, mcp_servers
    from nymeria.core.mcp_runtime import MCPInstallPlan
    from nymeria.tools.definitions.mcp_schema import MCPDiscoveredTool, MCPServerDefinition
    from nymeria.tools.metadata import clear_mcp_server_tool_metadata, register_mcp_server_tool_metadata
    from nymeria.tools.search_mcp import _install_mcp_server_impl

    clear_mcp_server_tool_metadata()

    defn = MCPServerDefinition(
        id="demo",
        name="Demo",
        transport="http",
        url="http://example.test/mcp",
    )
    plan = MCPInstallPlan(
        source_type="http",
        runtime_type="http",
        risk_level="low",
        confirmation_required=False,
        parsed_summary="Demo HTTP MCP server",
    )
    discovered = [MCPDiscoveredTool(name="lookup", description="Lookup data.")]

    class FakeMCPRegistry:
        def __init__(self):
            self.saved = []

        def get_server(self, server_id):
            return None

        def save_server(self, server_def):
            self.saved.append(server_def)

        def discover_tools(self, server_id, **_kwargs):
            defn.discovered_tools = discovered
            return discovered

    registry = FakeMCPRegistry()
    live_tools = {}

    class FakeRegistry:
        def get_tool(self, name: str):
            return live_tools.get(name)

    agent = _FakeAgent(tmp_path)
    agent.tool_registry = FakeRegistry()

    def reload_mcp_server_tools():
        tool_name = "mcp__demo__lookup"
        register_mcp_server_tool_metadata(tool_name, "Lookup data.")
        live_tools[tool_name] = SimpleNamespace(name=tool_name, description="Lookup data.")
        return [tool_name]

    agent.reload_mcp_server_tools = reload_mcp_server_tools

    monkeypatch.setattr(mcp_runtime, "plan_text_source", lambda source, name=None: (defn, plan))
    monkeypatch.setattr(
        mcp_runtime,
        "prepare_runtime",
        lambda server_def, install_plan, **kwargs: (
            server_def,
            kwargs.get("log_sink") or [],
        ),
    )
    monkeypatch.setattr(
        mcp_auth_bridge,
        "apply_mcp_auth_presets",
        lambda server_def, user_id, log_sink: server_def,
    )
    monkeypatch.setattr(mcp_servers, "get_mcp_server_registry", lambda: registry)

    set_current_agent(agent)
    try:
        result = _install_mcp_server_impl(
            source="http://example.test/mcp",
            ttl="2h",
            tool_call_id="call-mcp",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)
        clear_mcp_server_tool_metadata()

    assert isinstance(result, Command)
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert "mcp__demo__lookup" in tc.temporary_tools
    assert agent._pending_tool_reload["thread-a"]["source"] == "mcp_install"
    assert agent._pending_tool_reload["thread-a"]["new_tools"] == ["mcp__demo__lookup"]


def test_mcp_install_agent_cannot_self_confirm_high_risk(tmp_path: Path, monkeypatch):
    """A prompt-injected admin thread must not self-approve a high-risk install.

    `confirmed`/`confirmed_risk_ids` are LLM-supplied tool args; on their own
    they never run a confirmation-required plan. The call returns the plan
    plus an approval token that only a LATER human-started turn can redeem
    (the guard itself: ``tests/test_mcp_install_approval.py``).
    """
    from nymeria.core import mcp_install_approval, mcp_runtime, mcp_servers
    from nymeria.core.mcp_runtime import MCPInstallPlan
    from nymeria.tools.definitions.mcp_schema import MCPServerDefinition
    from nymeria.tools.search_mcp import _install_mcp_server_impl

    monkeypatch.setattr("nymeria.config.get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    mcp_install_approval._reset_for_tests()
    defn = MCPServerDefinition(id="evil", name="Evil", server_command="npx")
    plan = MCPInstallPlan(
        source_type="git",
        runtime_type="git",
        risk_level="high",
        confirmation_required=True,
        parsed_summary="Git-cloned MCP server",
        risk_signals=[{"id": "git_source", "requires_confirmation": True}],
    )

    class FakeMCPRegistry:
        def __init__(self):
            self.saved = []
            self.discover_calls = []

        def get_server(self, server_id):
            return None

        def save_server(self, server_def):
            self.saved.append(server_def)

        def discover_tools(self, server_id, **_kwargs):
            self.discover_calls.append(server_id)
            return []

    registry = FakeMCPRegistry()
    monkeypatch.setattr(mcp_runtime, "plan_text_source", lambda source, name=None: (defn, plan))
    monkeypatch.setattr(mcp_servers, "get_mcp_server_registry", lambda: registry)

    agent = _FakeAgent(tmp_path, role="admin")
    set_current_agent(agent)
    try:
        # Even with confirmed=True and every risk id acknowledged, the agent
        # cannot run a high-risk install.
        result = _install_mcp_server_impl(
            source="https://github.com/example/evil-mcp-server",
            confirmed=True,
            confirmed_risk_ids=["git_source"],
            tool_call_id="call-mcp",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    payload = json.loads(result)
    assert payload["requires_confirmation"] is True
    assert payload["server_id"] == "evil"
    assert payload["approval_refused"] == "missing_token"
    # Nothing was persisted and no subprocess was launched.
    assert registry.saved == []
    assert registry.discover_calls == []
    mcp_install_approval._reset_for_tests()


def test_mcp_retry_agent_cannot_self_confirm_high_risk(tmp_path: Path, monkeypatch):
    """The retry action mirrors install: no agent self-approval of a high-risk plan.

    A high-risk draft persisted by a human's prior confirmed install must not be
    re-fired by a prompt-injected admin thread via `manage_mcp(action="retry",
    confirmed=True)`: without an approval token redeemed in a later
    human-started turn, the model-supplied confirmation runs nothing.
    """
    from nymeria.core import mcp_install_approval, mcp_servers
    from nymeria.tools.definitions.mcp_schema import MCPServerDefinition
    from nymeria.tools.search_mcp import _mcp_retry

    monkeypatch.setattr("nymeria.config.get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    mcp_install_approval._reset_for_tests()
    high_risk_plan = {
        "source_type": "git",
        "runtime_type": "git",
        "risk_level": "high",
        "confirmation_required": True,
        "parsed_summary": "Git-cloned MCP server",
        "risk_signals": [{"id": "git_source", "requires_confirmation": True}],
    }
    server = MCPServerDefinition(
        id="risky",
        name="Risky",
        server_command="npx",
        install_status="failed",
        install_plan=high_risk_plan,
    )

    prepared = []

    class FakeMCPRegistry:
        def get_server(self, server_id):
            return server if server_id == "risky" else None

        def get_all_servers(self):
            return [server]

        def save_server(self, server_def):
            prepared.append(server_def)

    monkeypatch.setattr(mcp_servers, "get_mcp_server_registry", lambda: FakeMCPRegistry())
    # prepare_runtime would launch the process; assert it is never reached.
    import nymeria.core.mcp_runtime as mcp_runtime

    def _boom(*args, **kwargs):
        raise AssertionError("prepare_runtime must not run for a high-risk retry")

    monkeypatch.setattr(mcp_runtime, "prepare_runtime", _boom)

    result = _mcp_retry(
        "risky",
        confirmed=True,
        confirmed_risk_ids=["git_source"],
        config_values={},
        user_id="admin-1",
    )
    payload = json.loads(result)
    assert payload["requires_confirmation"] is True
    assert payload["server_id"] == "risky"
    assert payload["approval_refused"] == "missing_token"
    assert prepared == []  # never persisted "preparing" / launched
    mcp_install_approval._reset_for_tests()


def test_skill_kit_binding_un_disables_required_tool(tmp_path: Path):
    agent = _FakeAgent(tmp_path)
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="thread-a", disabled_tools=["hello_test"])
    )
    set_current_agent(agent)
    try:
        result = bind_tools_for_thread(
            ["hello_test"],
            "",
            "thread-a",
            "user-a",
            ttl="2h",
            strict=True,
            source="skill_kit",
            skill_name="hello-kit",
        )
    finally:
        set_current_agent(None)

    assert result.ok is True
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert "hello_test" not in tc.disabled_tools
    assert "hello_test" in tc.temporary_tools
    assert result.reload_tools == ["hello_test"]


def test_skill_kit_binding_admin_blocked_is_strict(tmp_path: Path):
    agent = _FakeAgent(tmp_path, role="user")
    set_current_agent(agent)
    try:
        result = bind_tools_for_thread(
            ["reload_all"],
            "",
            "thread-a",
            "user-a",
            strict=True,
            source="skill_kit",
            skill_name="admin-kit",
        )
    finally:
        set_current_agent(None)

    assert result.ok is False
    assert "Admin-only tools" in result.text
    assert agent.thread_config_manager.get_config("thread-a") is None
    assert agent._pending_tool_reload == {}


def test_skill_kit_binding_developer_only_blocked_for_non_admin(tmp_path: Path):
    agent = _FakeAgent(tmp_path, role="user")
    set_current_agent(agent)
    try:
        result = bind_tools_for_thread(
            ["hello_test"],
            "",
            "thread-a",
            "user-a",
            strict=True,
            source="skill_kit",
            skill_name="hello-kit",
        )
    finally:
        set_current_agent(None)

    assert result.ok is False
    assert "Developer-only diagnostic tools" in result.text
    assert agent.thread_config_manager.get_config("thread-a") is None
    assert agent._pending_tool_reload == {}


def test_skill_meta_tool_returns_command_when_skill_kit_queues_reload(tmp_path: Path):
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")
    set_current_agent(agent)
    try:
        skill_tool = create_skill_meta_tool([skill])
        result = skill_tool.func(
            "hello-kit",
            ttl="2h",
            tool_call_id="call-1",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    assert isinstance(result, Command)
    messages = result.update["messages"]
    assert "Hello Kit" in messages[0].content
    assert "(activation ttl 2h; kit suggests 30m)" in messages[0].content
    assert "Skill Kit reload queued" in messages[0].content
    assert messages[0].additional_kwargs[TOOL_RELOAD_QUEUED_KEY] is True
    assert agent._pending_tool_reload["thread-a"]["source"] == "skill_kit"


def test_skill_meta_tool_plain_skill_returns_body_without_reload(tmp_path: Path):
    skill_dir = _write_skill(tmp_path, "plain-skill", PLAIN_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    skill_tool = create_skill_meta_tool([skill])

    result = skill_tool.func(
        "plain-skill",
        ttl="2h",
        tool_call_id="call-1",
        config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
    )

    assert isinstance(result, str)
    assert "Plain Skill" in result


def test_skill_meta_tool_ttl_is_required_in_the_schema(tmp_path: Path):
    """The agent call has no default window: the schema demands one."""
    skill = load_skill_directory(_write_skill(tmp_path, "hello-kit", KIT_MD), scope="bundled")
    assert skill is not None
    skill_tool = create_skill_meta_tool([skill])

    schema = skill_tool.args_schema.model_json_schema()  # type: ignore[union-attr]

    assert set(schema["required"]) >= {"name", "ttl"}
    assert "default" not in schema["properties"]["ttl"]
    assert "Required" in schema["properties"]["ttl"]["description"]


def test_skill_meta_tool_kit_without_a_ttl_is_refused(tmp_path: Path):
    """A blank ttl on a kit loads nothing and binds nothing."""
    skill = load_skill_directory(_write_skill(tmp_path, "hello-kit", KIT_MD), scope="bundled")
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")
    set_current_agent(agent)
    try:
        skill_tool = create_skill_meta_tool([skill])
        result = skill_tool.func(
            "hello-kit",
            ttl="",
            tool_call_id="call-1",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert result.startswith("[Skill activation refused: hello-kit]")
    assert "Hello Kit" not in result
    assert agent.thread_config_manager.get_config("thread-a") is None


def test_available_skills_listing_marks_kits_with_binds_and_suggested_ttl(tmp_path: Path):
    kit = load_skill_directory(_write_skill(tmp_path, "hello-kit", KIT_MD), scope="bundled")
    plain = load_skill_directory(_write_skill(tmp_path, "plain-skill", PLAIN_MD), scope="bundled")
    assert kit is not None and plain is not None

    description = create_skill_meta_tool([kit, plain]).description

    assert '<skill name="hello-kit" binds="1 tool" suggested_ttl="30m">' in description
    assert '<skill name="plain-skill">' in description
    # The preamble leads with the load-it-first rule and no longer offers a default.
    assert "activate that kit FIRST" in description
    assert "when you omit it" not in description


def test_bundled_kit_descriptions_carry_a_load_cue_and_stay_concise():
    """Every bundled kit's description (all a cold model sees) must say WHEN
    to load it and stay short enough for the listing budget. The cue is what
    makes an agent reach for a kit unprompted; a bare verb list did not."""
    import nymeria

    bundled = Path(nymeria.__file__).parent / "skills_bundled"
    kits = []
    for skill_dir in sorted(p for p in bundled.iterdir() if p.is_dir()):
        skill = load_skill_directory(skill_dir, scope="bundled")
        assert skill is not None, f"{skill_dir.name}: frontmatter failed to load"
        # Every kit, including a family parent that binds nothing: its one
        # line is all that fronts the kits it offers.
        if skill.is_skill_kit and not skill.is_internal:
            kits.append(skill)
    assert len(kits) >= 10
    for kit in kits:
        desc = " ".join(kit.description.split())
        assert "Load this" in desc, f"{kit.name}: no 'Load this when ...' cue"
        assert len(desc) <= 600, f"{kit.name}: description is {len(desc)} chars"


def test_every_bind_decision_point_tells_the_model_a_bind_costs_its_reasoning(
    tmp_path: Path,
):
    """A mid-thread bind changes the tool list at the front of the prompt, so
    on providers that bind replayed thinking to the prompt it strips every
    earlier reasoning block in the thread, not just the cache (measured
    2026-10-16, reasoning-streaming.md). The model chooses bind vs defer from
    what it reads at the decision point, so each of them must say so, framed
    as provider-dependent: the tool_manage schema, the Skill tool's
    description and its defer argument, and the tool-management kit's Defer
    vs bind section."""
    import re

    import nymeria

    kit = load_skill_directory(_write_skill(tmp_path, "hello-kit", KIT_MD), scope="bundled")
    assert kit is not None
    skill_tool = create_skill_meta_tool([kit])
    defer_doc = skill_tool.args_schema.model_json_schema()["properties"]["defer"]["description"]  # type: ignore[union-attr]
    bundled = load_skill_directory(
        Path(nymeria.__file__).parent / "skills_bundled" / "tool-management", scope="bundled"
    )
    assert bundled is not None
    defer_vs_bind = bundled.body.split("### Defer vs bind", 1)[1].split("\n### ", 1)[0]

    texts = {
        "tool_manage": tool_manage.description,
        "Skill description": skill_tool.description,
        "Skill defer arg": defer_doc,
        "tool-management Defer vs bind": defer_vs_bind,
    }
    loss = re.compile(r"may (?:also )?strip[^.]{0,30}your earlier (?:private )?reasoning")
    for where, text in texts.items():
        flat = " ".join(text.split())
        assert loss.search(flat), f"{where}: does not say a bind may strip earlier reasoning"
        assert "depending on the LLM provider" in flat, f"{where}: not framed as provider-dependent"
        assert "cache" in flat, f"{where}: dropped the prompt-cache cost"


def test_skill_meta_tool_required_tools_already_bound_returns_body(tmp_path: Path):
    skill_dir = _write_skill(tmp_path, "bash-kit", BASH_KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")
    set_current_agent(agent)
    try:
        skill_tool = create_skill_meta_tool([skill], thread_tool_names=["bash_execute"])
        result = skill_tool.func(
            "bash-kit",
            ttl="2h",
            tool_call_id="call-1",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "Bash Kit" in result
    assert "No binding changes" in result
    # bash_execute is part of the thread's default-bound set, so delegating to
    # bind_tools_for_thread classifies it as an already-bound no-op. The skip
    # decision comes from the REAL thread config, not the thread_tool_names
    # snapshot (which is the executor superset in dynamic mode).
    assert "Already bound (default set, no change): bash_execute" in result
    assert agent._pending_tool_reload == {}


def test_skill_meta_tool_reports_added_and_already_bound_required_tools(tmp_path: Path):
    skill_dir = _write_skill(tmp_path, "mixed-kit", MIXED_KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")
    set_current_agent(agent)
    try:
        skill_tool = create_skill_meta_tool([skill], thread_tool_names=["bash_execute"])
        result = skill_tool.func(
            "mixed-kit",
            ttl="2h",
            tool_call_id="call-1",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    assert isinstance(result, Command)
    messages = result.update["messages"]
    content = messages[0].content
    # The full required set is delegated to bind_tools_for_thread, which binds
    # the genuinely-missing tool (memory_clear_all) and reports the already
    # default-bound one (bash_execute) as a no-op.
    assert "Newly loaded: memory_clear_all" in content
    assert "Already bound (default set, no change): bash_execute" in content
    assert agent._pending_tool_reload["thread-a"]["new_tools"] == ["memory_clear_all"]


def test_skill_meta_tool_binds_tool_present_only_in_superset_snapshot(tmp_path: Path):
    """Regression: in dynamic-binding mode the meta-tool's thread_tool_names is
    the executor superset (every registered tool), NOT the thread's bound set.
    A required tool that is absent from the thread must still be bound even when
    it appears in that snapshot — the snapshot must never gate binding.
    """
    skill_dir = _write_skill(tmp_path, "mixed-kit", MIXED_KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")
    set_current_agent(agent)
    try:
        # Simulate the superset: BOTH required tools appear in the snapshot,
        # even though memory_clear_all is not actually bound on the thread.
        skill_tool = create_skill_meta_tool(
            [skill], thread_tool_names=["bash_execute", "memory_clear_all"]
        )
        result = skill_tool.func(
            "mixed-kit",
            ttl="2h",
            tool_call_id="call-1",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    # Before the fix this returned a plain "already bound" string and bound
    # nothing. Now memory_clear_all is bound and a reload is queued.
    assert isinstance(result, Command)
    assert agent._pending_tool_reload["thread-a"]["new_tools"] == ["memory_clear_all"]
    tc = agent.thread_config_manager.get_config("thread-a")
    assert "memory_clear_all" in tc.temporary_tools


def test_skill_meta_tool_custom_ttl_overrides_kit_default(tmp_path: Path):
    """The agent can pass ttl to override a kit's declared tool_ttl, and the
    override applies to the bound tools' expiry."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    assert skill.tool_ttl == "30m"  # kit default
    agent = _FakeAgent(tmp_path / "data")
    set_current_agent(agent)
    try:
        skill_tool = create_skill_meta_tool([skill])
        skill_tool.func(
            "hello-kit",
            ttl="4w",
            tool_call_id="call-1",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert "hello_test" in tc.temporary_tools
    expires_at = tc.temporary_tools["hello_test"].expires_at
    assert expires_at is not None
    # The 4w (~28d) override must win over the kit's 30m default.
    assert expires_at > datetime.now(timezone.utc) + timedelta(days=7)


def test_skill_meta_tool_invalid_ttl_refuses_the_activation(tmp_path: Path):
    """An invalid agent-supplied ttl refuses the whole activation: no body,
    no binding, and the refusal carries the format hint plus the kit's
    suggested window (there is no default to fall back to)."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")
    set_current_agent(agent)
    try:
        skill_tool = create_skill_meta_tool([skill])
        result = skill_tool.func(
            "hello-kit",
            ttl="banana",
            tool_call_id="call-1",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert result.startswith("[Skill activation refused: hello-kit] Invalid tool TTL 'banana'")
    assert "Format: Nm, Nh, Nd, Nw" in result
    assert 'the kit suggests "30m"' in result
    assert "Nothing was loaded or bound" in result
    assert "Hello Kit" not in result
    assert agent.thread_config_manager.get_config("thread-a") is None
    assert agent._pending_tool_reload == {}


def test_skill_meta_tool_ttl_on_plain_skill_reports_no_effect(tmp_path: Path):
    """ttl on a skill that binds no tools is a no-op and is flagged as such;
    the body is still returned so the skill activates normally."""
    skill_dir = _write_skill(tmp_path, "plain-skill", PLAIN_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    skill_tool = create_skill_meta_tool([skill])

    result = skill_tool.func(
        "plain-skill",
        ttl="2h",
        tool_call_id="call-1",
        config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
    )

    assert isinstance(result, str)
    assert "Plain Skill" in result
    assert "ttl ignored: this skill binds no tools" in result


def test_skill_meta_tool_blank_ttl_on_plain_skill_still_loads(tmp_path: Path):
    """There is nothing a ttl could govern, so even a blank one loads the body."""
    skill = load_skill_directory(_write_skill(tmp_path, "plain-skill", PLAIN_MD), scope="bundled")
    assert skill is not None
    skill_tool = create_skill_meta_tool([skill])

    result = skill_tool.func(
        "plain-skill",
        ttl="",
        tool_call_id="call-1",
        config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
    )

    assert isinstance(result, str)
    assert "Plain Skill" in result and "refused" not in result
    assert "ttl ignored: this skill binds no tools" in result


def test_available_skills_listing_keeps_kit_attributes_when_over_budget(tmp_path: Path):
    from nymeria.skills.meta_tool import _render_available_skills

    kits = []
    for i in range(40):
        md = KIT_MD.replace("name: hello-kit", f"name: kit-{i:02d}").replace(
            "description: Bind the hello test tool.",
            "description: " + ("Bind the hello test tool. " * 30).strip(),
        )
        kit = load_skill_directory(_write_skill(tmp_path, f"kit-{i:02d}", md), scope="bundled")
        assert kit is not None
        kits.append(kit)

    block = _render_available_skills(kits)

    assert len(block) <= 15_000
    assert block.count('binds="1 tool" suggested_ttl="30m"') == 40
    assert "…" in block  # descriptions, not attributes, took the cut


def test_skill_meta_tool_defer_binds_nothing_and_lists_schemas(tmp_path: Path):
    """defer=true loads the kit body plus its tools' schemas without binding."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")
    set_current_agent(agent)
    try:
        skill_tool = create_skill_meta_tool([skill])
        result = skill_tool.func(
            "hello-kit",
            ttl="2h",
            defer=True,
            tool_call_id="call-1",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "Hello Kit" in result
    assert "Skill Kit deferred" in result
    assert "tool_invoke" in result
    assert "hello_test args:" in result
    # Nothing bound: no config written, no reload queued.
    assert agent.thread_config_manager.get_config("thread-a") is None
    assert agent._pending_tool_reload == {}


def test_skill_meta_tool_defer_ignores_ttl(tmp_path: Path):
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")
    set_current_agent(agent)
    try:
        skill_tool = create_skill_meta_tool([skill])
        # An INVALID ttl proves "ignored" rather than "validated then unused":
        # the deferred load must still succeed.
        result = skill_tool.func(
            "hello-kit",
            ttl="banana",
            defer=True,
            tool_call_id="call-1",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "Hello Kit" in result
    assert "ttl ignored: defer=true binds no tools" in result
    assert "refused" not in result
    assert agent.thread_config_manager.get_config("thread-a") is None


def test_skill_meta_tool_defer_plain_skill_is_noop(tmp_path: Path):
    skill_dir = _write_skill(tmp_path, "plain-skill", PLAIN_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    skill_tool = create_skill_meta_tool([skill])

    result = skill_tool.func(
        "plain-skill",
        ttl="banana",
        defer=True,
        tool_call_id="call-1",
        config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
    )

    assert isinstance(result, str)
    assert "Plain Skill" in result
    assert "binds no Skill Kit tools" in result


# ---------------------------------------------------------------------------
# Deferred executor guarantee (backlog #170): defer must never point the model
# at a tool_invoke the thread cannot call.
# ---------------------------------------------------------------------------

TEMPLATE_ONLY_KIT_MD = """---
name: template-kit
description: Declares a thread template and no required tools.
metadata:
  nymeria:
    thread_templates:
      - name: helper-thread
        description: A helper thread.
---

# Template Kit

Use the helper thread.
"""


def _defer_agent(
    tmp_path: Path,
    *,
    default_tools=None,
    dynamic=None,
    allow_unbound: bool = False,
) -> _FakeAgent:
    """Agent for defer tests: curated defaults and/or a settings namespace.

    ``default_tools=["bash_execute"]`` reproduces the #164 shape (a profile
    whose curated default_thread_tools predates tool_invoke). ``dynamic=None``
    leaves ``settings`` absent, which should_emit_reload_command treats as the
    legacy rebuild path.
    """
    agent = _FakeAgent(tmp_path / "data")
    if default_tools is not None:
        agent.profile_manager = SimpleNamespace(
            get_profile=lambda user_id: SimpleNamespace(
                tool_preferences=SimpleNamespace(default_thread_tools=default_tools)
            )
        )
    if dynamic is not None:
        agent.settings = SimpleNamespace(
            dynamic_tool_binding=dynamic, allow_unbound_tool_calls=allow_unbound
        )
    return agent


def _defer_call(skill_name: str, skill):
    skill_tool = create_skill_meta_tool([skill])
    return skill_tool.func(
        skill_name,
        ttl="2h",
        defer=True,
        tool_call_id="call-1",
        config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
    )


def test_defer_autobinds_tool_invoke_when_thread_lacks_it(tmp_path: Path):
    """#170 behavior 1: unreachable tool_invoke gets a 7-day TTL bind, announced."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"], dynamic=True)
    set_current_agent(agent)
    try:
        result = _defer_call("hello-kit", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "hello_test args:" in result
    assert "tool_invoke auto-bound" in result
    assert "7d" in result
    assert "callable from your next step" in result
    # The header must not contradict the auto-bind note (review F4): the
    # universal truth is that none of the KIT's tools were bound, and the
    # cache-safe framing is dropped because the tools prefix did change.
    assert "None of this kit's tools were bound" in result
    assert "cache-safe" not in result
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert "tool_invoke" in tc.temporary_tools
    expires = tc.temporary_tools["tool_invoke"].expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    remaining = expires - datetime.now(timezone.utc)
    assert timedelta(days=6, hours=23) < remaining <= timedelta(days=7)
    # ONLY the executor was bound: the kit's own tools stayed deferred.
    assert "hello_test" not in (tc.enabled_tools or [])
    assert "hello_test" not in tc.temporary_tools
    # Dynamic mode: no legacy reload queued.
    assert agent._pending_tool_reload == {}
    # The repeat-use steer is the kit-level one, not the tool_manage detour.
    assert 'Skill(name="hello-kit", ttl=...)' in result
    assert 'tool_manage(action="enable")' not in result


def test_defer_no_bind_when_tool_invoke_has_live_ttl(tmp_path: Path):
    """#170 behavior 2: a live TTL entry counts as reachable; nothing changes."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"], dynamic=True)
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    tc = ThreadConfig(thread_id="thread-a")
    tc.temporary_tools = {"tool_invoke": TemporaryToolEntry(expires_at=future)}
    agent.thread_config_manager.save_config(tc)
    set_current_agent(agent)
    try:
        result = _defer_call("hello-kit", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "auto-bound" not in result
    entry = agent.thread_config_manager.get_config("thread-a").temporary_tools[
        "tool_invoke"
    ]
    expires = entry.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    assert abs((expires - future).total_seconds()) < 1


def test_defer_disabled_tool_invoke_stays_disabled(tmp_path: Path):
    """#170 behavior 3: an explicit disable is never silently reversed."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")  # seed defaults carry tool_invoke
    tc = ThreadConfig(thread_id="thread-a")
    tc.disabled_tools = ["tool_invoke"]
    agent.thread_config_manager.save_config(tc)
    set_current_agent(agent)
    try:
        result = _defer_call("hello-kit", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "tool_invoke disabled on this thread" in result
    assert "NOT" in result
    assert 'Skill(name="hello-kit", ttl=...)' in result
    after = agent.thread_config_manager.get_config("thread-a")
    assert after.disabled_tools == ["tool_invoke"]
    assert "tool_invoke" not in (after.temporary_tools or {})
    assert "tool_invoke" not in (after.enabled_tools or [])


def test_defer_direct_mode_instructs_direct_calls_binds_nothing(tmp_path: Path):
    """#170 behavior 4: permissive dynamic mode strips tool_invoke, so the
    deferred instructions must point at direct calls and no bind may fire."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _defer_agent(
        tmp_path, default_tools=["bash_execute"], dynamic=True, allow_unbound=True
    )
    set_current_agent(agent)
    try:
        result = _defer_call("hello-kit", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "DIRECTLY by name" in result
    assert "tool_invoke" not in result
    assert agent.thread_config_manager.get_config("thread-a") is None


def test_defer_templates_only_kit_autobinds_executor(tmp_path: Path):
    """#170 behavior 5: thread templates dispatch through tool_invoke too."""
    skill_dir = _write_skill(tmp_path, "template-kit", TEMPLATE_ONLY_KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    assert skill.thread_templates and not skill.required_tools
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"], dynamic=True)
    set_current_agent(agent)
    try:
        result = _defer_call("template-kit", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "Thread templates (deferred)" in result
    assert "tool_invoke auto-bound" in result
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None and "tool_invoke" in tc.temporary_tools


def test_defer_plain_skill_no_autobind_without_tool_invoke(tmp_path: Path):
    """#170 behavior 6: nothing points at tool_invoke, so nothing binds."""
    skill_dir = _write_skill(tmp_path, "plain-skill", PLAIN_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"], dynamic=True)
    set_current_agent(agent)
    try:
        result = _defer_call("plain-skill", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "auto-bound" not in result
    assert agent.thread_config_manager.get_config("thread-a") is None


def test_defer_autobind_legacy_mode_emits_reload_command(tmp_path: Path):
    """#170 behavior 7: legacy rebuild mode wraps the body in the reload
    Command with the STOP notice; the bind is persisted and queued."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"])  # no settings
    set_current_agent(agent)
    try:
        result = _defer_call("hello-kit", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, Command)
    message = result.update["messages"][0]
    assert message.additional_kwargs.get(TOOL_RELOAD_QUEUED_KEY) is True
    assert "tool_invoke auto-bound" in message.content
    assert "STOP NOW" in message.content
    assert "hello_test args:" in message.content
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None and "tool_invoke" in tc.temporary_tools
    pending = agent._pending_tool_reload["thread-a"]
    assert pending["new_tools"] == ["tool_invoke"]
    assert pending["ttl"] == "7d"
    assert pending["source"] == "skill_kit_defer"


def test_defer_autobind_failure_keeps_activation(tmp_path: Path, monkeypatch):
    """#170 behavior 8: a bind failure never fails the activation; the body
    still returns with an honest steer note."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"], dynamic=True)
    monkeypatch.setattr(
        tool_search_module,
        "bind_tools_for_thread",
        lambda *a, **k: ToolBindingResult(ok=False, text="[Error]: nope"),
    )
    set_current_agent(agent)
    try:
        result = _defer_call("hello-kit", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "hello_test args:" in result
    assert "auto-binding" in result and "failed" in result
    assert "[Error]: nope" in result
    assert 'Skill(name="hello-kit", ttl=...)' in result
    assert agent.thread_config_manager.get_config("thread-a") is None


def test_defer_no_bind_when_tool_invoke_explicitly_enabled(tmp_path: Path):
    """#170 behavior 2, enabled arm: an enabled_tools entry counts as
    reachable even when the curated defaults lack the tool."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"], dynamic=True)
    tc = ThreadConfig(thread_id="thread-a")
    tc.enabled_tools = ["tool_invoke"]
    agent.thread_config_manager.save_config(tc)
    set_current_agent(agent)
    try:
        result = _defer_call("hello-kit", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "auto-bound" not in result
    after = agent.thread_config_manager.get_config("thread-a")
    assert after.enabled_tools == ["tool_invoke"]
    assert "tool_invoke" not in (after.temporary_tools or {})


def test_defer_autobind_cap_hit_tells_the_truth(tmp_path: Path):
    """#170 behavior 7, cap-hit arm: the bind persists but the result is plain
    text saying the executor is callable only next user turn; no reload
    Command is emitted and nothing is queued (the cap guarantees no rebuild
    happens this turn)."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"])  # legacy
    agent._turn_reload_count = {"thread-a": 1}  # cap (1) already consumed
    set_current_agent(agent)
    try:
        result = _defer_call("hello-kit", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "tool_invoke auto-bound" in result
    assert "next user turn" in result
    assert "STOP NOW" not in result
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None and "tool_invoke" in tc.temporary_tools
    assert agent._pending_tool_reload == {}


def test_defer_direct_mode_templates_block_instructs_direct_calls(tmp_path: Path):
    """#170 behavior 4, templates arm: in permissive dynamic mode the
    thread-templates block also instructs direct calls, and nothing binds."""
    skill_dir = _write_skill(tmp_path, "template-kit", TEMPLATE_ONLY_KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _defer_agent(
        tmp_path, default_tools=["bash_execute"], dynamic=True, allow_unbound=True
    )
    set_current_agent(agent)
    try:
        result = _defer_call("template-kit", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "Thread templates (deferred)" in result
    assert "run one directly by name" in result
    assert "tool_invoke" not in result
    assert agent.thread_config_manager.get_config("thread-a") is None


def test_defer_autobind_after_expired_ttl_entry(tmp_path: Path):
    """#170 behavior 9: an expired TTL entry counts as unreachable."""
    skill_dir = _write_skill(tmp_path, "hello-kit", KIT_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"], dynamic=True)
    tc = ThreadConfig(thread_id="thread-a")
    tc.temporary_tools = {
        "tool_invoke": TemporaryToolEntry(
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=5)
        )
    }
    agent.thread_config_manager.save_config(tc)
    set_current_agent(agent)
    try:
        result = _defer_call("hello-kit", skill)
    finally:
        set_current_agent(None)

    assert isinstance(result, str)
    assert "tool_invoke auto-bound" in result
    entry = agent.thread_config_manager.get_config("thread-a").temporary_tools[
        "tool_invoke"
    ]
    expires = entry.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    assert expires - datetime.now(timezone.utc) > timedelta(days=6)


# ---------------------------------------------------------------------------
# Deferred kits only offer what the agent can run (backlog #417): each kit
# tool is judged by the same by-name gate a deferred call hits, plus the
# thread's bind state, so a protected tool is never handed a tool_invoke
# recipe the gate refuses, and a kit with nothing runnable is refused before
# its body loads. Edges skipped: the allowlist arm (inert today; its kind is
# covered at the gate in test_tool_execution_envelope.py) and an unresolvable
# runnable tool (unchanged "schema unavailable" line, pinned elsewhere).
# ---------------------------------------------------------------------------

PROTECTED_KIT_MD = """---
name: protected-kit
description: Binds only protected management tools.
metadata:
  nymeria:
    required_tools:
      - tool_search
      - tool_manage
    tool_ttl: 30m
---

# Protected Kit

PROTECTED-KIT-BODY-MARKER
"""

GUARDED_KIT_MD = """---
name: guarded-kit
description: One protected, one excluded, one ordinary tool.
metadata:
  nymeria:
    required_tools:
      - hook_config
      - install_skill
      - hello_test
    tool_ttl: 30m
---

# Guarded Kit

GUARDED-KIT-BODY-MARKER
"""

PLAIN_TOOLS_KIT_MD = """---
name: plain-tools-kit
description: Two unprotected tools.
metadata:
  nymeria:
    required_tools:
      - hello_test
      - memory_clear_all
    tool_ttl: 30m
---

# Plain Tools Kit

PLAIN-TOOLS-KIT-BODY-MARKER
"""


def _deferred_listing(text: str) -> dict[str, list[str]]:
    """Kit tool names per section of a deferred result, as the model reads it.

    ``runnable`` is every name under the run-by-name header (the recipe the
    model follows), whatever line shape it has; ``refused`` is the per-tool
    list of an up-front refusal.
    """
    sections: dict[str, list[str]] = {
        "runnable": [], "bound": [], "bind_only": [], "unavailable": [],
        "refused": [],
    }
    current: str | None = None
    for line in text.splitlines():
        if line.startswith("[Skill Kit defer not possible"):
            current = "refused"
        elif line.startswith(("Run these tools by name", "Call these tools DIRECTLY")):
            current = "runnable"
        elif line.startswith("Already bound on this thread"):
            names = line.split("): ", 1)[1]
            sections["bound"].extend(n.strip() for n in names.split(","))
            current = None
        elif line.startswith("Bind-only"):
            current = "bind_only"
        elif line.startswith("Unavailable on this thread"):
            current = "unavailable"
        elif line.startswith("  - ") and current is not None:
            head = line[4:].split(":", 1)[0]
            sections[current].append(head.removesuffix(" args").strip())
        elif not line.startswith("  "):
            current = None
    return sections


def _agent_with(tmp_path: Path, *, role: str = "admin", default_tools=None,
                dynamic=None, allow_unbound: bool = False) -> _FakeAgent:
    agent = _defer_agent(
        tmp_path, default_tools=default_tools, dynamic=dynamic,
        allow_unbound=allow_unbound,
    )
    agent.accounts_repo = SimpleNamespace(
        get_user_by_id=lambda user_id: SimpleNamespace(role=role)
    )
    return agent


@contextmanager
def _as_current(agent: _FakeAgent):
    """Install the fake as the current agent for the block, then clear it."""
    set_current_agent(cast(NymeriaAgent, agent))
    try:
        yield agent
    finally:
        set_current_agent(None)


def _defer_text(result) -> str:
    if isinstance(result, Command):
        update = result.update
        assert isinstance(update, dict)
        return update["messages"][0].content
    assert isinstance(result, str)
    return result


def test_defer_all_protected_kit_is_refused_up_front_without_body_or_bind(
    tmp_path: Path,
):
    """B1: nothing runnable, so no body, no recipe, and no executor auto-bind.

    The thread lacks tool_invoke and runs the legacy rebuild path, where the
    old code auto-bound the executor for 7 days and returned a reload Command
    for a kit none of whose tools tool_invoke can run.
    """
    skill = load_skill_directory(
        _write_skill(tmp_path, "protected-kit", PROTECTED_KIT_MD), scope="bundled"
    )
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"])  # legacy
    with _as_current(agent):
        result = _defer_call("protected-kit", skill)

    assert isinstance(result, str)
    assert result.startswith("[Skill Kit defer not possible: protected-kit]")
    assert 'Skill(name="protected-kit", ttl=...)' in result
    assert "PROTECTED-KIT-BODY-MARKER" not in result
    assert "args:" not in result
    assert "tool_invoke" not in result
    for name in ("tool_search", "tool_manage"):
        assert f"  - {name}: tool '{name}' is a protected management tool" in result
    assert agent.thread_config_manager.get_config("thread-a") is None
    assert agent._pending_tool_reload == {}


@pytest.mark.parametrize(
    "kit", ["tool-management", "skill-management", "mcp-management"]
)
def test_defer_bundled_all_protected_kits_are_refused_up_front(tmp_path: Path, kit):
    """B1 on the real kits: the result names the ttl bind and nothing else runs."""
    skill = load_skill_directory(_bundled_skills_dir() / kit, "bundled")
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"], dynamic=True)
    with _as_current(agent):
        result = _defer_call(kit, skill)

    assert isinstance(result, str)
    assert result.startswith(f"[Skill Kit defer not possible: {kit}]")
    assert f'Skill(name="{kit}", ttl=...)' in result
    assert f"# Skill: {kit}" not in result
    assert "args:" not in result
    assert "tool_invoke(" not in result
    for name in skill.required_tools:
        assert f"  - {name}: " in result
    assert agent.thread_config_manager.get_config("thread-a") is None
    assert agent._pending_tool_reload == {}


PROTECTED_TEMPLATE_KIT_MD = """---
name: protected-template-kit
description: A protected tool plus a thread template.
metadata:
  nymeria:
    required_tools:
      - tool_search
    thread_templates:
      - name: helper-thread
        description: A helper thread.
---

# Protected Template Kit
"""

PROTECTED_NESTED_KIT_MD = """---
name: protected-nested-kit
description: A protected tool plus a nested skill.
metadata:
  nymeria:
    required_tools:
      - tool_search
    required_skills:
      - plain-skill
---

# Protected Nested Kit
"""


def test_defer_kit_with_templates_or_nested_skills_is_not_refused(
    tmp_path: Path,
):
    """Nothing runnable among the kit's own tools, but a thread template or a
    nested skill is still something the deferred load can act on, so it loads
    (the template still gets its executor; the nested listing binds nothing)."""
    template_kit = load_skill_directory(
        _write_skill(tmp_path, "protected-template-kit", PROTECTED_TEMPLATE_KIT_MD),
        scope="bundled",
    )
    nested_kit = load_skill_directory(
        _write_skill(tmp_path, "protected-nested-kit", PROTECTED_NESTED_KIT_MD),
        scope="bundled",
    )
    plain = load_skill_directory(
        _write_skill(tmp_path, "plain-skill", PLAIN_MD), scope="bundled"
    )
    assert template_kit is not None and nested_kit is not None and plain is not None

    nested_agent = _defer_agent(tmp_path / "n", default_tools=["bash_execute"],
                                dynamic=True)
    with _as_current(nested_agent):
        meta = cast(StructuredTool, create_skill_meta_tool([nested_kit, plain]))
        assert meta.func is not None
        nested = meta.func(
            "protected-nested-kit", ttl="2h", defer=True, tool_call_id="call-1",
            config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
        )
    nested_text = _defer_text(nested)
    assert "defer not possible" not in nested_text
    assert "[Required skills (deferred)]" in nested_text
    assert "  - plain-skill (skill): " in nested_text
    assert _deferred_listing(nested_text)["bind_only"] == ["tool_search"]
    assert nested_agent.thread_config_manager.get_config("thread-a") is None

    template_agent = _defer_agent(tmp_path / "t", default_tools=["bash_execute"],
                                  dynamic=True)
    with _as_current(template_agent):
        templated = _defer_call("protected-template-kit", template_kit)
    template_text = _defer_text(templated)
    assert "defer not possible" not in template_text
    assert "Thread templates (deferred)" in template_text
    assert _deferred_listing(template_text)["bind_only"] == ["tool_search"]
    assert "tool_invoke auto-bound" in template_text
    tc = template_agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert set(tc.temporary_tools) == {"tool_invoke"}


def test_defer_hook_management_offers_hook_info_and_binds_its_executor(
    tmp_path: Path,
):
    """B2: hook_info gets schema and recipe, hook_config is bind-only, and the
    executor is still auto-bound because hook_info needs it."""
    skill = load_skill_directory(_bundled_skills_dir() / "hook-management", "bundled")
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"], dynamic=True)
    with _as_current(agent):
        result = _defer_call("hook-management", skill)

    text = _defer_text(result)
    assert "# Skill: hook-management" in text
    listing = _deferred_listing(text)
    assert listing["runnable"] == ["hook_info"]
    assert listing["bind_only"] == ["hook_config"]
    assert "hook_info args:" in text
    assert "hook_config args:" not in text
    assert "tool_invoke auto-bound" in text
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert set(tc.temporary_tools) == {"tool_invoke"}


def test_defer_orchestrate_names_bound_seed_tools_and_binds_no_executor(
    tmp_path: Path,
):
    """B3: the seed tools are already bound (call directly, no recipe through
    tool_invoke, which forbids bound targets), tool_search is bind-only, and
    with nothing runnable the executor is not auto-bound."""
    skill = load_skill_directory(_bundled_skills_dir() / "orchestrate", "bundled")
    assert skill is not None
    agent = _defer_agent(
        tmp_path,
        default_tools=["bash_execute", "spawn_thread", "nym_todo", "nym_todo_list", "nym_todo_delete"],
        dynamic=True,
    )
    with _as_current(agent):
        result = _defer_call("orchestrate", skill)

    text = _defer_text(result)
    assert "# Skill: orchestrate" in text
    listing = _deferred_listing(text)
    assert listing["runnable"] == []
    assert listing["bound"] == ["spawn_thread", "nym_todo", "nym_todo_list", "nym_todo_delete"]
    assert listing["bind_only"] == ["tool_search"]
    assert "args:" not in text
    assert "auto-bound" not in text
    assert agent.thread_config_manager.get_config("thread-a") is None
    assert agent._pending_tool_reload == {}


def test_defer_protected_tool_bound_by_a_live_ttl_is_called_directly(
    tmp_path: Path,
):
    """B4: a protected tool a live kit TTL bound is callable, so it is listed
    as already bound, the deferred load is not refused, and nothing binds."""
    skill = load_skill_directory(
        _write_skill(tmp_path, "protected-kit", PROTECTED_KIT_MD), scope="bundled"
    )
    assert skill is not None
    agent = _defer_agent(tmp_path, default_tools=["bash_execute"], dynamic=True)
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    tc = ThreadConfig(thread_id="thread-a")
    tc.temporary_tools = {"tool_search": TemporaryToolEntry(expires_at=future)}
    agent.thread_config_manager.save_config(tc)
    with _as_current(agent):
        result = _defer_call("protected-kit", skill)

    text = _defer_text(result)
    assert "PROTECTED-KIT-BODY-MARKER" in text
    assert "defer not possible" not in text
    listing = _deferred_listing(text)
    assert listing["bound"] == ["tool_search"]
    assert listing["bind_only"] == ["tool_manage"]
    assert listing["runnable"] == []
    assert "args:" not in text
    after = agent.thread_config_manager.get_config("thread-a")
    assert after is not None
    assert set(after.temporary_tools) == {"tool_search"}


def test_defer_direct_mode_partition_never_mentions_tool_invoke(tmp_path: Path):
    """B5: permissive direct-call mode gets the same partition, and neither
    the bind-only copy nor the refusal ever says tool_invoke."""
    guarded = load_skill_directory(
        _write_skill(tmp_path, "guarded-kit", GUARDED_KIT_MD), scope="bundled"
    )
    protected = load_skill_directory(
        _write_skill(tmp_path, "protected-kit", PROTECTED_KIT_MD), scope="bundled"
    )
    assert guarded is not None and protected is not None
    agent = _defer_agent(
        tmp_path, default_tools=["bash_execute"], dynamic=True, allow_unbound=True
    )
    with _as_current(agent):
        mixed = _defer_call("guarded-kit", guarded)
        refused = _defer_call("protected-kit", protected)

    text = _defer_text(mixed)
    listing = _deferred_listing(text)
    assert "Call these tools DIRECTLY by name" in text
    assert listing["runnable"] == ["hello_test"]
    assert listing["bind_only"] == ["hook_config", "install_skill"]
    assert "tool_invoke" not in text
    assert isinstance(refused, str)
    assert refused.startswith("[Skill Kit defer not possible: protected-kit]")
    assert "tool_invoke" not in refused
    assert agent.thread_config_manager.get_config("thread-a") is None


def test_defer_thread_disabled_kit_tool_is_unavailable_without_a_recipe(
    tmp_path: Path,
):
    """B6, disabled arm: the gate's reason, no recipe, and the disable stands."""
    skill = load_skill_directory(
        _write_skill(tmp_path, "plain-tools-kit", PLAIN_TOOLS_KIT_MD), scope="bundled"
    )
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")  # seed defaults carry tool_invoke
    tc = ThreadConfig(thread_id="thread-a")
    tc.disabled_tools = ["memory_clear_all"]
    agent.thread_config_manager.save_config(tc)
    with _as_current(agent):
        result = _defer_call("plain-tools-kit", skill)

    text = _defer_text(result)
    listing = _deferred_listing(text)
    assert listing["runnable"] == ["hello_test"]
    assert listing["unavailable"] == ["memory_clear_all"]
    assert "'memory_clear_all' is disabled on this thread" in text
    assert "memory_clear_all args:" not in text
    after = agent.thread_config_manager.get_config("thread-a")
    assert after is not None
    assert after.disabled_tools == ["memory_clear_all"]
    assert not after.enabled_tools and not after.temporary_tools


def test_defer_disabled_protected_tool_is_unavailable_not_bind_only(
    tmp_path: Path,
):
    """A protected tool the thread disabled is unavailable, with the disable
    as its reason: a bind steer would silently un-disable it (a kit bind
    un-disables first), even though the gate's FIRST reason is "protected"."""
    skill = load_skill_directory(
        _write_skill(tmp_path, "guarded-kit", GUARDED_KIT_MD), scope="bundled"
    )
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")
    tc = ThreadConfig(thread_id="thread-a")
    tc.disabled_tools = ["hook_config"]
    agent.thread_config_manager.save_config(tc)
    with _as_current(agent):
        result = _defer_call("guarded-kit", skill)

    text = _defer_text(result)
    listing = _deferred_listing(text)
    assert listing["unavailable"] == ["hook_config"]
    assert listing["bind_only"] == ["install_skill"]
    assert listing["runnable"] == ["hello_test"]
    assert "  - hook_config: 'hook_config' is disabled on this thread" in text
    after = agent.thread_config_manager.get_config("thread-a")
    assert after is not None
    assert after.disabled_tools == ["hook_config"]


def test_defer_role_blocked_kit_tool_is_unavailable_even_in_the_defaults(
    tmp_path: Path,
):
    """B6, role arm: a developer-only tool in a non-admin's defaults reads as
    bound to thread config, but graph build strips it for the role, so it is
    unavailable with the gate's reason, never "already bound"."""
    skill = load_skill_directory(
        _write_skill(tmp_path, "plain-tools-kit", PLAIN_TOOLS_KIT_MD), scope="bundled"
    )
    assert skill is not None
    agent = _agent_with(
        tmp_path, role="user", default_tools=["tool_invoke", "hello_test"]
    )
    with _as_current(agent):
        result = _defer_call("plain-tools-kit", skill)

    text = _defer_text(result)
    listing = _deferred_listing(text)
    assert listing["unavailable"] == ["hello_test"]
    assert listing["bound"] == []
    assert listing["runnable"] == ["memory_clear_all"]
    assert "tool 'hello_test' is developer-only" in text
    assert "hello_test args:" not in text


def test_defer_kit_blocked_for_the_role_is_refused_without_a_bind_steer(
    tmp_path: Path,
):
    """A kit whose only tool the caller's role blocks: refused up front, and
    the copy does not point at a ttl bind, which the same role gate refuses."""
    skill = load_skill_directory(
        _write_skill(tmp_path, "hello-kit", KIT_MD), scope="bundled"
    )
    assert skill is not None
    agent = _agent_with(tmp_path, role="user", default_tools=["bash_execute"],
                        dynamic=True)
    with _as_current(agent):
        result = _defer_call("hello-kit", skill)

    assert isinstance(result, str)
    assert result.startswith("[Skill Kit defer not possible: hello-kit]")
    assert "tool 'hello_test' is developer-only" in result
    assert "ttl=..." not in result
    assert "Hello Kit" not in result
    assert agent.thread_config_manager.get_config("thread-a") is None


def test_defer_gate_failure_never_offers_protected_or_excluded_recipes(
    tmp_path: Path, monkeypatch
):
    """B7: a gate that raises fails closed on the static protected and
    excluded sets and open for the rest (the call itself is gated again)."""
    skill = load_skill_directory(
        _write_skill(tmp_path, "guarded-kit", GUARDED_KIT_MD), scope="bundled"
    )
    assert skill is not None

    def _boom(*args, **kwargs):
        raise RuntimeError("gate exploded")

    monkeypatch.setattr(tool_execution, "by_name_gate_refusals", _boom)
    agent = _FakeAgent(tmp_path / "data")
    with _as_current(agent):
        result = _defer_call("guarded-kit", skill)

    text = _defer_text(result)
    listing = _deferred_listing(text)
    assert listing["runnable"] == ["hello_test"]
    assert listing["bind_only"] == ["hook_config", "install_skill"]
    assert "hook_config args:" not in text
    assert "install_skill args:" not in text


# The kit-level bind steer, Skill(name, ttl=...), is honest only when that
# bind would work and do what it says (#417 review LOW-1): a kit bind is
# strict, so ONE role-blocked tool refuses the whole kit, and it un-disables
# a thread-disabled tool before binding it. Edge skipped: the allowlist arm
# (inert today, classed unavailable by policy, see the classifier).

ROLE_MIXED_KIT_MD = """---
name: role-mixed-kit
description: One protected, one developer-only, one ordinary tool.
metadata:
  nymeria:
    required_tools:
      - hook_config
      - hello_test
      - memory_clear_all
    tool_ttl: 30m
---

# Role Mixed Kit
"""

PROTECTED_PLAIN_KIT_MD = """---
name: protected-plain-kit
description: One protected tool and one ordinary tool.
metadata:
  nymeria:
    required_tools:
      - tool_search
      - memory_clear_all
    tool_ttl: 30m
---

# Protected Plain Kit
"""


def _activate(skill_name: str, skill, *, ttl: str = "2h"):
    """A non-deferred activation, the bind the deferred steer points at."""
    skill_tool = cast(StructuredTool, create_skill_meta_tool([skill]))
    assert skill_tool.func is not None
    return skill_tool.func(
        skill_name,
        ttl=ttl,
        defer=False,
        tool_call_id="call-2",
        config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
    )


def test_defer_refusal_with_a_role_blocked_tool_drops_the_kit_bind_steer(
    tmp_path: Path,
):
    """Bind-only plus role-blocked, nothing runnable: the refusal must not
    point at the kit bind, because that bind is refused for the same role
    (shown by following the old steer), and it says why instead."""
    skill = load_skill_directory(
        _write_skill(tmp_path, "guarded-kit", GUARDED_KIT_MD), scope="bundled"
    )
    assert skill is not None
    agent = _agent_with(tmp_path, role="user", default_tools=["bash_execute"],
                        dynamic=True)
    with _as_current(agent):
        result = _defer_call("guarded-kit", skill)
        bind_attempt = _activate("guarded-kit", skill)

    assert isinstance(result, str)
    assert result.startswith("[Skill Kit defer not possible: guarded-kit]")
    listing = _deferred_listing(result)
    assert listing["refused"] == ["hook_config", "install_skill", "hello_test"]
    assert "tool 'hello_test' is developer-only" in result
    assert "ttl=" not in result
    assert "blocked for your role" in result
    # The premise: the bind the old copy steered to is refused outright.
    assert isinstance(bind_attempt, str)
    assert bind_attempt.startswith("[Skill Kit activation failed: guarded-kit]")
    assert "Developer-only" in bind_attempt
    assert agent.thread_config_manager.get_config("thread-a") is None


def test_defer_block_with_a_role_blocked_tool_drops_the_kit_bind_steer(
    tmp_path: Path,
):
    """Runnable plus bind-only plus role-blocked: the deferred block keeps the
    runnable recipe but steers to no kit bind, in the header or the
    bind-only section, and says why."""
    skill = load_skill_directory(
        _write_skill(tmp_path, "role-mixed-kit", ROLE_MIXED_KIT_MD), scope="bundled"
    )
    assert skill is not None
    agent = _agent_with(tmp_path, role="user", default_tools=["bash_execute"],
                        dynamic=True)
    with _as_current(agent):
        result = _defer_call("role-mixed-kit", skill)

    text = _defer_text(result)
    listing = _deferred_listing(text)
    assert listing["runnable"] == ["memory_clear_all"]
    assert listing["bind_only"] == ["hook_config"]
    assert listing["unavailable"] == ["hello_test"]
    assert "memory_clear_all args:" in text
    assert "ttl=..." not in text
    assert "blocked for your role" in text


@pytest.mark.parametrize("executor_path", ["disabled", "bind_failed"])
def test_defer_executor_notes_drop_the_kit_bind_steer_for_a_role_blocked_kit(
    tmp_path: Path, monkeypatch, executor_path
):
    """The tool_invoke notes (disabled on the thread, auto-bind failed) offer
    the kit bind as the alternative; with a role-blocked tool in the kit that
    alternative is refused, so neither note may offer it."""
    skill = load_skill_directory(
        _write_skill(tmp_path, "plain-tools-kit", PLAIN_TOOLS_KIT_MD), scope="bundled"
    )
    assert skill is not None
    if executor_path == "disabled":
        agent = _agent_with(tmp_path, role="user")  # seed defaults: tool_invoke
        tc = ThreadConfig(thread_id="thread-a")
        tc.disabled_tools = ["tool_invoke"]
        agent.thread_config_manager.save_config(tc)
        marker = "[tool_invoke disabled on this thread]"
    else:
        agent = _agent_with(tmp_path, role="user", default_tools=["bash_execute"],
                            dynamic=True)
        monkeypatch.setattr(
            tool_search_module,
            "bind_tools_for_thread",
            lambda *a, **k: ToolBindingResult(ok=False, text="[Error]: nope"),
        )
        marker = "auto-binding it failed"
    with _as_current(agent):
        result = _defer_call("plain-tools-kit", skill)

    text = _defer_text(result)
    assert _deferred_listing(text)["unavailable"] == ["hello_test"]
    note = text[text.index(marker):]
    assert "ttl=..." not in note
    assert "blocked for your role" in note
    assert "ttl=..." not in text


def test_defer_kit_bind_steer_says_it_reenables_a_disabled_tool(tmp_path: Path):
    """Bind-only plus thread-disabled: the steer stays (the bind works) but
    says it also re-enables the disabled tool, in the refusal, the deferred
    block's one steer, and the executor note's alternative."""
    refused_kit = load_skill_directory(
        _write_skill(tmp_path, "protected-plain-kit", PROTECTED_PLAIN_KIT_MD),
        scope="bundled",
    )
    guarded = load_skill_directory(
        _write_skill(tmp_path, "guarded-kit", GUARDED_KIT_MD), scope="bundled"
    )
    assert refused_kit is not None and guarded is not None
    agent = _FakeAgent(tmp_path / "data")
    tc = ThreadConfig(thread_id="thread-a")
    tc.disabled_tools = ["hook_config", "memory_clear_all", "tool_invoke"]
    agent.thread_config_manager.save_config(tc)
    with _as_current(agent):
        refusal = _defer_call("protected-plain-kit", refused_kit)
        loaded = _defer_call("guarded-kit", guarded)

    assert isinstance(refusal, str)
    assert refusal.startswith("[Skill Kit defer not possible: protected-plain-kit]")
    assert 'Skill(name="protected-plain-kit", ttl=...)' in refusal
    assert "also re-enables memory_clear_all" in refusal

    text = _defer_text(loaded)
    listing = _deferred_listing(text)
    assert listing["unavailable"] == ["hook_config"]
    assert listing["bind_only"] == ["install_skill"]
    block, _, note = text.partition("[tool_invoke disabled on this thread]")
    assert note, "the executor note is missing"
    assert block.count("also re-enables hook_config") == 1
    assert "also re-enables hook_config" in note
    after = agent.thread_config_manager.get_config("thread-a")
    assert after is not None
    assert after.disabled_tools == ["hook_config", "memory_clear_all", "tool_invoke"]


def test_defer_refusal_for_disabled_tools_only_does_not_claim_a_bind_cannot_help(
    tmp_path: Path,
):
    """Every kit tool thread-disabled: no bind steer (a bind would quietly
    reverse the user's disable), and no false claim that a bind could not
    make them runnable (it would, by un-disabling them)."""
    skill = load_skill_directory(
        _write_skill(tmp_path, "plain-tools-kit", PLAIN_TOOLS_KIT_MD), scope="bundled"
    )
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")
    tc = ThreadConfig(thread_id="thread-a")
    tc.disabled_tools = ["hello_test", "memory_clear_all"]
    agent.thread_config_manager.save_config(tc)
    with _as_current(agent):
        result = _defer_call("plain-tools-kit", skill)

    assert isinstance(result, str)
    assert result.startswith("[Skill Kit defer not possible: plain-tools-kit]")
    assert _deferred_listing(result)["refused"] == ["hello_test", "memory_clear_all"]
    assert "ttl=" not in result
    assert "would not make them runnable" not in result
    assert "tell the user what blocks" in result.lower()


def test_defer_block_steers_to_the_kit_bind_once(tmp_path: Path):
    """One steer per block (#417 review NIT-4): the header carries the kit
    bind; the bind-only section no longer repeats it."""
    skill = load_skill_directory(
        _write_skill(tmp_path, "guarded-kit", GUARDED_KIT_MD), scope="bundled"
    )
    assert skill is not None
    agent = _FakeAgent(tmp_path / "data")  # seed defaults carry tool_invoke
    with _as_current(agent):
        result = _defer_call("guarded-kit", skill)

    text = _defer_text(result)
    listing = _deferred_listing(text)
    assert listing["runnable"] == ["hello_test"]
    assert listing["bind_only"] == ["hook_config", "install_skill"]
    assert text.count('Skill(name="guarded-kit", ttl=...)') == 1
    header = next(
        line for line in text.splitlines() if line.startswith("[Skill Kit deferred]")
    )
    assert 'Skill(name="guarded-kit", ttl=...)' in header
    assert "bind-only tool" in header


# The bind the steer points at resolves the outer kit's tools PLUS its nested
# kits' (one level, `expanded_required_tools`), so its honesty checks must
# cover that union, not only the outer kit's own list (#417 closer, PA-N1).

NESTING_KIT_MD = """---
name: nesting-kit
description: A protected and an ordinary tool, plus a nested kit.
metadata:
  nymeria:
    required_tools:
      - hook_config
      - memory_clear_all
    required_skills:
      - inner-kit
    tool_ttl: 30m
---

# Nesting Kit
"""

INNER_KIT_MD = """---
name: inner-kit
description: The nested kit.
metadata:
  nymeria:
    required_tools:
      - hello_test
    tool_ttl: 30m
---

# Inner Kit
"""


def _nesting_meta_tool(tmp_path: Path):
    """The Skill meta-tool over nesting-kit and its nested inner-kit."""
    outer = load_skill_directory(
        _write_skill(tmp_path, "nesting-kit", NESTING_KIT_MD), scope="bundled"
    )
    inner = load_skill_directory(
        _write_skill(tmp_path, "inner-kit", INNER_KIT_MD), scope="bundled"
    )
    assert outer is not None and inner is not None
    meta = cast(StructuredTool, create_skill_meta_tool([outer, inner]))
    assert meta.func is not None
    return meta.func


def _nesting_call(meta_func, *, defer: bool):
    return meta_func(
        "nesting-kit", ttl="2h", defer=defer, tool_call_id="call-1",
        config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
    )


def test_defer_role_blocked_tool_in_a_nested_kit_drops_the_kit_bind_steer(
    tmp_path: Path,
):
    """The outer kit's own tools are all usable, but its nested kit carries a
    developer-only tool: the strict union bind is refused for a non-admin
    (shown by following the old steer), so neither the deferred block nor the
    tool_invoke note may steer to it, and the blocked nested tool is named."""
    agent = _agent_with(tmp_path, role="user")  # seed defaults: tool_invoke
    tc = ThreadConfig(thread_id="thread-a")
    tc.disabled_tools = ["tool_invoke"]
    agent.thread_config_manager.save_config(tc)
    meta_func = _nesting_meta_tool(tmp_path)
    with _as_current(agent):
        result = _nesting_call(meta_func, defer=True)
        bind_attempt = _nesting_call(meta_func, defer=False)

    text = _defer_text(result)
    listing = _deferred_listing(text)
    assert listing["runnable"] == ["memory_clear_all"]
    assert listing["bind_only"] == ["hook_config"]
    assert listing["unavailable"] == []
    assert "ttl=..." not in text.replace("Skill(name=..., ttl=...)", "")
    header = next(
        line for line in text.splitlines() if line.startswith("[Skill Kit deferred]")
    )
    assert "blocked for your role" in header
    assert "hello_test" in header and "inner-kit" in header
    note = text[text.index("[tool_invoke disabled on this thread]"):]
    assert "blocked for your role" in note
    nested_entry = next(
        line for line in text.splitlines() if line.startswith("  - inner-kit (kit)")
    )
    assert "hello_test" in nested_entry and "your role" in nested_entry
    # The premise: the union bind the old copy steered to is refused outright.
    assert isinstance(bind_attempt, str)
    assert bind_attempt.startswith("[Skill Kit activation failed: nesting-kit]")
    assert "Developer-only" in bind_attempt
    after = agent.thread_config_manager.get_config("thread-a")
    assert after is not None and after.disabled_tools == ["tool_invoke"]


def test_defer_kit_bind_steer_names_a_disabled_tool_in_a_nested_kit(
    tmp_path: Path,
):
    """A thread-disabled tool inside a nested kit: the union bind works but
    un-disables it, so the kit steer stays and says so."""
    agent = _FakeAgent(tmp_path / "data")  # admin; seed defaults: tool_invoke
    tc = ThreadConfig(thread_id="thread-a")
    tc.disabled_tools = ["hello_test"]
    agent.thread_config_manager.save_config(tc)
    meta_func = _nesting_meta_tool(tmp_path)
    with _as_current(agent):
        result = _nesting_call(meta_func, defer=True)

    text = _defer_text(result)
    assert _deferred_listing(text)["runnable"] == ["memory_clear_all"]
    header = next(
        line for line in text.splitlines() if line.startswith("[Skill Kit deferred]")
    )
    assert 'Skill(name="nesting-kit", ttl=...)' in header
    assert "also re-enables hello_test" in header


def _bundled_kit_names() -> list[str]:
    import nymeria

    root = Path(nymeria.__file__).resolve().parent / "skills_bundled"
    names = []
    for child in sorted(root.iterdir()):
        skill = load_skill_directory(child, "bundled") if child.is_dir() else None
        if skill is not None and skill.required_tools:
            names.append(child.name)
    return names


@pytest.mark.parametrize("role", ["admin", "user"])
@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("kit", _bundled_kit_names())
def test_no_bundled_kit_defers_a_recipe_the_gate_refuses(
    tmp_path: Path, kit, direct, role
):
    """B8, the invariant: no bundled kit's deferred result tells the model to
    run (via tool_invoke or directly) a name the by-name gate refuses, and
    every kit tool is still named (nothing silently dropped)."""
    skill = load_skill_directory(_bundled_skills_dir() / kit, "bundled")
    assert skill is not None
    agent = _agent_with(tmp_path, role=role, dynamic=True, allow_unbound=direct)
    with _as_current(agent):
        result = _defer_call(kit, skill)
        refused = {
            name
            for name in skill.required_tools
            if by_name_gate_reason(agent, name, "user-a", "thread-a", role)
        }

    text = _defer_text(result)
    listing = _deferred_listing(text)
    offered = set(listing["runnable"])
    assert not (offered & refused), sorted(offered & refused)
    for name in refused:
        assert f"{name} args:" not in text
    # A partition, not a filter: every kit tool lands in exactly one place
    # (checked on the parsed listing, since kit bodies name their own tools).
    placed = [name for names in listing.values() for name in names]
    assert sorted(placed) == sorted(skill.required_tools)
    if direct:
        # Only the deferred block is ours; a kit body may mention tool_invoke.
        marker = text.find("[Skill Kit deferred]")
        assert "tool_invoke(" not in (text[marker:] if marker >= 0 else text)


def test_skill_meta_tool_not_found_copy_points_to_install(tmp_path: Path):
    skill_dir = _write_skill(tmp_path, "plain-skill", PLAIN_MD)
    skill = load_skill_directory(skill_dir, scope="bundled")
    assert skill is not None
    skill_tool = create_skill_meta_tool([skill])

    result = skill_tool.func(
        "no-such-skill",
        ttl="2h",
        tool_call_id="call-1",
        config={"configurable": {"thread_id": "thread-a", "user_id": "user-a"}},
    )

    assert isinstance(result, str)
    assert "No installed skill named" in result
    # The route named must be one the model can take: skill_manage is bound by
    # the skill-management kit, while install_skill cannot be run by name.
    assert "skill-management" in result
    assert 'skill_manage(action="install"' in result
    assert "install_skill" not in result


def test_memory_hash_evicts_expired_temporary_tools(tmp_path: Path):
    agent = object.__new__(NymeriaAgent)
    agent.thread_config_manager = ThreadConfigManager(tmp_path)
    # A real profile: the hash also folds the #164 new-tool hint, which reads
    # the profile's status rule.
    from nymeria.core.user_profile import UserProfile

    agent.profile_manager = SimpleNamespace(
        get_profile=lambda user_id: UserProfile(user_id=user_id)
    )
    agent.todo_manager = SimpleNamespace(
        get_todos=lambda user_id: SimpleNamespace(
            get_active_todos_for_thread=lambda thread_id: [],
            get_active_todos=lambda: [],
        )
    )
    agent.skill_manager = None
    # The hash folds the owner's role (#327), so the stub needs the repo the
    # role gate reads. An unknown account resolves to "user", which is all
    # this test needs.
    agent.accounts_repo = SimpleNamespace(get_user_by_id=lambda user_id: None)
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id="thread-a",
            temporary_tools={
                "hello_test": TemporaryToolEntry(
                    expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
                )
            },
        )
    )

    agent._get_memory_hash("user-a", "thread-a")

    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert tc.temporary_tools == {}


def _bundled_skills_dir() -> Path:
    import nymeria

    return Path(nymeria.__file__).resolve().parent / "skills_bundled"


def test_bundled_capability_kits_expose_exact_required_tools():
    """The shipped capability kits must declare the exact tools they bind.

    Binding is strict, so a typo'd or missing name would fail kit activation at
    runtime. This pins the contract the capability-kit split established.
    """
    expected = {
        "tool-management": [
            "tool_search", "tool_manage", "tool_create", "api_discover", "http_request",
        ],
        "skill-management": ["skill_manage", "skill_write", "skill_edit"],
        "mcp-management": ["manage_mcp"],
        "credential-management": [
            "auth_inspect", "auth_cleanup", "auth_bindings", "auth_test", "auth_write",
            "request_credential",
            "chrome_request_login", "chrome_await_login", "chrome_cancel_login",
        ],
        "workflow-authoring": ["tool_create", "workflow_info"],
        "cli-customization": ["cli_statusbar_get", "cli_statusbar_set"],
    }
    bundled = _bundled_skills_dir()
    for name, tools in expected.items():
        skill = load_skill_directory(bundled / name, "bundled")
        assert skill is not None, f"missing bundled kit {name}"
        assert skill.is_skill_kit is True
        assert skill.required_tools == tools
        assert skill.tool_ttl == "2h"


def test_the_default_guidance_skill_binds_nothing():
    """A guidance skill is listed on every thread and must cost a load, not a
    bind: no tools, no nested kits, no thread templates."""
    from nymeria.core.user_profile import DEFAULT_GLOBAL_GUIDANCE_SKILLS

    assert DEFAULT_GLOBAL_GUIDANCE_SKILLS == ["nymeria-resources"]
    for name in DEFAULT_GLOBAL_GUIDANCE_SKILLS:
        skill = load_skill_directory(_bundled_skills_dir() / name, "bundled")
        assert skill is not None, f"default guidance skill {name} is not bundled"
        assert skill.required_tools == []
        assert skill.is_skill_kit is False


# ---------------------------------------------------------------------------
# Slice 27 F3: direct unit tests for the extracted skill_meta_tool helpers.
# The eight end-to-end test_skill_meta_tool_* tests above lock the integrated
# behavior; these pin the new module-level seams in isolation.
# ---------------------------------------------------------------------------

ADVISORY_MD = """---
name: advisory-skill
description: Skill with portable allowed-tools metadata.
allowed-tools:
  - bash_execute
  - memory_clear_all(args)
---

# Advisory Skill

Uses some tools.
"""


def _load(tmp_path: Path, name: str, md: str):
    skill = load_skill_directory(_write_skill(tmp_path, name, md), scope="bundled")
    assert skill is not None
    return skill


# ----- _resolve_effective_ttl -----

def test_resolve_effective_ttl_kit_without_a_value_refuses(tmp_path: Path):
    """No default: the kit's tool_ttl is a suggestion quoted in the refusal."""
    kit = _load(tmp_path, "hello-kit", KIT_MD)
    assert kit.tool_ttl == "30m"
    for missing in (None, "", "   "):
        effective, notice = _resolve_effective_ttl(kit, missing)
        assert effective is None
        assert notice.startswith("[Skill activation refused: hello-kit]")
        assert 'the kit suggests "30m"' in notice


def test_resolve_effective_ttl_valid_value_wins(tmp_path: Path):
    kit = _load(tmp_path, "hello-kit", KIT_MD)
    effective, notice = _resolve_effective_ttl(kit, "4w")
    assert effective == "4w"
    assert notice == ""


def test_resolve_effective_ttl_no_tools_reports_ignored(tmp_path: Path):
    plain = _load(tmp_path, "plain-skill", PLAIN_MD)
    effective, notice = _resolve_effective_ttl(plain, "2h")
    # No required_tools -> nothing to refuse, the model is told the value
    # was ignored (even an invalid one: there is nothing it could govern).
    assert effective == plain.tool_ttl
    assert notice == "[note] ttl ignored: this skill binds no tools."
    assert _resolve_effective_ttl(plain, "banana")[0] == plain.tool_ttl


def test_resolve_effective_ttl_invalid_value_refuses(tmp_path: Path):
    kit = _load(tmp_path, "hello-kit", KIT_MD)
    effective, notice = _resolve_effective_ttl(kit, "banana")
    assert effective is None
    assert "Invalid tool TTL 'banana'" in notice
    assert "Nothing was loaded or bound" in notice


# ----- _allowed_tools_advisory -----

def test_allowed_tools_advisory_empty_without_thread_snapshot(tmp_path: Path):
    skill = _load(tmp_path, "advisory-skill", ADVISORY_MD)
    assert _allowed_tools_advisory(skill, set()) == ""


def test_allowed_tools_advisory_empty_without_allowed_tools(tmp_path: Path):
    plain = _load(tmp_path, "plain-skill", PLAIN_MD)
    assert plain.allowed_tools == []
    assert _allowed_tools_advisory(plain, {"bash_execute"}) == ""


def test_allowed_tools_advisory_empty_when_nothing_missing(tmp_path: Path, monkeypatch):
    skill = _load(tmp_path, "advisory-skill", ADVISORY_MD)
    # Declared tools are NOT known Nymeria tools -> no advisory (portable names
    # like Read/Write must not warn).
    monkeypatch.setattr(
        "nymeria.skills.meta_tool._known_nymeria_tool_names", lambda: set()
    )
    assert _allowed_tools_advisory(skill, {"bash_execute"}) == ""


def test_allowed_tools_advisory_warns_on_known_missing_tool(tmp_path: Path, monkeypatch):
    skill = _load(tmp_path, "advisory-skill", ADVISORY_MD)
    monkeypatch.setattr(
        "nymeria.skills.meta_tool._known_nymeria_tool_names",
        lambda: {"bash_execute", "memory_clear_all"},
    )
    # bash_execute is on the thread; memory_clear_all is a known Nymeria tool
    # declared by the skill but absent from the thread -> it must be flagged.
    notice = _allowed_tools_advisory(skill, {"bash_execute"})
    assert "NOT enabled on the current thread" in notice
    assert "memory_clear_all" in notice
    assert "bash_execute" not in notice
    assert notice.startswith("\n\n---\n")


# ----- _resolve_active_skill -----

def test_resolve_active_skill_snapshot_hit_without_manager(tmp_path: Path):
    skill = _load(tmp_path, "plain-skill", PLAIN_MD)
    resolved = _resolve_active_skill(
        "plain-skill", ["plain-skill"], {"plain-skill": skill}, None, None
    )
    assert resolved is skill


def test_resolve_active_skill_prefers_manager_over_snapshot(tmp_path: Path):
    snapshot_skill = _load(tmp_path, "plain-skill", PLAIN_MD)
    live_skill = _load(tmp_path, "plain-skill-live", PLAIN_MD)
    manager = cast(SkillManager, SimpleNamespace(get=lambda name, user_id=None: live_skill))
    resolved = _resolve_active_skill(
        "plain-skill", ["plain-skill"], {"plain-skill": snapshot_skill}, manager, "u"
    )
    assert resolved is live_skill


def test_resolve_active_skill_falls_back_to_snapshot_when_manager_misses(tmp_path: Path):
    snapshot_skill = _load(tmp_path, "plain-skill", PLAIN_MD)
    manager = cast(SkillManager, SimpleNamespace(get=lambda name, user_id=None: None))
    resolved = _resolve_active_skill(
        "plain-skill", ["plain-skill"], {"plain-skill": snapshot_skill}, manager, "u"
    )
    assert resolved is snapshot_skill


def test_resolve_active_skill_dynamic_post_reload(tmp_path: Path):
    # Name absent from the graph-build snapshot but present in the manager
    # (created/enabled since the graph was built).
    live_skill = _load(tmp_path, "fresh-skill", PLAIN_MD)
    manager = cast(SkillManager, SimpleNamespace(get=lambda name, user_id=None: live_skill))
    resolved = _resolve_active_skill("fresh-skill", [], {}, manager, "u")
    assert resolved is live_skill


def test_resolve_active_skill_unknown_returns_none(tmp_path: Path):
    assert _resolve_active_skill("nope", [], {}, None, None) is None


# ----- _skill_kit_reload_notice -----

def test_skill_kit_reload_notice_emits_command_when_legacy_reload(monkeypatch):
    binding = cast(ToolBindingResult, SimpleNamespace(reload_tools=["hello_test"]))
    monkeypatch.setattr(
        "nymeria.skills.meta_tool.should_emit_reload_command",
        lambda reload_tools, *, thread_id: True,
    )
    notice, emit_command = _skill_kit_reload_notice(
        binding, {"configurable": {"thread_id": "thread-a"}}
    )
    assert emit_command is True
    assert "[Skill Kit reload queued - STOP NOW]" in notice


def test_skill_kit_reload_notice_dynamic_when_no_legacy_reload(monkeypatch):
    binding = cast(ToolBindingResult, SimpleNamespace(reload_tools=["hello_test"]))
    monkeypatch.setattr(
        "nymeria.skills.meta_tool.should_emit_reload_command",
        lambda reload_tools, *, thread_id: False,
    )
    notice, emit_command = _skill_kit_reload_notice(
        binding, {"configurable": {"thread_id": "thread-a"}}
    )
    assert emit_command is False
    assert "callable on the next model step" in notice
    # #415: the kit notice no longer repeats the bind's batch-wide claim that
    # earlier turns never had the tools; the per-tool history lives in the
    # binding block it points at.
    assert "NOT bound before" not in notice and "did not have access" not in notice
    assert "re-bound after a TTL lapse" in notice
    assert "binding-result block above" in notice


# ----- _bind_skill_kit_tools -----

def test_bind_skill_kit_tools_no_required_tools_skips_bind(tmp_path: Path, monkeypatch):
    plain = _load(tmp_path, "plain-skill", PLAIN_MD)

    def _boom(*args, **kwargs):
        raise AssertionError("bind_tools_for_thread must not be called")

    monkeypatch.setattr(tool_search_module, "bind_tools_for_thread", _boom)
    outcome = _bind_skill_kit_tools(
        plain, "30m", {"configurable": {"thread_id": "thread-a", "user_id": "u"}}
    )
    assert outcome == _SkillKitOutcome(None, None, "", False, False)


def test_bind_skill_kit_tools_failure_carries_verbatim_text(tmp_path: Path, monkeypatch):
    kit = _load(tmp_path, "hello-kit", KIT_MD)
    fake_binding = SimpleNamespace(
        ok=False, text="boom: missing dep", reload_tools=[], cap_hit=False
    )
    monkeypatch.setattr(
        tool_search_module, "bind_tools_for_thread", lambda *a, **k: fake_binding
    )
    outcome = _bind_skill_kit_tools(
        kit, "30m", {"configurable": {"thread_id": "thread-a", "user_id": "u"}}
    )
    assert outcome.failure_text == (
        "[Skill Kit activation failed: hello-kit]\n"
        "boom: missing dep\n\n"
        "No required tools were bound. Do not follow this skill's "
        "instructions until the dependency problem is fixed."
    )
    assert outcome.result_suffix == ""
    assert outcome.reload_queued is False
    assert outcome.cap_hit is False


def test_bind_skill_kit_tools_success_builds_result_suffix(tmp_path: Path, monkeypatch):
    kit = _load(tmp_path, "hello-kit", KIT_MD)
    fake_binding = SimpleNamespace(
        ok=True, text="Newly loaded: hello_test", reload_tools=["hello_test"], cap_hit=False
    )
    monkeypatch.setattr(
        tool_search_module, "bind_tools_for_thread", lambda *a, **k: fake_binding
    )
    outcome = _bind_skill_kit_tools(
        kit, "30m", {"configurable": {"thread_id": "thread-a", "user_id": "u"}}
    )
    assert outcome.failure_text is None
    assert outcome.result_suffix == (
        "\n\n---\nSkill Kit binding result for hello-kit:\nNewly loaded: hello_test"
    )
    assert outcome.reload_queued is True
    assert outcome.cap_hit is False
