"""Tests for thread configuration and callable-team routes."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nymeria.core.accounts import AccountsRepo
from nymeria.core.thread_config import ThreadConfig, ThreadConfigManager, ThreadLLMConfig
from nymeria.core.thread_metadata import ThreadMetadataManager
from nymeria.tools import SEED_TOOLS


class FakeAgent:
    def __init__(self, data_dir: Path):
        self.accounts_repo = AccountsRepo(data_dir / "accounts.db")
        self.thread_config_manager = ThreadConfigManager(data_dir)
        self.thread_metadata_manager = ThreadMetadataManager(data_dir)
        self.invalidated: list[str] = []
        self.synced_tools = 0

    def invalidate_thread_config_cache(self, thread_id: str):
        self.invalidated.append(thread_id)

    def sync_agent_tools(self):
        self.synced_tools += 1


def _client(tmp_path: Path, api_client_builder) -> tuple[TestClient, FakeAgent, str]:
    settings = api_client_builder.settings(tmp_path)
    agent = FakeAgent(tmp_path)
    client, token = api_client_builder.authenticated_client(
        agent,
        settings,
        user_id="owner",
        email="owner@example.com",
        display_name="Owner",
    )
    agent.synced_tools = 0
    return client, agent, token


def test_thread_notepad_round_trip(tmp_path: Path, api_client_builder, monkeypatch):
    from nymeria.tools import thread_notes

    # Redirect the notepad store to a temp dir (thread_notes resolves its dir via
    # the global get_settings(), not the injected test settings).
    monkeypatch.setattr(thread_notes, "_notes_dir", tmp_path / "thread_notes")

    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "thread-notepad"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    # Empty to start.
    empty = client.get(f"/threads/{thread_id}/notepad", headers=headers)
    assert empty.status_code == 200
    assert empty.json()["content"] == ""
    assert empty.json()["char_count"] == 0
    assert empty.json()["char_limit"] > 0

    # Write content.
    note = "Remember: ship on Friday."
    put = client.put(
        f"/threads/{thread_id}/notepad",
        headers=headers,
        json={"content": note},
    )
    assert put.status_code == 200
    assert put.json()["content"] == note
    assert put.json()["char_count"] == len(note)

    # Read it back.
    got = client.get(f"/threads/{thread_id}/notepad", headers=headers)
    assert got.json()["content"] == note

    # Blank content clears the notepad.
    cleared = client.put(
        f"/threads/{thread_id}/notepad",
        headers=headers,
        json={"content": ""},
    )
    assert cleared.status_code == 200
    assert cleared.json()["content"] == ""
    assert client.get(f"/threads/{thread_id}/notepad", headers=headers).json()["content"] == ""


def test_thread_notepad_rejects_over_limit(tmp_path: Path, api_client_builder, monkeypatch):
    from nymeria.tools import thread_notes
    from nymeria.core import memory_limits

    monkeypatch.setattr(thread_notes, "_notes_dir", tmp_path / "thread_notes")
    # Force a tiny effective limit so the write is rejected.
    monkeypatch.setattr(
        memory_limits, "get_effective_thread_memory_char_limit", lambda *a, **k: 10
    )
    monkeypatch.setattr(
        thread_notes, "get_effective_thread_memory_char_limit", lambda *a, **k: 10
    )

    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "thread-notepad-limit"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    resp = client.put(
        f"/threads/{thread_id}/notepad",
        headers=headers,
        json={"content": "x" * 200},
    )
    assert resp.status_code == 400
    assert "limit" in resp.json()["detail"].lower()


def test_thread_config_update_syncs_callable_metadata_and_partial_llm(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "thread-config"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    response = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={
            "instructions": "Use the ops checklist.",
            "llm_config": {
                "provider": "openai",
                "model": "gpt-5.5",
                "temperature": 0.0,
                "max_tokens": 1,
            },
            "callable": True,
            "callable_name": "OpsHelper",
            "callable_description": "Help with ops.",
            "callable_max_iterations": 7,
            "enabled_skills": ["skill-a"],
            "disabled_skills": ["skill-b"],
            "inject_todos_in_prompt": True,
            "memory_char_limit": 6000,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["thread_id"] == thread_id
    assert body["instructions"] == "Use the ops checklist."
    assert body["llm_config"]["provider"] == "openai"
    assert body["llm_config"]["model"] == "gpt-5.5"
    assert body["llm_config"]["temperature"] == 0.0
    assert body["llm_config"]["max_tokens"] == 1
    assert body["callable"] is True
    assert body["callable_name"] == "OpsHelper"
    assert body["callable_description"] == "Help with ops."
    assert body["callable_max_iterations"] == 7
    assert body["enabled_skills"] == ["skill-a"]
    assert body["disabled_skills"] == ["skill-b"]
    assert body["inject_todos_in_prompt"] is True
    assert body["memory_char_limit"] == 6000
    assert body["has_customizations"] is True

    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None
    assert saved.llm_config is not None
    assert saved.llm_config.provider == "openai"
    assert saved.llm_config.model == "gpt-5.5"
    assert saved.memory_char_limit == 6000
    meta = agent.thread_metadata_manager.get_thread("owner", thread_id)
    assert meta is not None
    assert meta.title == "OpsHelper"
    assert agent.invalidated == [thread_id]
    assert agent.synced_tools == 1

    clear_model = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"llm_config": {"model": None}},
    )

    assert clear_model.status_code == 200
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None
    assert saved.llm_config is not None
    assert saved.llm_config.provider == "openai"
    assert saved.llm_config.model is None

    clear_memory_limit = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"clear_memory_char_limit": True},
    )

    assert clear_memory_limit.status_code == 200
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None
    assert saved.memory_char_limit is None


def test_thread_config_dreaming_partial_merge_and_clear(
    tmp_path: Path,
    api_client_builder,
):
    # Locks the dreaming call site of the shared `_merge_optional_submodel`
    # helper: build-from-None drops explicit None, merge-onto-existing applies
    # explicit None while preserving untouched fields, and clear nulls the whole
    # submodel.
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "thread-dreaming"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    # Build from None: set fields take effect; unmentioned fields keep model
    # defaults (min_idle_minutes -> None, enabled -> request value).
    created = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={
            "dreaming": {
                "enabled": True,
                "min_interval_hours": 12,
                "model": "dream-model",
            }
        },
    )
    assert created.status_code == 200
    assert created.json()["dreaming"]["model"] == "dream-model"
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None
    assert saved.dreaming is not None
    assert saved.dreaming.enabled is True
    assert saved.dreaming.min_interval_hours == 12
    assert saved.dreaming.model == "dream-model"
    assert saved.dreaming.min_idle_minutes is None
    # A dreaming-only update touches no callable/tool fields, so no tool sync.
    assert agent.synced_tools == 0

    # Merge onto existing: an explicit None nulls just that field; the other
    # fields set above survive (proves the setattr-loop branch, not a rebuild).
    merged = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"dreaming": {"model": None}},
    )
    assert merged.status_code == 200
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None
    assert saved.dreaming is not None
    assert saved.dreaming.model is None
    assert saved.dreaming.enabled is True
    assert saved.dreaming.min_interval_hours == 12

    # clear_dreaming wins over a same-request dreaming payload and nulls it all.
    cleared = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"clear_dreaming": True, "dreaming": {"enabled": True}},
    )
    assert cleared.status_code == 200
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None
    assert saved.dreaming is None

    # Build-from-None must DROP an explicit null, not force-set it. A fresh
    # thread hits the construct branch; DreamingConfig.enabled is a plain bool,
    # so force-setting enabled=None would raise (422). Dropping it yields the
    # model default (False), proving the construct-branch None filter.
    fresh_id = "thread-dreaming-fresh"
    agent.accounts_repo.claim_thread(fresh_id, "owner")
    built = client.patch(
        f"/threads/{fresh_id}/config",
        headers=headers,
        json={"dreaming": {"enabled": None, "min_interval_hours": 6}},
    )
    assert built.status_code == 200
    saved = agent.thread_config_manager.get_config(fresh_id)
    assert saved is not None
    assert saved.dreaming is not None
    assert saved.dreaming.enabled is False
    assert saved.dreaming.min_interval_hours == 6


def test_thread_config_reasoning_effort_validation_and_legacy_coercion(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "thread-effort"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    accepted = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"llm_config": {"reasoning_effort": "xhigh"}},
    )
    assert accepted.status_code == 200
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None
    assert saved.llm_config is not None
    assert saved.llm_config.reasoning_effort == "xhigh"

    rejected = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"llm_config": {"reasoning_effort": "ultra"}},
    )
    assert rejected.status_code == 422

    # Legacy garbage persisted on disk must not break the config load: it is
    # coerced to None (inherit) by the before-mode validator.
    config_path = tmp_path / "thread_configs" / f"{thread_id}.json"
    assert config_path.exists(), "expected a persisted thread config file"
    raw = config_path.read_text(encoding="utf-8")
    config_path.write_text(raw.replace('"xhigh"', '"turbo"'), encoding="utf-8")

    reloaded = agent.thread_config_manager.get_config(thread_id)
    assert reloaded is not None
    assert reloaded.llm_config is not None
    assert reloaded.llm_config.reasoning_effort is None


def test_thread_config_rejects_invalid_core_and_duplicate_callable_names(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    agent.accounts_repo.claim_thread("existing", "owner")
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="existing", callable=True, callable_name="Helper")
    )
    agent.accounts_repo.claim_thread("target", "owner")

    missing_name = client.patch(
        "/threads/target/config",
        headers=headers,
        json={"callable": True},
    )
    invalid_name = client.patch(
        "/threads/target/config",
        headers=headers,
        json={"callable_name": "bad name"},
    )
    core_name = client.patch(
        "/threads/target/config",
        headers=headers,
        json={"callable_name": SEED_TOOLS[0].name},
    )
    duplicate = client.patch(
        "/threads/target/config",
        headers=headers,
        json={"callable_name": "Helper"},
    )

    assert missing_name.status_code == 400
    assert "callable_name is required" in missing_name.json()["detail"]
    assert invalid_name.status_code == 400
    assert "Invalid callable name" in invalid_name.json()["detail"]
    assert core_name.status_code == 400
    assert "conflicts with a core tool name" in core_name.json()["detail"]
    assert duplicate.status_code == 409
    assert "already used by thread existing" in duplicate.json()["detail"]


def test_thread_config_delete_removes_callable_config_and_syncs_tools(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "callable-thread"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id=thread_id,
            callable=True,
            callable_name="Helper",
            llm_config=ThreadLLMConfig(provider="openai"),
        )
    )

    response = client.delete(
        f"/threads/{thread_id}/config",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "thread_id": thread_id, "fallback_hold_ended": False}
    assert agent.thread_config_manager.get_config(thread_id) is None
    assert agent.invalidated == [thread_id]
    assert agent.synced_tools == 1


def test_unconfigured_thread_config_matches_saved_config_shape(
    tmp_path: Path,
    api_client_builder,
):
    """An unconfigured thread must return the same payload shape as a saved one.

    The default payload was a hand-maintained dict that had drifted from the
    ThreadConfig model, dropping temporary_tools/enabled_skills/disabled_skills/
    inject_profile_in_prompt; a client read undefined for those on a fresh
    thread and a real value after the first save. The default is now derived
    from the model so the two branches can never diverge.
    """
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)

    fresh_id = "fresh-thread"
    agent.accounts_repo.claim_thread(fresh_id, "owner")

    default = client.get(f"/threads/{fresh_id}/config", headers=headers)
    assert default.status_code == 200
    default_body = default.json()

    # The four fields the old hand-built dict dropped are present with their
    # model defaults.
    assert default_body["temporary_tools"] == {}
    assert default_body["enabled_skills"] == []
    assert default_body["disabled_skills"] == []
    assert default_body["inject_profile_in_prompt"] is False

    # A fresh thread is uncustomized, and no config is persisted yet so the
    # timestamps stay null (the "no saved config" signal).
    assert default_body["has_customizations"] is False
    assert default_body["created_at"] is None
    assert default_body["updated_at"] is None

    # Saving a config and reading it back must yield the identical key set.
    saved_id = "saved-thread"
    agent.accounts_repo.claim_thread(saved_id, "owner")
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id=saved_id, instructions="hi")
    )
    saved = client.get(f"/threads/{saved_id}/config", headers=headers)
    assert saved.status_code == 200
    assert set(default_body) == set(saved.json())


def test_thread_config_image_window_size_round_trip(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "img-window-thread"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    # Default (unset) is None and inherits the model max.
    default = client.get(f"/threads/{thread_id}/config", headers=headers)
    assert default.status_code == 200
    assert default.json()["image_window_size"] is None

    set_resp = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"image_window_size": 5},
    )
    assert set_resp.status_code == 200
    body = set_resp.json()
    assert body["image_window_size"] == 5
    assert body["has_customizations"] is True
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None
    assert saved.image_window_size == 5

    clear_resp = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"clear_image_window_size": True},
    )
    assert clear_resp.status_code == 200
    assert clear_resp.json()["image_window_size"] is None
    cleared = agent.thread_config_manager.get_config(thread_id)
    assert cleared is not None
    assert cleared.image_window_size is None


def test_thread_config_idle_compaction_overrides_round_trip(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "idle-compact-thread"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    fields = {
        "idle_compact_enabled": True,
        "idle_compact_after_seconds": 600,
        "idle_compact_min_mode": "percentage",
        "idle_compact_min_tokens": 150_000,
        "idle_compact_min_pct": 60,
        "idle_compact_cache_aware": True,
    }

    set_resp = client.patch(
        f"/threads/{thread_id}/config", headers=headers, json={"llm_config": fields}
    )
    assert set_resp.status_code == 200, set_resp.text
    returned = set_resp.json()["llm_config"]
    assert {key: returned[key] for key in fields} == fields
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None and saved.llm_config is not None
    assert {key: getattr(saved.llm_config, key) for key in fields} == fields

    # An explicit False is an override, not "inherit": it must survive.
    off = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"llm_config": {"idle_compact_enabled": False}},
    )
    assert off.status_code == 200
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None and saved.llm_config is not None
    assert saved.llm_config.idle_compact_enabled is False
    assert saved.llm_config.idle_compact_cache_aware is True  # untouched

    for bad in (
        {"idle_compact_after_seconds": 29},
        {"idle_compact_after_seconds": 3601},
        {"idle_compact_min_mode": "ratio"},
        {"idle_compact_min_tokens": 999},
        {"idle_compact_min_pct": 101},
    ):
        refused = client.patch(
            f"/threads/{thread_id}/config", headers=headers, json={"llm_config": bad}
        )
        assert refused.status_code == 422, (bad, refused.text)
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None and saved.llm_config is not None
    assert saved.llm_config.idle_compact_after_seconds == 600


def test_thread_config_sequential_tool_execution_round_trip(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "seq-tools-thread"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    # Default (unset) is None -> inherits the global setting.
    default = client.get(f"/threads/{thread_id}/config", headers=headers)
    assert default.status_code == 200
    assert default.json()["sequential_tool_execution"] is None

    # Tri-state: explicit True (force sequential) and explicit False (force
    # concurrent) are both distinct overrides from "inherit".
    on_resp = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"sequential_tool_execution": True},
    )
    assert on_resp.status_code == 200
    assert on_resp.json()["sequential_tool_execution"] is True
    assert on_resp.json()["has_customizations"] is True
    assert agent.thread_config_manager.get_config(thread_id).sequential_tool_execution is True

    off_resp = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"sequential_tool_execution": False},
    )
    assert off_resp.status_code == 200
    assert off_resp.json()["sequential_tool_execution"] is False
    assert agent.thread_config_manager.get_config(thread_id).sequential_tool_execution is False

    clear_resp = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"clear_sequential_tool_execution": True},
    )
    assert clear_resp.status_code == 200
    assert clear_resp.json()["sequential_tool_execution"] is None
    assert agent.thread_config_manager.get_config(thread_id).sequential_tool_execution is None


def test_thread_config_claude_code_overrides_round_trip(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "cc-override-thread"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    # Default (unset) is None for both fields.
    default = client.get(f"/threads/{thread_id}/config", headers=headers)
    assert default.status_code == 200
    assert default.json()["claude_code_model"] is None
    assert default.json()["claude_code_mode"] is None

    set_resp = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"claude_code_model": "claude-opus-4-8", "claude_code_mode": "plan"},
    )
    assert set_resp.status_code == 200
    body = set_resp.json()
    assert body["claude_code_model"] == "claude-opus-4-8"
    assert body["claude_code_mode"] == "plan"
    assert body["has_customizations"] is True
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None
    assert saved.claude_code_model == "claude-opus-4-8"
    assert saved.claude_code_mode == "plan"

    clear_resp = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"clear_claude_code_model": True, "clear_claude_code_mode": True},
    )
    assert clear_resp.status_code == 200
    assert clear_resp.json()["claude_code_model"] is None
    assert clear_resp.json()["claude_code_mode"] is None
    cleared = agent.thread_config_manager.get_config(thread_id)
    assert cleared is not None
    assert cleared.claude_code_model is None
    assert cleared.claude_code_mode is None


def test_thread_config_claude_code_mode_rejects_invalid(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "cc-mode-invalid-thread"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    rejected = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"claude_code_mode": "explode-everything"},
    )
    assert rejected.status_code == 422


def test_thread_config_hook_enable_fields_round_trip(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "thread-hooks"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    # Set the per-thread master switch off and a per-hook override.
    set_resp = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"hooks_enabled": False, "hook_overrides": {"h1": False, "h2": True}},
    )
    assert set_resp.status_code == 200
    body = set_resp.json()
    assert body["hooks_enabled"] is False
    assert body["hook_overrides"] == {"h1": False, "h2": True}
    assert body["has_customizations"] is True

    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved.hooks_enabled is False
    assert saved.hook_overrides == {"h1": False, "h2": True}

    # Clear both back to inheriting the global default.
    clear_resp = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"clear_hooks_enabled": True, "clear_hook_overrides": True},
    )
    assert clear_resp.status_code == 200
    cleared = agent.thread_config_manager.get_config(thread_id)
    assert cleared.hooks_enabled is None
    assert cleared.hook_overrides == {}


def test_thread_config_clear_active_fallback_reverts_and_latches_end_note(
    tmp_path: Path, api_client_builder
):
    """The typed GUI revert: clears the hold and latches the model-facing end
    note (mirroring /fallback revert), through the route's own save."""
    from nymeria.core.thread_config import ActiveLLMFallback

    from types import SimpleNamespace

    client, agent, token = _client(tmp_path, api_client_builder)
    # The global route the end note names (#236: the model the thread runs
    # once the hold is gone, which here differs from the hold's source). The
    # route reads it off the agent, as resolution does; FakeAgent has none.
    setattr(
        agent,
        "settings",
        SimpleNamespace(llm_provider="anthropic", llm_model="claude-opus-5"),
    )
    headers = api_client_builder.auth(token)
    thread_id = "thread-fallback-revert"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id=thread_id,
            active_llm_fallback=ActiveLLMFallback(
                provider="openai",
                model="gpt-5.5",
                source_provider="anthropic",
                source_model="claude-fable-5",
                reason="refusal",
            ),
        )
    )

    resp = client.patch(
        f"/threads/{thread_id}/config",
        json={"clear_active_fallback": True},
        headers=headers,
    )
    assert resp.status_code == 200

    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved.active_llm_fallback is None
    note = saved.pending_fallback_note
    assert note is not None and note["phase"] == "end"
    assert note["kind"] == "refusal"
    assert "manually reverted" in note["text"]
    assert note["to_model"] == "claude-opus-5"
    assert thread_id in agent.invalidated

    # Idempotent: a second clear with no active hold changes nothing, and in
    # particular does NOT touch the still-unconsumed end-note latch.
    resp2 = client.patch(
        f"/threads/{thread_id}/config",
        json={"clear_active_fallback": True},
        headers=headers,
    )
    assert resp2.status_code == 200
    saved2 = agent.thread_config_manager.get_config(thread_id)
    assert saved2.active_llm_fallback is None
    assert saved2.pending_fallback_note == note


def test_enabled_tools_gate_judges_what_the_patch_adds(
    tmp_path: Path,
    api_client_builder,
):
    """#326: a now-gated name already on the thread must not brick every edit.

    `enabled_tools` is a whole-list replace, so a caller changing one tool
    resubmits the thread's whole set. Judging all of it meant an admin-only tool
    left behind by a role demotion refused every later edit to that thread with
    a 403 naming a tool the caller never touched.
    """
    from nymeria.tools import ADMIN_ONLY_TOOL_NAMES, DEVELOPER_ONLY_TOOL_NAMES

    client, agent, token = _client(tmp_path, api_client_builder)
    admin_only = sorted(ADMIN_ONLY_TOOL_NAMES)[0]
    developer_only = sorted(DEVELOPER_ONLY_TOOL_NAMES)[0]
    headers = api_client_builder.auth(token)

    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="t1", enabled_tools=[admin_only, developer_only])
    )

    kept = client.patch(
        "/threads/t1/config",
        headers=headers,
        json={"enabled_tools": [admin_only, developer_only, SEED_TOOLS[0].name]},
    )

    assert kept.status_code == 200, kept.json()
    stored = agent.thread_config_manager.get_config("t1").enabled_tools
    # Retained, not dropped: the entry is inert (re-gated at graph build and
    # again at by-name dispatch), and erasing it would lose the user's record.
    assert admin_only in stored
    assert SEED_TOOLS[0].name in stored


def test_enabled_tools_gate_still_refuses_a_newly_added_gated_tool(
    tmp_path: Path,
    api_client_builder,
):
    """The half that makes #326's relaxation safe: additions keep every gate."""
    from nymeria.tools import ADMIN_ONLY_TOOL_NAMES, DEVELOPER_ONLY_TOOL_NAMES

    client, agent, token = _client(tmp_path, api_client_builder)
    admin_only = sorted(ADMIN_ONLY_TOOL_NAMES)[0]
    developer_only = sorted(DEVELOPER_ONLY_TOOL_NAMES)[0]
    headers = api_client_builder.auth(token)

    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="t1", enabled_tools=[SEED_TOOLS[0].name])
    )

    admin_add = client.patch(
        "/threads/t1/config",
        headers=headers,
        json={"enabled_tools": [SEED_TOOLS[0].name, admin_only]},
    )
    dev_add = client.patch(
        "/threads/t1/config",
        headers=headers,
        json={"enabled_tools": [SEED_TOOLS[0].name, developer_only]},
    )

    assert admin_add.status_code == 403
    assert admin_only in admin_add.json()["detail"]
    assert dev_add.status_code == 403
    assert "Developer-only" in dev_add.json()["detail"]
    assert agent.thread_config_manager.get_config("t1").enabled_tools == [
        SEED_TOOLS[0].name
    ]


def test_enabled_tools_gate_never_fires_for_an_admin(
    tmp_path: Path,
    api_client_builder,
):
    from nymeria.tools import ADMIN_ONLY_TOOL_NAMES

    settings = api_client_builder.settings(tmp_path)
    agent = FakeAgent(tmp_path)
    client, token = api_client_builder.authenticated_client(
        agent,
        settings,
        user_id="boss",
        email="boss@example.com",
        display_name="Boss",
        role="admin",
    )
    admin_only = sorted(ADMIN_ONLY_TOOL_NAMES)[0]

    response = client.patch(
        "/threads/t1/config",
        headers=api_client_builder.auth(token),
        json={"enabled_tools": [admin_only]},
    )

    assert response.status_code == 200, response.json()
    assert agent.thread_config_manager.get_config("t1").enabled_tools == [admin_only]


def test_enabled_tools_gate_is_identical_on_both_shapes(
    tmp_path: Path,
    api_client_builder,
):
    """#326 two-shape parity: the in-process twin shares this router's gate.

    `PATCH /threads/{id}/config` and `CommandBackendClient.update_thread_config`
    carried byte-equivalent copies of the gate. They now call one function, and
    this is what fails if either is re-inlined and the two drift.
    """
    from nymeria.core.command_service import CommandBackendClient, _CommandBackendUser
    from nymeria.tools import ADMIN_ONLY_TOOL_NAMES

    client, agent, token = _client(tmp_path, api_client_builder)
    admin_only = sorted(ADMIN_ONLY_TOOL_NAMES)[0]
    other_admin_only = sorted(ADMIN_ONLY_TOOL_NAMES)[1]

    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="t1", enabled_tools=[admin_only])
    )
    agent.accounts_repo.claim_thread("t1", "owner")

    backend = CommandBackendClient(
        agent,
        user=_CommandBackendUser(id="owner", role="user"),
        settings_fn=lambda: api_client_builder.settings(tmp_path),
    )

    # Retaining the gated name the thread already had is allowed ...
    asyncio.run(
        backend.update_thread_config(
            "t1",
            user_id="owner",
            enabled_tools=[admin_only, SEED_TOOLS[0].name],
        )
    )
    stored = agent.thread_config_manager.get_config("t1").enabled_tools
    assert admin_only in stored
    assert SEED_TOOLS[0].name in stored

    # ... but ADDING a second gated name is refused on this shape too, with the
    # same STATUS and the same text the route answers. Comparing against the
    # route's own response rather than a literal is the point: a hardcoded
    # string would still pass if the two shapes drifted together.
    import httpx

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        asyncio.run(
            backend.update_thread_config(
                "t1",
                user_id="owner",
                enabled_tools=[admin_only, other_admin_only],
            )
        )
    route_refusal = client.patch(
        "/threads/t1/config",
        headers=api_client_builder.auth(token),
        json={"enabled_tools": [admin_only, other_admin_only]},
    )
    assert route_refusal.status_code == 403
    assert excinfo.value.response.status_code == route_refusal.status_code
    assert excinfo.value.response.json()["detail"] == route_refusal.json()["detail"]
    assert other_admin_only not in agent.thread_config_manager.get_config(
        "t1"
    ).enabled_tools

    # The developer-only axis and the admin short-circuit, on the command shape.
    from nymeria.tools import DEVELOPER_ONLY_TOOL_NAMES

    developer_only = sorted(DEVELOPER_ONLY_TOOL_NAMES)[0]
    with pytest.raises(httpx.HTTPStatusError) as dev_exc:
        asyncio.run(
            backend.update_thread_config(
                "t1", user_id="owner", enabled_tools=[admin_only, developer_only]
            )
        )
    assert "Developer-only" in dev_exc.value.response.json()["detail"]

    admin_backend = CommandBackendClient(
        agent,
        user=_CommandBackendUser(id="owner", role="admin"),
        settings_fn=lambda: api_client_builder.settings(tmp_path),
    )
    asyncio.run(
        admin_backend.update_thread_config(
            "t1", user_id="owner", enabled_tools=[admin_only, other_admin_only]
        )
    )
    assert other_admin_only in agent.thread_config_manager.get_config("t1").enabled_tools


def test_clear_enabled_tools_wins_over_the_gate_and_empties_the_list(
    tmp_path: Path,
    api_client_builder,
):
    """The guard the #326 delta silently depends on.

    `clear_enabled_tools` empties `tc.enabled_tools` EARLIER in the same handler
    than the gate reads it as the delta baseline. The two are kept mutually
    exclusive only by the `and not request.clear_enabled_tools` condition; drop
    it and a clear-plus-set request would diff against a list the clear had
    already emptied, so every submitted name would count as added and a thread
    holding a gated name could no longer be cleared. Nothing covered this field
    at all before.
    """
    from nymeria.tools import ADMIN_ONLY_TOOL_NAMES

    client, agent, token = _client(tmp_path, api_client_builder)
    admin_only = sorted(ADMIN_ONLY_TOOL_NAMES)[0]
    headers = api_client_builder.auth(token)

    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="t1", enabled_tools=[admin_only, SEED_TOOLS[0].name])
    )

    cleared = client.patch(
        "/threads/t1/config",
        headers=headers,
        json={"clear_enabled_tools": True, "enabled_tools": [admin_only]},
    )

    assert cleared.status_code == 200, cleared.json()
    assert agent.thread_config_manager.get_config("t1").enabled_tools == []


def test_an_empty_enabled_tools_list_erases_a_gated_name(
    tmp_path: Path,
    api_client_builder,
):
    """The one write that legitimately removes a retained gated entry.

    An empty submission has an empty delta, so the gate allows it, and the
    whole-list replace then drops the name. That is the escape hatch a
    non-admin has, and it is why #326 is milder than its account-scope twin.
    """
    from nymeria.tools import ADMIN_ONLY_TOOL_NAMES

    client, agent, token = _client(tmp_path, api_client_builder)
    admin_only = sorted(ADMIN_ONLY_TOOL_NAMES)[0]

    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="t1", enabled_tools=[admin_only])
    )

    emptied = client.patch(
        "/threads/t1/config",
        headers=api_client_builder.auth(token),
        json={"enabled_tools": []},
    )

    assert emptied.status_code == 200, emptied.json()
    assert agent.thread_config_manager.get_config("t1").enabled_tools == []


def test_thread_config_patch_on_a_new_thread_creates_its_metadata_row(
    tmp_path: Path, api_client_builder
):
    """Configure first, chat second: the configured thread must be listable and
    addressable by name from the write, not from its first turn (#272).

    The row is created with the default title (so the first good turn still
    auto-titles it) and a second config write leaves its timestamps alone: a
    config write is not activity and must not reorder the recent list.
    """
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "configured-first"
    store = agent.thread_metadata_manager.get_store("owner")
    assert thread_id not in store.threads

    response = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"llm_config": {"reasoning_effort": "low"}},
    )
    assert response.status_code == 200
    row = agent.thread_metadata_manager.get_store("owner").threads[thread_id]
    assert (row.title, row.title_source) == ("New Chat", "default")

    response = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"llm_config": {"reasoning_effort": "high"}},
    )
    assert response.status_code == 200
    again = agent.thread_metadata_manager.get_store("owner").threads[thread_id]
    assert (again.created_at, again.updated_at) == (row.created_at, row.updated_at)
    assert again.title_source == "default"


def test_thread_config_patch_does_not_resurrect_a_deleting_thread(
    tmp_path: Path, api_client_builder
):
    from nymeria.core.thread_lock_manager import begin_thread_deletion, end_thread_deletion

    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "deleting-config"
    begin_thread_deletion(thread_id)
    try:
        client.patch(
            f"/threads/{thread_id}/config",
            headers=headers,
            json={"llm_config": {"reasoning_effort": "low"}},
        )
    finally:
        end_thread_deletion(thread_id)
    assert thread_id not in agent.thread_metadata_manager.get_store("owner").threads


def test_ensured_row_is_auto_titled_by_the_next_good_turn(tmp_path: Path):
    """ensure_thread leaves the default title source, so the first good turn
    still titles the thread; a second ensure never rewrites the row."""
    manager = ThreadMetadataManager(tmp_path)
    row = manager.ensure_thread("owner", "cfg-first")
    assert (row.title, row.title_source) == ("New Chat", "default")
    path = manager._get_path("owner")
    stamp = path.stat().st_mtime_ns
    assert manager.ensure_thread("owner", "cfg-first") == row
    assert path.stat().st_mtime_ns == stamp  # no rewrite for an existing row

    assert manager.auto_title("owner", "cfg-first", "Plan the Q3 budget review") is not None
    titled = manager.get_store("owner").threads["cfg-first"]
    assert titled.title_source == "auto" and titled.title != "New Chat"
    assert titled.created_at == row.created_at


def test_thread_config_twitch_channel_round_trip(
    tmp_path: Path,
    api_client_builder,
):
    """The per-thread Twitch channel binding (tools/twitch.py reads it): stored
    as a clean login, flagged as a customization, clearable."""
    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "twitch-chatter-thread"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    default = client.get(f"/threads/{thread_id}/config", headers=headers)
    assert default.status_code == 200
    assert default.json()["twitch_channel"] is None

    set_resp = client.patch(
        f"/threads/{thread_id}/config", headers=headers, json={"twitch_channel": " #Foo_Bar "},
    )
    assert set_resp.status_code == 200
    assert set_resp.json()["twitch_channel"] == "foo_bar"
    assert set_resp.json()["has_customizations"] is True
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None and saved.twitch_channel == "foo_bar"

    too_long = client.patch(
        f"/threads/{thread_id}/config", headers=headers, json={"twitch_channel": "x" * 65},
    )
    assert too_long.status_code == 422

    clear_resp = client.patch(
        f"/threads/{thread_id}/config", headers=headers, json={"clear_twitch_channel": True},
    )
    assert clear_resp.status_code == 200
    assert clear_resp.json()["twitch_channel"] is None
    cleared = agent.thread_config_manager.get_config(thread_id)
    assert cleared is not None and cleared.twitch_channel is None


def test_config_write_completes_when_the_thread_list_is_unavailable(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#401: the thread row a config write ensures is bookkeeping. A refused
    metadata write (the owner's list could not be read or repaired) must not
    turn a saved config into a 503 with the tool sync skipped."""
    from nymeria.core.thread_metadata import ThreadMetadataUnavailableError

    client, agent, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    thread_id = "config-while-list-unavailable"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    def _refuse(*args, **kwargs):
        raise ThreadMetadataUnavailableError("thread list unreadable")

    monkeypatch.setattr(agent.thread_metadata_manager, "ensure_thread_unless_deleting", _refuse)
    monkeypatch.setattr(agent.thread_metadata_manager, "upsert_thread", _refuse)

    response = client.patch(
        f"/threads/{thread_id}/config",
        headers=headers,
        json={"callable": True, "callable_name": "list_helper", "callable_description": "Helps."},
    )

    assert response.status_code == 200, response.text
    saved = agent.thread_config_manager.get_config(thread_id)
    assert saved is not None and saved.callable_name == "list_helper"
    assert agent.synced_tools == 1


# --- #442: a reset keeps the model-facing notes ----------------------------


def _live_hold(*, expired: bool = False):
    from datetime import timedelta

    from nymeria.core.agent_llm_config import ActiveLLMFallback
    from nymeria.core.time_utils import utc_now

    now = utc_now()
    return ActiveLLMFallback(
        provider="anthropic",
        model="held-model",
        source_provider="openai",
        source_model="thread-model",
        hold_seconds=3600,
        activated_at=now,
        expires_at=now + (timedelta(seconds=-5) if expired else timedelta(hours=1)),
        reason="provider_server_error",
        http_status=502,
    )


def _destination_note():
    from nymeria.core.agent_llm_config import rejected_destination_note_stamp

    return rejected_destination_note_stamp("http://refused.example")


def _end_note():
    from nymeria.vendor.react_agent.nodes import fallback_note_stamp

    return fallback_note_stamp(
        {"from_model": "old-fallback", "to_model": "thread-model", "reason": "expired"},
        kind="transport",
        phase="end",
    )


def _reset_client(tmp_path: Path, api_client_builder, thread_id: str):
    from types import SimpleNamespace

    client, agent, token = _client(tmp_path, api_client_builder)
    agent.settings = SimpleNamespace(llm_provider="openai", llm_model="gpt-global")
    agent.accounts_repo.claim_thread(thread_id, "owner")
    return client, agent, token


def test_reset_with_a_live_hold_and_an_override_latches_a_changed_note_naming_the_global_model(
    tmp_path: Path, api_client_builder
):
    """Reset deleted the file, hold and all, so the next turn's model was never
    told it left the fallback. The row that survives holds only the note, and
    the note follows the #236 release rule: the reset also removed this
    thread's route override, so the reason is `changed` (a `reverted` note
    would have called the global model this thread's primary)."""
    client, agent, token = _reset_client(tmp_path, api_client_builder, "held-thread")
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id="held-thread",
            instructions="Be brief.",
            llm_config=ThreadLLMConfig(provider="openai", model="thread-model"),
            active_llm_fallback=_live_hold(),
        )
    )

    response = client.delete("/threads/held-thread/config", headers=api_client_builder.auth(token))

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "thread_id": "held-thread", "fallback_hold_ended": True}
    row = agent.thread_config_manager.get_config("held-thread")
    assert row is not None
    assert row.active_llm_fallback is None
    assert row.llm_config is None and not row.instructions
    note = row.pending_fallback_note
    assert note is not None and note["phase"] == "end" and note["reason"] == "changed"
    assert (note["from_model"], note["to_model"]) == ("held-model", "gpt-global")
    assert row.has_customizations() is False
    assert agent.invalidated == ["held-thread"]

    # The GUI reads the thread as unconfigured...
    shown = client.get("/threads/held-thread/config", headers=api_client_builder.auth(token))
    assert shown.status_code == 200
    assert shown.json()["has_customizations"] is False

    # ...and the next turn consumes the note, after which the row is gone.
    from nymeria.core.agent_llm_config import consume_pending_fallback_note

    assert consume_pending_fallback_note(agent, "held-thread") == note
    assert agent.thread_config_manager.get_config("held-thread") is None


def test_reset_of_a_held_thread_without_an_override_is_a_plain_revert(
    tmp_path: Path, api_client_builder
):
    client, agent, token = _reset_client(tmp_path, api_client_builder, "plain-held")
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="plain-held", instructions="x", active_llm_fallback=_live_hold())
    )

    client.delete("/threads/plain-held/config", headers=api_client_builder.auth(token))

    row = agent.thread_config_manager.get_config("plain-held")
    assert row is not None and row.pending_fallback_note is not None
    assert row.pending_fallback_note["reason"] == "reverted"
    assert row.pending_fallback_note["to_model"] == "gpt-global"


def test_reset_of_an_expired_unevicted_hold_reports_expiry(tmp_path: Path, api_client_builder):
    """Eviction is lazy; the expiry is the truer account of why the hold is gone."""
    client, agent, token = _reset_client(tmp_path, api_client_builder, "expired-held")
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="expired-held", active_llm_fallback=_live_hold(expired=True))
    )

    response = client.delete("/threads/expired-held/config", headers=api_client_builder.auth(token))

    assert response.json()["fallback_hold_ended"] is True
    row = agent.thread_config_manager.get_config("expired-held")
    assert row is not None and row.pending_fallback_note["reason"] == "expired"


def test_reset_carries_an_end_note_that_was_already_waiting(tmp_path: Path, api_client_builder):
    """A hold that ended a minute earlier left its note for the next turn;
    the reset must not eat it (the filing only named a LIVE hold)."""
    client, agent, token = _reset_client(tmp_path, api_client_builder, "noted-thread")
    waiting = _end_note()
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id="noted-thread",
            llm_config=ThreadLLMConfig(provider="openai", model="thread-model"),
            pending_fallback_note=waiting,
        )
    )

    response = client.delete("/threads/noted-thread/config", headers=api_client_builder.auth(token))

    assert response.json()["fallback_hold_ended"] is False
    row = agent.thread_config_manager.get_config("noted-thread")
    assert row is not None
    assert row.pending_fallback_note == waiting
    assert row.llm_config is None
    assert row.has_customizations() is False


def test_reset_drops_a_destination_notice_whose_endpoint_it_removed(
    tmp_path: Path, api_client_builder
):
    """The notice says "this thread is configured with a custom model endpoint";
    once the reset removes that override the sentence is false, so the note
    goes with the memo."""
    client, agent, token = _reset_client(tmp_path, api_client_builder, "refused-thread")
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id="refused-thread",
            llm_config=ThreadLLMConfig(provider="openai", base_url="http://refused.example"),
            rejected_llm_base_url="http://refused.example",
            pending_fallback_note=_destination_note(),
        )
    )

    client.delete("/threads/refused-thread/config", headers=api_client_builder.auth(token))

    assert agent.thread_config_manager.get_config("refused-thread") is None


def test_reset_carries_a_destination_notice_the_override_did_not_cause(
    tmp_path: Path, api_client_builder
):
    """A refusal that came from a user-owned credential (no base_url on the
    thread) is still true after the reset, so the notice is carried and the
    memo (a per-thread fact) is not."""
    client, agent, token = _reset_client(tmp_path, api_client_builder, "cred-thread")
    destination = _destination_note()
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id="cred-thread",
            instructions="x",
            rejected_llm_base_url="http://refused.example",
            pending_fallback_note=destination,
        )
    )

    client.delete("/threads/cred-thread/config", headers=api_client_builder.auth(token))

    row = agent.thread_config_manager.get_config("cred-thread")
    assert row is not None
    assert row.pending_fallback_note == destination
    assert row.rejected_llm_base_url is None
    assert row.has_customizations() is False


def test_reset_with_a_hold_and_a_waiting_destination_note_keeps_both_facts(
    tmp_path: Path, api_client_builder
):
    client, agent, token = _reset_client(tmp_path, api_client_builder, "both-thread")
    destination = _destination_note()
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id="both-thread",
            rejected_llm_base_url="http://refused.example",
            pending_fallback_note=destination,
            active_llm_fallback=_live_hold(),
        )
    )

    client.delete("/threads/both-thread/config", headers=api_client_builder.auth(token))

    row = agent.thread_config_manager.get_config("both-thread")
    assert row is not None
    note = row.pending_fallback_note
    assert note is not None
    assert note["phase"] == "end" and note["reason"] == "reverted" and note["to_model"] == "gpt-global"
    assert note["text"].startswith(destination["text"] + "\n\n")
    assert "gpt-global" in note["text"].split("\n\n", 1)[1]
    assert note["merged_from"] == [destination]


def test_reset_without_notes_still_deletes_outright(tmp_path: Path, api_client_builder):
    client, agent, token = _reset_client(tmp_path, api_client_builder, "plain-thread")
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="plain-thread", llm_config=ThreadLLMConfig(provider="openai"))
    )

    response = client.delete("/threads/plain-thread/config", headers=api_client_builder.auth(token))

    assert response.json() == {"status": "ok", "thread_id": "plain-thread", "fallback_hold_ended": False}
    assert agent.thread_config_manager.get_config("plain-thread") is None

    # A reset of a thread with no config at all (the desktop's cleanup call
    # after a thread deletion) writes nothing.
    again = client.delete("/threads/plain-thread/config", headers=api_client_builder.auth(token))
    assert again.status_code == 200
    assert agent.thread_config_manager.get_config("plain-thread") is None


def test_reset_writes_no_row_for_a_thread_mid_deletion(tmp_path: Path, api_client_builder):
    """The desktop fires this route right after DELETE /threads/{id}; a note
    row saved after the cascade's own config delete would resurrect the
    thread. Under the admission guard a deleting thread gets a plain delete."""
    from nymeria.core.thread_lock_manager import begin_thread_deletion

    client, agent, token = _reset_client(tmp_path, api_client_builder, "dying-thread")
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="dying-thread", active_llm_fallback=_live_hold())
    )
    begin_thread_deletion("dying-thread")

    response = client.delete("/threads/dying-thread/config", headers=api_client_builder.auth(token))

    assert response.status_code == 200
    assert agent.thread_config_manager.get_config("dying-thread") is None
