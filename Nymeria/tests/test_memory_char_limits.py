from __future__ import annotations

from types import SimpleNamespace

import pytest

from nymeria.core.accounts import AccountsRepo
from nymeria.core.memory_limits import (
    DEFAULT_GLOBAL_MEMORY_CHAR_LIMIT,
    DEFAULT_MEMORY_MAX_ENTRIES,
    DEFAULT_MEMORY_VALUE_MAX_CHARS,
    DEFAULT_TEAM_MEMORY_CHAR_LIMIT,
    DEFAULT_THREAD_MEMORY_CHAR_LIMIT,
    MAX_MEMORY_CHAR_LIMIT,
    MAX_MEMORY_MAX_ENTRIES,
    MAX_MEMORY_VALUE_MAX_CHARS,
    get_effective_thread_memory_char_limit,
    get_global_memory_char_limit,
    get_memory_max_entries,
    get_memory_value_max_chars,
    get_team_memory_char_limit,
    get_thread_memory_char_limit,
    memory_entries_full_error,
    validate_profile_memory_write,
)
from nymeria.core.user_profile import UserProfileManager
from nymeria.tools import memory as memory_tools
from nymeria.tools import thread_notes


def _patch_memory_settings(monkeypatch, tmp_path, **limits: int) -> SimpleNamespace:
    """Settings carrying only the named budgets; an unnamed one is its default."""
    settings = SimpleNamespace(data_dir=tmp_path, **limits)
    monkeypatch.setattr("nymeria.config.get_settings", lambda: settings)
    monkeypatch.setattr(memory_tools, "_profile_manager", None)
    monkeypatch.setattr(thread_notes, "_notes_dir", None)
    return settings


def _tool_config(*, user_id: str = "user", thread_id: str = "thread") -> dict:
    return {"configurable": {"user_id": user_id, "thread_id": thread_id}}


def test_memory_add_global_blocks_growth_over_limit(monkeypatch, tmp_path):
    _patch_memory_settings(monkeypatch, tmp_path, global_memory_char_limit=20)

    first = memory_tools.memory_add.func(
        scope="global",
        key="a",
        content="1234567890",
        config=_tool_config(),
    )
    second = memory_tools.memory_add.func(
        scope="global",
        key="b",
        content="1234567890",
        config=_tool_config(),
    )

    assert first.startswith("[Saved]:")
    assert second.startswith("[Error]: Global memory is full")
    manager = UserProfileManager(tmp_path)
    profile = manager.get_profile("user")
    assert [memory.key for memory in profile.memories] == ["a"]


def test_memory_edit_global_allows_reducing_existing_over_limit(monkeypatch, tmp_path):
    settings = _patch_memory_settings(monkeypatch, tmp_path, global_memory_char_limit=100)
    config = _tool_config()
    memory_tools.memory_add.func(scope="global", key="a", content="1234567890", config=config)
    memory_tools.memory_add.func(scope="global", key="b", content="1234567890", config=config)

    settings.global_memory_char_limit = 10
    result = memory_tools.memory_edit.func(
        scope="global",
        key="a",
        find="1234567890",
        replace="12345",
        config=config,
    )

    assert result == "[Saved]: Updated 'a'."
    manager = UserProfileManager(tmp_path)
    assert manager.get_profile("user").get_memory("a").value == "12345"


def test_memory_add_thread_blocks_over_effective_limit(monkeypatch, tmp_path):
    _patch_memory_settings(monkeypatch, tmp_path, thread_memory_char_limit=8)

    result = memory_tools.memory_add.func(
        scope="thread",
        content="123456789",
        config=_tool_config(),
    )

    assert result.startswith("[Error]: Thread memory is full")
    assert thread_notes.read_notepad("thread") is None


def test_memory_edit_thread_allows_reducing_existing_over_limit(monkeypatch, tmp_path):
    settings = _patch_memory_settings(monkeypatch, tmp_path, thread_memory_char_limit=20)
    config = _tool_config()
    memory_tools.memory_add.func(scope="thread", content="123456789012", config=config)

    settings.thread_memory_char_limit = 8
    result = memory_tools.memory_edit.func(
        scope="thread",
        find="9012",
        replace="9",
        config=config,
    )

    assert result.startswith("[Saved]: Text replaced")
    assert thread_notes.read_notepad("thread") == "123456789"


def test_the_out_of_box_budgets_are_22k_global_42k_thread_32k_team():
    from nymeria.config.settings import Settings

    # The literals are the product decision (2026-12-14); the settings fields,
    # the resolver fallbacks and the REST response defaults must all agree.
    assert (
        DEFAULT_GLOBAL_MEMORY_CHAR_LIMIT,
        DEFAULT_THREAD_MEMORY_CHAR_LIMIT,
        DEFAULT_TEAM_MEMORY_CHAR_LIMIT,
        DEFAULT_MEMORY_MAX_ENTRIES,
    ) == (22_000, 42_000, 32_000, 1000)
    from nymeria.api.schemas.settings import ServerSettingsResponse
    from nymeria.core.user_profile import UserProfile

    for model in (Settings, ServerSettingsResponse):
        fields = model.model_fields
        assert fields["global_memory_char_limit"].default == 22_000, model
        assert fields["thread_memory_char_limit"].default == 42_000, model
        assert fields["team_memory_char_limit"].default == 32_000, model
        assert fields["memory_max_entries"].default == 1000, model
    # The fallback a direct add_memory caller gets with no settings cap passed.
    assert UserProfile.MAX_MEMORIES == 1000

    bare = SimpleNamespace()
    assert get_global_memory_char_limit(bare) == 22_000
    assert get_thread_memory_char_limit(bare) == 42_000
    assert get_team_memory_char_limit(bare) == 32_000
    assert get_memory_max_entries(bare) == 1000


def test_each_budget_reads_only_its_own_setting():
    settings = {
        "global_memory_char_limit": 11,
        "thread_memory_char_limit": 22,
        "team_memory_char_limit": 33,
    }
    assert get_global_memory_char_limit(settings) == 11
    assert get_thread_memory_char_limit(settings) == 22
    assert get_team_memory_char_limit(settings) == 33
    # The retired shared name moves nothing.
    retired = {"memory_char_limit": 5}
    assert get_global_memory_char_limit(retired) == 22_000
    assert get_thread_memory_char_limit(retired) == 42_000
    assert get_team_memory_char_limit(retired) == 32_000


def test_budget_resolvers_fall_back_on_garbage_and_clamp_to_the_ceiling():
    garbage = SimpleNamespace(
        global_memory_char_limit="nope", thread_memory_char_limit=0, team_memory_char_limit=-4
    )
    assert get_global_memory_char_limit(garbage) == 22_000
    assert get_thread_memory_char_limit(garbage) == 42_000
    assert get_team_memory_char_limit(garbage) == 32_000
    huge = {name: 10**12 for name in (
        "global_memory_char_limit", "thread_memory_char_limit", "team_memory_char_limit"
    )}
    assert get_global_memory_char_limit(huge) == MAX_MEMORY_CHAR_LIMIT
    assert get_thread_memory_char_limit(huge) == MAX_MEMORY_CHAR_LIMIT
    assert get_team_memory_char_limit(huge) == MAX_MEMORY_CHAR_LIMIT


def test_the_retired_env_name_no_longer_sets_any_budget(monkeypatch):
    from nymeria.config.settings import Settings

    monkeypatch.setenv("MEMORY_CHAR_LIMIT", "5")
    settings = Settings(_env_file=None)
    assert settings.global_memory_char_limit == 22_000
    assert settings.thread_memory_char_limit == 42_000
    assert settings.team_memory_char_limit == 32_000

    monkeypatch.setenv("GLOBAL_MEMORY_CHAR_LIMIT", "111")
    monkeypatch.setenv("THREAD_MEMORY_CHAR_LIMIT", "222")
    monkeypatch.setenv("TEAM_MEMORY_CHAR_LIMIT", "333")
    settings = Settings(_env_file=None)
    assert settings.global_memory_char_limit == 111
    assert settings.thread_memory_char_limit == 222
    assert settings.team_memory_char_limit == 333


def test_a_tight_global_budget_leaves_the_notepad_alone_and_the_reverse(monkeypatch, tmp_path):
    settings = _patch_memory_settings(monkeypatch, tmp_path, global_memory_char_limit=10)
    config = _tool_config()

    # Notepad: far past the global budget, well inside its own default.
    assert memory_tools.memory_add.func(
        scope="thread", content="n" * 500, config=config
    ).startswith("[Saved]:")
    assert memory_tools.memory_add.func(
        scope="global", key="k", content="g" * 50, config=config
    ).startswith("[Error]: Global memory is full: character limit 10 exceeded")

    # Reverse: a tight notepad budget, global back on its default.
    del settings.global_memory_char_limit
    settings.thread_memory_char_limit = 600
    assert memory_tools.memory_add.func(
        scope="global", key="k", content="g" * 900, config=config
    ).startswith("[Saved]:")
    assert memory_tools.memory_add.func(
        scope="thread", content="n" * 200, config=config
    ).startswith("[Error]: Thread memory is full")
    assert thread_notes.read_notepad("thread").strip() == "n" * 500


def test_a_thread_without_an_override_follows_the_thread_default_not_the_global_budget():
    settings = SimpleNamespace(global_memory_char_limit=50, thread_memory_char_limit=500)
    configs = {
        "plain": SimpleNamespace(memory_char_limit=None),
        "pinned": SimpleNamespace(memory_char_limit=77),
    }
    manager = SimpleNamespace(get_config=lambda thread_id: configs[thread_id])

    def limit(thread_id):
        return get_effective_thread_memory_char_limit(
            thread_id, settings=settings, thread_config_manager=manager
        )

    assert limit("plain") == 500
    assert limit("pinned") == 77
    # Clearing the override returns the thread to the thread default.
    configs["pinned"].memory_char_limit = None
    assert limit("pinned") == 500


def test_the_default_entry_cap_no_longer_bites_at_100_keys(monkeypatch, tmp_path):
    _patch_memory_settings(monkeypatch, tmp_path)
    config = _tool_config()
    for i in range(101):
        saved = memory_tools.memory_add.func(
            scope="global", key=f"k{i:03d}", content="v", config=config
        )
        assert saved.startswith("[Saved]:"), (i, saved)
    assert len(UserProfileManager(tmp_path).get_profile("user").memories) == 101


def test_validate_profile_memory_write_entry_cap_blocks_new_key_allows_upsert(tmp_path):
    manager = UserProfileManager(tmp_path)
    profile = manager.get_profile("user")
    profile.add_memory("a", "one")
    profile.add_memory("b", "two")

    blocked = validate_profile_memory_write(
        profile, key="c", value="three", limit=8000, max_entries=2
    )
    upsert = validate_profile_memory_write(
        profile, key="a", value="replacement", limit=8000, max_entries=2
    )

    assert blocked == memory_entries_full_error(2)
    assert upsert is None


def test_memory_cap_resolvers_accept_mapping_and_attribute_settings():
    assert get_memory_max_entries({"memory_max_entries": 5}) == 5
    assert get_memory_value_max_chars({"memory_value_max_chars": 2500}) == 2500

    attrs = SimpleNamespace(memory_max_entries=7, memory_value_max_chars=1500)
    assert get_memory_max_entries(attrs) == 7
    assert get_memory_value_max_chars(attrs) == 1500


def test_memory_cap_resolvers_fall_back_on_garbage_values():
    garbage = SimpleNamespace(
        memory_max_entries="not-a-number",
        memory_value_max_chars=object(),
    )
    assert get_memory_max_entries(garbage) == DEFAULT_MEMORY_MAX_ENTRIES
    assert get_memory_value_max_chars(garbage) == DEFAULT_MEMORY_VALUE_MAX_CHARS

    zeros = {"memory_max_entries": 0, "memory_value_max_chars": -3}
    assert get_memory_max_entries(zeros) == DEFAULT_MEMORY_MAX_ENTRIES
    assert get_memory_value_max_chars(zeros) == DEFAULT_MEMORY_VALUE_MAX_CHARS


def test_memory_cap_resolvers_clamp_to_ceiling():
    huge = {"memory_max_entries": 10**9, "memory_value_max_chars": 10**9}
    assert get_memory_max_entries(huge) == MAX_MEMORY_MAX_ENTRIES
    assert get_memory_value_max_chars(huge) == MAX_MEMORY_VALUE_MAX_CHARS


class _MemoryApiAgent:
    def __init__(self, data_dir):
        self.accounts_repo = AccountsRepo(data_dir / "accounts.db")
        self.profile_manager = UserProfileManager(data_dir)
        self.settings = SimpleNamespace(data_dir=data_dir, global_memory_char_limit=20)

    def _get_memory_index(self, user_id: str):
        return None

    def sync_agent_tools(self) -> None:
        return None


@pytest.mark.parametrize("operation", ["save", "delete"])
@pytest.mark.parametrize("cancel", [False, True])
def test_memory_rest_updates_rag_off_loop(operation, cancel, tmp_path, monkeypatch):
    import asyncio
    import threading

    import httpx
    from fastapi import FastAPI

    from nymeria.api.routers.memory import create_memory_router
    from nymeria.core.memory_index import MemoryIndex

    agent = _MemoryApiAgent(tmp_path)
    with agent.profile_manager.atomic_update("owner") as profile:
        profile.add_memory("key", "old")
    index = MemoryIndex(tmp_path / "memory.db", embedding_provider="none")
    index.add_chunk("key: old", {"key": "key"}, "memory", "owner")
    agent._get_memory_index = lambda uid: index
    delete = index.delete_memory_key
    threads = []
    loop_thread = threading.get_ident()

    def delete_key(*args):
        threads.append(threading.get_ident())
        return delete(*args)

    monkeypatch.setattr(index, "delete_memory_key", delete_key)

    async def user():
        return None

    app = FastAPI()
    app.include_router(create_memory_router(user, lambda: agent, lambda *args: None))

    async def exercise():
        from nymeria.core.embedding_jobs import run_embedding_job, schedule_embedding_job, wait_for_pending_embedding_jobs

        queued = asyncio.Event()
        release = threading.Event()
        entered = threading.Event()

        def blocked():
            entered.set()
            assert release.wait(5)

        async def signal_job(*args, **kwargs):
            queued.set()
            return await run_embedding_job(*args, **kwargs)

        monkeypatch.setattr("nymeria.api.routers.memory.run_embedding_job", signal_job)
        if cancel:
            schedule_embedding_job(blocked, site="test.memory.blocked")
            assert await asyncio.to_thread(entered.wait, 5)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            request = (client.post("/users/owner/memories", json={"key": "key", "value": "new"})
                       if operation == "save" else client.delete("/users/owner/memories/key"))
            task = asyncio.create_task(request)
            try:
                if cancel:
                    await asyncio.wait_for(queued.wait(), 5)
                    task.cancel()
                    await asyncio.sleep(0)
            finally:
                release.set()
            if cancel:
                with pytest.raises(asyncio.CancelledError):
                    await task
                await wait_for_pending_embedding_jobs()
            else:
                response = await task
                assert response.status_code == 200
                assert response.json() == {"status": "ok", "key": "key"}

    try:
        asyncio.run(exercise())
        assert threads and all(tid != loop_thread for tid in threads)
        rows = index._get_connection().execute("SELECT content FROM chunks").fetchall()
        assert [row["content"] for row in rows] == (["key: new"] if operation == "save" else [])
        memory = agent.profile_manager.get_profile("owner").get_memory("key")
        assert (memory.value if memory else None) == ("new" if operation == "save" else None)
    finally:
        index.close()


def test_memory_rest_save_enforces_global_char_limit(tmp_path, api_client_builder):
    agent = _MemoryApiAgent(tmp_path)
    settings = api_client_builder.settings(tmp_path, global_memory_char_limit=20)
    client, token = api_client_builder.authenticated_client(
        agent,
        settings,
        user_id="owner",
        email="owner@example.com",
        display_name="Owner",
    )
    headers = api_client_builder.auth(token)

    ok = client.post(
        "/users/owner/memories",
        headers=headers,
        json={"key": "a", "value": "1234567890"},
    )
    blocked = client.post(
        "/users/owner/memories",
        headers=headers,
        json={"key": "b", "value": "1234567890"},
    )

    assert ok.status_code == 200
    assert blocked.status_code == 400
    assert "Global memory is full" in blocked.json()["detail"]


def test_memory_rest_save_accepts_long_value_when_cap_raised(
    tmp_path, api_client_builder
):
    """A >1000-char value passes the REST schema when the settings cap allows it."""
    agent = _MemoryApiAgent(tmp_path)
    agent.settings = SimpleNamespace(
        data_dir=tmp_path,
        global_memory_char_limit=10_000,
        memory_value_max_chars=5_000,
    )
    settings = api_client_builder.settings(tmp_path, global_memory_char_limit=10_000)
    client, token = api_client_builder.authenticated_client(
        agent,
        settings,
        user_id="owner",
        email="owner@example.com",
        display_name="Owner",
    )
    headers = api_client_builder.auth(token)
    long_value = "x" * 2_500

    response = client.post(
        "/users/owner/memories",
        headers=headers,
        json={"key": "long", "value": long_value},
    )

    assert response.status_code == 200
    stored = agent.profile_manager.get_profile("owner").get_memory("long")
    assert stored is not None
    assert stored.value == long_value


def test_memory_rest_save_blocks_at_entry_cap_but_allows_upsert(
    tmp_path, api_client_builder
):
    agent = _MemoryApiAgent(tmp_path)
    agent.settings = SimpleNamespace(
        data_dir=tmp_path,
        global_memory_char_limit=10_000,
        memory_max_entries=1,
    )
    settings = api_client_builder.settings(tmp_path, global_memory_char_limit=10_000)
    client, token = api_client_builder.authenticated_client(
        agent,
        settings,
        user_id="owner",
        email="owner@example.com",
        display_name="Owner",
    )
    headers = api_client_builder.auth(token)

    first = client.post(
        "/users/owner/memories",
        headers=headers,
        json={"key": "a", "value": "one"},
    )
    blocked = client.post(
        "/users/owner/memories",
        headers=headers,
        json={"key": "b", "value": "two"},
    )
    upsert = client.post(
        "/users/owner/memories",
        headers=headers,
        json={"key": "a", "value": "replacement"},
    )

    assert first.status_code == 200
    assert blocked.status_code == 400
    assert blocked.json()["detail"] == memory_entries_full_error(1)
    assert upsert.status_code == 200
