"""Focused tests for the extracted chat API router."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from nymeria.core.accounts import AccountsRepo
from nymeria.core.thread_lock_manager import get_thread_epoch


class _FakeThreadMeta:
    def __init__(
        self,
        *,
        title: str | None = None,
        title_source: str | None = None,
        platform: str | None = None,
        platform_meta: dict[str, Any] | None = None,
    ) -> None:
        self.title = title
        self.title_source = title_source
        self.platform = platform
        self.platform_meta = dict(platform_meta or {})


class FakeThreadMetadataManager:
    def __init__(self) -> None:
        self.auto_title_calls: list[tuple[str, str, str]] = []
        self.ensure_thread_calls: list[tuple[str, str]] = []
        self.threads: dict[tuple[str, str], _FakeThreadMeta] = {}

    def auto_title(self, user_id: str, thread_id: str, message: str) -> str:
        self.auto_title_calls.append((user_id, thread_id, message))
        return "Auto Title"

    def ensure_thread(self, user_id: str, thread_id: str) -> _FakeThreadMeta:
        self.ensure_thread_calls.append((user_id, thread_id))
        meta = self.threads.get((user_id, thread_id))
        if meta is None:
            meta = _FakeThreadMeta()
            self.threads[(user_id, thread_id)] = meta
        return meta

    def upsert_thread(
        self,
        user_id: str,
        thread_id: str,
        *,
        title: str | None = None,
        title_source: str | None = None,
        platform: str | None = None,
        platform_meta: dict[str, Any] | None = None,
    ) -> _FakeThreadMeta:
        # Merge semantics mirror the real ThreadMetadataManager: only provided
        # fields are written, so a title-less platform_meta upsert (e.g. the
        # idle-clock refresh) preserves the existing title.
        meta = self.threads.get((user_id, thread_id))
        if meta is None:
            meta = _FakeThreadMeta()
            self.threads[(user_id, thread_id)] = meta
        if title is not None:
            meta.title = title
        if title_source is not None:
            meta.title_source = title_source
        if platform is not None:
            meta.platform = platform
        if platform_meta is not None:
            meta.platform_meta = dict(platform_meta)
        return meta

    def get_thread(self, user_id: str, thread_id: str) -> _FakeThreadMeta | None:
        return self.threads.get((user_id, thread_id))


class _FakeThreadLocks:
    """Scripted busy-probe: pops queued responses, then reports idle."""

    def __init__(self) -> None:
        self.busy_responses: list[bool] = []
        # What is_thread_processing() reads (the /compact and branch guards).
        self.lock_info: dict[str, Any] | None = None

    def get_lock_info(self, thread_id: str):
        return self.lock_info

    def is_thread_busy(self, thread_id: str) -> bool:
        if self.busy_responses:
            return self.busy_responses.pop(0)
        return False


class FakeChatAgent:
    def __init__(self, data_dir: Path) -> None:
        from nymeria.core.hook_manager import HookManager

        self.accounts_repo = AccountsRepo(data_dir / "accounts.db")
        self.settings = SimpleNamespace(
            llm_provider="fallback-provider", llm_model="fallback-model"
        )
        self._thread_locks = _FakeThreadLocks()
        self.hook_manager = HookManager(data_dir)
        self.thread_metadata_manager = FakeThreadMetadataManager()
        self.thread_config_manager = object()
        self.synced_tools = 0
        self._last_chat_tool_calls = 2
        self.chat_calls: list[dict[str, Any]] = []
        self.astream_calls: list[dict[str, Any]] = []
        self.compact_calls: list[dict[str, Any]] = []
        self.compact_result: dict[str, Any] = {
            "success": True,
            "messages_removed": 3,
            "summary": "summary",
        }
        self.compact_should_start = True

    def sync_agent_tools(self) -> None:
        self.synced_tools += 1

    def chat(self, message: str, **kwargs: Any) -> str:
        self.chat_calls.append({"message": message, **kwargs})
        return "sync response"

    async def astream(
        self, message: str, **kwargs: Any
    ) -> AsyncIterator[dict[str, Any]]:
        # Record the holder-turn callback as a presence flag so the exact
        # kwargs pins below stay comparable (the real value is a closure).
        # Deliberately NOT invoked: these tests pin the pre-buffer wire
        # shape; the tee/turn_started behavior is pinned in
        # test_turn_stream_buffer.py.
        kwargs["_on_turn_started"] = kwargs.get("_on_turn_started") is not None
        # Same presence-flag treatment: the route mints a random uuid per
        # turn (None on /resume), so pin "a string id was passed" instead of
        # the value.
        kwargs["_turn_user_message_id"] = isinstance(
            kwargs.get("_turn_user_message_id"), str
        )
        self.astream_calls.append({"message": message, **kwargs})
        yield {"type": "thinking", "content": "working"}
        yield {"type": "response", "content": "stream response"}

    async def compact_now(self, thread_id: str, user_id: str, *, on_started=None, priority=None):
        self.compact_calls.append(
            {"thread_id": thread_id, "user_id": user_id, "priority": priority}
        )
        if self.compact_should_start and on_started is not None:
            result = on_started()
            if inspect.isawaitable(result):
                await result
        return self.compact_result

    def get_context_stats(self, thread_id: str) -> dict[str, int | str]:
        return {"thread_id": thread_id, "estimated_tokens": 123}

    def _get_llm_config_for_thread(self, thread_id: str):
        # Mirror the real LLMConfig shape (both provider and model present);
        # None here means "inherit the settings default".
        return SimpleNamespace(provider=None, model=None)


def _chat_client(tmp_path: Path, api_client_builder):
    settings = api_client_builder.settings(tmp_path)
    agent = FakeChatAgent(tmp_path)
    client, token = api_client_builder.authenticated_client(
        agent,
        settings,
        user_id="alice",
    )
    return client, agent, token


def _sse_events(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(line.removeprefix("data: "))
        for line in body.splitlines()
        if line.startswith("data: ")
    ]


def test_chat_rejects_deleting_thread_without_claiming_it(tmp_path, api_client_builder):
    from nymeria.core.thread_lock_manager import begin_thread_deletion, end_thread_deletion

    client, agent, token = _chat_client(tmp_path, api_client_builder)
    thread_id = "being-deleted"
    begin_thread_deletion(thread_id)
    try:
        for endpoint in ("/chat", "/chat/sync"):
            response = client.post(endpoint, headers=api_client_builder.auth(token), json={
                "thread_id": thread_id, "message": "late prompt",
            })
            assert response.status_code == 409
            assert "Retry in a new thread" in response.json()["detail"]
            assert agent.accounts_repo.get_thread_owner(thread_id) is None
    finally:
        end_thread_deletion(thread_id)


def test_chat_sync_uses_authenticated_user_not_body_user_id(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    response = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={
            "message": "hello",
            "thread_id": "thread-sync",
            "user_id": "bob",
            "is_self_invoke": True,
            "trigger_override": "watchdog",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "response": "sync response",
        "thread_id": "thread-sync",
        "tool_call_count": 2,
        "suppress_reply": False,
        "sensitive_input": False,
    }
    assert agent.chat_calls == [
        {
            "message": "hello",
            "thread_id": "thread-sync",
            "user_id": "alice",
            "attachments": None,
            "images": None,
            "force_unsupported_attachments": False,
            "_is_self_invoke": True,
            "_trigger_override": "watchdog",
            "source": "user",
            "source_id": None,
            "source_label": "alice",
            # A self-invoke from an ordinary account is an API caller, never
            # the platform itself.
            "client": "api",
            "_resume_halted_turn": False,
            "_thread_epoch": get_thread_epoch("thread-sync"),
        }
    ]
    assert agent.accounts_repo.get_thread_owner("thread-sync") == "alice"


def test_chat_sync_runs_turn_off_event_loop(
    tmp_path: Path,
    api_client_builder,
):
    # The whole sync turn must dispatch via to_thread: running it inline in
    # the async endpoint would freeze every SSE stream and probe in the
    # process for the turn's duration.
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    on_loop: list[bool] = []
    original_chat = agent.chat

    def _recording_chat(message: str, **kwargs: Any) -> str:
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return original_chat(message, **kwargs)

    agent.chat = _recording_chat

    response = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "hello", "thread_id": "thread-off-loop"},
    )

    assert response.status_code == 200
    assert response.json()["response"] == "sync response"
    assert on_loop == [False]


def test_run_sync_turn_tool_count_is_per_thread_under_concurrency():
    # Two sync turns running concurrently on worker threads must each report
    # their own tool count. The barrier forces both turns' writes to land
    # before either read, which the legacy shared _last_chat_tool_calls
    # attribute cannot survive (last writer wins for both).
    import threading

    from nymeria.api.routers.chat import run_sync_turn_with_tool_count

    class StubAgent:
        def __init__(self) -> None:
            self._chat_turn_local = threading.local()
            self._last_chat_tool_calls = 0
            self._barrier = threading.Barrier(2)

        def chat(self, message: str, **kwargs: Any) -> str:
            count = int(message)
            self._chat_turn_local.tool_calls = count
            self._last_chat_tool_calls = count
            self._barrier.wait(timeout=5)
            return f"resp-{count}"

    agent = StubAgent()

    async def _scenario():
        return await asyncio.gather(
            asyncio.to_thread(run_sync_turn_with_tool_count, agent, "1"),
            asyncio.to_thread(run_sync_turn_with_tool_count, agent, "2"),
        )

    results = asyncio.run(_scenario())
    assert sorted(results) == [("resp-1", 1), ("resp-2", 2)]


def test_run_sync_turn_tool_count_falls_back_to_shared_attribute():
    # Agents without the per-thread metadata channel (test fakes, stubs)
    # still report via the legacy shared attribute.
    from nymeria.api.routers.chat import run_sync_turn_with_tool_count

    class LegacyAgent:
        _last_chat_tool_calls = 7

        def chat(self, message: str, **kwargs: Any) -> str:
            return "r"

    assert run_sync_turn_with_tool_count(LegacyAgent(), "m") == ("r", 7)


def test_startup_handler_resizes_default_executor(
    tmp_path: Path,
    api_client_builder,
):
    # create_api_app registers a startup handler that installs a right-sized
    # default executor (the stock one is only min(32, cores + 4) threads and
    # carries nearly all of the runtime's blocking work).
    settings = api_client_builder.settings(
        tmp_path, default_executor_max_workers=9
    )
    agent = FakeChatAgent(tmp_path)
    client = api_client_builder.client(agent, settings)

    handlers = [
        h
        for h in client.app.router.on_startup
        if getattr(h, "__name__", "") == "_resize_default_executor"
    ]
    assert len(handlers) == 1

    async def _scenario():
        import threading

        await handlers[0]()
        loop = asyncio.get_running_loop()
        name = await loop.run_in_executor(
            None, lambda: threading.current_thread().name
        )
        return name, loop._default_executor._max_workers

    name, max_workers = asyncio.run(_scenario())
    assert name.startswith("nym-default")
    assert max_workers == 9


def test_chat_stream_preserves_sse_shape_and_attachment_conversion(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token, **{"x-nymeria-client-id": "client-1"}),
        json={
            "message": "stream this",
            "thread_id": "thread-stream",
            "user_id": "bob",
            "attachments": [
                {
                    "file_type": "image",
                    "data_url": "data:image/png;base64,AAAA",
                    "mime_type": "image/png",
                    "file_name": None,
                }
            ],
            "images": [
                {
                    "data_url": "data:image/jpeg;base64,BBBB",
                    "mime_type": "image/jpeg",
                }
            ],
            "force_unsupported_attachments": True,
        },
    ) as response:
        body = "".join(response.iter_text())

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    events = _sse_events(body)
    assert events == [
        {"type": "thinking", "content": "working", "thread_id": "thread-stream"},
        {"type": "response", "content": "stream response", "thread_id": "thread-stream"},
        {
            "type": "done",
            "thread_id": "thread-stream",
            "context_stats": {
                "thread_id": "thread-stream",
                "estimated_tokens": 123,
            },
            "model": "fallback-model",
            "title": "Auto Title",
            "title_source": "auto",
        },
    ]
    assert agent.astream_calls == [
        {
            "message": "stream this",
            "thread_id": "thread-stream",
            "user_id": "alice",
            "attachments": [
                {
                    "file_type": "image",
                    "data_url": "data:image/png;base64,AAAA",
                    "mime_type": "image/png",
                    "file_name": "",
                }
            ],
            "images": [
                {
                    "data_url": "data:image/jpeg;base64,BBBB",
                    "mime_type": "image/jpeg",
                }
            ],
            "force_unsupported_attachments": True,
            "_is_self_invoke": False,
            "_trigger_override": None,
            "source": "user",
            "source_id": None,
            "source_label": "alice",
            "client": None,
            "_on_turn_started": True,
            "_resume_halted_turn": False,
            "_thread_epoch": get_thread_epoch("thread-stream"),
            "_turn_user_message_id": True,
        }
    ]
    assert agent.thread_metadata_manager.auto_title_calls == [
        ("alice", "thread-stream", "stream this")
    ]
    assert agent.accounts_repo.get_thread_owner("thread-stream") == "alice"


def test_chat_stream_compact_emits_status_only_after_compaction_starts(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    agent.compact_should_start = False
    agent.compact_result = {
        "success": False,
        "reason": "Not enough messages (1, need 4)",
    }

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/compact", "thread_id": "thread-compact"},
    ) as response:
        skipped_body = "".join(response.iter_text())

    skipped_events = _sse_events(skipped_body)
    assert response.status_code == 200
    assert not any(event["type"] == "compacting" for event in skipped_events)
    assert any(
        event["type"] == "response" and "Could not compact" in event["content"]
        for event in skipped_events
    )

    agent.compact_should_start = True
    agent.compact_result = {
        "success": True,
        "messages_removed": 5,
        "summary": "prior state",
    }

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/compact", "thread_id": "thread-compact"},
    ) as response:
        compacted_body = "".join(response.iter_text())

    compacted_events = _sse_events(compacted_body)
    assert response.status_code == 200
    assert compacted_events[0] == {
        "type": "compacting",
        "message": "Compacting thread context...",
        "thread_id": "thread-compact",
    }
    assert compacted_events[1]["type"] == "compacted"


def test_chat_stream_compact_forwards_focus_instruction(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    agent.compact_should_start = True
    agent.compact_result = {"success": True, "messages_removed": 2, "summary": "s"}

    # Trailing text after /compact steers the summary; original case preserved.
    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={
            "message": "/compact Keep the AuthFlow decisions",
            "thread_id": "thread-compact",
        },
    ) as response:
        _ = "".join(response.iter_text())
    assert response.status_code == 200
    assert agent.compact_calls[-1]["priority"] == "Keep the AuthFlow decisions"

    # Bare /compact carries no priority.
    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/compact", "thread_id": "thread-compact"},
    ) as response:
        _ = "".join(response.iter_text())
    assert agent.compact_calls[-1]["priority"] is None


def _quick_thread_id_from_events(events: list[dict[str, Any]]) -> str:
    for event in events:
        if event.get("type") == "dispatched":
            return event["target_thread_id"]
    raise AssertionError(f"no dispatched event in {events}")


def test_quick_stream_creates_temporary_thread_and_streams_inline(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/quick summarize the news", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())

    assert response.status_code == 200
    events = _sse_events(body)
    quick_id = _quick_thread_id_from_events(events)
    assert quick_id.startswith("spawned-quick-")

    # The turn runs on the fresh thread with the mention prefix stripped.
    assert agent.astream_calls == [
        {
            "message": "summarize the news",
            "thread_id": quick_id,
            "user_id": "alice",
            "attachments": None,
            "images": None,
            "force_unsupported_attachments": False,
            "_is_self_invoke": False,
            "_trigger_override": None,
            "source": "user",
            "source_id": None,
            "source_label": "alice",
            "client": None,
            "_on_turn_started": True,
            "_resume_halted_turn": False,
            "_thread_epoch": get_thread_epoch(quick_id),
            "_turn_user_message_id": True,
        }
    ]

    # Every streamed event is re-tagged to the caller thread (inline display),
    # while the dispatch envelope points at the fresh thread.
    dispatched = next(e for e in events if e["type"] == "dispatched")
    assert dispatched["thread_id"] == "caller-1"
    assert dispatched["target_thread_id"] == quick_id
    for event in events:
        if event["type"] in {"thinking", "response", "done"}:
            assert event["thread_id"] == "caller-1"

    # The continue-footer is a trailing response chunk, before done, that names
    # the fresh thread so the user can resume it.
    assert [e["type"] for e in events][-1] == "done"
    footer = events[-2]
    assert footer["type"] == "response"
    assert "Continue this thread" in footer["content"]
    assert quick_id in footer["content"]
    assert footer["thread_id"] == "caller-1"

    # The fresh thread persists as a temporary (idle-swept) thread owned by the
    # user; nothing runs on the caller thread.
    meta = agent.thread_metadata_manager.get_thread("alice", quick_id)
    assert meta is not None
    assert meta.platform_meta["lifetime"] == "temporary"
    assert meta.platform_meta["idle_timeout_hours"] == "24"
    assert meta.platform_meta["last_active_at"]
    assert agent.accounts_repo.get_thread_owner(quick_id) == "alice"
    assert all(call["thread_id"] == quick_id for call in agent.astream_calls)


def test_quick_stream_empty_prompt_errors_without_creating_thread(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/quick", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())

    assert response.status_code == 200
    events = _sse_events(body)
    assert any(
        e["type"] == "response" and "Usage: `/quick" in e["content"] for e in events
    )
    assert agent.astream_calls == []
    assert agent.thread_metadata_manager.threads == {}


def test_quick_sync_creates_thread_and_appends_footer(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    response = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "/quick hello there", "thread_id": "caller-1"},
    )

    assert response.status_code == 200
    data = response.json()
    quick_id = data["thread_id"]
    assert quick_id.startswith("spawned-quick-")
    assert data["response"].startswith("sync response")
    assert "Continue this thread" in data["response"]
    assert quick_id in data["response"]
    assert agent.chat_calls == [
        {
            "message": "hello there",
            "thread_id": quick_id,
            "user_id": "alice",
            "attachments": None,
            "images": None,
            "force_unsupported_attachments": False,
            "_is_self_invoke": False,
            "_trigger_override": None,
            "source": "user",
            "source_id": None,
            "source_label": "alice",
            "client": None,
            "_resume_halted_turn": False,
            "_thread_epoch": get_thread_epoch(quick_id),
        }
    ]
    meta = agent.thread_metadata_manager.get_thread("alice", quick_id)
    assert meta is not None
    assert meta.platform_meta["lifetime"] == "temporary"
    assert agent.accounts_repo.get_thread_owner(quick_id) == "alice"


def test_quick_sync_empty_prompt_errors(tmp_path: Path, api_client_builder):
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    response = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "/quick", "thread_id": "caller-1"},
    )

    assert response.status_code == 200
    assert "Usage: `/quick" in response.json()["response"]
    assert agent.chat_calls == []
    assert agent.thread_metadata_manager.threads == {}


def test_interactive_turn_on_temporary_spawned_thread_refreshes_idle_clock(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    # A temporary spawned thread with a stale activity timestamp.
    stale = "2000-01-01T00:00:00+00:00"
    agent.thread_metadata_manager.upsert_thread(
        "alice",
        "spawned-quick-existing",
        title="Quick query",
        title_source="auto",
        platform_meta={
            "lifetime": "temporary",
            "idle_timeout_hours": "24",
            "last_active_at": stale,
        },
    )

    # Continuing it with a normal (non-/quick) turn must reset the idle clock,
    # otherwise the sweep could reap an actively-used thread.
    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "keep going", "thread_id": "spawned-quick-existing"},
    ) as response:
        _ = "".join(response.iter_text())

    assert response.status_code == 200
    meta = agent.thread_metadata_manager.get_thread("alice", "spawned-quick-existing")
    assert meta is not None
    assert meta.platform_meta["last_active_at"] != stale
    assert meta.platform_meta["lifetime"] == "temporary"


# --- /done: one-shot DONE-hook arming (backlog #70) --------------------------

def _user_hooks(agent):
    """Alice's hooks minus the ever-present virtual system turn-metadata hook."""
    from nymeria.core.hook_manager import SYSTEM_HOOK_IDS
    return [h for h in agent.hook_manager.get_hooks("alice") if h.id not in SYSTEM_HOOK_IDS]

def test_done_stream_busy_arms_single_use_hook(tmp_path: Path, api_client_builder):
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    agent._thread_locks.busy_responses = [True, True]  # probe + race re-check

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/done check the tests", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())

    assert response.status_code == 200
    events = _sse_events(body)
    assert any(
        e["type"] == "response" and "Follow-up armed" in e["content"] for e in events
    )
    # No turn ran; the hook is stored, single-use, bound to the busy thread.
    assert agent.astream_calls == []
    (hook,) = _user_hooks(agent)
    assert hook.event == "done"
    assert hook.logic.text == "check the tests"
    assert hook.single_use is True
    assert hook.once is True
    assert hook.scope == "thread"
    assert hook.thread_id == "caller-1"
    assert hook.created_by == "user"


def test_done_stream_hooks_disabled_errors_without_arming(
    tmp_path: Path, api_client_builder
):
    # The DONE fire would never pick the hook up with the engine off, so
    # /done must fail honestly instead of acking a dead follow-up.
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    agent._thread_locks.busy_responses = [True, True]
    agent.settings.hooks_enabled = False

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/done check the tests", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())

    events = _sse_events(body)
    assert any(
        e["type"] == "response" and "hooks are disabled" in e["content"]
        for e in events
    )
    assert agent.astream_calls == []
    assert _user_hooks(agent) == []


def test_done_stream_idle_runs_prompt_now(tmp_path: Path, api_client_builder):
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    # No busy responses queued: the thread is idle (degenerate case).

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/done check the tests", "thread_id": "caller-1"},
    ) as response:
        "".join(response.iter_text())

    assert response.status_code == 200
    assert len(agent.astream_calls) == 1
    assert agent.astream_calls[0]["message"] == "check the tests"
    assert agent.astream_calls[0]["thread_id"] == "caller-1"
    assert _user_hooks(agent) == []


def test_done_stream_empty_prompt_is_usage_error(tmp_path: Path, api_client_builder):
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/done", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())

    events = _sse_events(body)
    assert any(
        e["type"] == "response" and "Usage: `/done" in e["content"] for e in events
    )
    assert agent.astream_calls == []
    assert _user_hooks(agent) == []


def test_done_stream_race_claimed_back_runs_now(tmp_path: Path, api_client_builder):
    # Turn ends between the busy probe and the create: the delete claim
    # succeeds (the hook never fired), so the prompt runs as a normal turn.
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    agent._thread_locks.busy_responses = [True, False]

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/done follow up", "thread_id": "caller-1"},
    ) as response:
        "".join(response.iter_text())

    assert len(agent.astream_calls) == 1
    assert agent.astream_calls[0]["message"] == "follow up"
    assert _user_hooks(agent) == []


def test_done_stream_race_already_fired_acks(
    tmp_path: Path, api_client_builder, monkeypatch
):
    # Turn ends AND the DONE fire consumes the hook before the re-check: the
    # delete claim fails, so the ack stands (the prompt already ran).
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    agent._thread_locks.busy_responses = [True, False]
    monkeypatch.setattr(agent.hook_manager, "delete_hook", lambda *a, **k: False)

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/done follow up", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())

    events = _sse_events(body)
    assert any(
        e["type"] == "response" and "Follow-up armed" in e["content"] for e in events
    )
    assert agent.astream_calls == []


def test_done_sync_parity(tmp_path: Path, api_client_builder):
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    # Busy: arm the hook, no turn.
    agent._thread_locks.busy_responses = [True, True]
    resp = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "/done wrap up", "thread_id": "caller-1"},
    )
    assert resp.status_code == 200
    assert "Follow-up armed" in resp.json()["response"]
    assert agent.chat_calls == []
    (hook,) = _user_hooks(agent)
    assert hook.single_use is True and hook.logic.text == "wrap up"

    # Idle: the prompt runs as a normal sync turn.
    agent.hook_manager.delete_hook("alice", hook.id)
    resp = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "/done wrap up", "thread_id": "caller-1"},
    )
    assert resp.status_code == 200
    assert len(agent.chat_calls) == 1
    assert agent.chat_calls[0]["message"] == "wrap up"


# --- chat_stream outcome vocabulary (backlog #132) ---------------------------


def _response_contents(body: str) -> list[str]:
    return [event["content"] for event in _sse_events(body) if event["type"] == "response"]


def test_chat_stream_command_failures_use_markdown_outcome_not_sentinel(
    tmp_path: Path, api_client_builder
):
    """These commands bypass the command dispatcher, so whatever they return
    reaches the user verbatim: a failure must carry the same ``**Error:**``
    artifact every surface already renders, never a raw sentinel (#132)."""
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    usage_markers = {
        "/quick": "Usage: `/quick",
        "/done": "Usage: `/done",
        "/orchestrate": "Usage: `/orchestrate",
    }
    for command, marker in usage_markers.items():
        with client.stream(
            "POST",
            "/chat",
            headers=api_client_builder.auth(token),
            json={"message": command, "thread_id": "caller-1"},
        ) as response:
            body = "".join(response.iter_text())
        contents = _response_contents(body)
        assert contents, command
        assert contents[0].startswith("**Error:** "), (command, contents[0])
        assert marker in contents[0], (command, contents[0])
        assert "[Error]" not in contents[0], (command, contents[0])

    # Relayed helper outcomes too: prepare_skill_slash_command returns a
    # plain body plus a bool, so the router must render the artifact itself
    # or a /skill failure would arrive with no outcome marker at all.
    for command, marker in (
        ("/skill", "Usage: `/skill <name> [prompt]`."),
        ("/kit", "Usage: `/kit <name> [ttl] [prompt]`."),
        ("/skill demo", "Skill manager unavailable."),
    ):
        with client.stream(
            "POST",
            "/chat",
            headers=api_client_builder.auth(token),
            json={"message": command, "thread_id": "caller-1"},
        ) as response:
            body = "".join(response.iter_text())
        (content,) = _response_contents(body)
        assert content == f"**Error:** {marker}", (command, content)
    assert agent.astream_calls == []

    # The busy-thread /continue refusal is the same vocabulary.
    agent._thread_locks.busy_responses = [True]
    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/continue", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())
    (resume_content,) = _response_contents(body)
    assert resume_content.startswith("**Error:** A turn is already running")
    assert "[Error]" not in resume_content


def test_chat_stream_command_readout_carries_no_outcome_artifact(
    tmp_path: Path, api_client_builder
):
    """A readout is not an outcome: the /done ack keeps its plain body, with
    neither a legacy ``[Info]:`` sentinel nor a success artifact (#132)."""
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    agent._thread_locks.busy_responses = [True, True]

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/done check the tests", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())

    (content,) = _response_contents(body)
    assert content.startswith("Follow-up armed:")
    assert "[Info]" not in content
    assert "**Done.**" not in content


def test_done_hooks_disabled_failure_uses_markdown_outcome(
    tmp_path: Path, api_client_builder
):
    """The other /done failure path (hooks off) is authored in the same
    vocabulary as the usage error (#132)."""
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    agent._thread_locks.busy_responses = [True, True]
    agent.settings.hooks_enabled = False

    resp = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "/done check the tests", "thread_id": "caller-1"},
    )

    assert resp.status_code == 200
    content = resp.json()["response"]
    assert content.startswith("**Error:** Lifecycle hooks are disabled")
    assert "[Error]" not in content
    assert _user_hooks(agent) == []


def test_slash_response_frame_carries_the_level(
    tmp_path: Path, api_client_builder
):
    """#144: the one-shot slash frame carries the authored ``level``
    alongside the rendered markdown (additive; lets a client style these
    outcomes without string matching). Error and info both pinned so the
    field provably tracks the outcome rather than a constant."""
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/quick", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())
    (frame,) = [e for e in _sse_events(body) if e["type"] == "response"]
    assert frame["level"] == "error"
    assert frame["content"].startswith("**Error:** Usage: `/quick")

    agent._thread_locks.busy_responses = [True, True]
    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/done check the tests", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())
    (frame,) = [e for e in _sse_events(body) if e["type"] == "response"]
    assert frame["level"] == "info"
    assert frame["content"].startswith("Follow-up armed:")


def test_skill_deactivation_relay_confirms_with_done_artifact(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#144 normalization: a real /skill deactivation renders the same
    ``**Done.**`` artifact the dispatcher gives every completed action (it
    used to arrive as a bare unstyled body), while the deactivation NO-OP
    ("was not active") stays an artifact-free info readout: the router
    renders whatever level the command layer authored
    (`SkillSlashResult.level`; the authoring itself is pinned in
    test_skill_kit_slash_commands.py)."""
    from nymeria.core import command_service as cs

    prepared = cs.SkillSlashResult(
        True, False, "Deactivated skill 'demo'.", "demo", level="success"
    )
    monkeypatch.setattr(
        cs, "prepare_skill_slash_command", lambda **kwargs: prepared
    )
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    def _stream_frame() -> dict[str, Any]:
        with client.stream(
            "POST",
            "/chat",
            headers=api_client_builder.auth(token),
            json={"message": "/skill demo off", "thread_id": "caller-1"},
        ) as response:
            body = "".join(response.iter_text())
        (frame,) = [e for e in _sse_events(body) if e["type"] == "response"]
        return frame

    frame = _stream_frame()
    assert frame["content"] == "**Done.** Deactivated skill 'demo'."
    assert frame["level"] == "success"

    # Sync parity: same helper, same level passthrough, ChatResponse body.
    resp = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "/skill demo off", "thread_id": "caller-1"},
    )
    assert resp.status_code == 200
    assert resp.json()["response"] == "**Done.** Deactivated skill 'demo'."

    # The no-op must NOT claim **Done.** (the #144 review catch): the CLI
    # turns that artifact into a checkmark glyph, which would be a lie.
    prepared = cs.SkillSlashResult(
        True, False, "Skill 'demo' was not active.", "demo", level="info"
    )
    frame = _stream_frame()
    assert frame["content"] == "Skill 'demo' was not active."
    assert frame["level"] == "info"
    assert agent.astream_calls == [] and agent.chat_calls == []


def test_orchestrate_clear_renders_the_authored_level(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#144 normalization, the third relayed-success site: /orchestrate
    clear renders deactivate_skill_kit's authored level (Done. on a real
    deactivation, bare info body on the no-op)."""
    from nymeria.core import command_service as cs

    outcome = ("success", "Skill kit 'orchestrate' deactivated.")
    monkeypatch.setattr(
        cs, "deactivate_skill_kit", lambda **kwargs: outcome
    )
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    def _frame() -> dict[str, Any]:
        with client.stream(
            "POST",
            "/chat",
            headers=api_client_builder.auth(token),
            json={"message": "/orchestrate clear", "thread_id": "caller-1"},
        ) as response:
            body = "".join(response.iter_text())
        (frame,) = [e for e in _sse_events(body) if e["type"] == "response"]
        return frame

    frame = _frame()
    assert frame["content"] == "**Done.** Skill kit 'orchestrate' deactivated."
    assert frame["level"] == "success"

    outcome = ("info", "Skill kit 'orchestrate' was not active.")
    frame = _frame()
    assert frame["content"] == "Skill kit 'orchestrate' was not active."
    assert frame["level"] == "info"
    assert agent.astream_calls == []


def test_goal_command_is_gone_and_reaches_the_agent_as_plain_text(
    tmp_path: Path, api_client_builder
):
    """The /goal subsystem was deleted. Nothing in the chat pipeline may
    still intercept the word: the line must fall through to a normal turn
    exactly as any other unregistered slash text does, with no supervisor
    spawn, no kit activation, and no usage banner."""
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    for message in ("/goal", "/goal ship the beta", "/goal status"):
        agent.astream_calls.clear()
        with client.stream(
            "POST",
            "/chat",
            headers=api_client_builder.auth(token),
            json={"message": message, "thread_id": "caller-1"},
        ) as response:
            body = "".join(response.iter_text())
        contents = _response_contents(body)
        # The old intercept answered inline and never ran a turn; now the
        # turn runs and the model sees the raw text.
        assert agent.astream_calls, message
        assert agent.astream_calls[0]["message"] == message
        assert contents == ["stream response"], (message, contents)


def test_command_catalog_has_no_goal_commands() -> None:
    """Behaviour 1: no `goal*` name, path, or alias survives the catalog, so
    /help cannot list one and the dispatcher cannot resolve one. The alias
    half matters on its own: the eight registrations each carried a flat
    `goal_*` bot spelling that resolves BEFORE the visibility gates."""
    from nymeria.core.command_service import CommandService

    service = CommandService()
    infos = service.list_commands(source=None, include_hidden=True)
    offenders = sorted(
        {
            token
            for info in infos
            for token in [info.name, ".".join(info.path), *info.aliases]
            if token == "goal" or token.startswith(("goal ", "goal.", "goal_"))
        }
    )
    assert offenders == [], offenders

    for spelling in (
        "goal",
        "goal status",
        "goal approve",
        "goal cancel",
        "goal clear",
        "goal pause",
        "goal resume",
        "goal edit",
        "goal_approve",
        "goal_status",
    ):
        assert service.find_command(spelling) is None, spelling


def test_continue_stream_busy_acks_error_without_queueing(
    tmp_path: Path, api_client_builder
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    agent._thread_locks.busy_responses = [True]

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/continue", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())

    assert response.status_code == 200
    events = _sse_events(body)
    assert any(
        e["type"] == "response" and "already running" in e["content"] for e in events
    )
    # /continue must never run or queue a turn on a busy thread.
    assert agent.astream_calls == []


def test_continue_stream_idle_runs_message_less_resume(
    tmp_path: Path, api_client_builder
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/continue", "thread_id": "caller-1"},
    ) as response:
        body = "".join(response.iter_text())

    assert response.status_code == 200
    assert len(agent.astream_calls) == 1
    call = agent.astream_calls[0]
    # Message-less resume: nothing is added to history, the agent-side
    # resume mode does the validation and re-drive.
    assert call["message"] == ""
    assert call["_resume_halted_turn"] is True
    assert call["thread_id"] == "caller-1"
    # A resume adds no HumanMessage, so no anchor id is minted (the
    # presence-flag in FakeChatAgent.astream records None as False).
    assert call["_turn_user_message_id"] is False
    # The streamed continuation still flows to the client.
    assert any(e["type"] == "response" for e in _sse_events(body))


def test_continue_sync_parity(tmp_path: Path, api_client_builder):
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    # Busy: explicit error, never queued.
    agent._thread_locks.busy_responses = [True]
    resp = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "/continue", "thread_id": "caller-1"},
    )
    assert resp.status_code == 200
    assert "already running" in resp.json()["response"]
    assert agent.chat_calls == []

    # Idle: the message-less resume runs as a sync turn.
    resp = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "/continue", "thread_id": "caller-1"},
    )
    assert resp.status_code == 200
    assert len(agent.chat_calls) == 1
    assert agent.chat_calls[0]["message"] == ""
    assert agent.chat_calls[0]["_resume_halted_turn"] is True


def test_a_bare_resume_from_an_older_client_still_re_drives_a_halted_turn(
    tmp_path: Path, api_client_builder
):
    """``/resume`` opens another thread wherever a command is dispatched,
    and the re-drive is ``/continue``. On THIS door a bare ``/resume`` is
    the Resume button of an app build from before the rename (the web
    bundle the backend serves, an installed desktop or phone app): it never
    meant "switch thread" here, and unread it reaches the model as text."""
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    with client.stream(
        "POST",
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/resume", "thread_id": "caller-1"},
    ) as response:
        "".join(response.iter_text())
    assert response.status_code == 200
    assert [call.get("_resume_halted_turn") for call in agent.astream_calls] == [True]

    resp = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "/resume", "thread_id": "caller-1"},
    )
    assert resp.status_code == 200
    assert [call.get("_resume_halted_turn") for call in agent.chat_calls] == [True]


def test_resume_with_a_thread_name_is_not_the_re_drive(tmp_path: Path, api_client_builder):
    """Only the bare word is the legacy button. ``/resume <thread>`` is the
    new command, which this door does not run and must not re-drive."""
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    resp = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "/resume release-notes", "thread_id": "caller-1"},
    )

    assert resp.status_code == 200
    assert not any(call.get("_resume_halted_turn") for call in agent.chat_calls)


# ---------------------------------------------------------------------------
# Interactive admission control (backlog #83)
# ---------------------------------------------------------------------------

import pytest  # noqa: E402

from nymeria.core.interactive_admission import (  # noqa: E402
    CAPACITY_DETAIL,
    get_interactive_turn_gate,
    reset_interactive_turn_gate_for_tests,
)


@pytest.fixture(autouse=True)
def _fresh_interactive_gate():
    """Isolate the process-global admission gate per test in this module."""
    reset_interactive_turn_gate_for_tests()
    yield
    reset_interactive_turn_gate_for_tests()


def _capacity_client(tmp_path: Path, api_client_builder, agent=None):
    settings = api_client_builder.settings(
        tmp_path, max_concurrent_interactive=1
    )
    agent = agent or FakeChatAgent(tmp_path)
    client, token = api_client_builder.authenticated_client(
        agent, settings, user_id="alice"
    )
    return client, agent, token


def test_chat_stream_sheds_429_at_interactive_capacity(
    tmp_path: Path, api_client_builder
):
    client, agent, token = _capacity_client(tmp_path, api_client_builder)
    held = get_interactive_turn_gate().try_acquire(1)
    assert held is not None

    response = client.post(
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "hello", "thread_id": "cap-1"},
    )

    # Shed BEFORE the SSE handshake: a plain HTTP 429 with the documented
    # string detail and the advisory Retry-After, and no turn was started.
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "10"
    assert response.json() == {"detail": CAPACITY_DETAIL}
    assert agent.astream_calls == []
    held.release()


def test_chat_sync_sheds_429_at_interactive_capacity(
    tmp_path: Path, api_client_builder
):
    client, agent, token = _capacity_client(tmp_path, api_client_builder)
    held = get_interactive_turn_gate().try_acquire(1)
    assert held is not None

    response = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "hello", "thread_id": "cap-sync"},
    )

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "10"
    assert response.json() == {"detail": CAPACITY_DETAIL}
    assert agent.chat_calls == []
    held.release()


def test_chat_stream_busy_thread_bypasses_capacity(
    tmp_path: Path, api_client_builder
):
    # A prompt aimed at a busy thread queues onto the running holder turn
    # (no new concurrency), so it must pass through even at the ceiling.
    client, agent, token = _capacity_client(tmp_path, api_client_builder)
    held = get_interactive_turn_gate().try_acquire(1)
    assert held is not None
    agent._thread_locks.busy_responses = [True]

    response = client.post(
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "hello", "thread_id": "busy-1"},
    )

    assert response.status_code == 200
    assert len(agent.astream_calls) == 1
    held.release()


def test_chat_stream_self_invoke_bypasses_capacity(
    tmp_path: Path, api_client_builder
):
    # Relay turns are bounded by max_concurrent_autonomous on the dispatch
    # side; the interactive ceiling must not double-count them.
    client, agent, token = _capacity_client(tmp_path, api_client_builder)
    held = get_interactive_turn_gate().try_acquire(1)
    assert held is not None

    response = client.post(
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "go", "thread_id": "relay-1", "is_self_invoke": True},
    )

    assert response.status_code == 200
    assert len(agent.astream_calls) == 1
    held.release()


def test_chat_stream_slot_freed_at_turn_end(tmp_path: Path, api_client_builder):
    # With limit=1, two sequential turns must both run: the first turn's
    # slot is released in the stream generator's finally.
    client, agent, token = _capacity_client(tmp_path, api_client_builder)

    for thread in ("seq-1", "seq-2"):
        response = client.post(
            "/chat",
            headers=api_client_builder.auth(token),
            json={"message": "hello", "thread_id": thread},
        )
        assert response.status_code == 200

    assert len(agent.astream_calls) == 2
    assert get_interactive_turn_gate().active == 0


def test_chat_stream_releases_slot_on_prompt_queued(
    tmp_path: Path, api_client_builder
):
    # An admitted request that loses the lock race becomes a queued prompt:
    # the route gives its slot back as soon as astream reports prompt_queued.
    # The fake embeds the gate's live count into the NEXT chunk, which the
    # route only sees after processing prompt_queued.
    class QueueProbeAgent(FakeChatAgent):
        async def astream(self, message: str, **kwargs: Any):
            yield {"type": "prompt_queued", "position": 1, "source": "user"}
            yield {
                "type": "response",
                "content": f"active={get_interactive_turn_gate().active}",
            }

    agent = QueueProbeAgent(tmp_path)
    client, agent, token = _capacity_client(
        tmp_path, api_client_builder, agent=agent
    )

    response = client.post(
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "hello", "thread_id": "race-1"},
    )

    assert response.status_code == 200
    events = _sse_events(response.text)
    probe = [e for e in events if e["type"] == "response"]
    assert probe and probe[0]["content"] == "active=0"
    assert get_interactive_turn_gate().active == 0


def test_chat_sync_admits_and_frees_slot(tmp_path: Path, api_client_builder):
    client, agent, token = _capacity_client(tmp_path, api_client_builder)

    for thread in ("s-1", "s-2"):
        response = client.post(
            "/chat/sync",
            headers=api_client_builder.auth(token),
            json={"message": "hello", "thread_id": thread},
        )
        assert response.status_code == 200

    assert len(agent.chat_calls) == 2
    assert get_interactive_turn_gate().active == 0


def _asgi_scope(path: str, token: str, body: bytes) -> dict[str, Any]:
    """Minimal ASGI HTTP scope for driving the app without a test client."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"authorization", f"Bearer {token}".encode()),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }


def test_chat_stream_disconnect_before_first_byte_frees_slot(
    tmp_path: Path, api_client_builder
):
    # A client that is already gone when the StreamingResponse starts can
    # cancel the response task before the SSE generator is ever iterated; a
    # never-started generator never runs its slot-releasing finally. The
    # weakref backstop must return the slot regardless of whether the
    # generator ran (normal finally), started-then-cancelled (GeneratorExit
    # finally), or never started (backstop on GC).
    import gc

    client, agent, token = _capacity_client(tmp_path, api_client_builder)
    app = client.app
    body = json.dumps({"message": "hello", "thread_id": "gone-1"}).encode()

    async def _scenario():
        delivered = {"body": False}

        async def receive():
            if not delivered["body"]:
                delivered["body"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        sent: list[dict[str, Any]] = []

        async def send(message):
            sent.append(message)

        await app(_asgi_scope("/chat", token, body), receive, send)
        # Force collection of any never-iterated generator, then let the
        # backstop's call_soon_threadsafe callback run.
        gc.collect()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return sent

    sent = asyncio.run(_scenario())
    assert sent and sent[0]["type"] == "http.response.start"
    assert get_interactive_turn_gate().active == 0


def test_chat_stream_bounded_wait_admits_when_slot_frees(
    tmp_path: Path, api_client_builder
):
    # End-to-end bounded-wait handoff on one loop (matching production's
    # single-loop runtime): with limit=1, a second request waits at admission
    # while the first turn runs, then admits when the first turn's slot is
    # released, instead of shedding.
    class SlowAgent(FakeChatAgent):
        def __init__(self, data_dir: Path) -> None:
            super().__init__(data_dir)
            self.gate_event: asyncio.Event | None = None

        async def astream(self, message: str, **kwargs: Any):
            yield {"type": "response", "content": "slow"}
            if self.gate_event is not None:
                await self.gate_event.wait()

    settings = api_client_builder.settings(
        tmp_path,
        max_concurrent_interactive=1,
        interactive_admission_wait_seconds=5.0,
    )
    agent = SlowAgent(tmp_path)
    client, token = api_client_builder.authenticated_client(
        agent, settings, user_id="alice"
    )
    app = client.app

    async def _post(payload: dict[str, Any]) -> list[dict[str, Any]]:
        body = json.dumps(payload).encode()
        delivered = {"body": False}

        async def receive():
            if not delivered["body"]:
                delivered["body"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()  # connected client: never disconnects

        sent: list[dict[str, Any]] = []

        async def send(message):
            sent.append(message)

        await app(_asgi_scope("/chat", token, body), receive, send)
        return sent

    async def _scenario():
        agent.gate_event = asyncio.Event()
        first = asyncio.create_task(_post({"message": "one", "thread_id": "bw-1"}))
        for _ in range(500):
            if get_interactive_turn_gate().active == 1:
                break
            await asyncio.sleep(0.01)
        assert get_interactive_turn_gate().active == 1

        second = asyncio.create_task(_post({"message": "two", "thread_id": "bw-2"}))
        await asyncio.sleep(0.05)  # let the second request reach the wait
        agent.gate_event.set()  # first turn finishes; slot hands off
        return await asyncio.wait_for(asyncio.gather(first, second), 10)

    first_sent, second_sent = asyncio.run(_scenario())
    assert first_sent[0]["status"] == 200
    assert second_sent[0]["status"] == 200
    assert get_interactive_turn_gate().active == 0


# ---------------------------------------------------------------------------
# Create-on-first-message refuses a non-canonical thread id (spec behavior 3)
# ---------------------------------------------------------------------------


def test_chat_refuses_non_canonical_new_thread_before_any_turn(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)

    sync = client.post(
        "/chat/sync",
        headers=headers,
        json={"message": "hello", "thread_id": "qa-collide/1"},
    )
    stream = client.post(
        "/chat",
        headers=headers,
        json={"message": "hello", "thread_id": "qa-collide/1"},
    )
    canonical = client.post(
        "/chat/sync",
        headers=headers,
        json={"message": "hello", "thread_id": "qa-collide1"},
    )

    assert sync.status_code == 400
    assert "stored as 'qa-collide1'" in sync.json()["detail"]
    assert "letters, digits, '-' and '_'" in sync.json()["detail"]
    assert stream.status_code == 400
    assert "stored as 'qa-collide1'" in stream.json()["detail"]
    assert agent.accounts_repo.get_thread_owner("qa-collide/1") is None
    assert agent.astream_calls == []
    assert canonical.status_code == 200
    assert [call["thread_id"] for call in agent.chat_calls] == ["qa-collide1"]
    assert agent.accounts_repo.get_thread_owner("qa-collide1") == "alice"


def test_chat_grandfathered_non_canonical_thread_still_runs(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    agent.accounts_repo.backfill_threads(["legacy.thread"], "alice")

    response = client.post(
        "/chat/sync",
        headers=api_client_builder.auth(token),
        json={"message": "hello", "thread_id": "legacy.thread"},
    )

    assert response.status_code == 200
    assert response.json()["thread_id"] == "legacy.thread"
    assert [call["thread_id"] for call in agent.chat_calls] == ["legacy.thread"]


def test_deleted_turn_cannot_recreate_metadata_by_auto_title(tmp_path, api_client_builder):
    from nymeria.core.thread_lock_manager import begin_thread_deletion, end_thread_deletion

    class DeletedAgent(FakeChatAgent):
        async def astream(self, message, **kwargs):
            thread_id = kwargs["thread_id"]
            begin_thread_deletion(thread_id)
            end_thread_deletion(thread_id)
            yield {"type": "error", "code": "thread_deleted", "content": "Retry in a new thread."}

    settings = api_client_builder.settings(tmp_path)
    agent = DeletedAgent(tmp_path)
    client, token = api_client_builder.authenticated_client(agent, settings, user_id="alice")
    response = client.post("/chat", headers=api_client_builder.auth(token),
                           json={"thread_id": "deleted-title", "message": "Rejected prompt"})
    assert '"code": "thread_deleted"' in response.text
    assert agent.thread_metadata_manager.auto_title_calls == []
    assert '"title": "Auto Title"' not in response.text


def _compact_while_busy(tmp_path, api_client_builder, *, refusal=None):
    settings = api_client_builder.settings(tmp_path)
    agent = FakeChatAgent(tmp_path)
    agent._thread_locks.lock_info = {"holder": "turn"}
    requests: list[tuple[str, bool, str | None]] = []

    def _request(thread_id, *, resume, focus=None):
        if refusal is not None:
            return refusal
        requests.append((thread_id, resume, focus))
        return None

    agent.request_turn_compaction = _request
    client, token = api_client_builder.authenticated_client(agent, settings, user_id="alice")
    response = client.post(
        "/chat",
        headers=api_client_builder.auth(token),
        json={"message": "/compact keep the auth decisions", "thread_id": "thread-busy"},
    )
    assert response.status_code == 200
    events = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]
    return agent, requests, events


def test_chat_stream_compact_on_a_processing_thread_is_handed_to_the_running_turn(
    tmp_path, api_client_builder
):
    """The desktop's `/compact` enters through the chat endpoint. Mid-turn it
    must never start a summary against the live turn (#258), and it no
    longer just refuses either: the running turn is asked to compact at its
    next safe point, with the user's focus text, and the user is told so."""
    agent, requests, events = _compact_while_busy(tmp_path, api_client_builder)

    assert requests == [("thread-busy", True, "keep the auth decisions")]
    assert [event["type"] for event in events] == ["response", "done"]
    assert events[0]["content"].startswith("Compaction scheduled. The running turn compacts")
    assert events[1]["thread_id"] == "thread-busy"
    # Nothing was compacted by this request itself, and no turn was started.
    assert agent.compact_calls == []
    assert agent.astream_calls == []


def test_chat_stream_compact_says_why_when_the_running_turn_cannot_take_it(
    tmp_path, api_client_builder
):
    from nymeria.core.agent_compaction import COMPACT_BUSY_MESSAGE

    agent, requests, events = _compact_while_busy(
        tmp_path,
        api_client_builder,
        refusal="a compaction is already running on this thread.",
    )

    assert events[0]["content"] == (
        f"{COMPACT_BUSY_MESSAGE}: a compaction is already running on this thread."
    )
    assert agent.compact_calls == [] and agent.astream_calls == []


def test_errored_first_turn_still_leaves_a_metadata_row(tmp_path, api_client_builder):
    """A turn that errors skips auto-title (there is nothing to title from) but
    the thread now exists, so it gets its default row: without one it was
    invisible to /thread list and every by-name command (#272). A clean turn
    keeps taking the title path and never the ensure path."""

    class ErroringAgent(FakeChatAgent):
        async def astream(self, message, **kwargs):
            yield {"type": "error", "code": "provider_error", "content": "upstream 500"}

    settings = api_client_builder.settings(tmp_path)
    agent = ErroringAgent(tmp_path)
    client, token = api_client_builder.authenticated_client(agent, settings, user_id="alice")
    response = client.post(
        "/chat", headers=api_client_builder.auth(token),
        json={"thread_id": "errored-first", "message": "hello"},
    )
    assert '"provider_error"' in response.text
    assert agent.thread_metadata_manager.auto_title_calls == []
    assert agent.thread_metadata_manager.ensure_thread_calls == [("alice", "errored-first")]

    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    clean = FakeChatAgent(clean_dir)
    client, token = api_client_builder.authenticated_client(
        clean, api_client_builder.settings(clean_dir), user_id="bob"
    )
    client.post(
        "/chat", headers=api_client_builder.auth(token),
        json={"thread_id": "clean-first", "message": "hello"},
    )
    assert clean.thread_metadata_manager.auto_title_calls == [("bob", "clean-first", "hello")]
    assert clean.thread_metadata_manager.ensure_thread_calls == []


# ---------------------------------------------------------------------------
# A command that carries a secret never becomes a turn
# ---------------------------------------------------------------------------

_TYPED_SECRET = "sk-live-do-not-leak-7731"


def _post_chat(client, headers, door: str, message: str, thread_id: str) -> dict[str, Any]:
    """Send ``message`` through one chat door; return the reply as
    ``{"content", "sensitive_input", "level"}`` whichever door it was."""
    payload = {"message": message, "thread_id": thread_id}
    if door == "sync":
        response = client.post("/chat/sync", headers=headers, json=payload)
        assert response.status_code == 200
        data = response.json()
        return {
            "content": data["response"],
            "sensitive_input": data["sensitive_input"],
            "frames": 1,
        }
    with client.stream("POST", "/chat", headers=headers, json=payload) as response:
        body = "".join(response.iter_text())
    assert response.status_code == 200
    events = _sse_events(body)
    replies = [e for e in events if e["type"] == "response"]
    assert [e["type"] for e in events] == ["response", "done"], events
    return {
        "content": replies[0]["content"],
        "sensitive_input": replies[0].get("sensitive_input", False),
        "frames": len(replies),
        "level": replies[0]["level"],
    }


def _assert_no_turn_ran(agent) -> None:
    assert agent.astream_calls == []
    assert agent.chat_calls == []


def _assert_no_turn(agent) -> None:
    _assert_no_turn_ran(agent)
    assert agent.thread_metadata_manager.threads == {}
    assert agent.thread_metadata_manager.auto_title_calls == []
    assert _user_hooks(agent) == []


@pytest.mark.parametrize("door", ["stream", "sync"])
@pytest.mark.parametrize(
    "message",
    [
        f"/auth set K7Q2 {_TYPED_SECRET}",
        f"  /AUTH SET K7Q2 {_TYPED_SECRET}",
        f"/auth test K7Q2 {_TYPED_SECRET}",
        # A mistyped subcommand still has the secret in it.
        f"/auth sett K7Q2 {_TYPED_SECRET}",
        # The prompt of a wrapper runs as a turn too, split on any
        # whitespace exactly as the wrapper's own intercept splits it.
        f"/quick /auth set K7Q2 {_TYPED_SECRET}",
        f"/done /auth set K7Q2 {_TYPED_SECRET}",
        f"/quick\t/auth set K7Q2 {_TYPED_SECRET}",
        f"/quick\n/auth set K7Q2 {_TYPED_SECRET}",
        f"/done\t/auth set K7Q2 {_TYPED_SECRET}",
        f"/quick /done /auth set K7Q2 {_TYPED_SECRET}",
        # A value handed to the wrong member of the family is still a value.
        f"/auth show K7Q2 {_TYPED_SECRET}",
        f"/auth deny K7Q2 {_TYPED_SECRET}",
        f"/auth K7Q2 {_TYPED_SECRET}",
        # Any argument to any command of the family: nothing here is worth
        # a model turn, and what follows the code could be anything.
        "/auth show K7Q2",
        # A chat app's own spelling of the command.
        f"/auth@NymeriaBot set K7Q2 {_TYPED_SECRET}",
        f"!auth set K7Q2 {_TYPED_SECRET}",
        # The same spellings on the wrapper in front of it.
        f"/quick@NymeriaBot /auth set K7Q2 {_TYPED_SECRET}",
        f"/done@NymeriaBot /auth set K7Q2 {_TYPED_SECRET}",
        f"!quick /auth set K7Q2 {_TYPED_SECRET}",
        f"!quick !auth set K7Q2 {_TYPED_SECRET}",
        # A thread mention between the wrapper and the command, and one that
        # names no thread (so nothing was dispatched before the check).
        f"/quick @work /auth set K7Q2 {_TYPED_SECRET}",
        f"@no-such-thread-here /auth set K7Q2 {_TYPED_SECRET}",
        # Other commands that hand their tail on to the model.
        f"/compact /auth set K7Q2 {_TYPED_SECRET}",
        f"/resume /auth set K7Q2 {_TYPED_SECRET}",
        # Spaces and characters a keyboard, a phone or a paste puts there.
        f"/auth\u00a0set K7Q2 {_TYPED_SECRET}",
        f"/auth\u3000set K7Q2 {_TYPED_SECRET}",
        f"\u200b/auth set K7Q2 {_TYPED_SECRET}",
        f"\uff0fauth set K7Q2 {_TYPED_SECRET}",
        # Copied with the markdown the instruction was shown in.
        f"`/auth set K7Q2 {_TYPED_SECRET}`",
        f"`/auth` set K7Q2 {_TYPED_SECRET}",
        f"> /auth set K7Q2 {_TYPED_SECRET}",
        # On a later line: under the line a relay adds to name the sender,
        # or under a sentence of the person's own.
        f"[Message from Alice]\n/auth set K7Q2 {_TYPED_SECRET}",
        f"[Message from Alice]\n`/auth set K7Q2 {_TYPED_SECRET}`",
        f"here is the key you asked for\n\n/auth set K7Q2 {_TYPED_SECRET}",
        # However far down: there is no line after which nobody looks.
        "x\n" * 300 + f"/auth set K7Q2 {_TYPED_SECRET}",
        # More of what a chat app or a paste puts in front of a command.
        f"- /auth set K7Q2 {_TYPED_SECRET}",
        f"**/auth set K7Q2 {_TYPED_SECRET}**",
        f"||/auth set K7Q2 {_TYPED_SECRET}||",
        f'"/auth set K7Q2 {_TYPED_SECRET}"',
        f"\\/auth set K7Q2 {_TYPED_SECRET}",
        f"<@123456789> /auth set K7Q2 {_TYPED_SECRET}",
        f"<at>Nymeria Bot</at> /auth set K7Q2 {_TYPED_SECRET}",
        f"&gt; !auth set K7Q2 {_TYPED_SECRET}",
        f"@a @b @c @d @e @f @g @h @i /auth set K7Q2 {_TYPED_SECRET}",
    ],
)
def test_a_secret_carrying_command_sent_as_chat_is_refused_not_run(
    tmp_path: Path, api_client_builder, caplog, door, message
):
    """The chat door runs model turns. A line that is really `/auth set
    CODE <key>` must not become one: no turn, no thread, no title, no hook,
    and the key in no log line or reply."""
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    agent._thread_locks.busy_responses = [True, True]  # /done would arm a hook

    with caplog.at_level("DEBUG"):
        reply = _post_chat(client, api_client_builder.auth(token), door, message, "caller-1")

    _assert_no_turn(agent)
    assert reply["sensitive_input"] is True
    assert "not passed to the assistant" in reply["content"]
    assert "`/auth" in reply["content"]
    assert _TYPED_SECRET not in reply["content"]
    assert _TYPED_SECRET not in caplog.text
    assert "K7Q2" not in caplog.text


@pytest.mark.parametrize("door", ["stream", "sync"])
@pytest.mark.parametrize(
    "message",
    [
        "/auth",  # lists requests elsewhere; here it is just text
        "/auth list",
        "/tools list core",
        "!important: read this",
        "how do I use /auth set K7Q2 with my key?",
        "auth set K7Q2 some words",
        "/done check the tests",
        # Leading tokens that are walked past and lead nowhere.
        "/home/alice/notes.txt summarise this file",
        "> a quoted line, then my question",
        "`pip install` fails, why?",
        "/help auth set",
        "two lines\nand /auth set K7Q2 in the middle of the second",
        # A command's arguments end with its line: what is written under it
        # is the person talking.
        "/env show\nwhat does this output mean?",
        "/auth list\nthanks",
        "/tools list\n/auth list\nwhich is which?",
    ],
)
def test_messages_without_a_secret_still_run_as_turns(
    tmp_path: Path, api_client_builder, door, message
):
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    payload = {"message": message, "thread_id": "caller-1"}
    if door == "sync":
        response = client.post("/chat/sync", headers=api_client_builder.auth(token), json=payload)
        assert response.json()["sensitive_input"] is False
        assert len(agent.chat_calls) == 1
    else:
        with client.stream(
            "POST", "/chat", headers=api_client_builder.auth(token), json=payload
        ) as response:
            body = "".join(response.iter_text())
        assert all("sensitive_input" not in e for e in _sse_events(body))
        assert len(agent.astream_calls) == 1


def test_an_alias_for_a_secret_carrying_command_is_refused_too(tmp_path, api_client_builder):
    from nymeria.core.user_aliases import get_user_aliases_repo

    client, agent, token = _chat_client(tmp_path, api_client_builder)
    get_user_aliases_repo().create_alias(
        user_id="alice",
        name="key",
        command_id="auth set",
        tokens=("auth", "set"),
        author_actor="user",
    )

    reply = _post_chat(
        client, api_client_builder.auth(token), "stream", f"/key K7Q2 {_TYPED_SECRET}", "caller-1"
    )

    _assert_no_turn(agent)
    assert reply["sensitive_input"] is True
    assert "`/auth set`" in reply["content"]


@pytest.mark.parametrize("door", ["stream", "sync"])
@pytest.mark.parametrize(
    "message",
    [
        f"/triggers create Deploy alert --secret {_TYPED_SECRET}",
        f"/triggers add Deploy alert --secret {_TYPED_SECRET}",
        f"/triggers edit a1b2c3d4 source_config='{{\"secret\": \"{_TYPED_SECRET}\"}}'",
        # The family rule: any argument to any member of it.
        f"/triggers test {_TYPED_SECRET}",
    ],
    ids=["create", "old-spelling", "edit", "sibling"],
)
def test_a_trigger_command_with_arguments_sent_as_chat_is_refused_not_run(
    tmp_path: Path, api_client_builder, caplog, door, message
):
    """A webhook secret typed after `/triggers` is a credential the user
    chose: the chat door refuses the line like `/auth set`."""
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    with caplog.at_level("DEBUG"):
        reply = _post_chat(client, api_client_builder.auth(token), door, message, "caller-1")

    _assert_no_turn(agent)
    assert reply["sensitive_input"] is True
    assert "not passed to the assistant" in reply["content"]
    assert "`/triggers" in reply["content"]
    assert _TYPED_SECRET not in reply["content"]
    assert _TYPED_SECRET not in caplog.text


def test_a_shared_chat_refusal_says_how_to_replace_a_secret_the_user_chose():
    """A trigger's secret has no provider to rotate it with: the shared-chat
    warning names both kinds of replacement."""
    from nymeria.api.routers.chat import _secret_command_refusal
    from nymeria.core.accounts import AuthenticatedUser

    user = AuthenticatedUser(id="alice", email="a@example.com", display_name="A", role="user")
    refusal = _secret_command_refusal(
        f"/triggers create Hook --secret {_TYPED_SECRET}", user=user, thread_id="discord_111_222"
    )

    assert refusal is not None
    assert "Treat it as exposed and replace it" in refusal
    assert "a secret you chose (a trigger's) with a new one" in refusal
    assert _TYPED_SECRET not in refusal


@pytest.mark.parametrize(
    ("origin", "warned"),
    [
        # `/quick ...` or `@thread ...` typed in a group runs elsewhere, but
        # the line was typed where the bot relayed it from.
        ({"platform": "telegram", "channel_id": "-100777", "message_id": "9"}, True),
        ({"platform": "telegram", "channel_id": "4242", "message_id": "9"}, False),
        # No other platform's chat id says whether it is one-to-one.
        ({"platform": "discord", "channel_id": "222", "message_id": "9"}, True),
        (None, False),
    ],
)
def test_the_refusal_judges_exposure_by_the_chat_the_line_was_typed_in(origin, warned):
    from nymeria.api.routers.chat import _secret_command_refusal

    user = SimpleNamespace(id="alice", role="user", via_act_as=True)
    refusal = _secret_command_refusal(
        f"/auth set K7Q2 {_TYPED_SECRET}",
        user=user,
        thread_id="caller-1",
        platform_origin=SimpleNamespace(**origin) if origin else None,
    )
    assert refusal is not None
    assert ("Treat it as exposed" in refusal) is warned


@pytest.mark.parametrize(
    ("thread_id", "warned"),
    [
        ("discord_111_222", True),  # a server channel: everyone saw it
        ("telegram_-100777", True),
        ("discord_dm_333", False),
        ("telegram_4242", False),
        ("caller-1", False),
    ],
)
def test_the_refusal_says_the_value_is_exposed_only_in_a_shared_chat(thread_id, warned):
    from nymeria.api.routers.chat import _secret_command_refusal

    user = SimpleNamespace(id="alice", role="user", via_act_as=False)
    refusal = _secret_command_refusal(
        f"/auth set K7Q2 {_TYPED_SECRET}", user=user, thread_id=thread_id
    )
    assert refusal is not None
    assert ("Treat it as exposed" in refusal) is warned
    assert _TYPED_SECRET not in refusal


@pytest.mark.parametrize("door", ["stream", "sync"])
@pytest.mark.parametrize(
    ("typed_in", "dispatched_to", "warned"),
    [
        # `@work /auth set ...` typed in a server channel: the room saw it,
        # whatever the thread it names looks like.
        ("discord_111_222", "work", True),
        # Typed privately at a thread that is itself a shared chat: nobody
        # else saw the line.
        ("caller-1", "discord_111_222", False),
    ],
)
def test_a_dispatched_secret_command_is_judged_by_where_it_was_typed(
    tmp_path: Path, api_client_builder, monkeypatch, door, typed_in, dispatched_to, warned
):
    import nymeria.api.routers.chat as chat_mod
    from nymeria.core.mention import MentionTarget

    line = f"/auth set K7Q2 {_TYPED_SECRET}"

    def _resolve(message, **_kwargs):
        if not message.startswith("@"):
            return None
        return MentionTarget(
            thread_id=dispatched_to, title="Target", reference="target", message=line
        )

    monkeypatch.setattr(chat_mod, "resolve_thread_mention", _resolve)
    client, agent, _ = _chat_client(tmp_path, api_client_builder)
    # A bot relays for its users: only such a caller can reach a shared chat.
    agent.accounts_repo.create_user("bot", "bot@example.com", "Bot", role="admin")
    headers = api_client_builder.auth(
        agent.accounts_repo.issue_token("bot"), **{"X-Nymeria-Act-As": "alice"}
    )

    reply = _post_chat(client, headers, door, f"@target {line}", typed_in)

    _assert_no_turn_ran(agent)
    assert "not passed to the assistant" in reply["content"]
    assert ("Treat it as exposed" in reply["content"]) is warned


@pytest.mark.parametrize("door", ["stream", "sync"])
def test_a_dispatched_turn_is_recorded_as_shown_where_it_was_typed(
    tmp_path: Path, api_client_builder, monkeypatch, door
):
    """`@work ...` typed in a server channel runs on `work` and is answered
    in the channel. While that turn runs, a tool asking "who can read this
    turn?" must get the channel's answer; afterwards nothing is remembered."""
    import nymeria.api.routers.chat as chat_mod
    from nymeria.core.credential_requests import resolve_origin
    from nymeria.core.mention import MentionTarget
    from nymeria.core.turn_render import turn_render_targets

    def shared(thread_id: str) -> bool:
        return resolve_origin(thread_id, targets=turn_render_targets(thread_id)).shared_space

    during: list[bool] = []

    class Agent(FakeChatAgent):
        def chat(self, message: str, **kwargs: Any) -> str:
            during.append(shared(kwargs["thread_id"]))
            return super().chat(message, **kwargs)

        async def astream(self, message: str, **kwargs: Any):
            kwargs["_on_turn_started"]()
            during.append(shared(kwargs["thread_id"]))
            yield {"type": "response", "content": "stream response"}

    monkeypatch.setattr(
        chat_mod,
        "resolve_thread_mention",
        lambda message, **_kwargs: MentionTarget(
            thread_id="work", title="Work", reference="work", message="hello"
        )
        if message.startswith("@")
        else None,
    )
    agent = Agent(tmp_path)
    client, _ = api_client_builder.authenticated_client(
        agent, api_client_builder.settings(tmp_path), user_id="alice"
    )
    agent.accounts_repo.create_user("bot", "bot@example.com", "Bot", role="admin")
    headers = api_client_builder.auth(
        agent.accounts_repo.issue_token("bot"), **{"X-Nymeria-Act-As": "alice"}
    )
    payload = {"message": "@work hello", "thread_id": "discord_111_222"}

    assert shared("work") is False
    if door == "sync":
        assert client.post("/chat/sync", headers=headers, json=payload).status_code == 200
    else:
        with client.stream("POST", "/chat", headers=headers, json=payload) as response:
            "".join(response.iter_text())
        assert response.status_code == 200

    assert during == [True]
    assert turn_render_targets("work") == ()


# -- @thread requests answered through notify (2026-12-01) -------------------


def _dispatch_to_work(monkeypatch, bound: list[str]):
    """Resolve `@work ...` to thread `work`; record notify-binding calls."""
    import nymeria.api.routers.chat as chat_mod
    from nymeria.core import user_requests
    from nymeria.core.mention import MentionTarget

    def _resolve(message, **_kwargs):
        if not message.startswith("@work "):
            return None
        return MentionTarget(
            thread_id="work", title="Work", reference="work",
            message=message.removeprefix("@work "),
        )

    monkeypatch.setattr(chat_mod, "resolve_thread_mention", _resolve)
    monkeypatch.setattr(
        user_requests, "ensure_notify_bound",
        lambda _agent, user_id, thread_id: bound.append(f"{user_id}:{thread_id}") or False,
    )


def _request_id(message: str) -> str:
    import re

    match = re.search(r'request_id="(ureq-[0-9a-f]+)"', message)
    assert match, message
    return match.group(1)


def _bot_headers(agent, api_client_builder):
    agent.accounts_repo.create_user("bot", "bot@example.com", "Bot", role="admin")
    return api_client_builder.auth(
        agent.accounts_repo.issue_token("bot"), **{"X-Nymeria-Act-As": "alice"}
    )


def test_an_at_dispatch_tells_the_thread_to_answer_with_notify_and_records_the_origin(
    tmp_path: Path, api_client_builder, monkeypatch
):
    from nymeria.core import user_requests

    bound: list[str] = []
    _dispatch_to_work(monkeypatch, bound)
    client, agent, _token = _chat_client(tmp_path, api_client_builder)
    headers = _bot_headers(agent, api_client_builder)

    with client.stream(
        "POST", "/chat", headers=headers,
        json={
            "message": "@work why did it fire?", "thread_id": "telegram_111",
            "platform_origin": {"platform": "telegram", "channel_id": "111",
                                "message_id": "9", "kind": "message"},
        },
    ) as response:
        events = _sse_events("".join(response.iter_text()))

    assert response.status_code == 200
    assert any(e["type"] == "dispatched" for e in events)
    (call,) = agent.astream_calls
    assert call["thread_id"] == "work"
    assert call["message"].startswith("[User Request]\n")
    assert call["message"].endswith("[/User Request]\n\nwhy did it fire?")
    request, reason = user_requests.lookup_for(
        _request_id(call["message"]), user_id="alice", thread_id="work",
    )
    assert reason == ""
    assert request is not None
    assert (request.origin_thread_id, request.origin_platform) == ("telegram_111", "telegram")
    assert bound == ["alice:work"]


def test_a_plain_message_carries_no_request_block(
    tmp_path: Path, api_client_builder, monkeypatch
):
    bound: list[str] = []
    _dispatch_to_work(monkeypatch, bound)
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    with client.stream(
        "POST", "/chat", headers=api_client_builder.auth(token),
        json={"message": "@nobody hello", "thread_id": "caller-1"},
    ) as response:
        "".join(response.iter_text())

    (call,) = agent.astream_calls
    assert (call["thread_id"], call["message"]) == ("caller-1", "@nobody hello")
    assert bound == []


def test_sync_dispatch_gets_the_same_request_block(
    tmp_path: Path, api_client_builder, monkeypatch
):
    from nymeria.core import user_requests

    bound: list[str] = []
    _dispatch_to_work(monkeypatch, bound)
    client, agent, _token = _chat_client(tmp_path, api_client_builder)

    response = client.post(
        "/chat/sync", headers=_bot_headers(agent, api_client_builder),
        json={
            "message": "@work status?", "thread_id": "discord_dm_5",
            "platform_origin": {"platform": "discord", "channel_id": "5",
                                "message_id": "7", "kind": "message"},
        },
    )

    assert response.status_code == 200
    (call,) = agent.chat_calls
    assert call["thread_id"] == "work"
    assert call["message"].startswith("[User Request]\n")
    assert call["message"].endswith("status?")
    assert "from Discord" in call["message"]
    request, _ = user_requests.lookup_for(
        _request_id(call["message"]), user_id="alice", thread_id="work",
    )
    assert request is not None and request.origin_thread_id == "discord_dm_5"
    assert bound == ["alice:work"]


@pytest.mark.parametrize("door", ["stream", "sync"])
@pytest.mark.parametrize("platform", [None, "slack"])
def test_an_origin_that_renders_the_stream_gets_no_request(
    tmp_path: Path, api_client_builder, monkeypatch, door, platform
):
    """Desktop, CLI and MCP (no platform) and Slack/Teams/WhatsApp/Twitch
    render the dispatched stream, so the thread is NOT told the user sees
    only notify: no block, no record, notify left alone."""
    bound: list[str] = []
    _dispatch_to_work(monkeypatch, bound)
    client, agent, _token = _chat_client(tmp_path, api_client_builder)
    payload: dict[str, Any] = {"message": "@work status?", "thread_id": "desk-1"}
    if platform:
        payload["platform_origin"] = {"platform": platform, "channel_id": "c",
                                      "message_id": "m", "kind": "message"}
    headers = _bot_headers(agent, api_client_builder)

    if door == "sync":
        assert client.post("/chat/sync", headers=headers, json=payload).status_code == 200
        (call,) = agent.chat_calls
    else:
        with client.stream("POST", "/chat", headers=headers, json=payload) as response:
            "".join(response.iter_text())
        (call,) = agent.astream_calls

    assert (call["thread_id"], call["message"]) == ("work", "status?")
    assert bound == []
    assert not any(user_requests_dir(tmp_path).glob("*.json"))


def user_requests_dir(_tmp_path: Path) -> Path:
    from nymeria.core import user_requests

    return user_requests._STORE.dir()


@pytest.mark.parametrize("door", ["stream", "sync"])
def test_a_secret_in_a_router_chat_is_refused_as_sensitive_not_as_unaddressed(
    tmp_path: Path, api_client_builder, monkeypatch, door
):
    _dispatch_to_work(monkeypatch, [])
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    payload = {"message": f"/auth set K7Q2 {_TYPED_SECRET}", "thread_id": "telegram_111",
               "require_mention": True}

    if door == "sync":
        data = client.post("/chat/sync", headers=api_client_builder.auth(token), json=payload).json()
        assert data["sensitive_input"] is True
        assert "Nothing was sent" not in data["response"]
    else:
        with client.stream("POST", "/chat", headers=api_client_builder.auth(token), json=payload) as r:
            events = _sse_events("".join(r.iter_text()))
        assert events[0].get("sensitive_input") is True
        assert all(e.get("code") != "mention_required" for e in events)
    _assert_no_turn_ran(agent)


@pytest.mark.parametrize("text", ["hello there", "@nobody hello"])
def test_require_mention_refuses_a_message_that_addresses_no_thread(
    tmp_path: Path, api_client_builder, monkeypatch, text
):
    _dispatch_to_work(monkeypatch, [])
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    with client.stream(
        "POST", "/chat", headers=api_client_builder.auth(token),
        json={"message": text, "thread_id": "telegram_111", "require_mention": True},
    ) as response:
        events = _sse_events("".join(response.iter_text()))

    assert [e["type"] for e in events] == ["error", "done"]
    assert events[0]["code"] == "mention_required"
    assert "Nothing was sent" in events[0]["content"]
    assert events[1]["status"] == "error"
    assert agent.astream_calls == []

    sync = client.post(
        "/chat/sync", headers=api_client_builder.auth(token),
        json={"message": text, "thread_id": "telegram_111", "require_mention": True},
    )
    assert sync.status_code == 200
    assert "Nothing was sent" in sync.json()["response"]
    assert agent.chat_calls == []


def test_require_mention_lets_a_resolved_mention_through(
    tmp_path: Path, api_client_builder, monkeypatch
):
    _dispatch_to_work(monkeypatch, [])
    client, agent, token = _chat_client(tmp_path, api_client_builder)

    with client.stream(
        "POST", "/chat", headers=api_client_builder.auth(token),
        json={"message": "@work go", "thread_id": "telegram_111", "require_mention": True},
    ) as response:
        "".join(response.iter_text())

    (call,) = agent.astream_calls
    assert call["thread_id"] == "work"
    assert call["message"].endswith("go")


def test_sync_quick_after_a_mention_records_no_request(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """`@work /quick ...` answers inline from a throwaway thread on both
    doors: no request, no notify bind on the quick thread."""
    bound: list[str] = []
    _dispatch_to_work(monkeypatch, bound)
    client, agent, _token = _chat_client(tmp_path, api_client_builder)

    response = client.post(
        "/chat/sync", headers=_bot_headers(agent, api_client_builder),
        json={
            "message": "@work /quick what time is it", "thread_id": "telegram_111",
            "platform_origin": {"platform": "telegram", "channel_id": "111",
                                "message_id": "9", "kind": "message"},
        },
    )

    assert response.status_code == 200
    (call,) = agent.chat_calls
    assert call["message"] == "what time is it"
    assert bound == []


@pytest.mark.parametrize("door", ["stream", "sync"])
@pytest.mark.parametrize("spelling", ["/btw", "/side"])
def test_an_alias_of_quick_runs_as_quick_not_as_text(
    tmp_path: Path, api_client_builder, door: str, spelling: str
):
    """The chat-stream commands are matched by canonical word here, so an
    alias (``/btw``, ``/side``) has to be respelled first. Before that it
    reached the model as text, on the caller's thread."""
    client, agent, token = _chat_client(tmp_path, api_client_builder)
    payload = {"message": f"{spelling} hello there", "thread_id": "caller-1"}

    if door == "sync":
        response = client.post("/chat/sync", headers=api_client_builder.auth(token), json=payload)
        assert response.status_code == 200
        calls = agent.chat_calls
    else:
        with client.stream(
            "POST", "/chat", headers=api_client_builder.auth(token), json=payload
        ) as response:
            "".join(response.iter_text())
        calls = agent.astream_calls

    assert [call["message"] for call in calls] == ["hello there"]
    (quick_id,) = {call["thread_id"] for call in calls}
    assert quick_id != "caller-1"
    meta = agent.thread_metadata_manager.get_thread("alice", quick_id)
    assert meta is not None
    assert meta.platform_meta["lifetime"] == "temporary"
