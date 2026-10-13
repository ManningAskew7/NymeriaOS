"""spawn_thread's model roles (main / background, plus legacy spellings).

A role expands into a concrete provider + model (+ the background base URL
override) on the child's config, so the runtime sees literal ids. An unset
background refuses before anything is created or counted.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.runnables import RunnableConfig

from nymeria.core.thread_config import ThreadConfigManager
from nymeria.core.thread_metadata import ThreadMetadataManager
from nymeria.tools.spawn_thread import spawn_thread

spawn_thread_module = importlib.import_module("nymeria.tools.spawn_thread")


class _StubAccountsRepo:
    def get_user_by_id(self, user_id: str):
        return SimpleNamespace(role="user")

    def claim_thread(self, thread_id: str, user_id: str) -> None:
        pass


class _StubAgent:
    def __init__(self, data_dir: Path, **settings: Any) -> None:
        self.thread_config_manager = ThreadConfigManager(data_dir)
        self.thread_metadata_manager = ThreadMetadataManager(data_dir)
        self.accounts_repo = _StubAccountsRepo()
        self.tool_registry = None
        base = dict(
            llm_provider="anthropic",
            llm_model="claude-main",
            llm_background_model=None,
            llm_background_base_url=None,
        )
        base.update(settings)
        self.settings = SimpleNamespace(**base)

    def invalidate_thread_config_cache(self, thread_id: str) -> None:
        pass

    def sync_agent_tools(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _clear_rate_state():
    with spawn_thread_module._spawn_rate_lock:
        spawn_thread_module._spawn_counts.clear()
    yield
    with spawn_thread_module._spawn_rate_lock:
        spawn_thread_module._spawn_counts.clear()


def _spawn(agent: _StubAgent, **args: Any) -> str:
    config: RunnableConfig = {"configurable": {"user_id": "u1", "thread_id": "parent-1"}}
    with patch("nymeria.core.agent.get_current_agent", return_value=agent), patch(
        "nymeria.core.event_bus.publish_sync_event", lambda *a, **kw: None
    ):
        return spawn_thread.invoke({"title": "child", **args}, config=config)


def _child_llm(agent: _StubAgent, result: str):
    match = re.search(r"thread_id=(spawned-[A-Za-z0-9-]+)", result)
    assert match, result
    config = agent.thread_config_manager.get_config(match.group(1))
    assert config is not None and config.llm_config is not None
    return config.llm_config


def test_background_role_writes_the_background_route(tmp_path):
    agent = _StubAgent(tmp_path, llm_background_model="claude-haiku-4-5-20251001")
    for spelling in ("background", "fast"):
        llm = _child_llm(agent, _spawn(agent, llm_model=spelling))
        assert (llm.provider, llm.model) == ("anthropic", "claude-haiku-4-5-20251001")
        assert llm.base_url is None


def test_background_role_carries_the_base_url_override(tmp_path):
    agent = _StubAgent(
        tmp_path,
        llm_background_model="openai:qwen2.5-7b",
        llm_background_base_url="http://localhost:1234/v1",
    )
    llm = _child_llm(agent, _spawn(agent, llm_model="background"))
    assert (llm.provider, llm.model) == ("openai", "qwen2.5-7b")
    assert llm.base_url == "http://localhost:1234/v1"


def test_unset_background_refuses_before_creating_or_counting(tmp_path):
    agent = _StubAgent(tmp_path)
    result = _spawn(agent, llm_model="background", prompt="do a thing")

    assert result.startswith("[Error]: llm_model='background' needs a background model")
    assert 'llm_model="main"' in result
    assert "/background set" in result
    # Nothing was created, and the refusal spent no rate-limit slot.
    assert agent.thread_config_manager.list_configured_threads() == []
    assert spawn_thread_module._spawn_counts.get("parent-1") in (None, [])


def test_main_role_is_the_global_pair_and_wins_over_an_explicit_provider(tmp_path):
    agent = _StubAgent(tmp_path)
    for spelling in ("main", "default", "smart"):
        llm = _child_llm(agent, _spawn(agent, llm_model=spelling, llm_provider="openai"))
        assert (llm.provider, llm.model) == ("anthropic", "claude-main")


def test_a_literal_model_is_left_alone(tmp_path):
    agent = _StubAgent(tmp_path)
    llm = _child_llm(agent, _spawn(agent, llm_model="gpt-x", llm_provider="openai"))
    assert (llm.provider, llm.model) == ("openai", "gpt-x")
