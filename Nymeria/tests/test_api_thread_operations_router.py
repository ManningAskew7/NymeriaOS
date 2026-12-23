"""Tests for thread portability, attachment validation, and control routes."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from nymeria.core.accounts import AccountsRepo
from nymeria.core.chat_bindings import ChatBindingsRepo
from nymeria.core.thread_config import ThreadConfig, ThreadConfigManager, ThreadLLMConfig
from nymeria.core.thread_metadata import ThreadMetadataManager


class FakeThreadLocks:
    def __init__(self):
        self.lock_info = None
        self.busy = False

    def get_lock_info(self, thread_id: str):
        return self.lock_info

    def is_thread_busy(self, thread_id: str) -> bool:
        return self.busy


class FakeToolRegistry:
    def list_tools(self):
        return [{"name": "custom_weather", "description": "Weather"}]


class FakeAgent:
    def __init__(self, data_dir: Path):
        accounts_db = data_dir / "accounts.db"
        self.accounts_repo = AccountsRepo(accounts_db)
        self.chat_bindings_repo = ChatBindingsRepo(accounts_db)
        self.thread_metadata_manager = ThreadMetadataManager(data_dir)
        self.thread_config_manager = ThreadConfigManager(data_dir)
        self.tool_registry = FakeToolRegistry()
        self.skill_manager = None
        self.settings = SimpleNamespace(llm_provider="openai", llm_model="gpt-5.5")
        self._callable_tool_thread_map = {}
        self._thread_locks = FakeThreadLocks()
        self.aborted_threads: list[str] = []
        self.abort_restore_flags: list[bool] = []
        self.restored_to_return: list = []
        self.compactions: list[tuple[str, str, str | None]] = []
        self.prunes: list[tuple[str, str, str]] = []
        self.rewinds: list[tuple[str, object]] = []
        self.rewind_return = 0
        self.rewind_exchanges = 0
        self.rewind_missing_target = False
        self.synced_tools = 0

    def _get_llm_config_for_thread(self, thread_id: str) -> ThreadLLMConfig:
        config = self.thread_config_manager.get_config(thread_id)
        if config and config.llm_config:
            return config.llm_config
        return ThreadLLMConfig()

    async def compact_now(self, thread_id: str, user_id: str, *, priority: str | None = None):
        self.compactions.append((thread_id, user_id, priority))
        return {"status": "compacted", "thread_id": thread_id, "user_id": user_id}

    async def prune_now(self, thread_id: str, user_id: str, *, mode: str = "full"):
        self.prunes.append((thread_id, user_id, mode))
        return {"success": True, "pruned_count": 3, "chars_saved": 1234}

    def rewind_thread(
        self,
        thread_id: str,
        *,
        steps: int | None = None,
        to_message_id: str | None = None,
    ):
        from nymeria.core.agent_context import RewindResult, RewindTargetNotFound

        if to_message_id is not None:
            if self.rewind_missing_target:
                raise RewindTargetNotFound(to_message_id)
            self.rewinds.append((thread_id, to_message_id))
            return RewindResult(self.rewind_return, self.rewind_exchanges)
        self.rewinds.append((thread_id, steps))
        return RewindResult(self.rewind_return, self.rewind_exchanges)

    def abort_with_cascade(self, thread_id: str, *, restore_queue: bool = False):
        self.aborted_threads.append(thread_id)
        self.abort_restore_flags.append(restore_queue)
        return list(self.restored_to_return) if restore_queue else []

    def invalidate_thread_config_cache(self, thread_id: str):
        pass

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
    return client, agent, token


def test_attachment_validation_uses_effective_thread_model(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-attachments"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id=thread_id,
            llm_config=ThreadLLMConfig(provider="openai", model="openai/gpt-5.5"),
        )
    )

    response = client.post(
        f"/threads/{thread_id}/attachments/validate",
        headers=api_client_builder.auth(token),
        json={
            "attachments": [
                {
                    "file_type": "image",
                    "data_url": "data:image/png;base64,abc",
                    "mime_type": "image/png",
                    "file_name": "image.png",
                }
            ]
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["compatible"] is True
    assert body["effective_provider"] == "openai"
    assert body["effective_model"] == "openai/gpt-5.5"
    assert body["required_modalities"] == ["image"]
    assert body["unsupported_modalities"] == []
    assert body["can_force_send"] is True


def test_attachment_validation_does_not_leak_other_users_thread_model(
    tmp_path: Path,
    api_client_builder,
):
    client, agent, _token = _client(tmp_path, api_client_builder)
    agent.accounts_repo.create_user("other", "other@example.com", "Other")
    other_token = agent.accounts_repo.issue_token("other")
    thread_id = "thread-owned-by-owner"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id=thread_id,
            llm_config=ThreadLLMConfig(provider="openai", model="openai/gpt-5.5"),
        )
    )

    response = client.post(
        f"/threads/{thread_id}/attachments/validate",
        headers=api_client_builder.auth(other_token),
        json={"attachments": []},
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Not found"


def test_attachment_validation_creates_no_thread(tmp_path: Path, api_client_builder):
    """A client checks attachments before the first message, when its thread
    does not exist yet: the check answers and the thread still does not."""
    client, agent, token = _client(tmp_path, api_client_builder)

    response = client.post(
        "/threads/not-started-yet/attachments/validate",
        headers=api_client_builder.auth(token),
        json={"attachments": []},
    )

    assert response.status_code == 200
    assert response.json()["compatible"] is True
    assert agent.accounts_repo.get_thread_owner("not-started-yet") is None
    listed = client.get("/threads?owned_only=true", headers=api_client_builder.auth(token))
    assert listed.json()["threads"] == []


def test_compact_route_runs_under_authenticated_user(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-compact"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    response = client.post(
        f"/threads/{thread_id}/compact",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200
    assert response.json() == {
        "status": "compacted",
        "thread_id": thread_id,
        "user_id": "owner",
    }
    assert agent.compactions == [(thread_id, "owner", None)]


def test_compact_route_forwards_priority(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-compact-focus"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    response = client.post(
        f"/threads/{thread_id}/compact",
        params={"priority": "keep the failing test names"},
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200
    assert agent.compactions == [(thread_id, "owner", "keep the failing test names")]


def test_prune_route_runs_under_authenticated_user(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-prune"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    response = client.post(
        f"/threads/{thread_id}/prune",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "pruned_count": 3,
        "chars_saved": 1234,
    }
    assert agent.prunes == [(thread_id, "owner", "full")]


def test_rewind_route_defaults_to_one_step(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-rewind"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.rewind_return = 2

    response = client.post(
        f"/threads/{thread_id}/rewind",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "thread_id": thread_id,
        "steps": 1,
        "removed": 2,
    }
    assert agent.rewinds == [(thread_id, 1)]


def test_rewind_route_accepts_explicit_steps(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-rewind-many"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.rewind_return = 5

    response = client.post(
        f"/threads/{thread_id}/rewind",
        headers=api_client_builder.auth(token),
        json={"steps": 3},
    )

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "thread_id": thread_id,
        "steps": 3,
        "removed": 5,
    }
    assert agent.rewinds == [(thread_id, 3)]


def test_rewind_route_rejects_zero_or_negative_steps(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-rewind-bad"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    zero = client.post(
        f"/threads/{thread_id}/rewind",
        headers=api_client_builder.auth(token),
        json={"steps": 0},
    )
    negative = client.post(
        f"/threads/{thread_id}/rewind",
        headers=api_client_builder.auth(token),
        json={"steps": -2},
    )

    assert zero.status_code == 422
    assert negative.status_code == 422
    assert agent.rewinds == []


def test_rewind_route_accepts_to_message_id(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-rewind-target"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.rewind_return = 4
    agent.rewind_exchanges = 2

    response = client.post(
        f"/threads/{thread_id}/rewind",
        headers=api_client_builder.auth(token),
        json={"to_message_id": "h2"},
    )

    assert response.status_code == 200
    # steps echoes the resolved exchange count in id mode.
    assert response.json() == {
        "status": "ok",
        "thread_id": thread_id,
        "steps": 2,
        "removed": 4,
    }
    assert agent.rewinds == [(thread_id, "h2")]


def test_rewind_route_404_when_target_missing(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-rewind-gone"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.rewind_missing_target = True

    response = client.post(
        f"/threads/{thread_id}/rewind",
        headers=api_client_builder.auth(token),
        json={"to_message_id": "compacted-away"},
    )

    assert response.status_code == 404
    assert "Rewind target not found" in response.json()["detail"]
    assert agent.rewinds == []


def test_rewind_route_409_while_thread_locked(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-rewind-busy"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent._thread_locks.lock_info = {"holder": "chat", "held_seconds": 3.2}

    response = client.post(
        f"/threads/{thread_id}/rewind",
        headers=api_client_builder.auth(token),
        json={"steps": 1},
    )

    assert response.status_code == 409
    assert "Thread is busy" in response.json()["detail"]
    assert agent.rewinds == []


def test_rewind_route_409_when_lock_held_without_info(
    tmp_path: Path, api_client_builder
):
    """The raw lock probe refuses even before the holder stamps lock_info."""
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-rewind-probe"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent._thread_locks.busy = True

    response = client.post(
        f"/threads/{thread_id}/rewind",
        headers=api_client_builder.auth(token),
        json={"steps": 1},
    )

    assert response.status_code == 409
    assert "Thread is busy" in response.json()["detail"]
    assert agent.rewinds == []


def test_rewind_route_skips_sync_event_when_nothing_removed(
    tmp_path: Path, api_client_builder, monkeypatch
):
    from nymeria.core import event_bus as event_bus_module

    published = []

    class _CapturingBus:
        def publish(self, event):
            published.append(event)

    monkeypatch.setattr(
        event_bus_module, "get_event_bus", lambda: _CapturingBus()
    )

    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-rewind-noop"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.rewind_return = 0

    response = client.post(
        f"/threads/{thread_id}/rewind",
        headers=api_client_builder.auth(token),
        json={"steps": 1},
    )

    assert response.status_code == 200
    assert response.json()["removed"] == 0
    assert published == []


def test_rewind_route_publishes_thread_rewound_sync_event(
    tmp_path: Path, api_client_builder, monkeypatch
):
    from nymeria.core import event_bus as event_bus_module

    published = []

    class _CapturingBus:
        def publish(self, event):
            published.append(event)

    monkeypatch.setattr(
        event_bus_module, "get_event_bus", lambda: _CapturingBus()
    )

    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-rewind-event"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.rewind_return = 4
    agent.rewind_exchanges = 2

    response = client.post(
        f"/threads/{thread_id}/rewind",
        headers=api_client_builder.auth(
            token, **{"x-nymeria-client-id": "client-abc"}
        ),
        json={"to_message_id": "h2"},
    )

    assert response.status_code == 200
    assert len(published) == 1
    event = published[0]
    assert event.event_type == "thread_rewound"
    assert event.thread_id == thread_id
    assert event.user_id == "owner"
    assert event.data == {
        "steps": 2,
        "removed": 4,
        "to_message_id": "h2",
        "_origin_client_id": "client-abc",
    }


def test_stop_route_aborts_only_when_thread_is_running(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-stop"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent._thread_locks.lock_info = {"holder": "chat", "held_seconds": 2.4}

    response = client.post(
        f"/threads/{thread_id}/stop",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "stopping"
    assert body["thread_id"] == thread_id
    assert body["holder"] == "chat"
    assert body["held_seconds"] == 2.4
    assert body["restored_prompts"] == []
    assert "Thread was held by 'chat'" in body["message"]
    assert agent.aborted_threads == [thread_id]
    assert agent.abort_restore_flags == [True]


def test_stop_route_idle_returns_empty_restored_prompts(
    tmp_path: Path, api_client_builder
):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-stop-idle"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    response = client.post(
        f"/threads/{thread_id}/stop",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "idle"
    assert body["restored_prompts"] == []
    assert agent.aborted_threads == []


def test_stop_route_cancels_a_code_run_that_holds_no_lock(
    tmp_path: Path, api_client_builder
):
    """A /code run lives in its own registry (no thread lock), so the stop
    route must reach it through the cancel seam and say so."""
    import threading
    import time

    from nymeria.core import claude_code_delivery as delivery
    from nymeria.tools.claude_code_background import ClaudeCodeJob

    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-stop-code"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    delivery.reset_registry_for_tests()
    cancel = threading.Event()
    job = ClaudeCodeJob(
        id="c0de",
        thread_id=thread_id,
        user_id="owner",
        prompt="fix it",
        cwd="/repo",
        mode="bypassPermissions",
        started_at=time.time() - 12,
        detached_message="",
        cancel_event=cancel,
    )
    assert delivery.claim(job) is None
    try:
        response = client.post(
            f"/threads/{thread_id}/stop",
            headers=api_client_builder.auth(token),
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "stopping"
        assert body["holder"] == "Claude Code job c0de"
        assert body["held_seconds"] >= 12
        assert "Claude Code job c0de" in body["message"]
        assert cancel.is_set()
        # No turn held the thread: nothing to abort-cascade.
        assert agent.aborted_threads == []

        # A finished job is left alone; the thread reads idle.
        job.done.set()
        again = client.post(
            f"/threads/{thread_id}/stop",
            headers=api_client_builder.auth(token),
        ).json()
        assert again["status"] == "idle"
    finally:
        delivery.reset_registry_for_tests()


def test_stop_route_cancels_a_detached_tool_run_with_no_lock(
    tmp_path: Path, api_client_builder
):
    """The agent's own claude_code run, once its tool call has returned,
    holds no lock and is in no /code registry; the stop route reaches it
    through the shared live registry and names it as the holder."""
    import threading
    import time

    from nymeria.tools import claude_code_background as bg

    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-stop-tool"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    bg.reset_jobs_for_tests()
    cancel = threading.Event()
    job = bg.ClaudeCodeJob(
        id="t00l",
        thread_id=thread_id,
        user_id="owner",
        prompt="agent work",
        cwd="/repo",
        mode="dontAsk",
        started_at=time.time() - 3,
        detached_message="",
        cancel_event=cancel,
    )
    bg.register(job)
    try:
        body = client.post(
            f"/threads/{thread_id}/stop",
            headers=api_client_builder.auth(token),
        ).json()
        assert body["status"] == "stopping"
        assert body["holder"] == "Claude Code job t00l"
        assert cancel.is_set()
        assert agent.aborted_threads == []
    finally:
        bg.reset_jobs_for_tests()


def test_stop_route_returns_restored_prompts_and_publishes_queue_restored(
    tmp_path: Path, api_client_builder, monkeypatch
):
    from nymeria.core import event_bus as event_bus_module
    from nymeria.core.pending_prompt_queue import make_pending_prompt

    published = []

    class _CapturingBus:
        def publish(self, event):
            published.append(event)

    monkeypatch.setattr(
        event_bus_module, "get_event_bus", lambda: _CapturingBus()
    )

    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-stop-restore"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent._thread_locks.lock_info = {"holder": "chat", "held_seconds": 1.0}
    pending = make_pending_prompt(
        message="queued while busy",
        source="user",
        source_id=None,
        source_label="Owner",
        user_id="owner",
        is_autonomous=False,
        fanout_mailbox=None,
        consumer_loop=None,
    )
    agent.restored_to_return = [pending]

    response = client.post(
        f"/threads/{thread_id}/stop",
        headers=api_client_builder.auth(
            token, **{"x-nymeria-client-id": "client-abc"}
        ),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "stopping"
    assert body["restored_prompts"] == [
        {
            "text": "queued while busy",
            "prompt_id": pending.prompt_id,
            "source_label": "Owner",
            "user_id": "owner",
            "enqueued_at": pending.enqueued_at,
        }
    ]

    assert len(published) == 1
    event = published[0]
    assert event.event_type == "queue_restored"
    assert event.thread_id == thread_id
    assert event.user_id == "owner"
    assert event.data == {
        "count": 1,
        "prompts": ["queued while busy"],
        "_origin_client_id": "client-abc",
    }


def test_attachment_validation_returns_per_model_limits(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-claude"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id=thread_id,
            llm_config=ThreadLLMConfig(provider="anthropic", model="claude-opus-4-7"),
        )
    )

    response = client.post(
        f"/threads/{thread_id}/attachments/validate",
        headers=api_client_builder.auth(token),
        json={"attachments": []},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["effective_provider"] == "anthropic"
    assert body["effective_model"] == "claude-opus-4-7"
    assert body["limits"]["max_images_per_request"] == 100
    assert body["limits"]["max_image_bytes"] == 5 * 1024 * 1024
    assert body["limits"]["max_pdf_pages"] == 100


def test_attachment_limits_endpoint_returns_per_model_caps(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-gpt"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id=thread_id,
            llm_config=ThreadLLMConfig(provider="openai", model="openai/gpt-5.5"),
        )
    )

    response = client.get(
        f"/threads/{thread_id}/attachment_limits",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["effective_provider"] == "openai"
    assert body["effective_model"] == "openai/gpt-5.5"
    assert body["limits"]["max_images_per_request"] == 1500
    assert body["limits"]["max_total_bytes"] == 512 * 1024 * 1024
    # The pixel ceiling has to reach the client too: it is the one cap a
    # frontend cannot infer from the file it is about to upload.
    assert body["limits"]["max_image_dimension"] == 2000


def test_attachment_limits_endpoint_falls_back_to_settings_model(
    tmp_path: Path, api_client_builder
):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-default"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    # No ThreadConfig saved; the route should fall back to agent.settings.

    response = client.get(
        f"/threads/{thread_id}/attachment_limits",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["effective_provider"] == "openai"
    assert body["effective_model"] == "gpt-5.5"
    assert body["limits"]["max_images_per_request"] == 1500


def test_attachment_limits_endpoint_denies_non_owner(tmp_path: Path, api_client_builder):
    client, agent, _token = _client(tmp_path, api_client_builder)
    agent.accounts_repo.create_user("other", "other@example.com", "Other")
    other_token = agent.accounts_repo.issue_token("other")
    thread_id = "thread-owned-by-owner"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    response = client.get(
        f"/threads/{thread_id}/attachment_limits",
        headers=api_client_builder.auth(other_token),
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Not found"


def test_attachment_download_streams_original_bytes(
    tmp_path: Path, api_client_builder, monkeypatch
):
    monkeypatch.setenv("NYMERIA_WORKSPACE_DIR", str(tmp_path / "workspace"))
    from nymeria.core import attachment_sandbox
    import base64

    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-download"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    payload = b"hello, sandbox!"
    record = attachment_sandbox.write_attachment(
        thread_id,
        {
            "file_type": "document",
            "data_url": f"data:text/plain;base64,{base64.b64encode(payload).decode()}",
            "mime_type": "text/plain",
            "file_name": "notes.txt",
        },
    )

    response = client.get(
        f"/threads/{thread_id}/attachments/{record.id}/download",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200
    assert response.content == payload
    assert response.headers["content-type"].startswith("text/plain")
    assert "notes.txt" in response.headers.get("content-disposition", "")


def test_attachment_download_404_for_unknown_id(tmp_path: Path, api_client_builder):
    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-download-missing"
    agent.accounts_repo.claim_thread(thread_id, "owner")

    response = client.get(
        f"/threads/{thread_id}/attachments/no-such-id/download",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Attachment not found"


def test_attachment_download_denies_non_owner(
    tmp_path: Path, api_client_builder, monkeypatch
):
    monkeypatch.setenv("NYMERIA_WORKSPACE_DIR", str(tmp_path / "workspace"))
    from nymeria.core import attachment_sandbox
    import base64

    client, agent, _token = _client(tmp_path, api_client_builder)
    agent.accounts_repo.create_user("other", "other@example.com", "Other")
    other_token = agent.accounts_repo.issue_token("other")
    thread_id = "thread-private"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    record = attachment_sandbox.write_attachment(
        thread_id,
        {
            "file_type": "document",
            "data_url": f"data:text/plain;base64,{base64.b64encode(b'secret').decode()}",
            "mime_type": "text/plain",
            "file_name": "secret.txt",
        },
    )

    # Other user must not be able to download by guessing the attachment id.
    response = client.get(
        f"/threads/{thread_id}/attachments/{record.id}/download",
        headers=api_client_builder.auth(other_token),
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "Not found"


def test_thread_share_available_skill_names_logs_on_failure(caplog):
    """A failing skill_manager surfaces a warning instead of silently emptying."""
    import logging

    from nymeria.api.routers.thread_operations import (
        _thread_share_available_skill_names,
    )

    def boom(*, user_id):
        raise RuntimeError("skill store unavailable")

    agent = SimpleNamespace(skill_manager=SimpleNamespace(list_installed=boom))

    with caplog.at_level(logging.WARNING):
        result = _thread_share_available_skill_names(agent, "owner")

    assert result == set()
    assert "Failed to list installed skills" in caplog.text


def test_thread_share_available_skill_names_no_manager_is_quiet(caplog):
    """No skill_manager is a normal empty result, not a logged failure."""
    import logging

    from nymeria.api.routers.thread_operations import (
        _thread_share_available_skill_names,
    )

    agent = SimpleNamespace(skill_manager=None)

    with caplog.at_level(logging.WARNING):
        result = _thread_share_available_skill_names(agent, "owner")

    assert result == set()
    assert "Failed to list installed skills" not in caplog.text


def test_withdraw_queued_prompt_removes_only_target_and_publishes_sync(
    tmp_path, api_client_builder, monkeypatch,
):
    from nymeria.core import event_bus, pending_prompt_queue as ppq

    backend = ppq.InMemoryPendingPromptQueue()
    monkeypatch.setattr(ppq, '_singleton', backend)
    published = []
    monkeypatch.setattr(event_bus, 'get_event_bus', lambda: SimpleNamespace(publish=published.append))
    client, agent, token = _client(tmp_path, api_client_builder)
    agent.accounts_repo.claim_thread('withdraw-thread', 'owner')
    prompts = [ppq.make_pending_prompt(message=text, source='user', source_id=None,
        source_label='Owner', user_id='owner', is_autonomous=False) for text in ('keep first', 'withdraw me', 'keep last')]
    for index, prompt in enumerate(prompts):
        prompt.prompt_id = f'prompt-{index}'
        backend.enqueue('withdraw-thread', prompt)
    response = client.delete('/threads/withdraw-thread/queue/prompt-1',
        headers=api_client_builder.auth(token, **{'x-nymeria-client-id': 'withdraw-client'}))
    assert response.status_code == 200 and response.json() == {'withdrawn': True}
    assert [p.message for p in backend.drain('withdraw-thread')] == ['keep first', 'keep last']
    assert prompts[1].error_code == 'withdrawn' and prompts[1].notify_event.is_set()
    assert not prompts[1].abandoned and not prompts[1].restored
    assert agent.aborted_threads == []
    assert [(e.event_type, e.thread_id, e.user_id, e.data) for e in published] == [
        ('queue_withdrawn', 'withdraw-thread', 'owner', {'prompt_id': 'prompt-1', '_origin_client_id': 'withdraw-client'}),
    ]
    missing = client.delete('/threads/withdraw-thread/queue/prompt-1', headers=api_client_builder.auth(token))
    assert missing.status_code == 404 and missing.json()['detail']['code'] == 'prompt_not_queued'


def test_withdraw_queued_prompt_requires_access_without_claiming_unknown_thread(
    tmp_path, api_client_builder, monkeypatch,
):
    from nymeria.core import pending_prompt_queue as ppq

    backend = ppq.InMemoryPendingPromptQueue()
    monkeypatch.setattr(ppq, '_singleton', backend)
    client, agent, token = _client(tmp_path, api_client_builder)
    agent.accounts_repo.claim_thread('private-queue', 'owner')
    agent.accounts_repo.create_user('other', 'other@example.com', 'Other')
    other_token = agent.accounts_repo.issue_token('other')
    prompt = ppq.make_pending_prompt(message='private pending text', source='user', source_id=None,
        source_label='Owner', user_id='owner', is_autonomous=False)
    prompt.prompt_id = 'private-id'
    backend.enqueue('private-queue', prompt)
    denied = client.delete('/threads/private-queue/queue/private-id', headers=api_client_builder.auth(other_token))
    assert denied.status_code == 404 and denied.json()['detail'] == 'Not found'
    unknown = client.delete('/threads/never-created/queue/private-id', headers=api_client_builder.auth(token))
    assert unknown.status_code == 404 and unknown.json()['detail']['code'] == 'prompt_not_queued'
    assert agent.accounts_repo.get_thread_owner('never-created') is None
    assert backend.drain('private-queue') == [prompt]
    assert not prompt.notify_event.is_set()


def test_withdraw_reports_success_even_if_sync_publish_fails(tmp_path, api_client_builder, monkeypatch):
    from nymeria.core import event_bus, pending_prompt_queue as ppq

    backend = ppq.InMemoryPendingPromptQueue()
    monkeypatch.setattr(ppq, '_singleton', backend)
    def fail_publish(event):
        raise RuntimeError('test bus unavailable')
    monkeypatch.setattr(event_bus, 'get_event_bus', lambda: SimpleNamespace(publish=fail_publish))
    client, agent, token = _client(tmp_path, api_client_builder)
    agent.accounts_repo.claim_thread('withdraw-publish-failed', 'owner')
    prompt = ppq.make_pending_prompt(message='withdraw despite publish failure', source='user', source_id=None,
        source_label='Owner', user_id='owner', is_autonomous=False)
    backend.enqueue('withdraw-publish-failed', prompt)
    response = client.delete(f'/threads/withdraw-publish-failed/queue/{prompt.prompt_id}',
        headers=api_client_builder.auth(token))
    assert response.json() == {'withdrawn': True}
    assert backend.drain('withdraw-publish-failed') == []
    assert prompt.error_code == 'withdrawn'


def test_compact_route_refuses_a_processing_thread(tmp_path: Path, api_client_builder):
    """POST /threads/{id}/compact mirrors branch's mid-turn 409 (#258).

    A manual compaction on a processing thread ran its summary invoke against
    the live turn and reported the summarizer's failure; now it refuses with
    the cause, before any compaction work, and compacts once the turn ends.
    """
    from nymeria.core.agent_compaction import COMPACT_BUSY_MESSAGE

    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-compact-busy"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    agent._thread_locks.lock_info = {"holder": "turn", "since": 1.0}

    response = client.post(
        f"/threads/{thread_id}/compact", headers=api_client_builder.auth(token)
    )

    assert response.status_code == 409
    assert response.json()["detail"] == COMPACT_BUSY_MESSAGE
    assert agent.compactions == []

    agent._thread_locks.lock_info = None
    response = client.post(
        f"/threads/{thread_id}/compact", headers=api_client_builder.auth(token)
    )
    assert response.status_code == 200
    assert agent.compactions == [(thread_id, "owner", None)]


def _real_prune(agent: FakeAgent, thread_id: str):
    """Put the real PruneManager (and a real turn lock) behind the route."""
    from types import SimpleNamespace

    from langchain_core.messages import ToolMessage

    from nymeria.core.agent_prune import PruneManager
    from nymeria.core.thread_lock_manager import ThreadLockManager
    from nymeria.core.token_tracker import TokenTracker

    class Graph:
        def __init__(self):
            self.messages = [ToolMessage(content="x" * 900, tool_call_id="tc1", id="t1")]

        async def aget_state(self, config):
            return SimpleNamespace(values={"messages": list(self.messages)})

        async def aupdate_state(self, config, payload):
            by_id = {m.id: m for m in payload["messages"]}
            self.messages = [by_id.get(m.id, m) for m in self.messages]

    host = SimpleNamespace(
        _default_async_graph=Graph(),
        _thread_locks=ThreadLockManager(),
        _token_tracker=TokenTracker(),
        _compaction=SimpleNamespace(
            _estimate_messages_tokens=lambda msgs, _model="": 0, _model_for=lambda _tid: "m"
        ),
    )
    agent.prune_now = PruneManager(host).prune_now
    return host, host._thread_locks.get_lock(thread_id)


def test_prune_refuses_a_processing_thread_over_rest_and_over_the_http_command_client(
    tmp_path: Path, api_client_builder
):
    """POST /threads/{id}/prune answers 409 while a turn holds the thread, and
    /prune through the out-of-process command client renders that cause."""
    import asyncio

    import httpx

    from nymeria.core.agent_prune import PRUNE_BUSY_MESSAGE
    from nymeria.core.command_service import CommandContext, CommandHttpClient, CommandService

    client, agent, token = _client(tmp_path, api_client_builder)
    thread_id = "thread-prune-busy"
    agent.accounts_repo.claim_thread(thread_id, "owner")
    host, lock = _real_prune(agent, thread_id)
    headers = api_client_builder.auth(token)
    ctx = CommandContext(user_id="owner", thread_id=thread_id, actor="user", surface="cli")

    async def prune_over_http():
        http = CommandHttpClient("http://api.test", token, use_act_as=False)
        http._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app), base_url="http://api.test"
        )
        try:
            return await CommandService().execute(ctx, "/prune", api=http)
        finally:
            await http.aclose()

    assert lock.acquire(blocking=False)
    try:
        response = client.post(f"/threads/{thread_id}/prune", headers=headers)
        assert response.status_code == 409
        assert response.json()["detail"] == PRUNE_BUSY_MESSAGE
        busy = asyncio.run(prune_over_http())
    finally:
        lock.release()
    assert busy.success is False
    assert PRUNE_BUSY_MESSAGE in busy.markdown
    assert host._default_async_graph.messages[0].content == "x" * 900

    done = asyncio.run(prune_over_http())
    assert done.success is True, done.markdown
    assert "Pruned 1 tool result" in done.markdown
    assert host._default_async_graph.messages[0].content != "x" * 900
