from __future__ import annotations

import dataclasses
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from cli_fixtures import run
from nymeria.api.routers import todos as todos_router
from nymeria.api.routers.commands import create_commands_router
from nymeria.core.accounts import AuthenticatedUser
from nymeria.core.command_forms import (
    CommandOutput,
    checkbox_field,
    command_data,
    command_error,
    command_info,
    command_success,
    command_warning,
    form_option,
    form_options_markdown,
    form_payload,
    form_tab,
    radio_field,
    render_outcome,
    search_field,
    table_cell,
    text_field,
)
from nymeria.core.command_service import (
    CommandBackendClient,
    CommandContext,
    CommandHttpClient,
    CommandService,
    _CommandBackendUser,
    _CommandExecutor,
)
from nymeria.core.todo_manager import TodoManager


class FakeCommandApi:
    def __init__(self) -> None:
        self.closed = False
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.todos: list[dict[str, Any]] = [
            {"status": "pending"},
            {"status": "in_progress"},
        ]
        self.memories = [{"key": "a", "value": "12345"}]
        # Published custom tool definitions (#278): {name: <stored id>, ...}.
        self.custom_tool_definitions: list[dict[str, Any]] = []
        self.env_set_keys: set[str] = set()
        # Settable so a test can model an APPLIED CLIProxy route, which on
        # the wire is an ordinary provider plus a proxy base URL.
        self.llm_base_url: str | None = None
        self.llm_provider = "openai"
        self.provider_test_result: dict[str, Any] = {"ok": True, "message": ""}
        self.thread_config = {"enabled_tools": [], "disabled_tools": [], "memory_char_limit": None}
        # The account-wide default tool set behind `/tools enable ... global`.
        # `default_tools_error` models the client's refusal (the admin-only and
        # developer-only gates live below the command layer, in the one shared
        # writer both TurnExecutor shapes call).
        self.default_tools: list[str] = ["bash_execute"]
        self.default_tools_error: str | BaseException | None = None
        self.threads: list[dict[str, Any]] = [
            {
                "thread_id": "thread-1",
                "title": "Current",
                "pinned": False,
                "platform": "cli",
                "updated_at": "2026-05-10T12:00:00Z",
            },
            {
                "thread_id": "thread-2",
                "title": "Next",
                "pinned": True,
                "platform": "cli",
                "updated_at": "2026-05-10T13:00:00Z",
            },
        ]
        self.thread_teams: list[dict[str, Any]] = []
        # What a `/settings reload` reports as moved; settable so a test can
        # model a reload that touched a #157-sensitive key.
        self.reload_changed: list[str] = ["llm_model"]
        # The notepad doors: a store keyed by thread id, and the limit the
        # server resolves (settable, so a test can tell the door's limit from
        # any re-derivation off settings or the thread config).
        self.notepads: dict[str, str] = {}
        self.notepad_char_limit = 8000

    async def close(self) -> None:
        self.closed = True

    async def cliproxy_auth_files(
        self, provider: str | None = None, *, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        # The default fake models an unconfigured install: the real facade
        # answers the wire-shaped 400 the /cliproxy routes return.
        self.calls.append(("cliproxy_auth_files", (provider,), {}))
        request = httpx.Request("GET", "http://test/cliproxy/auth-files")
        response = httpx.Response(
            400,
            json={"detail": "CLIProxy management is not configured"},
            request=request,
        )
        raise httpx.HTTPStatusError(
            "CLIProxy management is not configured",
            request=request,
            response=response,
        )

    async def list_threads(self, user_id: str | None = None) -> list[dict[str, Any]]:
        self.calls.append(("list_threads", (user_id,), {}))
        return [dict(thread) for thread in self.threads]

    async def list_thread_teams(self, user_id: str | None = None) -> list[dict[str, Any]]:
        self.calls.append(("list_thread_teams", (user_id,), {}))
        return [dict(team) for team in self.thread_teams]

    async def create_thread(
        self,
        user_id: str | None = None,
        *,
        thread_id: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("create_thread", (user_id,), {"thread_id": thread_id, "title": title}))
        created = {
            "thread_id": thread_id or "thread-new",
            "title": title or "New Chat",
            "pinned": False,
            "platform": "cli",
        }
        self.threads.append(dict(created))
        return created

    async def update_thread_metadata(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        title: str | None = None,
        pinned: bool | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "update_thread_metadata",
                (thread_id,),
                {"user_id": user_id, "title": title, "pinned": pinned},
            )
        )
        for item in self.threads:
            if item["thread_id"] == thread_id:
                if title is not None:
                    item["title"] = title
                if pinned is not None:
                    item["pinned"] = pinned
                return dict(item)
        return {"thread_id": thread_id, "title": title, "pinned": pinned}

    async def delete_thread(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        self.calls.append(("delete_thread", (thread_id,), {"user_id": user_id}))
        self.threads = [item for item in self.threads if item["thread_id"] != thread_id]
        return {"ok": True, "thread_id": thread_id}

    async def branch_thread(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        title: str | None = None,
        from_message_index: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "branch_thread",
                (thread_id,),
                {"user_id": user_id, "title": title, "from_message_index": from_message_index},
            )
        )
        return {
            "thread_id": "branch-1",
            "title": title or "Branch of Current",
            "from_message_index": from_message_index,
        }

    async def compact_thread(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        self.calls.append(("compact_thread", (thread_id,), {"user_id": user_id}))
        return {"messages_removed": 3, "messages_before": 8, "messages_after": 5}

    async def set_default_tools(self, user_id: str, tool_names: list[str]) -> dict[str, Any]:
        self.calls.append(("set_default_tools", (user_id, list(tool_names)), {}))
        if self.default_tools_error is not None:
            # A str models the in-process client (which raises ValueError with
            # the detail); an exception instance models the HTTP client, whose
            # refusal arrives wrapped in an HTTPStatusError.
            if isinstance(self.default_tools_error, BaseException):
                raise self.default_tools_error
            raise ValueError(self.default_tools_error)
        self.default_tools = list(tool_names)
        return {"status": "ok", "default_tools": sorted(tool_names), "count": len(tool_names)}

    async def get_default_tools(self, user_id: str = "default") -> dict[str, Any]:
        self.calls.append(("get_default_tools", (user_id,), {}))
        return {
            "default_tools": list(self.default_tools),
            "available_tools": [
                {
                    "name": "bash_execute",
                    "description": "Execute shell commands\nwith safeguards",
                    "category": "general",
                },
                {
                    "name": "browser",
                    "description": "Use a browser",
                    "category": "web",
                },
            ],
        }

    async def get_thread_config(
        self,
        thread_id: str,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("get_thread_config", (thread_id,), {"user_id": user_id}))
        return dict(self.thread_config)

    def require_thread_access(self, thread_id: str, *, claim: bool = False) -> None:
        # The entry gate's door (execute(gate_thread=True), the options
        # route); this fake admits every thread, a subclass refuses.
        self.calls.append(("require_thread_access", (thread_id,), {"claim": claim}))

    async def get_thread_notepad(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        self.calls.append(("get_thread_notepad", (thread_id,), {}))
        content = self.notepads.get(thread_id, "")
        return {
            "thread_id": thread_id,
            "content": content,
            "char_count": len(content),
            "char_limit": self.notepad_char_limit,
        }

    async def write_thread_notepad(
        self, thread_id: str, content: str, *, mode: str = "append", user_id: str | None = None
    ) -> str:
        self.calls.append(("write_thread_notepad", (thread_id, content), {"mode": mode}))
        existing = self.notepads.get(thread_id, "")
        new = f"{existing}\n\n{content}" if mode == "append" and existing else content
        if not new.strip():
            if self.notepads.pop(thread_id, None) is None:
                return "[Info]: Notepad was already empty."
            return "[Saved]: Notepad is empty."
        self.notepads[thread_id] = new
        return f"[Saved]: Notepad updated ({len(new)} / {self.notepad_char_limit} chars)."

    async def get_settings(self, user_id: str | None = None) -> dict[str, Any]:
        self.calls.append(("get_settings", (), {"user_id": user_id}))
        return {
            "llm_provider": self.llm_provider,
            "llm_model": "gpt-test",
            "llm_base_url": self.llm_base_url,
            "llm_extended_thinking": False,
            "llm_reasoning_effort": None,
            "context_management": "auto_compact",
            "compact_threshold": 0.8,
            "global_memory_char_limit": 8000,
            "thread_memory_char_limit": 9000,
            "team_memory_char_limit": 7000,
        }

    async def get_context_stats(self, thread_id: str) -> dict[str, Any]:
        self.calls.append(("get_context_stats", (thread_id,), {}))
        return {
            "model": "gpt-test",
            "total_tokens": 1200,
            "context_limit": 8000,
            "usage_percentage": 15,
            "compaction_count": 0,
            "context_management": "auto_compact",
            "cumulative_tokens": 2400,
        }

    async def get_history(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        self.calls.append(
            ("get_history", (thread_id,), {"user_id": user_id, "include_internal": include_internal})
        )
        return {
            "thread_id": thread_id,
            "messages": [
                {"role": "human", "content": "make a report"},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "name": "file_write",
                            "artifacts": [
                                {"path": "/workspace/report.txt", "name": "report.txt", "size_bytes": 2048},
                            ],
                        }
                    ],
                },
                {
                    "role": "assistant",
                    "artifacts": [{"path": "/workspace/data.csv", "sizeBytes": 1500000}],
                },
            ],
        }

    async def get_tool_categories(self) -> dict[str, Any]:
        self.calls.append(("get_tool_categories", (), {}))
        return {"categories": {"general": ["bash_execute"], "web": ["browser"]}}

    async def get_custom_tool_definitions(self) -> list[dict[str, Any]]:
        self.calls.append(("get_custom_tool_definitions", (), {}))
        return list(self.custom_tool_definitions)

    async def list_todos(
        self,
        user_id: str,
        *,
        filter_status: str | None = None,
        thread_id: str | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(
            (
                "list_todos",
                (user_id,),
                {"filter_status": filter_status, "thread_id": thread_id},
            )
        )
        # Honor the filter the way both real clients do (active-only when
        # unset), so a handler that forgets filter_status="all" cannot pass
        # a done-visibility test (#143 review catch).
        items = [dict(item) for item in self.todos]
        if filter_status == "all":
            return items
        if filter_status:
            return [i for i in items if i.get("status") == filter_status]
        return [i for i in items if i.get("status") != "done"]

    async def add_todo(
        self,
        user_id: str,
        task: str,
        scheduled_for: str | None = "1d",
        notes: str | None = None,
        recurrence: str | None = None,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "add_todo",
                (user_id,),
                {
                    "task": task,
                    "scheduled_for": scheduled_for,
                    "notes": notes,
                    "recurrence": recurrence,
                    "thread_id": thread_id,
                },
            )
        )
        return {
            "id": "todo-new-12345",
            "task": task,
            "status": "pending",
            "scheduled_for": scheduled_for,
            "recurrence": recurrence,
            "thread_id": thread_id,
        }

    async def update_todo(self, user_id: str, todo_id: str, **patch: Any) -> dict[str, Any]:
        self.calls.append(("update_todo", (user_id, todo_id), dict(patch)))
        base = next((dict(t) for t in self.todos if t.get("id") == todo_id), {"id": todo_id})
        base.update({k: v for k, v in patch.items() if not k.startswith("clear_")})
        return base

    async def complete_todo(self, user_id: str, todo_id: str) -> dict[str, Any]:
        self.calls.append(("complete_todo", (user_id, todo_id), {}))
        base = next((dict(t) for t in self.todos if t.get("id") == todo_id), {"id": todo_id})
        base["status"] = "done"
        return base

    async def delete_todo(self, user_id: str, todo_id: str) -> dict[str, Any]:
        self.calls.append(("delete_todo", (user_id, todo_id), {}))
        return {"status": "ok", "deleted_id": todo_id}

    async def get_env_var(
        self,
        key: str,
        *,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("get_env_var", (key,), {"user_id": user_id}))
        return {"name": key, "value": "secret-value"}

    async def get_env_vars(self, *, user_id: str | None = None) -> dict[str, Any]:
        self.calls.append(("get_env_vars", (), {"user_id": user_id}))
        entries = [
            {"name": name, "is_set": name in self.env_set_keys}
            for name in (
                "openai_api_key",
                "anthropic_api_key",
                "anthropic_direct_api_key",
                "openrouter_api_key",
            )
        ]
        return {"entries": entries}

    async def test_llm_provider_config(
        self,
        request: dict[str, Any],
        *,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            ("test_llm_provider_config", (request,), {"user_id": user_id})
        )
        return dict(self.provider_test_result)

    async def list_memories(self, user_id: str) -> list[dict[str, Any]]:
        self.calls.append(("list_memories", (user_id,), {}))
        return list(self.memories)

    async def save_memory(self, user_id: str, key: str, value: str) -> dict[str, Any]:
        self.calls.append(("save_memory", (user_id, key, value), {}))
        self.memories.append({"key": key, "value": value})
        return {"key": key, "value": value}

    async def forget_memory(self, user_id: str, key: str) -> dict[str, Any]:
        self.calls.append(("forget_memory", (user_id, key), {}))
        self.memories = [m for m in self.memories if m.get("key") != key]
        return {"key": key}

    async def search_memories(self, user_id: str, query: str) -> list[dict[str, Any]]:
        self.calls.append(("search_memories", (user_id, query), {}))
        return [m for m in self.memories if query in m.get("key", "") or query in m.get("value", "")]

    async def update_settings(self, *, user_id: str | None = None, **kwargs) -> dict[str, Any]:
        self.calls.append(("update_settings", (), {"user_id": user_id, **kwargs}))
        return {"updated": list(kwargs), "restart_required": False}

    async def reload_settings(
        self, *, user_id: str | None = None, gate_agent_writes: bool = False
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "reload_settings",
                (),
                {"user_id": user_id, "gate_agent_writes": gate_agent_writes},
            )
        )
        return {
            "message": "Reloaded 1 env file(s); 1 setting(s) changed",
            "changed": list(self.reload_changed),
            "files": ["/tmp/.env"],
            "restart_required": False,
        }

    async def update_thread_config(
        self,
        thread_id: str,
        *,
        user_id: str | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        self.calls.append(("update_thread_config", (thread_id,), {"user_id": user_id, **kwargs}))
        self.thread_config.update(kwargs)
        if kwargs.get("clear_memory_char_limit"):
            self.thread_config["memory_char_limit"] = None
        return dict(self.thread_config)


class _FakeAccountsRepo:
    def __init__(self, default_role: str = "user") -> None:
        self.claims: list[tuple[str, str]] = []
        self.default_role = default_role
        # Mirrors the real thread_owners table: claim_thread is INSERT OR
        # IGNORE (first writer wins) and get_thread_owner is the read that
        # does NOT insert. Modelling both is what lets a test tell a
        # claiming door from a read-only one.
        self.owners: dict[str, str] = {}
        self.owner_lookups: list[str] = []

    def claim_thread(self, thread_id: str, user_id: str) -> str:
        self.claims.append((thread_id, user_id))
        return self.owners.setdefault(thread_id, user_id)

    def get_thread_owner(self, thread_id: str) -> str | None:
        self.owner_lookups.append(thread_id)
        return self.owners.get(thread_id)

    def get_user_by_id(self, user_id: str):
        return SimpleNamespace(
            id=user_id,
            email=f"{user_id}@example.test",
            display_name=user_id,
            role=self.default_role,
        )


class _FakeThreadLocks:
    def __init__(self) -> None:
        self.lock_info: dict[str, Any] | None = None

    def get_lock_info(self, thread_id: str):
        return self.lock_info


class _FakeThreadMetadataManager:
    def __init__(self) -> None:
        self.deleted: list[tuple[str, str]] = []
        self.ensured: list[tuple[str, str]] = []

    def delete_thread(self, user_id: str, thread_id: str) -> None:
        self.deleted.append((user_id, thread_id))

    def ensure_thread_unless_deleting(self, user_id: str, thread_id: str) -> None:
        self.ensured.append((user_id, thread_id))


class _FakeAsyncGraph:
    async def aget_state(self, config: dict) -> SimpleNamespace:
        return SimpleNamespace(values={"messages": []})


class _GatherBaseFailure(BaseException):
    pass


class _PartiallyFailingCommandApi(FakeCommandApi):
    async def get_settings(self, user_id: str | None = None) -> dict[str, Any]:
        raise _GatherBaseFailure("settings unavailable")


class _FailingContextCommandApi(FakeCommandApi):
    async def get_context_stats(self, thread_id: str) -> dict[str, Any]:
        raise _GatherBaseFailure("context unavailable")

    async def get_tool_categories(self) -> dict[str, Any]:
        raise _GatherBaseFailure("categories unavailable")


class _FakeAgent:
    def __init__(self) -> None:
        self.accounts_repo = _FakeAccountsRepo()
        self._thread_locks = _FakeThreadLocks()
        self.aborted: list[str] = []
        self.thread_metadata_manager = _FakeThreadMetadataManager()
        self._default_async_graph = _FakeAsyncGraph()
        self._memory_seeded_threads: set[str] = set()
        from nymeria.core.token_tracker import TokenTracker

        self._token_tracker = TokenTracker()
        self.flushed: list[tuple[str, str]] = []

    def get_context_stats(self, thread_id: str) -> dict[str, Any]:
        return {
            "thread_id": thread_id,
            "total_tokens": 1200,
            "context_limit": 8000,
            "usage_percentage": 15,
            "compaction_count": 0,
            "context_management": "auto_compact",
        }

    def abort_with_cascade(self, thread_id: str, *, restore_queue: bool = False):
        self.aborted.append(thread_id)
        restored = getattr(self, "restored_to_return", [])
        return list(restored) if restore_queue else []

    def _flush_memories_before_trim(self, user_id: str, thread_id: str, messages: list) -> None:
        self.flushed.append((user_id, thread_id))


def _command_names(service: CommandService, **kwargs: Any) -> set[str]:
    return {cmd.name for cmd in service.list_commands(**kwargs)}


def test_registry_exposes_full_path_metadata_and_visibility_filters() -> None:
    service = CommandService()

    admin_desktop = service.list_commands(actor="user", surface="desktop", is_admin=True)
    tools_list = next(cmd for cmd in admin_desktop if cmd.id == "tools.list")
    compact = next(cmd for cmd in admin_desktop if cmd.id == "compact")

    assert tools_list.name == "tools list"
    assert tools_list.path == ["tools", "list"]
    assert "/tools_enabled" in tools_list.aliases
    # `/tools_core` is an INJECTED alias (#133): it carries its filter
    # token, so it is truthfully listed with the rest.
    assert "/tools_core" in tools_list.aliases
    assert tools_list.scope == "global"
    assert tools_list.agent_allowed is True
    assert tools_list.requires_thread is False
    assert tools_list.execution_kind == "command"

    assert compact.execution_kind == "chat_stream"
    assert compact.agent_allowed is False
    assert compact.requires_thread is True

    non_admin = _command_names(
        service,
        actor="user",
        surface="desktop",
        is_admin=False,
    )
    assert "env get" not in non_admin
    assert "settings set" not in non_admin
    assert "settings" in non_admin

    # An agent's listing follows its command access: a full-access command
    # (`/compact`) is listed for a full-access agent only, and a command no
    # agent may run (`/clear`) is listed for none.
    standard = _command_names(
        service, actor="agent", surface="agent", is_admin=True, agent_full=False
    )
    full = _command_names(
        service, actor="agent", surface="agent", is_admin=True, agent_full=True
    )
    assert "compact" not in standard
    assert "compact" in full
    assert "clear" not in full
    assert "tools list" in standard


def test_displayed_names_are_hyphenated_and_paths_stay_stored_form() -> None:
    """Rule 4 (#131 wave B): one displayed spelling, and it is the usage line's.

    `GET /commands` serializes `CommandInfo` verbatim, so `name` is what every
    palette prints and what the desktop composer inserts. It must agree with
    the generated `usage`, which has rendered hyphens since #129, while `path`
    keeps the stored underscore form the dispatcher matches on.
    """
    service = CommandService()
    by_id = {cmd.id: cmd for cmd in service.list_commands(actor="user", is_admin=True)}

    for command_id, name, path in (
        ("sequential_tools", "sequential-tools", ["sequential_tools"]),
        ("background.set_url", "background set-url", ["background", "set_url"]),
        (
            "provider.reasoning_passback",
            "provider reasoning-passback",
            ["provider", "reasoning_passback"],
        ),
    ):
        info = by_id[command_id]
        assert info.name == name
        assert info.path == path
        assert info.usage.startswith(f"/{name}"), info.usage

    # No payload name may carry an underscore at all.
    underscored = [cmd.name for cmd in by_id.values() if "_" in cmd.name]
    assert underscored == []

    # The derived subcommand list is display copy too: it is what the wire
    # payload carries and what a usage error prints after "Subcommands:".
    assert "set-url" in by_id["background"].subcommands
    assert "set_url" not in by_id["background"].subcommands

    # Aliases keep their stored spelling: the flat `family_verb` forms ARE the
    # chat platforms' command names, and Telegram rejects a hyphen in one.
    assert "/background_set_url" not in by_id["background.set_url"].aliases
    assert "/provider_reasoning_passback" in by_id["provider.reasoning_passback"].aliases
    assert "/tools_enabled" in by_id["tools.list"].aliases


def test_help_renders_the_hyphenated_spelling_everywhere() -> None:
    """The card title, the subcommand table, and the family list must agree."""
    service = CommandService()
    ctx = CommandContext(user_id="alice", actor="user", surface="cli", is_admin=True)

    card = run(service.execute(ctx, "/help background", api=FakeCommandApi()))
    assert card.success is True, card.markdown
    assert "## /background" in card.markdown
    # The subcommand row label and its generated usage speak one spelling.
    assert "| set-url | `/background set-url <base-url>` |" in card.markdown
    assert "set_url" not in card.markdown

    leaf = run(service.execute(ctx, "/help background set-url", api=FakeCommandApi()))
    assert leaf.success is True, leaf.markdown
    assert "## /background set-url" in leaf.markdown
    assert "set_url" not in leaf.markdown

    # The underscore spelling still RESOLVES; it just is not what is shown.
    typed_underscore = run(
        service.execute(ctx, "/help background set_url", api=FakeCommandApi())
    )
    assert typed_underscore.markdown == leaf.markdown

    index = run(service.execute(ctx, "/help", api=FakeCommandApi()))
    assert "`/sequential-tools`" in index.markdown
    assert "`/sequential_tools`" not in index.markdown

    listing = run(service.execute(ctx, "/help all", api=FakeCommandApi()))
    assert "`/sequential-tools`" in listing.markdown
    assert "`/background set-url`" in listing.markdown
    assert "_url" not in listing.markdown


def test_registry_rejects_duplicate_ids_paths_and_alias_conflicts() -> None:
    service = CommandService()

    with pytest.raises(ValueError, match="Duplicate command id"):
        service.register(
            "new command",
            id="help",
            description="Duplicate id",
            category="Tests",
        )

    with pytest.raises(ValueError, match="Duplicate command path"):
        service.register(
            "help",
            id="help.again",
            description="Duplicate path",
            category="Tests",
        )

    with pytest.raises(ValueError, match="conflicts with command path"):
        service.register(
            "test alias",
            description="Alias conflict",
            category="Tests",
            aliases=("tools enable",),
        )


def test_alias_resolution_and_command_path_execution() -> None:
    service = CommandService()
    api = FakeCommandApi()

    result = run(
        service.execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="telegram",
                is_admin=True,
            ),
            "/tools_list core",
            api=api,
        )
    )

    assert result.success is True
    assert result.command == "tools list"
    # A readout is level "info" since #132 (the success collapse is gone).
    assert result.level == "info"
    assert "### Core Tools" in result.markdown
    assert "bash_execute" in result.markdown


def test_status_degrades_when_parallel_fetch_returns_base_exception() -> None:
    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="cli",
                is_admin=True,
            ),
            "/status",
            api=_PartiallyFailingCommandApi(),
        )
    )

    assert result.success is True
    assert "### Nymeria Status" in result.markdown
    assert "1 pending / 1 in progress" in result.markdown


@pytest.mark.parametrize(
    "limit, size, expected",
    [
        (8000, 1200, "notepad: 1200 / 8000 chars"),
        # The limit is the one the door reports (the one writes enforce),
        # never re-derived: settings and the thread config here say 8000 and
        # no override. The state rides as a compact suffix.
        (20000, 17000, "notepad: 17000 / 20000 chars (nearly full)"),
        (100, 101, "notepad: 101 / 100 chars (over the cap)"),
    ],
)
def test_status_shows_how_full_the_notepad_is(limit, size, expected) -> None:
    """#101 entry 24: the user sees the notepad approach its cap too."""
    api = FakeCommandApi()
    api.notepad_char_limit = limit
    api.notepads = {"thread-1": "x" * size, "alice": "y" * 5}  # keyed by THREAD id
    result = run(CommandService().execute(_status_ctx(), "/status", api=api))

    context = result.markdown.split("Context", 1)[1].split("Tools", 1)[0]
    assert f"  {expected}\n" in context


@pytest.mark.parametrize("status_code", [404, 500])
def test_status_drops_the_notepad_line_when_the_door_refuses_or_fails(status_code) -> None:
    """A refused door (a thread the caller cannot reach) or a failed one drops
    the line and nothing else: /status never reports a size it was not
    allowed to read, and never guesses a limit."""

    class _Refusing(FakeCommandApi):
        async def get_thread_notepad(self, thread_id, user_id=None):
            request = httpx.Request("GET", "nymeria://threads")
            response = httpx.Response(status_code, json={"detail": "Not found"}, request=request)
            raise httpx.HTTPStatusError("refused", request=request, response=response)

    api = _Refusing()
    api.notepads = {"thread-1": "x" * 1200}
    result = run(CommandService().execute(_status_ctx(), "/status", api=api))
    assert result.success is True
    assert "notepad:" not in result.markdown and "Tasks" in result.markdown


def _code_record(**overrides: Any):
    from nymeria import _provenance

    fields: dict[str, Any] = dict(
        version="0.2.0-beta.6", started_at=1_790_000_000.0, commit="a" * 40,
        installed=False, dist_version=None, fingerprint=None,
    )
    fields.update(overrides)
    return _provenance.BootRecord(**fields)


def test_status_says_which_code_the_process_runs(monkeypatch) -> None:
    """#101 entry 23b: version, commit and start time, and no restart line
    while the code on disk is what the process loaded."""
    from nymeria import _provenance

    monkeypatch.setattr(_provenance, "boot_record", lambda: _code_record())
    monkeypatch.setattr(_provenance, "drift", lambda record: None)
    result = run(CommandService().execute(_status_ctx(), "/status", api=FakeCommandApi()))

    assert result.success is True
    assert (
        "Code\n  0.2.0-beta.6 @ aaaaaaaa | started 2026-09-21 14:13 UTC (up "
        in result.markdown
    )
    assert "restart to load newer code" not in result.markdown
    # The block sits after Tasks, before the thread/user footer.
    assert result.markdown.index("Tasks") < result.markdown.index("Code\n")
    assert result.markdown.index("Code\n") < result.markdown.index("thread: thread-1")


@pytest.mark.parametrize("is_admin, shown", [(True, True), (None, True), (False, False)])
def test_status_says_when_newer_code_is_on_disk(monkeypatch, is_admin, shown) -> None:
    """The restart hint is operator state: an admin and an agent actor (None,
    like every admin gate here) see it; a known non-admin, who cannot act on
    it, keeps the version line only."""
    from nymeria import _provenance

    monkeypatch.setattr(_provenance, "boot_record", lambda: _code_record(commit=None))
    monkeypatch.setattr(
        _provenance, "drift",
        lambda record: "the checkout moved to bbbbbbbb since this process started",
    )
    ctx = CommandContext(user_id="alice", thread_id="thread-1", actor="user",
                         surface="cli", is_admin=is_admin)
    result = run(CommandService().execute(ctx, "/status", api=FakeCommandApi()))

    assert "Code\n  0.2.0-beta.6 | started" in result.markdown
    assert (
        "  restart to load newer code: the checkout moved to bbbbbbbb since this "
        "process started" in result.markdown
    ) is shown


def test_status_survives_a_provenance_failure(monkeypatch) -> None:
    from nymeria import _provenance

    def boom():
        raise OSError("package dir vanished")

    monkeypatch.setattr(_provenance, "boot_record", boom)
    result = run(CommandService().execute(_status_ctx(), "/status", api=FakeCommandApi()))

    assert result.success is True
    assert "Code\n" not in result.markdown
    assert "Tasks" in result.markdown and "thread: thread-1" in result.markdown


def test_status_code_block_is_wired_to_the_real_boot_record() -> None:
    from nymeria import __version__

    result = run(CommandService().execute(_status_ctx(), "/status", api=FakeCommandApi()))

    assert f"Code\n  {__version__}" in result.markdown


# -- #434: the Settings file block ------------------------------------------


@pytest.fixture
def booted_settings_file(tmp_path, monkeypatch):
    """A container-shaped boot: (runtime file, boot fn). ``boot(text, **env)``
    sets the compose env (None = unset), writes the file, runs the real load."""
    from nymeria.config import settings as settings_mod

    settings_mod.reset_env_loading_state_for_tests()
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.setattr(settings_mod, "PROJECT_ROOT", app)
    monkeypatch.setattr(settings_mod, "_PROCESS_ROOT", app)
    monkeypatch.setattr(settings_mod, "_env_file_loading_suppressed", False)
    runtime = tmp_path / "settings.env"
    monkeypatch.setenv("NYMERIA_SETTINGS_FILE", str(runtime))

    def boot(text: str, **env: str | None) -> None:
        for key, value in env.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        runtime.write_text(text, encoding="utf-8")
        settings_mod.reset_env_loading_state_for_tests()
        settings_mod.load_env_files_into_environ(force=True)

    yield runtime, boot
    settings_mod.reset_env_loading_state_for_tests()


def _status_as(is_admin: bool | None, actor: Literal["user", "agent"] = "user") -> str:
    ctx = CommandContext(user_id="alice", thread_id="thread-1", actor=actor,
                         surface="cli", is_admin=is_admin)
    return run(CommandService().execute(ctx, "/status", api=FakeCommandApi())).markdown


@pytest.mark.parametrize(
    "is_admin, actor, shown",
    [(True, "user", True), (None, "agent", True), (False, "user", False)],
)
def test_status_names_what_the_app_saved_settings_override(
    booted_settings_file, is_admin, actor, shown
) -> None:
    """Operator state like the drift line: an admin and an agent actor see
    the shadowed keys with their class and the remedy; a known non-admin
    sees nothing. Names only, never a value."""
    runtime, boot = booted_settings_file
    boot(
        "OPENAI_API_KEY=sk-dummy-434-old\nLLM_BASE_URL=https://dummy-434.example/v1\n"
        "USER_TIMEZONE=Australia/Sydney\nTWITCH_CHANNEL=only-in-app\n",
        OPENAI_API_KEY="cpx-dummy-434", LLM_BASE_URL="http://proxy:8317/v1",
        USER_TIMEZONE="UTC", TWITCH_CHANNEL=None,
    )

    markdown = _status_as(is_admin, actor)

    assert ("Settings file\n" in markdown) is shown
    assert "dummy-434" not in markdown
    if shown:
        block = markdown.split("Settings file\n", 1)[1].split("\n\n", 1)[0]
        assert f"{runtime} (saved in the app) overrides values set elsewhere" in block
        assert (
            "LLM_BASE_URL (route), OPENAI_API_KEY (credential), USER_TIMEZONE" in block
        )
        assert "to use the other value: /settings clear <KEY>" in block
        assert "save it as OPENAI_DIRECT_API_KEY first" in block
        # Saved only in the app: silent here (doctor lists it).
        assert "TWITCH_CHANNEL" not in markdown
        assert markdown.index("Tasks") < markdown.index("Settings file")
        assert markdown.index("Settings file") < markdown.index("thread: thread-1")


def test_status_is_unchanged_when_nothing_is_shadowed(booted_settings_file, monkeypatch) -> None:
    _runtime, boot = booted_settings_file
    boot("TWITCH_CHANNEL=only-in-app\n", TWITCH_CHANNEL=None)
    with_file = _status_as(True)
    monkeypatch.delenv("NYMERIA_SETTINGS_FILE")
    without_file = _status_as(True)

    assert "Settings file" not in with_file
    # Everything but the uptime clause, which moves with the wall clock.
    strip = lambda text: [line for line in text.splitlines() if "started" not in line]  # noqa: E731
    assert strip(with_file) == strip(without_file)


def _clear_result(
    key: str,
    *,
    credential: bool = False,
    source: str = "elsewhere",
    restart_required: bool = False,
    direct_slot: str | None = None,
) -> dict[str, Any]:
    """The clear applier's whole reply (``clear_server_setting``; its key set
    is pinned in test_api_settings_router.py), so the command layer is tested
    against what it really receives, not a partial dict it has to guess at."""
    return {
        "message": f"Cleared {key} from the app's saved settings.",
        "cleared": key,
        "field": key.lower(),
        "updated": [key.lower()],
        "source": source,
        "credential": credential,
        "direct_slot": direct_slot,
        "restart_required": restart_required,
    }


class _ClearRecordingApi(FakeCommandApi):
    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__()
        self.clear_result = result

    async def clear_setting(self, key, *, user_id=None, gate_agent_writes=False):
        self.calls.append(("clear_setting", (key,), {"gate_agent_writes": gate_agent_writes}))
        return dict(self.clear_result)


@pytest.mark.parametrize(
    "key, credential, restart_required",
    [("OPENAI_API_KEY", True, False), ("EMBEDDING_PROVIDER", False, True)],
)
def test_settings_clear_renders_a_discard_or_a_pending_restart_as_a_warning(
    key, credential, restart_required
) -> None:
    # A discarded key and a value not live until a restart both get more than
    # a success tick. The applier's own copy is pinned end to end in
    # test_api_settings_router.py; here the command layer's verdict and the
    # call it makes (the raw key, a human's clear ungated) are the outcome.
    api = _ClearRecordingApi(
        _clear_result(key, credential=credential, restart_required=restart_required)
    )

    result = run(CommandService().execute(_ctx(), f"/settings clear {key}", api=api))

    assert result.success is True
    assert result.level == "warning"
    assert [call for call in api.calls if call[0] == "clear_setting"] == [
        ("clear_setting", (key,), {"gate_agent_writes": False})
    ]


def test_settings_clear_of_a_plain_setting_is_a_success() -> None:
    api = _ClearRecordingApi(_clear_result("USER_TIMEZONE"))

    result = run(CommandService().execute(_ctx(), "/env clear USER_TIMEZONE", api=api))

    assert result.success is True and result.level == "success"


def test_an_agent_clearing_a_sensitive_setting_alerts_the_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clear moves the route like a write does, so the #157 owner alert
    fires for an agent actor (and only for one)."""
    import nymeria.core.notification_dispatch as dispatch_mod

    alerts: list[str] = []
    monkeypatch.setattr(
        dispatch_mod,
        "send_owner_alert",
        lambda message, settings, *, user_id, thread_id="", task_id=None: alerts.append(
            message
        ),
    )
    api = _ClearRecordingApi(_clear_result("LLM_BASE_URL"))
    agent_ctx = CommandContext(user_id="alice", thread_id="thread-1", actor="agent",
                               surface="cli", is_admin=True)

    assert run(CommandService().execute(agent_ctx, "/settings clear LLM_BASE_URL", api=api)).success
    assert len(alerts) == 1
    assert "An agent cleared server setting LLM_BASE_URL" in alerts[0]
    assert run(CommandService().execute(_ctx(), "/settings clear LLM_BASE_URL", api=api)).success
    assert len(alerts) == 1


def test_an_agent_clearing_any_credential_alerts_the_owner_by_name_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clear is a pure discard, and the app's copy of a key may have been
    the only one, so an agent clearing ANY credential (not only the #157
    alert set) reaches the owner. The key's name, never its value."""
    import nymeria.core.notification_dispatch as dispatch_mod
    from nymeria.core.command_service import _CommandExecutor

    alerts: list[str] = []
    monkeypatch.setattr(
        dispatch_mod,
        "send_owner_alert",
        lambda message, settings, *, user_id, thread_id="", task_id=None: alerts.append(
            message
        ),
    )
    # The pre-clear read the alert would otherwise draw a "was" clause from.
    monkeypatch.setattr(
        _CommandExecutor, "_current_setting_value", lambda self, key: "sk-dummy-434-saved"
    )
    credential = _ClearRecordingApi(
        _clear_result("OPENAI_API_KEY", credential=True, direct_slot="OPENAI_DIRECT_API_KEY")
    )
    plain = _ClearRecordingApi(_clear_result("USER_TIMEZONE"))
    agent_ctx = CommandContext(user_id="alice", thread_id="thread-1", actor="agent",
                               surface="telegram", is_admin=True)

    run(CommandService().execute(agent_ctx, "/settings clear OPENAI_API_KEY", api=credential))
    run(CommandService().execute(_ctx(), "/settings clear OPENAI_API_KEY", api=credential))
    run(CommandService().execute(agent_ctx, "/settings clear USER_TIMEZONE", api=plain))

    assert len(alerts) == 1
    [alert] = alerts
    assert "An agent cleared server setting OPENAI_API_KEY" in alert
    assert "via telegram on thread thread-1" in alert
    assert "it now uses the value set elsewhere" in alert
    assert "The saved key is gone and is not shown here." in alert
    assert "dummy-434" not in alert and "sk-" not in alert


@pytest.mark.parametrize(
    "source, clause",
    [
        ("elsewhere", "; it now uses the value set elsewhere."),
        ("unset", "; nothing else sets it, so it is now unset."),
        # POSTGRES_URI is container-pinned and a credential: the line goes,
        # the value the compose file set stays.
        ("pinned", "; the container configuration fixes its value."),
    ],
)
def test_an_agent_clear_alert_says_where_the_value_now_comes_from(
    monkeypatch: pytest.MonkeyPatch, source: str, clause: str
) -> None:
    """Each of the applier's three sources gets its own sentence in the owner
    alert; none rides a catch-all (#434 delta review)."""
    import nymeria.core.notification_dispatch as dispatch_mod

    alerts: list[str] = []
    monkeypatch.setattr(
        dispatch_mod,
        "send_owner_alert",
        lambda message, settings, *, user_id, thread_id="", task_id=None: alerts.append(
            message
        ),
    )
    api = _ClearRecordingApi(_clear_result("POSTGRES_URI", credential=True, source=source))
    agent_ctx = CommandContext(user_id="alice", thread_id="thread-1", actor="agent",
                               surface="cli", is_admin=True)

    run(CommandService().execute(agent_ctx, "/settings clear POSTGRES_URI", api=api))

    [alert] = alerts
    assert f"from the app's saved settings{clause} The saved key is gone" in alert


def test_settings_clear_is_refused_for_a_non_admin_and_gated_for_an_agent() -> None:
    api = _ClearRecordingApi(_clear_result("USER_TIMEZONE"))
    refused = run(CommandService().execute(
        _ctx(is_admin=False), "/settings clear HOOKS_ENABLED", api=api
    ))
    agent_ctx = CommandContext(user_id="alice", thread_id="thread-1", actor="agent",
                               surface="cli", is_admin=True)
    blocked = run(CommandService().execute(agent_ctx, "/settings clear HOOKS_ENABLED", api=api))
    ordinary = run(CommandService().execute(agent_ctx, "/settings clear user_timezone", api=api))

    assert refused.success is False and "requires an admin" in refused.markdown.lower()
    assert blocked.success is False and "gating machinery" in blocked.markdown
    # The agent's ordinary clear goes through, carrying the gate for the
    # applier (the HTTP shape cannot see this layer's actor).
    assert ordinary.success is True
    assert [call for call in api.calls if call[0] == "clear_setting"] == [
        ("clear_setting", ("user_timezone",), {"gate_agent_writes": True})
    ]


def _hold_payload(
    *,
    expires_in: timedelta | None = timedelta(hours=2),
    reason: str = "auth_error",
) -> dict[str, Any]:
    """An active_llm_fallback dict in the GET /threads/{id}/config shape."""
    expires_at = (
        (datetime.now(timezone.utc) + expires_in).isoformat()
        if expires_in is not None
        else None
    )
    return {
        "provider": "anthropic",
        "model": "claude-haiku-4-5-20251001",
        "source_provider": "anthropic",
        "source_model": "claude-opus-5",
        "expires_at": expires_at,
        "reason": reason,
    }


def _status_ctx() -> CommandContext:
    return CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )


def test_status_shows_fallback_hold_and_marks_it_active() -> None:
    api = FakeCommandApi()
    api.thread_config = {"active_llm_fallback": _hold_payload()}

    result = run(CommandService().execute(_status_ctx(), "/status", api=api))

    assert result.success is True
    assert "global: gpt-test | openai | thinking: off" in result.markdown
    assert (
        "fallback hold (active): anthropic/claude-haiku-4-5-20251001 until"
        in result.markdown
    )
    assert "(revert: /fallback revert)" in result.markdown


def test_status_marks_thread_override_active_without_hold() -> None:
    api = FakeCommandApi()
    api.thread_config = {"llm_config": {"model": "kimi-k2", "provider": "moonshotai"}}

    result = run(CommandService().execute(_status_ctx(), "/status", api=api))

    assert "global: gpt-test | openai" in result.markdown
    assert "thread override (active): kimi-k2 (moonshotai)" in result.markdown
    assert "fallback hold" not in result.markdown


def test_status_shows_provider_only_thread_override() -> None:
    """/provider switch <p> thread writes provider with NO model; /status
    must not read that as "no override"."""
    api = FakeCommandApi()
    api.thread_config = {"llm_config": {"provider": "anthropic"}}

    result = run(CommandService().execute(_status_ctx(), "/status", api=api))

    assert "global: gpt-test | openai" in result.markdown
    assert "thread override (active): provider anthropic" in result.markdown


def test_status_hides_override_equal_to_global() -> None:
    """A pin equal to the global value changes nothing: single-line block,
    matching /context's precedent."""
    api = FakeCommandApi()
    api.thread_config = {"llm_config": {"model": "gpt-test", "provider": "openai"}}

    result = run(CommandService().execute(_status_ctx(), "/status", api=api))

    assert "  gpt-test | openai | thinking: off" in result.markdown
    assert "thread override" not in result.markdown
    assert "global:" not in result.markdown
    assert "(active)" not in result.markdown


def test_hold_line_gives_agent_actor_no_refused_command() -> None:
    """/fallback revert is agent_allowed=False, so the agent's hold line
    must not nudge it into a guaranteed refusal."""
    api = FakeCommandApi()
    api.thread_config = {"active_llm_fallback": _hold_payload()}

    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="agent",
                surface="agent",
            ),
            "/status",
            api=api,
        )
    )

    assert "fallback hold (active):" in result.markdown
    assert "(user can revert with /fallback revert)" in result.markdown
    assert "(revert: /fallback revert)" not in result.markdown


class _RaisingThreadConfigApi(FakeCommandApi):
    async def get_thread_config(
        self, thread_id: str, user_id: str | None = None
    ) -> dict[str, Any]:
        raise RuntimeError("thread config unavailable")


def test_status_and_fallback_degrade_when_thread_config_unreachable() -> None:
    """An unreachable (or refused: foreign thread) config read renders as
    "no hold", never an error and never leaked data."""
    api = _RaisingThreadConfigApi()

    status = run(CommandService().execute(_status_ctx(), "/status", api=api))
    fallback = run(CommandService().execute(_status_ctx(), "/fallback", api=api))

    assert status.success is True
    assert "fallback hold" not in status.markdown
    assert fallback.success is True
    assert "Active hold" not in fallback.markdown


def test_status_hold_outranks_thread_override() -> None:
    api = FakeCommandApi()
    api.thread_config = {
        "llm_config": {"model": "kimi-k2", "provider": "moonshotai"},
        "active_llm_fallback": _hold_payload(),
    }

    result = run(CommandService().execute(_status_ctx(), "/status", api=api))

    assert "global: gpt-test | openai" in result.markdown
    assert "thread override: kimi-k2 (moonshotai)" in result.markdown
    assert "fallback hold (active):" in result.markdown
    # Exactly one line carries the marker: hold > override > global.
    assert result.markdown.count("(active)") == 1


def test_status_without_override_or_hold_keeps_single_model_line() -> None:
    result = run(
        CommandService().execute(_status_ctx(), "/status", api=FakeCommandApi())
    )

    assert "  gpt-test | openai | thinking: off" in result.markdown
    assert "global:" not in result.markdown
    assert "(active)" not in result.markdown
    assert "fallback hold" not in result.markdown


def test_status_ignores_expired_hold() -> None:
    api = FakeCommandApi()
    api.thread_config = {
        "active_llm_fallback": _hold_payload(expires_in=-timedelta(minutes=5))
    }

    result = run(CommandService().execute(_status_ctx(), "/status", api=api))

    assert "fallback hold" not in result.markdown
    assert "(active)" not in result.markdown


def test_status_permanent_hold_renders_permanent() -> None:
    api = FakeCommandApi()
    api.thread_config = {"active_llm_fallback": _hold_payload(expires_in=None)}

    result = run(CommandService().execute(_status_ctx(), "/status", api=api))

    assert (
        "fallback hold (active): anthropic/claude-haiku-4-5-20251001 "
        "permanent (revert: /fallback revert)" in result.markdown
    )
    assert "until" not in result.markdown


def test_fallback_list_shows_active_hold_line() -> None:
    api = FakeCommandApi()
    api.thread_config = {"active_llm_fallback": _hold_payload()}

    result = run(CommandService().execute(_status_ctx(), "/fallback", api=api))

    assert result.success is True
    assert (
        "Active hold (this thread): anthropic/claude-haiku-4-5-20251001 until"
        in result.markdown
    )
    assert "(revert: /fallback revert)" in result.markdown


def test_fallback_list_without_thread_has_no_hold_line() -> None:
    api = FakeCommandApi()
    api.thread_config = {"active_llm_fallback": _hold_payload()}

    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice", thread_id=None, actor="user", surface="cli"
            ),
            "/fallback",
            api=api,
        )
    )

    assert result.success is True
    assert "Active hold" not in result.markdown


def test_fallback_status_renders_hold_without_inprocess_manager() -> None:
    """The HTTP command shape has no thread-config manager; the hold section
    must come from get_thread_config (the same source the GUI chip reads)
    instead of silently vanishing."""
    api = FakeCommandApi()
    api.thread_config = {"active_llm_fallback": _hold_payload()}

    result = run(
        CommandService().execute(_status_ctx(), "/fallback status", api=api)
    )

    assert result.success is True
    assert (
        "This thread: on anthropic/claude-haiku-4-5-20251001 "
        "(from claude-opus-5; reason: auth_error) until" in result.markdown
    )
    assert "(revert: /fallback revert)" in result.markdown


def test_context_degrades_when_parallel_fetch_returns_base_exception() -> None:
    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="cli",
                is_admin=True,
            ),
            "/context",
            api=_FailingContextCommandApi(),
        )
    )

    assert result.success is True
    assert "### Context Breakdown" in result.markdown
    assert "gpt-test | openai" in result.markdown
    # Was pinned as "0 / 0 tokens", which encoded the defect: a window of zero
    # capacity is the ABSENCE of a reading, not a reading. The degradation this
    # test exists for is unchanged; only the honesty of the unknown case moved.
    assert "unavailable" in result.markdown
    assert "0 / 0 tokens" not in result.markdown


def test_memory_limit_command_shows_usage_and_updates_limits() -> None:
    service = CommandService()
    api = FakeCommandApi()
    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )

    shown = run(service.execute(ctx, "/memory limit", api=api))
    global_set = run(service.execute(ctx, "/memory limit 12000 global", api=api))
    thread_set = run(service.execute(ctx, "/memory limit 6000 thread", api=api))
    thread_clear = run(service.execute(ctx, "/memory limit inherit thread", api=api))

    assert shown.success is True
    assert "global: 8 / 8000 chars" in shown.markdown
    # Team memory is budgeted per team, from its own setting.
    assert "team: 7000 chars per team" in shown.markdown
    assert global_set.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "global_memory_char_limit": 12000},
    ) in api.calls
    assert thread_set.success is True
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "memory_char_limit": 6000},
    ) in api.calls
    assert thread_clear.success is True
    assert api.thread_config["memory_char_limit"] is None


def test_sequential_tools_command_shows_status_and_updates() -> None:
    service = CommandService()
    api = FakeCommandApi()
    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )

    shown = run(service.execute(ctx, "/sequential-tools", api=api))
    thread_on = run(service.execute(ctx, "/sequential-tools on", api=api))
    thread_off = run(service.execute(ctx, "/sequential-tools off", api=api))
    thread_inherit = run(service.execute(ctx, "/sequential-tools inherit", api=api))
    global_on = run(service.execute(ctx, "/sequential-tools on global", api=api))

    # Status: global default off, thread inherits (no override set).
    assert shown.success is True
    assert "global: off" in shown.markdown
    assert "inherits global" in shown.markdown

    # Thread override on / off go to update_thread_config as a flat boolean.
    assert thread_on.success is True
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "sequential_tool_execution": True},
    ) in api.calls
    assert thread_off.success is True
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "sequential_tool_execution": False},
    ) in api.calls

    # inherit clears the override.
    assert thread_inherit.success is True
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "clear_sequential_tool_execution": True},
    ) in api.calls

    # global writes the server setting.
    assert global_on.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "sequential_tool_execution": True},
    ) in api.calls


def test_sequential_tools_command_global_works_without_thread() -> None:
    # The global scope must not require a thread; the default (thread) scope
    # does, and never silently falls back to writing the global default.
    service = CommandService()
    api = FakeCommandApi()
    ctx = CommandContext(
        user_id="alice",
        thread_id=None,
        actor="user",
        surface="cli",
        is_admin=True,
    )

    global_off = run(service.execute(ctx, "/sequential-tools off global", api=api))
    assert global_off.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "sequential_tool_execution": False},
    ) in api.calls

    needs_thread = run(service.execute(ctx, "/sequential-tools on", api=api))
    assert needs_thread.success is False
    assert "requires an active thread" in needs_thread.markdown
    # Exactly one global write happened: the default scope did not become
    # "global" just because there was no thread to write.
    assert [call for call in api.calls if call[0] == "update_settings"] == [
        ("update_settings", (), {"user_id": "alice", "sequential_tool_execution": False})
    ]


def test_sequential_tools_command_status_shows_override_and_default_alias() -> None:
    # Covers the status (override) display branch and the `default` alias of `inherit`.
    service = CommandService()
    api = FakeCommandApi()
    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )

    # An explicit thread override renders distinctly from "inherits global".
    run(service.execute(ctx, "/sequential-tools on", api=api))
    status = run(service.execute(ctx, "/sequential-tools", api=api))
    assert status.success is True
    assert "thread: on (override)" in status.markdown

    # `default` is an alias of `inherit` and clears the override.
    cleared = run(service.execute(ctx, "/sequential-tools default", api=api))
    assert cleared.success is True
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "clear_sequential_tool_execution": True},
    ) in api.calls


def test_sequential_tools_in_process_whitelist_persists_tristate() -> None:
    """Slash commands persist via ``CommandBackendClient.update_thread_config``,
    NOT the HTTP PATCH route, so its separate kwarg whitelist must round-trip the
    tri-state. Locks on->True, off->explicit False (not omitted), clear->None, and
    the clear-flag-wins precedence the HTTP route also enforces.
    """
    from nymeria.core.thread_config import ThreadConfig

    class _Manager:
        def __init__(self) -> None:
            self.configs: dict[str, ThreadConfig] = {}

        def get_config(self, thread_id: str):
            return self.configs.get(thread_id)

        def save_config(self, tc: ThreadConfig) -> bool:
            self.configs[tc.thread_id] = tc
            return True

    manager = _Manager()
    agent = SimpleNamespace(
        thread_config_manager=manager,
        # The config write also ensures the thread's metadata row (#272).
        thread_metadata_manager=SimpleNamespace(ensure_thread_unless_deleting=lambda uid, tid: None),
        accounts_repo=SimpleNamespace(claim_thread=lambda tid, uid: uid),
        invalidate_thread_config_cache=lambda tid: None,
    )
    user = _CommandBackendUser(id="alice", role="admin")
    client = CommandBackendClient(agent, user=user)

    run(client.update_thread_config("t1", user_id="alice", sequential_tool_execution=True))
    assert manager.configs["t1"].sequential_tool_execution is True

    run(client.update_thread_config("t1", user_id="alice", sequential_tool_execution=False))
    assert manager.configs["t1"].sequential_tool_execution is False

    run(client.update_thread_config("t1", user_id="alice", clear_sequential_tool_execution=True))
    assert manager.configs["t1"].sequential_tool_execution is None

    # The clear flag wins even when a boolean is also supplied (HTTP-route parity).
    run(
        client.update_thread_config(
            "t1",
            user_id="alice",
            sequential_tool_execution=True,
            clear_sequential_tool_execution=True,
        )
    )
    assert manager.configs["t1"].sequential_tool_execution is None


def test_fast_and_smart_commands_are_gone() -> None:
    """The fast/smart tiers were retired for the main/background/fallback
    roles: their commands no longer exist, and nothing is written."""
    service = CommandService()
    api = FakeCommandApi()
    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )

    for line in ("/fast", "/smart on", "/fast set gpt-mini", "/smart set x"):
        result = run(service.execute(ctx, line, api=api))
        assert result.success is False, line
    assert not any(
        name in {"update_settings", "update_thread_config"} for name, _a, _kw in api.calls
    )
    names = {cmd.name for cmd in service._commands.values()}
    assert not names & {"fast", "smart", "fast set", "smart set"}


class _BackgroundSetCommandApi(FakeCommandApi):
    async def get_settings(self, user_id: str | None = None) -> dict[str, Any]:
        data = await super().get_settings(user_id=user_id)
        data["llm_background_model"] = "anthropic:claude-haiku-4-5-20251001"
        data["llm_background_base_url"] = "http://localhost:1234/v1"
        return data


def test_background_show_with_a_model_names_its_route() -> None:
    service = CommandService()
    api = _BackgroundSetCommandApi()
    ctx = CommandContext(user_id="alice", thread_id="thread-1", actor="user", surface="cli", is_admin=True)

    shown = run(service.execute(ctx, "/background", api=api))
    assert shown.success is True
    assert "Background model: anthropic:claude-haiku-4-5-20251001" in shown.markdown
    assert "Resolves to: claude-haiku-4-5-20251001 (anthropic)" in shown.markdown
    assert "Base URL override: http://localhost:1234/v1" in shown.markdown


class _RoleNamedBackgroundApi(FakeCommandApi):
    async def get_settings(self, user_id: str | None = None) -> dict[str, Any]:
        data = await super().get_settings(user_id=user_id)
        data["llm_background_model"] = "main"  # e.g. written straight into the env file
        return data


def test_background_show_flags_a_role_name_stored_as_the_model() -> None:
    service = CommandService()
    ctx = CommandContext(user_id="alice", thread_id="thread-1", actor="user", surface="cli", is_admin=True)

    shown = run(service.execute(ctx, "/background", api=_RoleNamedBackgroundApi()))

    assert shown.success is True
    assert "which is a role name, not a model id" in shown.markdown
    assert "Background features are off" in shown.markdown
    assert "Resolves to" not in shown.markdown


def test_background_command_shows_set_and_clears() -> None:
    service = CommandService()
    api = FakeCommandApi()
    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )

    # Show: unset background says the features are off and how to set one;
    # it never names the main model as a stand-in, and writes nothing.
    shown = run(service.execute(ctx, "/background", api=api))
    assert shown.success is True
    assert "Background model: not set." in shown.markdown
    assert "Background features are off" in shown.markdown
    assert "/background set <model>" in shown.markdown
    assert "gpt-test" not in shown.markdown
    assert not any(name == "update_settings" for name, _a, _kw in api.calls)

    # Set the model.
    did_set = run(service.execute(ctx, "/background set llama-3.3-70b", api=api))
    assert did_set.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_background_model": "llama-3.3-70b"},
    ) in api.calls

    # Set a base URL override.
    did_url = run(service.execute(ctx, "/background set-url http://localhost:1234/v1", api=api))
    assert did_url.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_background_base_url": "http://localhost:1234/v1"},
    ) in api.calls

    # Clear writes empty strings for both keys.
    did_clear = run(service.execute(ctx, "/background clear", api=api))
    assert did_clear.success is True
    assert "Background features are off" in did_clear.markdown
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_background_model": "", "llm_background_base_url": ""},
    ) in api.calls

    # Global-only: never touches the thread config.
    assert not any(name == "update_thread_config" for name, _a, _kw in api.calls)


def test_background_set_rejects_tier_alias() -> None:
    service = CommandService()
    api = FakeCommandApi()
    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )

    for role in ("smart", "main", "fast", "background"):
        result = run(service.execute(ctx, f"/background set {role}", api=api))
        assert result.success is False, role
    assert not any(name == "update_settings" for name, _a, _kw in api.calls)


def test_fallback_add_updates_global_chain() -> None:
    service = CommandService()
    api = FakeCommandApi()
    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )

    added = run(service.execute(ctx, "/fallback add openai:gpt-4o-mini", api=api))

    assert added.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_fallback_models": "openai:gpt-4o-mini"},
    ) in api.calls


class _OffEffortCommandApi(FakeCommandApi):
    async def get_settings(self, user_id: str | None = None) -> dict[str, Any]:
        data = await super().get_settings(user_id=user_id)
        data["llm_reasoning_effort"] = "off"
        return data


def test_think_on_global_clears_persisted_off_effort() -> None:
    """/think on global after /think off must clear effort="off" (null)."""
    api = _OffEffortCommandApi()

    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="cli",
                is_admin=True,
            ),
            "/think on global",
            api=api,
        )
    )

    assert result.success is True
    assert "effort reset to default" in result.markdown
    updates = [call for call in api.calls if call[0] == "update_settings"]
    assert updates == [
        (
            "update_settings",
            (),
            {
                "user_id": "alice",
                "llm_extended_thinking": True,
                "llm_reasoning_effort": None,
            },
        )
    ]


def test_think_on_in_thread_with_global_off_guides_instead_of_no_op() -> None:
    """A thread-scoped on cannot neutralize a globally persisted "off"
    (the choke point resolves a thread "" back to the global value), so the
    handler must guide instead of writing a no-op."""
    api = _OffEffortCommandApi()

    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="cli",
                is_admin=True,
            ),
            "/think on",
            api=api,
        )
    )

    assert result.success is False
    assert "/think on global" in result.markdown
    assert not [call for call in api.calls if call[0] == "update_settings"]
    assert not [call for call in api.calls if call[0] == "update_thread_config"]


def test_think_on_defaults_to_thread_scope_when_thread_active() -> None:
    api = FakeCommandApi()

    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="cli",
                is_admin=True,
            ),
            "/think on",
            api=api,
        )
    )

    assert result.success is True
    assert "this thread" in result.markdown
    assert not [call for call in api.calls if call[0] == "update_settings"]
    thread_updates = [
        call for call in api.calls if call[0] == "update_thread_config"
    ]
    assert thread_updates == [
        (
            "update_thread_config",
            ("thread-1",),
            {"user_id": "alice", "llm_config": {"extended_thinking": True}},
        )
    ]


def test_think_on_without_persisted_off_leaves_effort_untouched() -> None:
    api = FakeCommandApi()

    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="cli",
                is_admin=True,
            ),
            "/think on global",
            api=api,
        )
    )

    assert result.success is True
    updates = [call for call in api.calls if call[0] == "update_settings"]
    assert updates == [
        (
            "update_settings",
            (),
            {"user_id": "alice", "llm_extended_thinking": True},
        )
    ]


class _ModeledCommandApi(FakeCommandApi):
    """FakeCommandApi reporting a global provider/model for clamp notes."""

    def __init__(self, provider: str, model: str) -> None:
        super().__init__()
        self.provider = provider
        self.model = model

    async def get_settings(self, user_id: str | None = None) -> dict[str, Any]:
        data = await super().get_settings(user_id=user_id)
        data["llm_provider"] = self.provider
        data["llm_model"] = self.model
        return data


def _run_think(api: FakeCommandApi, command: str):
    return run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="cli",
                is_admin=True,
                supports_forms=True,
            ),
            command,
            api=api,
        )
    )


def test_think_over_ask_reports_clamped_level() -> None:
    api = _ModeledCommandApi("openai", "gpt-5.1")

    result = _run_think(api, "/think xhigh")

    assert result.success is True
    assert "effort: xhigh" in result.markdown
    assert "gpt-5.1 runs at high" in result.markdown


def test_think_supported_level_has_no_clamp_note() -> None:
    api = _ModeledCommandApi("anthropic", "claude-opus-4-8")

    result = _run_think(api, "/think max")

    assert result.success is True
    assert "runs at" not in result.markdown


def test_think_off_on_undisableable_model_reports_floor() -> None:
    api = _ModeledCommandApi("anthropic", "claude-fable-5")

    result = _run_think(api, "/think off")

    assert result.success is True
    assert "cannot disable thinking" in result.markdown
    assert "runs at low" in result.markdown


def test_think_show_lists_supported_levels() -> None:
    api = _ModeledCommandApi("anthropic", "claude-fable-5")

    result = _run_think(api, "/think")

    assert result.success is True
    assert "low, medium, high, xhigh, max (claude-fable-5)" in result.markdown
    # Scope-aware show: global state plus the active thread's override row.
    assert "Global" in result.markdown
    assert "Effective" in result.markdown


def test_think_level_in_thread_writes_thread_config_and_reasoning_hint() -> None:
    api = FakeCommandApi()

    result = _run_think(api, "/think high")

    assert result.success is True
    assert "this thread" in result.markdown
    thread_updates = [
        call for call in api.calls if call[0] == "update_thread_config"
    ]
    assert thread_updates == [
        (
            "update_thread_config",
            ("thread-1",),
            {
                "user_id": "alice",
                "llm_config": {"extended_thinking": True, "reasoning_effort": "high"},
            },
        )
    ]
    assert result.data == {"state": {"reasoning": {"enabled": True, "effort": "high"}}}


def test_think_off_in_thread_persists_off_and_hint_disables() -> None:
    api = FakeCommandApi()

    result = _run_think(api, "/think off")

    assert result.success is True
    thread_updates = [
        call for call in api.calls if call[0] == "update_thread_config"
    ]
    assert thread_updates == [
        (
            "update_thread_config",
            ("thread-1",),
            {
                "user_id": "alice",
                "llm_config": {"extended_thinking": False, "reasoning_effort": "off"},
            },
        )
    ]
    assert result.data is not None
    assert result.data["state"]["reasoning"]["enabled"] is False


def test_reasoning_and_thinking_are_catalog_aliases_of_think() -> None:
    api = FakeCommandApi()

    shown = _run_think(api, "/reasoning")
    assert shown.success is True
    assert "Thinking:" in shown.markdown

    set_result = _run_think(api, "/thinking medium global")
    assert set_result.success is True
    updates = [call for call in api.calls if call[0] == "update_settings"]
    assert updates == [
        (
            "update_settings",
            (),
            {
                "user_id": "alice",
                "llm_extended_thinking": True,
                "llm_reasoning_effort": "medium",
            },
        )
    ]


def test_think_bare_attaches_the_scope_form() -> None:
    """Bare /think keeps its markdown and declares the level picker: one tab
    per writable scope, each with its own tab-level submit template."""
    api = FakeCommandApi()
    api.thread_config["llm_config"] = {"reasoning_effort": "medium"}

    result = _run_think(api, "/think")

    assert result.success is True
    assert "Thinking:" in result.markdown  # fallback intact
    form = (result.data or {}).get("form")
    assert form is not None
    assert form["title"] == "Thinking"
    assert form["submit"] == {"command": "think {thread_level} thread"}
    labels = [tab["label"] for tab in form["tabs"]]
    assert labels == ["This thread", "Global"]
    assert form["tabs"][0]["submit"] == {"command": "think {thread_level} thread"}
    assert form["tabs"][1]["submit"] == {"command": "think {global_level} global"}
    # Distinct field keys per tab: the CLI renderer keys its cursor by field
    # key alone, so a shared key would park the cursor on the OTHER tab's
    # current value (last tab wins in init_state) and Enter would apply the
    # wrong level.
    assert form["tabs"][0]["fields"][0]["key"] == "thread_level"
    assert form["tabs"][1]["fields"][0]["key"] == "global_level"

    def current_of(tab: dict[str, Any]) -> str:
        options = tab["fields"][0]["options"]
        assert [o["id"] for o in options] == [
            "off", "on", "low", "medium", "high", "xhigh", "max",
        ]
        return next(o["id"] for o in options if o["current"])

    # Thread tab parks on the thread's effective value (the override);
    # global tab on the global state (thinking disabled, no effort).
    assert current_of(form["tabs"][0]) == "medium"
    assert current_of(form["tabs"][1]) == "off"


def test_think_form_meta_carries_clamp_notes_for_the_active_model() -> None:
    api = _ModeledCommandApi("openai", "gpt-5.1")

    result = _run_think(api, "/think")

    form = (result.data or {}).get("form")
    assert form is not None
    options = form["tabs"][0]["fields"][0]["options"]
    xhigh = next(o for o in options if o["id"] == "xhigh")
    assert xhigh["meta"] == "runs at high"


def test_think_bare_without_thread_offers_only_the_global_tab() -> None:
    api = FakeCommandApi()

    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="",
                actor="user",
                surface="cli",
                is_admin=True,
                supports_forms=True,
            ),
            "/think",
            api=api,
        )
    )

    assert result.success is True
    form = (result.data or {}).get("form")
    assert form is not None
    assert [tab["label"] for tab in form["tabs"]] == ["Global"]
    assert form["submit"] == {"command": "think {global_level} global"}


def test_think_show_reports_on_for_an_effort_only_config() -> None:
    """A persisted level enables thinking at every provider factory even
    with the extended_thinking flag off (they gate on either signal), so the
    status line and the form's current flag agree on that."""

    class _EffortOnlyApi(FakeCommandApi):
        async def get_settings(self, user_id: str | None = None) -> dict[str, Any]:
            data = await super().get_settings(user_id=user_id)
            data["llm_reasoning_effort"] = "high"
            return data

    result = _run_think(_EffortOnlyApi(), "/think")

    assert result.success is True
    assert "Thinking: on" in result.markdown
    form = (result.data or {}).get("form")
    assert form is not None
    options = form["tabs"][1]["fields"][0]["options"]
    assert next(o["id"] for o in options if o["current"]) == "high"


def test_think_rejects_unknown_tokens() -> None:
    api = FakeCommandApi()

    result = _run_think(api, "/think sideways")

    assert result.success is False
    assert "Usage:" in result.markdown
    assert not [call for call in api.calls if call[0].startswith("update_")]


# ── /settings (delegating alias of the /config family) ─────────────────────


def _run_command(
    api: FakeCommandApi,
    command: str,
    *,
    is_admin: bool = True,
    surface: str = "cli",
):
    return run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface=surface,
                is_admin=is_admin,
                supports_forms=True,
            ),
            command,
            api=api,
        )
    )


def test_settings_bare_and_view_delegate_to_config_show() -> None:
    api = FakeCommandApi()

    bare = _run_command(api, "/settings")
    view = _run_command(api, "/settings view")

    for result in (bare, view):
        assert result.success is True
        assert "provider: openai" in result.markdown
        assert "model: gpt-test" in result.markdown


def test_settings_readout_names_each_memory_budget() -> None:
    shown = _run_command(FakeCommandApi(), "/settings")

    assert shown.success is True
    assert "memory char limits: global 8000, thread 9000, team 7000" in shown.markdown


def test_settings_get_and_set_delegate_to_config_handlers() -> None:
    api = FakeCommandApi()

    got = _run_command(api, "/settings get llm_model")
    assert got.success is True
    assert "llm_model = gpt-test" in got.markdown

    set_result = _run_command(api, "/settings set log_level DEBUG")
    assert set_result.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "log_level": "DEBUG"},
    ) in api.calls

    unknown = _run_command(api, "/settings frobnicate")
    assert unknown.success is False
    assert "do not fit this command" in unknown.markdown
    assert "frobnicate" not in unknown.markdown
    assert "Valid subcommands: clear, get, reload, set." in unknown.markdown
    assert "Usage: `/settings`" in unknown.markdown


# ── /provider family ────────────────────────────────────────────────────────


def test_provider_show_reports_active_provider_and_credential_status() -> None:
    api = FakeCommandApi()
    api.env_set_keys = {"openai_api_key"}

    result = _run_command(api, "/provider")

    assert result.success is True
    assert "OpenAI" in result.markdown
    assert "authenticated (server)" in result.markdown
    assert "gpt-test" in result.markdown


def test_provider_show_degrades_when_env_listing_is_admin_gated() -> None:
    class _EnvDeniedApi(FakeCommandApi):
        async def get_env_vars(self, *, user_id: str | None = None) -> dict[str, Any]:
            raise RuntimeError("403 admin required")

    result = _run_command(_EnvDeniedApi(), "/provider")

    assert result.success is True
    assert "unknown (unavailable (admin only))" in result.markdown


def test_provider_root_attaches_the_providers_cliproxy_form() -> None:
    """Bare /provider keeps its markdown and declares the two-layer entry
    point: a Providers tab (registry-wide, tier-grouped) submitting into
    the per-provider ACTION step (/provider <name>), and a CLIProxy tab
    listing the subscription-OAuth catalog behind /provider cliproxy."""
    api = FakeCommandApi()
    api.env_set_keys = {"openai_api_key"}

    result = _run_command(api, "/provider")

    assert result.success is True
    assert "Active provider" in result.markdown  # fallback intact
    form = (result.data or {}).get("form")
    assert form is not None
    assert form["version"] == 1
    assert form["title"] == "Provider"
    assert form["submit"] == {"command": "provider {provider}"}
    labels = [tab["label"] for tab in form["tabs"]]
    assert labels == ["Providers", "CLIProxy"]
    assert form["tabs"][0]["submit"] == {"command": "provider {provider}"}
    assert form["tabs"][1]["submit"] == {"command": "provider cliproxy {target}"}

    fields = form["tabs"][0]["fields"]
    assert [field["kind"] for field in fields] == ["search", "radio"]
    options = fields[1]["options"]
    by_id = {option["id"]: option for option in options}
    # Registry-wide, not the /provider set trio.
    assert "groq" in by_id
    assert by_id["openai"]["current"] is True
    # Credential status rides meta for the managed trio only.
    assert "authenticated" in by_id["openai"]["meta"]
    assert "authenticated" not in by_id["groq"]["meta"]
    # notes_for_user is folded into meta (the renderer shows meta OR
    # description, and meta is never empty here); description stays empty.
    from nymeria.config.llm_providers import get_llm_provider_spec

    groq_spec = get_llm_provider_spec("groq")
    assert groq_spec is not None and groq_spec.notes_for_user
    assert groq_spec.notes_for_user in by_id["groq"]["meta"]
    assert all(not option["description"] for option in options)
    # Grouped by tier: every native option precedes the first gateway one.
    tiers = ["[NATIVE]" if "[NATIVE]" in o["meta"] else "" for o in options]
    assert "[NATIVE]" not in tiers[tiers.index("") :]
    # The CLIProxy tab mirrors the subscription catalog.
    from nymeria.cliproxy.catalog import list_cliproxy_providers

    cliproxy_ids = [o["id"] for o in form["tabs"][1]["fields"][0]["options"]]
    assert cliproxy_ids == [spec.id for spec in list_cliproxy_providers()]
    assert "claude" in cliproxy_ids
    # No secret material anywhere in the payload.
    assert "sk-" not in str(form)


def test_provider_cliproxy_reports_target_route_and_management_status() -> None:
    api = FakeCommandApi()

    overview = _run_command(api, "/provider cliproxy")
    assert overview.success is True
    assert "claude" in overview.markdown
    assert "not configured" in overview.markdown

    detail = _run_command(api, "/provider cliproxy claude")
    assert detail.success is True
    assert "Claude (Max/Pro subscription)" in detail.markdown
    assert "anthropic" in detail.markdown  # route shape
    assert "cliproxy_management_url" in detail.markdown  # enable guidance

    unknown = _run_command(api, "/provider cliproxy nope")
    assert unknown.success is False
    assert "Unknown CLIProxy target" in unknown.markdown


def test_provider_root_gives_non_admins_the_picker_without_cliproxy() -> None:
    """The picker now submits into the ungated action step, so non-admins
    browse too (their action step offers the thread scope); only the
    CLIProxy tab, whose submit target refuses them, is dropped. The agent
    actor gets the same treatment (provider cliproxy is agent_allowed
    False)."""
    api = FakeCommandApi()

    result = _run_command(api, "/provider", is_admin=False)

    assert result.success is True
    assert "Active provider" in result.markdown
    form = (result.data or {}).get("form")
    assert form is not None
    labels = [tab["label"] for tab in form["tabs"]]
    assert labels == ["Providers"]
    assert form["tabs"][0]["submit"] == {"command": "provider {provider}"}

    agent_result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="agent",
                surface="agent",
                is_admin=None,
                # The flag controls DELIVERY, the actor controls CONTENT:
                # an agent-driven form client still gets the agent-shaped tabs.
                supports_forms=True,
            ),
            "/provider",
            api=api,
        )
    )
    agent_form = (agent_result.data or {}).get("form")
    assert agent_form is not None
    assert [tab["label"] for tab in agent_form["tabs"]] == ["Providers"]


def test_provider_action_step_offers_use_setup_cliproxy_and_test() -> None:
    """/provider <name> is the per-provider action step: status markdown
    plus tabs of next moves, each submitting a REAL registered command so
    the dispatch gate stays the only authorization layer."""
    api = FakeCommandApi()

    result = _run_command(api, "/provider anthropic")

    assert result.success is True
    assert "Provider: Anthropic" in result.markdown
    assert "missing key" in result.markdown  # credential row, trio provider
    # The markdown fallback names every typed equivalent.
    assert "/provider switch anthropic [global|thread]" in result.markdown
    assert "/provider setup anthropic" in result.markdown
    assert "/provider cliproxy claude" in result.markdown
    assert "/provider test anthropic" in result.markdown

    form = (result.data or {}).get("form")
    assert form is not None
    assert form["title"] == "Provider: Anthropic"
    labels = [tab["label"] for tab in form["tabs"]]
    # anthropic has a CLIProxy OAuth target (claude), so all four tabs.
    assert labels == ["Use", "Set up", "CLIProxy", "Test"]
    submits = {tab["label"]: tab["submit"]["command"] for tab in form["tabs"]}
    assert submits == {
        "Use": "provider switch anthropic {scope}",
        "Set up": "provider setup anthropic",
        "CLIProxy": "provider cliproxy {target}",
        "Test": "provider test anthropic",
    }
    by_label = {tab["label"]: tab for tab in form["tabs"]}
    scope_ids = [
        option["id"] for option in by_label["Use"]["fields"][0]["options"]
    ]
    assert scope_ids == ["thread", "global"]
    # Set up and Test are fieldless ACTION tabs (#139): their placeholder-
    # free templates dispatch as-is on Enter, and the description explains
    # the action (this retired the live-token one-option-radio workaround).
    assert by_label["Set up"]["fields"] == []
    assert "Chained setup" in by_label["Set up"]["description"]
    assert by_label["Test"]["fields"] == []
    assert "connectivity test" in by_label["Test"]["description"]
    assert "claude" in [
        o["id"] for o in by_label["CLIProxy"]["fields"][0]["options"]
    ]
    # Distinct field keys across the fielded tabs (the /think cursor trap).
    keys = [
        tab["fields"][0]["key"] for tab in form["tabs"] if tab["fields"]
    ]
    assert len(keys) == len(set(keys))
    assert "sk-" not in str(form)


def test_provider_action_step_without_cliproxy_target_or_thread() -> None:
    api = FakeCommandApi()
    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id=None,
                actor="user",
                surface="cli",
                is_admin=True,
                supports_forms=True,
            ),
            "/provider groq",
            api=api,
        )
    )

    assert result.success is True
    assert "GROQ_API_KEY" in result.markdown  # untracked provider env hint
    form = (result.data or {}).get("form")
    assert form is not None
    labels = [tab["label"] for tab in form["tabs"]]
    # groq has no OAuth target; no thread context, so scope offers global only.
    assert labels == ["Use", "Set up", "Test"]
    by_label = {tab["label"]: tab for tab in form["tabs"]}
    scope_ids = [
        option["id"] for option in by_label["Use"]["fields"][0]["options"]
    ]
    assert scope_ids == ["global"]


def test_provider_action_step_marks_current_scopes() -> None:
    api = FakeCommandApi()
    api.thread_config["llm_config"] = {"provider": "anthropic"}

    result = _run_command(api, "/provider anthropic")

    assert "this thread's override" in result.markdown
    form = (result.data or {}).get("form")
    scope = {
        option["id"]: option
        for option in form["tabs"][0]["fields"][0]["options"]
    }
    assert scope["thread"]["current"] is True
    assert scope["global"]["current"] is False

    active = _run_command(api, "/provider openai")
    assert "the global default" in active.markdown
    active_form = (active.data or {}).get("form")
    active_scope = {
        option["id"]: option
        for option in active_form["tabs"][0]["fields"][0]["options"]
    }
    assert active_scope["global"]["current"] is True


def test_provider_action_step_non_admin_gets_thread_scope_only() -> None:
    api = FakeCommandApi()

    result = _run_command(api, "/provider anthropic", is_admin=False)

    assert result.success is True
    # The markdown offers only what the caller can run.
    assert "/provider switch anthropic" in result.markdown
    assert "/provider setup" not in result.markdown
    assert "/provider test" not in result.markdown
    form = (result.data or {}).get("form")
    assert form is not None
    labels = [tab["label"] for tab in form["tabs"]]
    assert labels == ["Use"]
    scope_ids = [
        option["id"] for option in form["tabs"][0]["fields"][0]["options"]
    ]
    assert scope_ids == ["thread"]


def test_provider_action_step_agent_actor_omits_the_secret_flows() -> None:
    # provider setup / cliproxy are agent_allowed=False at dispatch; the
    # action step mirrors that cosmetically so the agent is never handed a
    # submit it cannot run. Switch and test stay for an admin's agent with
    # full command access (an unresolved role is not an admin, and is not
    # offered the admin-only test either).
    api = FakeCommandApi()
    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="agent",
                surface="agent",
                is_admin=True,
                supports_forms=True,
            ),
            "/provider anthropic",
            api=api,
        )
    )

    assert result.success is True
    assert "/provider setup" not in result.markdown
    assert "/provider cliproxy" not in result.markdown
    assert "/provider test anthropic" in result.markdown
    form = (result.data or {}).get("form")
    assert form is not None
    labels = [tab["label"] for tab in form["tabs"]]
    assert labels == ["Use", "Test"]


def test_provider_action_step_unknown_provider() -> None:
    api = FakeCommandApi()

    result = _run_command(api, "/provider bogus")

    assert result.success is False
    assert "Unknown provider" in result.markdown
    assert "/provider list" in result.markdown


def test_provider_action_step_suggests_mistyped_subcommands() -> None:
    # One token is valid grammar now, so "/provider lst" reaches the
    # action step; the guidance layer's suggestion must survive instead
    # of misdiagnosing the typo as an unknown provider.
    api = FakeCommandApi()

    result = _run_command(api, "/provider lst")

    assert result.success is False
    assert "Usage:" in result.markdown
    assert "Did you mean `/provider list`?" in result.markdown


def test_provider_action_step_resolves_stored_aliases() -> None:
    # llm_provider and the thread override may hold a registry ALIAS
    # (claude -> anthropic); a casefold-only compare read the provider as
    # idle, dropped the "In use as" row, and parked the scope radio on
    # "thread" instead of the current "global" (review finding F1).
    class AliasedApi(FakeCommandApi):
        async def get_settings(self, user_id: str | None = None) -> dict[str, Any]:
            settings = await super().get_settings(user_id=user_id)
            settings["llm_provider"] = "claude"
            return settings

    api = AliasedApi()

    result = _run_command(api, "/provider anthropic")

    assert "the global default" in result.markdown
    form = (result.data or {}).get("form")
    scope = {
        option["id"]: option
        for option in form["tabs"][0]["fields"][0]["options"]
    }
    assert scope["global"]["current"] is True

    # Same for a thread override stored as an alias.
    plain = FakeCommandApi()
    plain.thread_config["llm_config"] = {"provider": "claude"}
    threaded = _run_command(plain, "/provider anthropic")
    assert "this thread's override" in threaded.markdown
    thread_scope = {
        option["id"]: option
        for option in (threaded.data or {})["form"]["tabs"][0]["fields"][0]["options"]
    }
    assert thread_scope["thread"]["current"] is True

    # The bare card shares the fix: an aliased active provider keeps its
    # real credential status instead of "not managed by /provider".
    bare_api = AliasedApi()
    bare_api.env_set_keys = {"anthropic_api_key"}
    bare = _run_command(bare_api, "/provider")
    assert "authenticated" in bare.markdown
    assert "not managed by /provider" not in bare.markdown


def test_provider_action_step_blocked_surface_drops_secret_flows() -> None:
    # provider setup / cliproxy carry blocked_surfaces for chat platforms
    # (typed keys persist in platform history); the action step's offers
    # derive from the registry flags, so a telegram admin is not invited
    # to run commands execute() will refuse.
    api = FakeCommandApi()
    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="telegram",
                is_admin=True,
                supports_forms=True,
            ),
            "/provider anthropic",
            api=api,
        )
    )

    assert result.success is True
    assert "/provider setup" not in result.markdown
    assert "/provider cliproxy" not in result.markdown
    assert "/provider test anthropic" in result.markdown
    form = (result.data or {}).get("form")
    assert [tab["label"] for tab in form["tabs"]] == ["Use", "Test"]


def test_provider_action_step_act_line_matches_available_scopes() -> None:
    # Non-admin without a thread: neither switch scope applies, no form,
    # and the markdown must not advertise a switch the gate refuses.
    api = FakeCommandApi()
    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id=None,
                actor="user",
                surface="cli",
                is_admin=False,
            ),
            "/provider groq",
            api=api,
        )
    )

    assert result.success is True
    assert not (result.data or {}).get("form")
    assert "Act:" not in result.markdown
    assert "/provider switch" not in result.markdown

    # Non-admin WITH a thread: the act line names the one usable scope.
    threaded = _run_command(api, "/provider groq", is_admin=False)
    assert "/provider switch groq thread" in threaded.markdown
    assert "[global|thread]" not in threaded.markdown


def test_provider_list_groups_by_tier_without_secrets() -> None:
    api = FakeCommandApi()
    api.env_set_keys = {"anthropic_api_key"}

    result = _run_command(api, "/provider list")

    assert result.success is True
    assert "[NATIVE]" in result.markdown
    assert "anthropic" in result.markdown
    assert "authenticated" in result.markdown
    assert "secret" not in result.markdown.lower()


def test_provider_list_default_view_withholds_the_unverified_tier() -> None:
    """The registry's 100+ unverified specs are opt-in, not the default.

    The full table was long enough to be cut mid-row by the output
    budget, which reads as a complete answer. The default view keeps the
    curated tiers and says how many rows it withheld.
    """
    api = FakeCommandApi()

    default = _run_command(api, "/provider list")

    assert default.success is True
    assert "[NATIVE]" in default.markdown
    assert "[GATEWAY]" in default.markdown
    # `deepinfra` is unverified and inactive: withheld from the default.
    assert "deepinfra" not in default.markdown
    assert "/provider list --all" in default.markdown
    assert "more unverified providers" in default.markdown


def test_provider_list_all_and_tier_filters_reach_the_full_registry() -> None:
    api = FakeCommandApi()

    everything = _run_command(api, "/provider list --all")
    assert everything.success is True
    assert "deepinfra" in everything.markdown
    assert "[NATIVE]" in everything.markdown
    # Nothing was withheld, so the footer must not claim otherwise.
    assert "more unverified providers" not in everything.markdown

    unverified = _run_command(api, "/provider list --tier unverified")
    assert unverified.success is True
    assert "deepinfra" in unverified.markdown
    assert "[NATIVE]" not in unverified.markdown

    native = _run_command(api, "/provider list --tier native")
    assert native.success is True
    assert "[NATIVE]" in native.markdown
    assert "[GATEWAY]" not in native.markdown
    assert "deepinfra" not in native.markdown
    # An explicit --tier states the caller's scope, so the default view's
    # "N more unverified" footer would just be counting what they excluded.
    assert "more unverified providers" not in native.markdown

    bogus = _run_command(api, "/provider list --tier nonsense")
    assert bogus.success is False
    assert "nonsense" in bogus.markdown


def test_provider_list_always_shows_the_active_provider_whatever_its_tier() -> None:
    """The one row that can never be withheld is the one in use."""
    api = FakeCommandApi()
    api.llm_provider = "deepinfra"

    default = _run_command(api, "/provider list")

    assert default.success is True
    assert "deepinfra" in default.markdown


def test_provider_list_carries_the_cliproxy_catalog() -> None:
    """CLIProxy targets are a separate catalog and used to be invisible.

    They appeared only inside form payloads, so every non-form surface
    (and every user who typed the command rather than clicking) was told
    the registry list was the whole story.
    """
    api = FakeCommandApi()

    result = _run_command(api, "/provider list")

    assert result.success is True
    assert "[CLIPROXY]" in result.markdown
    # Inside the CLIProxy SECTION, not merely somewhere in the markdown:
    # claude, kimi and grok are also registry-provider text.
    section = result.markdown.split("[CLIPROXY]", 1)[1].split("[NATIVE]", 1)[0]
    for target in ("claude", "codex", "gemini-cli", "antigravity", "kimi", "grok"):
        assert target in section, target
    assert "/provider cliproxy" in result.markdown

    only = _run_command(api, "/provider list --tier cliproxy")
    assert "[CLIPROXY]" in only.markdown
    assert "[NATIVE]" not in only.markdown


def test_provider_list_cliproxy_tier_explains_itself_when_it_is_withheld() -> None:
    """A filtered view whose only rows are hidden must not answer blank.

    /provider cliproxy is admin-only and chat-blocked, so its section is
    dropped for those callers. `--tier cliproxy` then had nothing left to
    render and returned a bare table header, which reads as "there are
    none" rather than "you cannot see these".
    """
    api = FakeCommandApi()

    non_admin = _run_command(api, "/provider list --tier cliproxy", is_admin=False)
    assert non_admin.success is False
    assert "not available to you" in non_admin.markdown
    assert "/provider list" in non_admin.markdown

    chat = _run_command(api, "/provider list --tier cliproxy", surface="discord")
    assert chat.success is False
    assert "not available to you" in chat.markdown


def test_provider_list_hides_cliproxy_from_callers_it_would_refuse() -> None:
    """Cosmetic gating only: the refusal itself stays at the dispatch gate.

    /provider cliproxy is admin-only and blocked on chat platforms, so
    advertising it to a non-admin or in Discord would be an offer the
    gate refuses.
    """
    api = FakeCommandApi()

    non_admin = _run_command(api, "/provider list", is_admin=False)
    assert non_admin.success is True
    assert "[CLIPROXY]" not in non_admin.markdown
    assert "[NATIVE]" in non_admin.markdown

    chat = _run_command(api, "/provider list", surface="discord")
    assert chat.success is True
    assert "[CLIPROXY]" not in chat.markdown


def test_provider_list_tags_an_active_route_that_runs_through_cliproxy() -> None:
    """An applied CLIProxy route persists as a plain provider + base URL.

    Without the tag the table shows a subscription as an ordinary
    direct-API credential, which is how a Claude Max route could sit in
    the list looking like a plain Anthropic key.
    """
    direct = FakeCommandApi()
    assert "via CLIProxy" not in _run_command(direct, "/provider list").markdown

    proxied = FakeCommandApi()
    proxied.llm_base_url = "http://cli-proxy-api:8317/v1"

    result = _run_command(proxied, "/provider list")

    assert result.success is True
    assert "via CLIProxy" in result.markdown
    # On the row that is actually active, not sprayed across the table.
    active_rows = [
        line
        for line in result.markdown.splitlines()
        if "via CLIProxy" in line and " yes " in line
    ]
    assert len(active_rows) == 1
    assert "openai" in active_rows[0]

    card = _run_command(proxied, "/provider")
    assert "via CLIProxy" in card.markdown


def test_provider_card_offers_cliproxy_only_where_it_is_usable() -> None:
    api = FakeCommandApi()

    assert "cliproxy" in _run_command(api, "/provider").markdown
    assert "cliproxy" not in _run_command(api, "/provider", is_admin=False).markdown


def test_provider_cliproxy_targets_dispatch_from_the_provider_root() -> None:
    """`/provider gemini-cli` used to be told the name did not exist.

    gemini-cli is a valid CLIProxy target; the handler fuzzy-matched the
    token against /provider's subcommands only and never consulted the
    catalog it imports four lines later.
    """
    from nymeria.cliproxy.catalog import get_cliproxy_provider

    api = FakeCommandApi()

    for target in ("gemini-cli", "codex", "antigravity"):
        result = _run_command(api, f"/provider {target}")
        assert "Unknown provider" not in result.markdown, target
        # The CLIProxy target step for THAT target, identified by its
        # own brief plus the catalog label the step renders.
        assert "Routes as" in result.markdown, target
        spec = get_cliproxy_provider(target)
        assert spec is not None
        assert spec.label in result.markdown, target


def test_provider_registry_ids_keep_winning_over_cliproxy_targets() -> None:
    """claude/kimi/grok are registry aliases first.

    Their ungated, read-only provider card must not be replaced by an
    admin-gated OAuth step; the card already offers CLIProxy as a tab.
    """
    api = FakeCommandApi()

    for token, expected in (
        ("claude", "Anthropic"),
        ("kimi", "Moonshot"),
        ("grok", "xAI"),
    ):
        result = _run_command(api, f"/provider {token}")
        assert result.success is True, token
        assert expected in result.markdown, token
        assert "Routes as" not in result.markdown, token


def test_provider_cliproxy_target_spellings_inherit_the_gates() -> None:
    """An injected alias resolves to the target's definition, so it
    cannot widen access: the same admin, agent and chat-surface refusals
    apply to `/provider codex` as to `/provider cliproxy codex`."""
    api = FakeCommandApi()

    non_admin = _run_command(api, "/provider codex", is_admin=False)
    assert non_admin.success is False
    assert "admin" in non_admin.markdown.lower()

    chat = _run_command(api, "/provider codex", surface="discord")
    assert chat.success is False
    assert "message history" in chat.markdown


def test_unknown_provider_error_points_at_both_catalogs() -> None:
    api = FakeCommandApi()

    result = _run_command(api, "/provider switch definitely-not-real")

    assert result.success is False
    assert "/provider list" in result.markdown
    assert "/provider cliproxy" in result.markdown

    # Not advertised to a caller the CLIProxy command would refuse.
    non_admin = _run_command(api, "/provider definitely-not-real", is_admin=False)
    assert non_admin.success is False
    assert "/provider cliproxy" not in non_admin.markdown


def test_provider_set_maps_credential_fields_to_settings() -> None:
    api = FakeCommandApi()

    result = _run_command(api, "/provider set openai api_key=sk-new")

    assert result.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "openai_api_key": "sk-new"},
    ) in api.calls

    unknown = _run_command(api, "/provider set bogus api_key=x")
    assert unknown.success is False
    assert "Unknown provider for /provider set" in unknown.markdown

    # A registered provider without credential settings fields is refused by
    # set (which stays trio-only), pointing at the virtual llm_api_key slot,
    # which routes the key to the provider's declared env var (a bare
    # /env set GROQ_API_KEY writes the var but configures no provider trio).
    unmanaged = _run_command(api, "/provider set groq api_key=x")
    assert unmanaged.success is False
    assert "/env set llm_api_key" in unmanaged.markdown

    bad_field = _run_command(api, "/provider set openai token=x")
    assert bad_field.success is False
    assert "Allowed fields" in bad_field.markdown
    # Only the first, valid call reached update_settings.
    assert len([call for call in api.calls if call[0] == "update_settings"]) == 1


def test_provider_set_requires_admin() -> None:
    api = FakeCommandApi()

    result = _run_command(api, "/provider set openai api_key=sk-new", is_admin=False)

    assert result.success is False
    assert "admin" in result.markdown.lower()
    assert not [call for call in api.calls if call[0] == "update_settings"]


def test_provider_switch_warns_without_server_credential() -> None:
    api = FakeCommandApi()

    result = _run_command(api, "/provider switch anthropic")

    assert result.success is True
    assert "Switched provider to Anthropic" in result.markdown
    assert "no server credential" in result.markdown
    # Honest scope note: switch changes only llm_provider, and says so.
    assert "model (gpt-test) stays unchanged" in result.markdown
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_provider": "anthropic"},
    ) in api.calls


def test_provider_switch_accepts_any_registered_provider() -> None:
    """switch is registry-wide (not the /provider set trio); unmanaged
    providers get a generic env-var hint instead of credential status."""
    api = FakeCommandApi()

    result = _run_command(api, "/provider switch groq")

    assert result.success is True
    assert "Switched provider to Groq" in result.markdown
    assert "GROQ_API_KEY" in result.markdown
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_provider": "groq"},
    ) in api.calls

    unknown = _run_command(api, "/provider switch bogus")
    assert unknown.success is False
    assert "Unknown provider" in unknown.markdown
    assert "/provider list" in unknown.markdown


def test_a_thread_switch_onto_the_global_proxy_says_whose_key_it_uses() -> None:
    """Claude behind a CLIProxy, no OpenAI key at all: a thread switched to
    openai stays on that proxy and is sent the global route's key, so the old
    "no server credential, set an OpenAI key" warning is false and its advice
    changes nothing."""
    api = FakeCommandApi()
    api.llm_provider = "anthropic"
    api.llm_base_url = "http://cli-proxy-api:8317"
    api.env_set_keys = {"anthropic_api_key"}

    result = _run_command(api, "/provider switch openai thread")

    assert result.success is True
    assert "no server credential" not in result.markdown
    assert "/provider set openai" not in result.markdown
    assert "the global route's key" in result.markdown


def test_a_thread_switch_onto_the_global_proxy_still_warns_when_it_has_no_key() -> None:
    api = FakeCommandApi()
    api.llm_provider = "anthropic"
    api.llm_base_url = "http://cli-proxy-api:8317"

    result = _run_command(api, "/provider switch openai thread")

    assert "no server credential" in result.markdown
    assert "the global route's key" not in result.markdown


def test_a_thread_switch_that_leaves_the_proxy_keeps_the_providers_own_status() -> None:
    """A thread pinned direct (base_url "") or to its own key is not riding
    the global proxy, and neither is a provider the proxy does not front."""
    for thread_llm, command in (
        ({"base_url": ""}, "/provider switch openai thread"),
        ({"api_key": "cpx-own"}, "/provider switch openai thread"),
        ({}, "/provider switch openrouter thread"),
    ):
        api = FakeCommandApi()
        api.llm_provider = "anthropic"
        api.llm_base_url = "http://cli-proxy-api:8317"
        api.env_set_keys = {"anthropic_api_key"}
        api.thread_config = {**api.thread_config, "llm_config": thread_llm}

        result = _run_command(api, command)

        assert "the global route's key" not in result.markdown, (thread_llm, command)
        assert "no server credential" in result.markdown, (thread_llm, command)


def test_a_global_switch_never_claims_the_proxy_key() -> None:
    # Global scope changes which provider IS the global route: its own slot is
    # the one that matters, so the warning stands.
    api = FakeCommandApi()
    api.llm_provider = "anthropic"
    api.llm_base_url = "http://cli-proxy-api:8317"
    api.env_set_keys = {"anthropic_api_key"}

    result = _run_command(api, "/provider switch openai")

    assert "no server credential" in result.markdown
    assert "the global route's key" not in result.markdown


def test_provider_switch_thread_scope_writes_the_thread_override() -> None:
    api = FakeCommandApi()

    result = _run_command(api, "/provider switch anthropic thread")

    assert result.success is True
    assert "Provider for this thread set to Anthropic" in result.markdown
    # Same up-front credential honesty as the global scope: a thread
    # switched to an unconfigured provider fails at turn time.
    assert "no server credential" in result.markdown
    # The thread inherits the global model; say it stays put.
    assert "effective model (gpt-test) stays" in result.markdown
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "llm_config": {"provider": "anthropic"}},
    ) in api.calls
    # The global provider is untouched.
    assert not [
        call
        for call in api.calls
        if call[0] == "update_settings" and "llm_provider" in call[2]
    ]
    # #376: anthropic is also served by a CLIProxy target (claude), so the
    # thread switch names the walkthrough that pins the whole route.
    assert "/provider cliproxy claude" in result.markdown
    assert "apply thread" in result.markdown
    # The hint is gated on offerability: /provider cliproxy is admin-only,
    # so a non-admin's thread switch is not pointed at a command that
    # would refuse them.
    demoted = _run_command(api, "/provider switch anthropic thread", is_admin=False)
    assert demoted.success is True
    assert "/provider cliproxy" not in demoted.markdown


def test_provider_switch_hands_off_to_model_pick() -> None:
    """The switch is half a route: both scopes end with an explicit model
    next step (B15), and a form-capable caller gets the picker resolved
    for the provider JUST switched to, not the settings default (B16)."""

    class _SwitchModelsApi(FakeCommandApi):
        def __init__(self) -> None:
            super().__init__()
            self.model_list_providers: list[str | None] = []

        async def list_available_models(
            self,
            provider: str | None = None,
            user_id: str | None = None,
            *,
            api_key: str | None = None,
            base_url: str | None = None,
        ) -> list[dict[str, Any]]:
            self.model_list_providers.append(provider)
            return [
                {"id": "claude-opus-4-7", "owned_by": "anthropic"},
                {"id": "claude-haiku-4-5", "owned_by": "anthropic"},
            ]

    api = _SwitchModelsApi()
    # A CLIProxy-shaped base URL so the picker metas carry attribution
    # (the gate suppresses owned_by on direct providers).
    api.llm_base_url = "http://localhost:8318/v1"
    result = _run_command(api, "/provider switch anthropic thread")

    assert result.success is True
    assert (
        "Next: pick this thread's model: /model <name> thread"
        in result.markdown
    )
    assert api.model_list_providers == ["anthropic"]
    form = (result.data or {}).get("form")
    assert form is not None
    assert form["submit"]["command"] == "model {model} thread"
    options = form["tabs"][0]["fields"][1]["options"]
    assert [o["id"] for o in options] == [
        "claude-opus-4-7",
        "claude-haiku-4-5",
    ]
    assert options[0]["meta"] == "anthropic"

    api2 = _SwitchModelsApi()
    result2 = _run_command(api2, "/provider switch anthropic")
    assert "Next: pick the model: /model <name> global" in result2.markdown
    form2 = (result2.data or {}).get("form")
    assert form2 is not None
    assert form2["submit"]["command"] == "model {model} global"


def test_provider_switch_without_listing_keeps_text_next_step() -> None:
    """No listing endpoint: the explicit next step still lands, form-free
    (the base FakeCommandApi has no list_available_models at all)."""
    api = FakeCommandApi()

    result = _run_command(api, "/provider switch anthropic")

    assert result.success is True
    assert "Next: pick the model: /model <name> global" in result.markdown
    assert result.data is None


def test_provider_switch_thread_scope_requires_an_active_thread() -> None:
    api = FakeCommandApi()
    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id=None,
                actor="user",
                surface="cli",
                is_admin=True,
            ),
            "/provider switch anthropic thread",
            api=api,
        )
    )
    assert result.success is False
    assert "requires an active thread" in result.markdown
    assert not [call for call in api.calls if call[0] == "update_thread_config"]


def test_provider_switch_scopes_gate_admin_per_scope() -> None:
    # Global is the admin surface; thread scope is any user's own override
    # (the /model precedent). The registry deliberately carries no
    # requires_admin so the split lives in the handler.
    api = FakeCommandApi()

    denied = _run_command(api, "/provider switch groq global", is_admin=False)
    assert denied.success is False
    assert "requires an admin user" in denied.markdown
    # The refusal offers the scope the caller CAN use.
    assert "/provider switch groq thread" in denied.markdown
    assert not [
        call
        for call in api.calls
        if call[0] == "update_settings" and "llm_provider" in call[2]
    ]

    allowed = _run_command(api, "/provider switch groq thread", is_admin=False)
    assert allowed.success is True
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "llm_config": {"provider": "groq"}},
    ) in api.calls


def test_provider_switch_agent_context_keeps_both_scopes() -> None:
    # A context whose role nobody resolved: this handler gate blocks only on
    # a definite False, so the global switch stays offered and the backend
    # client's own role check has the last word. (The slash_command tool
    # resolves the role now; tests/test_agent_command_access.py covers it.)
    api = FakeCommandApi()
    service = CommandService()

    def _agent_run(command: str):
        return run(
            service.execute(
                CommandContext(
                    user_id="alice",
                    thread_id="thread-1",
                    actor="agent",
                    surface="agent",
                    is_admin=None,
                ),
                command,
                api=api,
            )
        )

    global_result = _agent_run("/provider switch anthropic")
    assert global_result.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_provider": "anthropic"},
    ) in api.calls

    thread_result = _agent_run("/provider switch anthropic thread")
    assert thread_result.success is True
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "llm_config": {"provider": "anthropic"}},
    ) in api.calls


def test_provider_switch_rejects_bad_scope_and_extra_args() -> None:
    api = FakeCommandApi()

    # A word in the scope slot is not a scope: it is an argument the command
    # has no room for, and the dispatcher says so before the handler runs.
    bad_scope = _run_command(api, "/provider switch anthropic sideways")
    assert bad_scope.success is False
    assert "do not fit this command" in bad_scope.markdown
    assert "sideways" not in bad_scope.markdown

    extra = _run_command(api, "/provider switch anthropic thread now")
    assert extra.success is False
    assert "Usage: `/provider switch <provider> [global|thread]`" in extra.markdown

    assert not [
        call
        for call in api.calls
        if call[0] in ("update_thread_config",)
        or (call[0] == "update_settings" and "llm_provider" in call[2])
    ]


def test_provider_test_uses_spec_default_model_for_inactive_provider() -> None:
    api = FakeCommandApi()

    result = _run_command(api, "/provider test groq")

    assert result.success is True
    test_calls = [call for call in api.calls if call[0] == "test_llm_provider_config"]
    assert len(test_calls) == 1
    request = test_calls[0][1][0]
    # Not the active provider: the spec's default model is used, and the
    # active provider's base_url/api_mode are NOT leaked into the request.
    assert request == {
        "llm_provider": "groq",
        "llm_model": "llama-3.3-70b-versatile",
    }


def test_provider_test_builds_request_without_client_secret() -> None:
    api = FakeCommandApi()

    result = _run_command(api, "/provider test")

    assert result.success is True
    assert "provider test succeeded" in result.markdown
    test_calls = [call for call in api.calls if call[0] == "test_llm_provider_config"]
    assert len(test_calls) == 1
    request = test_calls[0][1][0]
    # The active provider keeps its configured model; the credential is
    # resolved server-side (vault -> settings -> env), never sent by the
    # command handler.
    assert request == {
        "llm_provider": "openai",
        "llm_model": "gpt-test",
        "openai_api_mode": "responses",
    }
    assert "api_key" not in request


def test_provider_test_failure_renders_backend_message() -> None:
    api = FakeCommandApi()
    api.provider_test_result = {"ok": False, "message": "401 unauthorized"}

    result = _run_command(api, "/provider test openai")

    assert result.success is False
    assert "401 unauthorized" in result.markdown


def test_provider_test_translates_cliproxy_unknown_model() -> None:
    """The proxy's raw 502 reads as a Nymeria bug; through a CLIProxy base
    URL the failure gains the what-it-means line (dogfood 2026-08-05)."""
    api = FakeCommandApi()
    api.llm_base_url = "http://localhost:8318/v1"
    api.provider_test_result = {
        "ok": False,
        "message": (
            "Provider returned HTTP 502: unknown provider for model"
            " gemini-3.5-flash"
        ),
    }

    result = _run_command(api, "/provider test openai")

    assert result.success is False
    assert "unknown provider for model gemini-3.5-flash" in result.markdown
    assert "no logged-in subscription" in result.markdown
    assert "/provider cliproxy" in result.markdown


def test_provider_test_translates_cliproxy_upstream_not_found() -> None:
    api = FakeCommandApi()
    api.llm_base_url = "http://localhost:8318/v1"
    api.provider_test_result = {
        "ok": False,
        "message": (
            "Provider returned HTTP 404: Requested entity was not found."
        ),
    }

    result = _run_command(api, "/provider test openai")

    assert result.success is False
    assert "does not serve this model id" in result.markdown


def test_provider_test_translates_cliproxy_auth_unavailable() -> None:
    """The proxy-local 503 backoff shape gains the honest self-clearing
    copy (#148 shared helper; the shape reads as logged-out otherwise)."""
    api = FakeCommandApi()
    api.llm_base_url = "http://localhost:8318/v1"
    api.provider_test_result = {
        "ok": False,
        "message": (
            "Provider returned HTTP 503: auth_unavailable: no auth available"
            " (providers=claude, model=claude-fable-5)"
        ),
    }

    result = _run_command(api, "/provider test openai")

    assert result.success is False
    assert "error backoff" in result.markdown
    assert "re-login does not help" in result.markdown


def test_provider_test_failure_untouched_off_cliproxy() -> None:
    """A direct-API failure carrying the same phrase gains no CLIProxy
    editorial (the hint keys on the runtime's own URL predicate)."""
    api = FakeCommandApi()
    api.llm_base_url = "https://api.example.com/v1"
    api.provider_test_result = {
        "ok": False,
        "message": "unknown provider for model gpt-x",
    }

    result = _run_command(api, "/provider test openai")

    assert result.success is False
    assert "unknown provider for model gpt-x" in result.markdown
    assert "no logged-in subscription" not in result.markdown


def test_default_execution_uses_current_agent_backend_without_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nymeria.core.agent as agent_module

    fake_agent = _FakeAgent()
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: fake_agent)
    monkeypatch.setattr(
        CommandHttpClient,
        "from_service_token",
        classmethod(lambda cls: pytest.fail("HTTP loopback should not be used")),
    )

    result = run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="api",
            ),
            "/thread",
        )
    )

    assert result.success is True
    assert "thread id: thread-1" in result.markdown
    # Proof the IN-PROCESS backend answered (the point of this test) is that
    # its access check ran against the agent's own repo. This used to assert a
    # CLAIM, which incidentally pinned a defect: /thread is a read, and reads
    # no longer TOFU-claim, so the ownership LOOKUP is the honest signal now.
    assert fake_agent.accounts_repo.owner_lookups == ["thread-1"]
    assert fake_agent.accounts_repo.claims == []


def test_thread_required_admin_required_and_group_errors_are_metadata_driven() -> None:
    service = CommandService()
    api = FakeCommandApi()

    no_thread = run(
        service.execute(
            CommandContext(user_id="alice", actor="user", surface="desktop"),
            "/tools enabled",
            api=api,
        )
    )
    assert no_thread.success is False
    assert no_thread.level == "error"
    assert "requires an active thread" in no_thread.markdown

    non_admin = run(
        service.execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="desktop",
                is_admin=False,
            ),
            "/env get perplexity_api_key",
            api=api,
        )
    )
    assert non_admin.success is False
    assert "requires an admin user" in non_admin.markdown

    # /restart is the one family the canon keeps root-less on purpose (a bare
    # /restart must never have a default action), so it is what a group root
    # with no bare command still looks like.
    group = run(
        service.execute(
            CommandContext(user_id="alice", actor="user", surface="desktop"),
            "/restart",
            api=api,
        )
    )
    assert group.success is False
    assert "`/restart` requires a subcommand" in group.markdown
    assert "api" in group.markdown

    unknown_subcommand = run(
        service.execute(
            CommandContext(user_id="alice", actor="user", surface="desktop"),
            "/restart nope",
            api=api,
        )
    )
    assert unknown_subcommand.success is False
    assert "Unknown subcommand `nope`" in unknown_subcommand.markdown

    assert api.calls == []


def test_help_is_generated_from_canonical_metadata_without_group_duplicates() -> None:
    service = CommandService()

    result = run(
        service.execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="desktop",
                is_admin=False,
            ),
            "/help all",
            api=FakeCommandApi(),
        )
    )

    assert result.success is True
    assert result.markdown.count("| `/tools list` |") == 1
    # A family root is a real command now (style-guide rule 2), so it earns a
    # row; the admin-only verbs still do not, for a non-admin.
    assert result.markdown.count("| `/tools` |") == 1
    assert "| `/env get` |" not in result.markdown
    assert "| `/settings` |" in result.markdown


def test_compact_is_listed_but_not_executed_by_command_service() -> None:
    service = CommandService()
    compact = next(
        cmd
        for cmd in service.list_commands(actor="user", surface="desktop", is_admin=True)
        if cmd.id == "compact"
    )

    result = run(
        service.execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="user",
                surface="desktop",
                is_admin=True,
            ),
            "/compact",
            api=FakeCommandApi(),
        )
    )

    assert compact.execution_kind == "chat_stream"
    assert result.success is False
    assert "handled outside the command service" in result.markdown
    # Structural marker for generic bot passthroughs: they re-route
    # chat_stream commands into the chat path based on this, not on
    # matching the error string.
    assert result.data == {"execution_kind": "chat_stream"}


def test_prune_is_registered_as_executable_command() -> None:
    service = CommandService()
    prune = next(
        cmd
        for cmd in service.list_commands(actor="user", surface="desktop", is_admin=True)
        if cmd.id == "prune"
    )
    assert prune.execution_kind == "command"
    assert prune.agent_allowed is False
    assert prune.requires_thread is True
    assert prune.mutates_state is True

    agent_visible = {
        cmd.name
        for cmd in service.list_commands(actor="agent", surface="agent", is_admin=True)
    }
    assert "prune" not in agent_visible


def test_prune_dispatches_to_backend_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nymeria.core.agent as agent_module

    fake_agent = _FakeAgent()

    async def fake_prune_now(
        thread_id: str, user_id: str, *, mode: str = "full"
    ) -> dict[str, Any]:
        assert mode == "full"  # default when /prune has no mode arg
        return {
            "success": True,
            "pruned_count": 2,
            "skipped_already_pruned": 0,
            "skipped_too_short": 1,
            "chars_saved": 5000,
        }

    fake_agent.prune_now = fake_prune_now  # type: ignore[attr-defined]
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: fake_agent)

    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )
    result = run(CommandService().execute(ctx, "/prune"))
    assert result.success is True
    assert "Pruned 2" in result.markdown
    assert "5,000" in result.markdown


def test_stop_aborts_active_thread_and_reports_idle_when_no_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nymeria.core.agent as agent_module

    fake_agent = _FakeAgent()
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: fake_agent)

    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )

    idle = run(CommandService().execute(ctx, "/stop"))
    assert idle.success is True
    assert "idle" in idle.markdown.lower()
    assert fake_agent.aborted == []

    fake_agent._thread_locks.lock_info = {"holder": "astream", "held_seconds": 4.2}
    active = run(CommandService().execute(ctx, "/stop"))
    assert active.success is True
    assert "astream" in active.markdown
    assert "iteration boundary" in active.markdown
    assert fake_agent.aborted == ["thread-1"]


def test_stop_echoes_restored_prompts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nymeria.core.agent as agent_module
    from nymeria.core.pending_prompt_queue import make_pending_prompt

    fake_agent = _FakeAgent()
    fake_agent._thread_locks.lock_info = {"holder": "astream", "held_seconds": 4.2}
    fake_agent.restored_to_return = [
        make_pending_prompt(
            message="follow-up question",
            source="user",
            source_id=None,
            source_label="Alice",
            user_id="alice",
            is_autonomous=False,
            fanout_mailbox=None,
            consumer_loop=None,
        )
    ]
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: fake_agent)

    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )
    result = run(CommandService().execute(ctx, "/stop"))
    assert result.success is True
    assert "This queued message was NOT sent:" in result.markdown
    assert "> follow-up question" in result.markdown


def test_stop_is_blocked_for_agent_actor() -> None:
    service = CommandService()
    result = run(
        service.execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="agent",
                surface="agent",
                is_admin=True,
            ),
            "/stop",
            api=FakeCommandApi(),
        )
    )
    assert result.success is False
    assert "`/stop` is not available to the agent: it stops the turn you are in" in (
        result.markdown
    )
    assert result.data == {"refused": True}


def test_clear_clears_history_and_preserves_notepad(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nymeria.core.agent as agent_module

    fake_agent = _FakeAgent()
    from nymeria.core.thread_lock_manager import ThreadLockManager

    fake_agent._thread_locks = ThreadLockManager()
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: fake_agent)

    # Monkeypatch delete_thread_checkpoints to a no-op
    import nymeria.core.checkpoint_cleanup as cleanup_mod

    deleted_checkpoints: list[str] = []

    def fake_delete(settings, thread_id):
        deleted_checkpoints.append(thread_id)

    monkeypatch.setattr(cleanup_mod, "delete_thread_checkpoints", fake_delete)

    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )

    result = run(CommandService().execute(ctx, "/clear"))
    assert result.success is True
    assert "cleared" in result.markdown.lower()
    assert "notepad" in result.markdown.lower()
    # A clear keeps the thread's row (it stays listable and addressable);
    # only the conversation goes.
    assert fake_agent.thread_metadata_manager.deleted == []
    assert fake_agent.thread_metadata_manager.ensured == [("alice", "thread-1")]
    assert deleted_checkpoints == ["thread-1"]


def test_clear_is_blocked_for_agent_actor() -> None:
    service = CommandService()
    result = run(
        service.execute(
            CommandContext(
                user_id="alice",
                thread_id="thread-1",
                actor="agent",
                surface="agent",
                is_admin=True,
            ),
            "/clear",
            api=FakeCommandApi(),
        )
    )
    assert result.success is False
    assert "`/clear` is not available to the agent" in result.markdown
    assert result.data == {"refused": True}


def test_restart_api_requires_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nymeria.core.agent as agent_module

    fake_agent = _FakeAgent()
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: fake_agent)

    # Non-admin should be blocked at the dispatch level
    non_admin_ctx = CommandContext(
        user_id="alice",
        thread_id=None,
        actor="user",
        surface="cli",
        is_admin=False,
    )
    result = run(CommandService().execute(non_admin_ctx, "/restart api"))
    assert result.success is False
    assert "requires an admin" in result.markdown.lower()

    # Admin should succeed — mock the restart helper to prevent actual restart
    import nymeria.api.routers.system as system_mod

    restarted: list[bool] = []

    def fake_restart(agent, settings):
        restarted.append(True)

    monkeypatch.setattr(system_mod, "restart_api_process", fake_restart)

    # Use a fake agent whose accounts_repo returns admin role
    admin_agent = _FakeAgent()
    admin_agent.accounts_repo = _FakeAccountsRepo(default_role="admin")
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: admin_agent)

    admin_ctx = CommandContext(
        user_id="alice",
        thread_id=None,
        actor="user",
        surface="cli",
        is_admin=True,
    )
    result = run(CommandService().execute(admin_ctx, "/restart api"))
    assert result.success is True
    assert "restarting" in result.markdown.lower()
    assert restarted == [True]


def test_settings_reload_requires_admin_and_reports_what_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/settings reload is the command spelling of POST /settings/reload (#302).

    Gated like `settings set`, because it applies whatever the config file now
    says, and it is the one route by which an agent-written env file reaches
    the running process.
    """
    import nymeria.core.agent as agent_module
    import nymeria.api.routers.settings as settings_mod

    fake_agent = _FakeAgent()
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: fake_agent)

    non_admin_ctx = CommandContext(
        user_id="alice",
        thread_id=None,
        actor="user",
        surface="cli",
        is_admin=False,
    )
    refused = run(CommandService().execute(non_admin_ctx, "/settings reload"))
    assert refused.success is False
    assert "requires an admin" in refused.markdown.lower()

    def fake_reload(*, settings, agent, get_settings_fn, blocked_settings=frozenset()):
        return {
            "message": "Reloaded 1 env file(s); 2 setting(s) changed",
            "changed": ["llm_model", "redis_url"],
            "files": ["/tmp/.env"],
            "restart_required": True,
        }

    monkeypatch.setattr(settings_mod, "reload_settings_from_env_files", fake_reload)

    admin_agent = _FakeAgent()
    admin_agent.accounts_repo = _FakeAccountsRepo(default_role="admin")
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: admin_agent)

    admin_ctx = CommandContext(
        user_id="alice",
        thread_id=None,
        actor="user",
        surface="cli",
        is_admin=True,
    )
    result = run(CommandService().execute(admin_ctx, "/settings reload"))

    assert result.success is True
    assert "llm_model" in result.markdown
    assert "redis_url" in result.markdown
    # A boot-captured key moved, so the outcome must say the value is live in
    # Settings and dead where it counts until a restart. Same honesty a write
    # owes, on the path that never had a `restart_required` verdict before.
    assert "/restart api" in result.markdown


def test_restart_api_flat_alias_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/restart_api dispatches like /restart api (family flat-alias convention).

    Before the alias existed, the dispatcher answered /restart_api with a
    did-you-mean pointing at bare /restart, which bot-local handlers
    intercept on bot surfaces (restarting the BOT, not the API) and which
    elsewhere needs a second hop through the subcommand listing (2026-08-10
    outage, bug 3).
    """
    import nymeria.api.routers.system as system_mod
    import nymeria.core.agent as agent_module

    restarted: list[bool] = []
    monkeypatch.setattr(
        system_mod, "restart_api_process", lambda agent, settings: restarted.append(True)
    )
    admin_agent = _FakeAgent()
    admin_agent.accounts_repo = _FakeAccountsRepo(default_role="admin")
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: admin_agent)

    admin_ctx = CommandContext(
        user_id="alice",
        thread_id=None,
        actor="user",
        surface="cli",
        is_admin=True,
    )
    result = run(CommandService().execute(admin_ctx, "/restart_api"))
    assert result.success is True
    assert restarted == [True]


def test_env_set_resolves_env_var_spellings() -> None:
    """/env set speaks env-var names: exact divergent names reverse-map to
    their field (the S3 family), everything else case-folds."""
    api = FakeCommandApi()
    result = run(
        CommandService().execute(_ctx(), "/env set AWS_ACCESS_KEY_ID AKIA-x", api=api)
    )
    assert result.success is True
    sent = [c for c in api.calls if c[0] == "update_settings"][-1][2]
    assert sent.get("s3_access_key_id") == "AKIA-x"

    result = run(
        CommandService().execute(
            _ctx(), "/env set NYMERIA_PUBLIC_URL https://x.example", api=api
        )
    )
    assert result.success is True
    sent = [c for c in api.calls if c[0] == "update_settings"][-1][2]
    assert sent.get("nymeria_public_url") == "https://x.example"


class _UnappliedCommandApi(FakeCommandApi):
    """Backend answering like the applier when it filters the whole update."""

    async def update_settings(self, *, user_id=None, **kwargs):
        await super().update_settings(user_id=user_id, **kwargs)
        return {"updated": [], "restart_required": False, "warnings": []}


def test_env_set_unapplied_key_reports_error() -> None:
    """A write the applier dropped must not be reported as set.

    The applier filters an explicit None outside _CLEARABLE_NULL_SETTINGS
    ("No updates provided"); echoing "set to None" would be the silent-drop
    lie one layer up.
    """
    result = run(
        CommandService().execute(
            _ctx(), "/env set REDIS_URL none", api=_UnappliedCommandApi()
        )
    )
    assert result.success is False
    assert "was not applied" in result.markdown
    assert "does not support clearing" in result.markdown


@pytest.mark.parametrize(
    "command",
    ["/settings set memory_char_limit 30000", "/env set MEMORY_CHAR_LIMIT 30000"],
)
def test_setting_the_retired_shared_memory_limit_names_its_three_successors(command) -> None:
    """The applier drops the retired key for old clients; a person typing it
    is told what replaced it instead of a bare "was not applied"."""
    result = run(CommandService().execute(_ctx(), command, api=_UnappliedCommandApi()))

    assert result.success is False
    assert "memory_char_limit was not applied: it was replaced by" in result.markdown
    for successor in (
        "global_memory_char_limit",
        "thread_memory_char_limit",
        "team_memory_char_limit",
    ):
        assert successor in result.markdown


def test_an_unapplied_key_with_no_successor_keeps_the_plain_error() -> None:
    result = run(
        CommandService().execute(
            _ctx(), "/settings set llm_fast_model x", api=_UnappliedCommandApi()
        )
    )
    assert result.success is False
    assert result.markdown.rstrip().endswith("llm_fast_model was not applied.")


class _WarningCommandApi(FakeCommandApi):
    """Backend echoing an applier warning alongside a successful write."""

    async def update_settings(self, *, user_id=None, **kwargs):
        result = await super().update_settings(user_id=user_id, **kwargs)
        result["warnings"] = [
            "This looks like an Outlook Safe Links wrapper, not the real site URL."
        ]
        return result


def test_env_set_renders_server_warnings_as_warning_level() -> None:
    """Applier warnings ride the typed warning level, not a success body."""
    result = run(
        CommandService().execute(
            _ctx(),
            "/env set NYMERIA_PUBLIC_URL https://wrapped.example",
            api=_WarningCommandApi(),
        )
    )
    assert result.success is True
    assert result.level == "warning"
    assert "Safe Links" in result.markdown
    assert "nymeria_public_url set to" in result.markdown


class _RejectingCommandApi(FakeCommandApi):
    """Backend raising the applier's 400 in the httpx shape both shapes use."""

    async def update_settings(self, *, user_id=None, **kwargs):
        from nymeria.core.command_service import _raise_http_status

        _raise_http_status(
            400, "Unknown setting: bogus_key. Did you mean bog_key (BOG_KEY)?"
        )


def test_env_set_unknown_key_renders_applier_error() -> None:
    """The applier's 400 detail reaches the user through the dispatcher."""
    result = run(
        CommandService().execute(
            _ctx(), "/env set BOGUS_KEY x", api=_RejectingCommandApi()
        )
    )
    assert result.success is False
    assert "Unknown setting: bogus_key" in result.markdown


def test_unknown_root_suggestion_expands_subcommand_only_family() -> None:
    """A suggested subcommand-only root expands to its full path when unique.

    Suggesting bare `/restart` costs the user another hop (and on bot
    surfaces a bot-local handler intercepts it); the hint should name the
    spelling that dispatches directly.
    """
    result = run(CommandService().execute(_ctx(), "/restartapi", api=FakeCommandApi()))
    assert result.success is False
    assert "Did you mean `/restart api`?" in result.markdown


def _client(
    *,
    user: AuthenticatedUser | None = None,
    api: FakeCommandApi | None = None,
    monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    app = FastAPI()
    resolved_user = user or AuthenticatedUser(
        id="alice",
        email="alice@example.test",
        display_name="Alice",
        role="user",
    )

    async def verify_api_key() -> AuthenticatedUser:
        return resolved_user

    if api is not None:
        monkeypatch.setattr(
            CommandBackendClient,
            "from_context",
            classmethod(lambda cls, ctx, **kwargs: api),
        )

    app.include_router(create_commands_router(verify_api_key))
    return TestClient(app)


def test_commands_api_lists_actor_surface_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch=monkeypatch)

    response = client.get(
        "/commands",
        params={"actor": "user", "surface": "desktop"},
        headers={"Authorization": "Bearer token"},
    )

    assert response.status_code == 200
    data = response.json()
    tools_list = next(item for item in data if item["id"] == "tools.list")
    assert tools_list["path"] == ["tools", "list"]
    assert tools_list["execution_kind"] == "command"
    assert tools_list["requires_thread"] is False
    assert all(item["id"] != "env.get" for item in data)


def test_commands_api_execute_returns_markdown_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    api = FakeCommandApi()
    client = _client(
        user=AuthenticatedUser(
            id="admin",
            email="admin@example.test",
            display_name="Admin",
            role="admin",
        ),
        api=api,
        monkeypatch=monkeypatch,
    )

    response = client.post(
        "/commands/execute",
        json={
            "command": "/tools_list core",
            "thread_id": "thread-1",
            "actor": "user",
            "surface": "telegram",
        },
        headers={"Authorization": "Bearer token"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "markdown": "### Core Tools: 1 tools\n\nbash_execute: Execute shell commands",
        "command": "tools list",
        "level": "info",
        "data": None,
    }
    assert api.closed is False


def test_commands_api_options_endpoint_resolves_a_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _ModelCatalogCommandApi()
    client = _client(api=api, monkeypatch=monkeypatch)

    response = client.get(
        "/commands/options/models",
        params={"thread_id": "thread-1"},
        headers={"Authorization": "Bearer token"},
    )

    assert response.status_code == 200
    body = response.json()
    assert [option["id"] for option in body] == ["gpt-test", "gpt-next"]
    assert all(
        set(option) == {"id", "label", "meta", "description", "current"}
        for option in body
    )


def test_commands_api_options_endpoint_filters_and_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """q/limit narrow server-side so per-keystroke callers (Discord's 3s
    autocomplete deadline) never pull whole catalogs."""
    api = _ModelCatalogCommandApi()
    client = _client(api=api, monkeypatch=monkeypatch)
    headers = {"Authorization": "Bearer token"}

    filtered = client.get(
        "/commands/options/models", params={"q": "next"}, headers=headers
    )
    assert filtered.status_code == 200
    assert [option["id"] for option in filtered.json()] == ["gpt-next"]

    capped = client.get(
        "/commands/options/models", params={"limit": 1}, headers=headers
    )
    assert capped.status_code == 200
    assert [option["id"] for option in capped.json()] == ["gpt-test"]


def test_commands_api_options_endpoint_404_on_unknown_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(api=FakeCommandApi(), monkeypatch=monkeypatch)

    response = client.get(
        "/commands/options/nonesuch",
        headers={"Authorization": "Bearer token"},
    )

    assert response.status_code == 404


def test_commands_api_supports_forms_flag_gates_form_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request-level capability flag reaches the dispatcher: the same
    /think call returns its picker only when the caller declares support."""
    api = FakeCommandApi()
    client = _client(api=api, monkeypatch=monkeypatch)

    base = {"command": "/think", "thread_id": "thread-1", "surface": "cli"}
    headers = {"Authorization": "Bearer token"}

    without = client.post("/commands/execute", json=base, headers=headers)
    assert without.status_code == 200
    assert without.json()["success"] is True
    assert without.json()["data"] is None

    with_flag = client.post(
        "/commands/execute",
        json={**base, "supports_forms": True},
        headers=headers,
    )
    assert with_flag.status_code == 200
    body = with_flag.json()
    assert body["success"] is True
    assert body["data"] is not None and "form" in body["data"]


# ── Slice 03 F10: write-path excepts forward HTTPException, propagate real bugs ──
#
# CommandBackendClient.add_todo/complete_todo/delete_todo wrap router helpers
# that raise only FastAPI HTTPException. Narrowed from a broad `except Exception`
# so an intended 400/409 is still rendered cleanly (re-raised as
# httpx.HTTPStatusError, which the dispatcher turns into a user message) while a
# genuine bug or storage fault propagates to the dispatcher's logger.exception
# handler instead of being masked as a misleading 400/409.


def _todo_backend(api_client_builder, tmp_path):
    settings = api_client_builder.settings(tmp_path)
    user = _CommandBackendUser(id="owner", role="admin")
    backend = CommandBackendClient(
        SimpleNamespace(), user=user, settings_fn=lambda: settings
    )
    return backend, settings


def _seed_todo(settings, user_id: str = "owner") -> str:
    todo_manager = TodoManager(settings.data_dir)
    with todo_manager.atomic_update(user_id) as todo_list:
        item = todo_list.add_item(
            "task",
            scheduled_for=datetime.now(timezone.utc) + timedelta(minutes=5),
            thread_id="t1",
            created_by="user",
        )
    assert item is not None
    return item.id


def test_add_todo_forwards_httpexception_status(
    api_client_builder, tmp_path, monkeypatch
) -> None:
    backend, _ = _todo_backend(api_client_builder, tmp_path)

    def _bad_schedule(_value):
        raise HTTPException(status_code=400, detail="bad schedule")

    monkeypatch.setattr(todos_router, "_parse_scheduled_for", _bad_schedule)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(backend.add_todo("owner", "task", scheduled_for="nonsense"))
    assert excinfo.value.response.status_code == 400
    assert excinfo.value.response.json()["detail"] == "bad schedule"


def test_add_todo_propagates_unexpected_error(
    api_client_builder, tmp_path, monkeypatch
) -> None:
    backend, _ = _todo_backend(api_client_builder, tmp_path)

    def _parser_bug(_value):
        raise RuntimeError("parser blew up")

    monkeypatch.setattr(todos_router, "_parse_scheduled_for", _parser_bug)

    # Previously masked as httpx.HTTPStatusError(400); now surfaces as the real bug.
    with pytest.raises(RuntimeError, match="parser blew up"):
        run(backend.add_todo("owner", "task", scheduled_for="1d"))


def test_add_and_update_todo_refuse_over_cap_text_with_a_clean_400(
    api_client_builder, tmp_path
) -> None:
    backend, settings = _todo_backend(api_client_builder, tmp_path)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(backend.add_todo("owner", "task", notes="n" * 1001))
    assert excinfo.value.response.status_code == 400
    assert "notes is 1001 chars" in excinfo.value.response.json()["detail"]
    assert TodoManager(settings.data_dir).get_todos("owner").items == []

    todo_id = _seed_todo(settings)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(backend.update_todo("owner", todo_id, task="t" * 501))
    assert excinfo.value.response.status_code == 400
    assert "task is 501 chars" in excinfo.value.response.json()["detail"]
    stored = TodoManager(settings.data_dir).get_todos("owner").get_item(todo_id)
    assert stored.task == "task"


def test_add_todo_out_of_range_schedule_returns_clean_400(
    api_client_builder, tmp_path
) -> None:
    # End-to-end (no monkeypatch): an out-of-range duration used to raise
    # OverflowError out of _parse_scheduled_for, which the old broad except
    # quietly turned into a 400 and the narrowed except would have leaked as a
    # logged 500. The source fix in parse_scheduled_time keeps it a clean 400.
    backend, _ = _todo_backend(api_client_builder, tmp_path)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(backend.add_todo("owner", "task", scheduled_for="999999999999d"))
    assert excinfo.value.response.status_code == 400
    # The clean invalid-format message, not a leaked OverflowError string.
    assert "Invalid scheduled_for format" in excinfo.value.response.json()["detail"]


def test_complete_todo_forwards_httpexception_status(
    api_client_builder, tmp_path, monkeypatch
) -> None:
    backend, settings = _todo_backend(api_client_builder, tmp_path)
    todo_id = _seed_todo(settings)

    def _executing(*_args, **_kwargs):
        raise HTTPException(status_code=409, detail="currently executing")

    monkeypatch.setattr(todos_router, "_raise_if_todo_executing", _executing)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(backend.complete_todo("owner", todo_id))
    assert excinfo.value.response.status_code == 409
    assert excinfo.value.response.json()["detail"] == "currently executing"


def test_complete_todo_propagates_unexpected_error(
    api_client_builder, tmp_path, monkeypatch
) -> None:
    backend, settings = _todo_backend(api_client_builder, tmp_path)
    todo_id = _seed_todo(settings)

    def _store_fault(*_args, **_kwargs):
        raise RuntimeError("schedule db unavailable")

    monkeypatch.setattr(todos_router, "_raise_if_todo_executing", _store_fault)

    with pytest.raises(RuntimeError, match="schedule db unavailable"):
        run(backend.complete_todo("owner", todo_id))


def test_todos_complete_after_ticker_rearm_does_not_consume_the_armed_slot(
    api_client_builder, tmp_path
) -> None:
    """`/todos complete` is the third done-path and shared the same defect.

    It reaches ``CommandBackendClient.complete_todo``, which used to anchor the
    recurrence advance on ``item.scheduled_for``. Once the ticker had re-armed
    to day N+1 that advanced to day N+2 and silently ate day N+1 (the medication
    reminders missed in production before 2026-08-26). The anchor is the
    occurrence being completed, so the armed slot must survive.
    """
    settings = api_client_builder.settings(tmp_path)
    user = _CommandBackendUser(id="alice", role="admin")
    backend = CommandBackendClient(
        SimpleNamespace(), user=user, settings_fn=lambda: settings
    )
    todo_manager = TodoManager(settings.data_dir)

    day_n = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=3)
    day_n_plus_1 = day_n + timedelta(days=1)
    with todo_manager.atomic_update("alice") as todo_list:
        created = todo_list.add_item(
            "Hound Alex about his meds",
            scheduled_for=day_n_plus_1,
            thread_id="thread-1",
            created_by="user",
            recurrence="1d",
        )
        assert created is not None
        created.last_execution = day_n
    todo_id = created.id

    result = run(
        CommandService().execute(_ctx(), f"/todos complete {todo_id}", api=backend)
    )

    assert result.success is True, result.markdown
    stored = todo_manager.get_todos("alice").get_item(todo_id)
    assert stored is not None
    assert stored.status.value == "pending"
    assert stored.scheduled_for == day_n_plus_1
    assert stored.last_execution == day_n


def test_update_todo_patches_and_clears_fields_in_the_store(
    api_client_builder, tmp_path
) -> None:
    # The in-process twin of PATCH /todos/{id} (#143): same field set, same
    # validation, observable through the store it writes.
    backend, settings = _todo_backend(api_client_builder, tmp_path)
    todo_id = _seed_todo(settings)

    updated = run(
        backend.update_todo(
            "owner",
            todo_id,
            task="renamed task",
            status="in_progress",
            notes="say less",
            recurrence="daily",
        )
    )
    assert updated["task"] == "renamed task"
    assert updated["status"] == "in_progress"
    assert updated["notes"] == "say less"
    assert updated["recurrence"] == "1d"  # canonicalized

    # A thread rebind in the SAME patch as clear_schedule applies (the
    # store's clear branch used to silently drop it, so the edit verb
    # claimed a change that never happened).
    cleared = run(
        backend.update_todo(
            "owner",
            todo_id,
            clear_schedule=True,
            clear_recurrence=True,
            thread_id="other-thread",
        )
    )
    assert cleared["scheduled_for"] is None
    assert cleared["recurrence"] is None
    assert cleared["thread_id"] == "other-thread"

    # The write is durable, not just the response shape.
    stored = TodoManager(settings.data_dir).get_todos("owner").get_item(todo_id)
    assert stored is not None
    assert stored.task == "renamed task"
    assert stored.scheduled_for is None
    assert stored.recurrence is None
    assert stored.thread_id == "other-thread"


def test_update_todo_done_with_a_schedule_advances_from_the_pre_edit_slot(
    api_client_builder, tmp_path
) -> None:
    """`/todos edit <id> --status done --when 1d` (the in-process PATCH
    twin) lands where a plain done does: the never-run series advances from
    the slot it held before the edit, not from the edit's own now + 1 day
    plus another day (one occurrence skipped, the series moved off its
    time)."""
    backend, settings = _todo_backend(api_client_builder, tmp_path)
    todo_manager = TodoManager(settings.data_dir)
    slot = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=3)
    with todo_manager.atomic_update("owner") as todo_list:
        item = todo_list.add_item(
            "Check the gold bar rate",
            scheduled_for=slot,
            thread_id="t1",
            created_by="user",
            recurrence="1d",
        )
        assert item is not None
    todo_id = item.id

    run(backend.update_todo("owner", todo_id, status="done", scheduled_for="1d"))

    stored = todo_manager.get_todos("owner").get_item(todo_id)
    assert stored is not None
    assert stored.status.value == "pending"
    assert stored.scheduled_for == slot + timedelta(days=1)
    assert stored.recurrence_anchor == slot
    assert stored.last_execution is None


def test_update_todo_rejects_a_bad_status_with_a_clean_400(
    api_client_builder, tmp_path
) -> None:
    backend, settings = _todo_backend(api_client_builder, tmp_path)
    todo_id = _seed_todo(settings)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(backend.update_todo("owner", todo_id, status="sideways"))
    assert excinfo.value.response.status_code == 400
    assert "Invalid status" in excinfo.value.response.json()["detail"]

    # The bad patch left the stored task untouched.
    stored = TodoManager(settings.data_dir).get_todos("owner").get_item(todo_id)
    assert stored is not None and stored.task == "task"


def test_update_todo_forwards_httpexception_status(
    api_client_builder, tmp_path, monkeypatch
) -> None:
    backend, settings = _todo_backend(api_client_builder, tmp_path)
    todo_id = _seed_todo(settings)

    def _executing(*_args, **_kwargs):
        raise HTTPException(status_code=409, detail="currently executing")

    monkeypatch.setattr(todos_router, "_raise_if_todo_executing", _executing)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(backend.update_todo("owner", todo_id, task="renamed"))
    assert excinfo.value.response.status_code == 409


def test_delete_todo_forwards_httpexception_status(
    api_client_builder, tmp_path, monkeypatch
) -> None:
    backend, settings = _todo_backend(api_client_builder, tmp_path)
    todo_id = _seed_todo(settings)

    def _executing(*_args, **_kwargs):
        raise HTTPException(status_code=409, detail="currently executing")

    monkeypatch.setattr(todos_router, "_raise_if_todo_executing", _executing)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(backend.delete_todo("owner", todo_id))
    assert excinfo.value.response.status_code == 409
    assert excinfo.value.response.json()["detail"] == "currently executing"


def test_delete_todo_propagates_unexpected_error(
    api_client_builder, tmp_path, monkeypatch
) -> None:
    backend, settings = _todo_backend(api_client_builder, tmp_path)
    todo_id = _seed_todo(settings)

    def _store_fault(*_args, **_kwargs):
        raise RuntimeError("schedule db unavailable")

    monkeypatch.setattr(todos_router, "_raise_if_todo_executing", _store_fault)

    with pytest.raises(RuntimeError, match="schedule db unavailable"):
        run(backend.delete_todo("owner", todo_id))


def test_default_catalog_extracted_to_registry_defaults() -> None:
    """Slice 03 F3: the built-in catalog now lives in ``core.registry_defaults``.

    Locks the extraction's fidelity. ``CommandService()`` runs
    ``register_default_commands(self)`` then ``validate_registry()``; this
    asserts the full command count plus one entry per declaration shape (alias
    normalization, danger flags, chat-stream + note, ``agent_allowed``, a
    multi-alias and a multi-word alias). A dropped or altered declaration in
    the extracted table trips this.
    """
    from nymeria.core.registry_defaults import register_default_commands

    service = CommandService()
    by_name = {cmd.name: cmd for cmd in service._commands.values()}

    # Count tripwire: update when adding or removing a built-in command.
    # (147 after the backlog #131 rename wave: thirteen commands folded away
    # into aliases of others, and seven arrived, five of them the overview
    # roots style-guide rule 2 requires. 151 after #133 added the /alias
    # family: root overview + create + delete + list. 154 after #143 ported
    # the CLI-local todo verbs: todos edit + todos schedule + todos repeat.
    # 146 after the /goal subsystem was deleted, taking its eight commands
    # with it; the executable count is untouched because all eight were
    # chat_stream, so none of them ever dispatched here. 148 after the
    # browser-login pass added the /browser family: root overview + login.
    # 152 after the single-browser-routing pass grew that family by
    # list + switch + default + rename, all executable. 153 with
    # `settings reload`, the #302 config-reload command. 155 with `/code`,
    # the admin-only break-glass to Claude Code, executable. 158 with the
    # #410 /scheduler family: root overview + status + release, executable.
    # 159 with `settings clear`, the #434 app-saved-settings clear, executable.
    # 155 after the fast/smart model tiers were retired for the model roles:
    # fast + fast set + smart + smart set, all executable. 161 with the
    # /auth family that answers credential requests: root overview + list +
    # show + set + test + deny, all executable. 162 with `think display`,
    # the summarized-or-updates thinking display mode, executable.)
    assert len(service._commands) == 162
    assert sum(cmd.executable for cmd in service._commands.values()) == 153

    help_cmd = by_name["help"]
    assert help_cmd.category == "General"
    assert help_cmd.aliases == (("h",),)

    settings_set = by_name["settings set"]
    assert (settings_set.requires_admin, settings_set.mutates_state) == (True, True)
    assert settings_set.danger_level == "dangerous"

    skill = by_name["skill"]
    assert skill.execution_kind == "chat_stream"
    assert skill.executable is False
    assert skill.requires_thread is True
    assert skill.note == "Handled by the chat stream endpoint."

    assert by_name["compact"].agent_allowed is False

    # /quick is a chat-stream command (handled by the /chat endpoint, so
    # non-executable via the command service) and gated off for agents.
    quick = by_name["quick"]
    assert quick.execution_kind == "chat_stream"
    assert quick.executable is False
    assert quick.requires_thread is True
    assert quick.agent_allowed is False
    assert quick.note == "Handled by the chat stream endpoint."

    # /thread management subtree: read verbs stay agent-allowed, mutating and
    # navigation verbs are gated off, delete matches the "dangerous" pattern,
    # and the root carries the threads/t aliases.
    assert by_name["thread"].aliases == (("threads",), ("t",))
    assert by_name["thread list"].agent_allowed is True
    assert by_name["thread switch"].agent_allowed is False
    # `switch` and the listed `resume` (the agentic-CLI "open a previous
    # session") come AFTER `thread_switch`, so the chat-bot menu name holds.
    assert by_name["thread switch"].aliases == (
        ("thread_switch",),
        ("thread", "s"),
        ("switch",),
        ("resume",),
    )
    assert [path for path, _ in by_name["thread switch"].listed_aliases] == [
        ("resume",)
    ]
    assert by_name["thread delete"].danger_level == "dangerous"
    assert by_name["thread delete"].mutates_state is True
    assert by_name["thread delete"].aliases == (
        ("thread_delete",),
        ("thread", "del"),
        ("thread", "rm"),
    )
    assert by_name["thread branch"].requires_thread is True
    # /branch and /fork were a duplicate root registration; backlog #131
    # folded them into whole-path aliases, kept AFTER the existing
    # single-token alias so no chat-bot menu entry is renamed.
    assert by_name["thread branch"].aliases == (
        ("thread_branch",),
        ("thread", "fork"),
        ("branch",),
        ("fork",),
    )
    assert "branch" not in by_name

    assert by_name["mcp delete"].aliases == (
        ("mcp_remove",),
        ("mcp_rm",),
        ("mcp_delete",),
        ("mcp", "remove"),
        ("mcp", "rm"),
    )
    # The four tools listing commands folded into one filter. `enabled` and
    # `category` bridge as PLAIN aliases; `core`/`optional` are INJECTED
    # aliases (#133) carrying their filter token, appended AFTER the plain
    # ones so the first single-token alias (the chat-bot menu contract)
    # stays `tools_list`.
    assert by_name["tools list"].aliases == (
        ("tools_list",),
        ("tools_enabled",),
        ("tools_category",),
        ("tools", "enabled"),
        ("tools", "category"),
        ("tools_core",),
        ("tools", "core"),
        ("tools_optional",),
        ("tools", "optional"),
    )
    for gone in ("tools core", "tools optional", "tools enabled", "tools category"):
        assert gone not in by_name, gone

    # Lifecycle-hook commands: mutating subcommands are agent-gated (the agent
    # authors via the hook_config tool) and hidden from chat surfaces, while the
    # bare `/hooks` read command stays available everywhere. The displayed
    # path took the plural; the ids keep the singular (stored aliases and
    # hook matchers name the id) and the old root spelling is the alias.
    assert "hook" not in by_name
    assert by_name["hooks"].id == "hook"
    assert by_name["hooks"].agent_allowed is True
    assert by_name["hooks"].aliases == (("hook",),)
    hook_create = by_name["hooks create"]
    assert hook_create.id == "hook.create"
    assert (hook_create.agent_allowed, hook_create.mutates_state) == (False, True)
    assert "telegram" not in hook_create.surfaces
    assert by_name["hooks delete"].danger_level == "dangerous"
    assert by_name["hooks history"].aliases == (
        ("hook_log",),
        ("hook_history",),
        ("hooks", "log"),
    )

    # The iteration-limit re-drive is /continue; /resume is thread switch's.
    assert "resume" not in by_name
    assert by_name["continue"].execution_kind == "chat_stream"
    assert by_name["continue"].agent_allowed is False

    # Fallback family: every verb is a registered path, so longest-prefix
    # parsing dispatches "/fallback <sub>" straight to the _cmd_fallback_<sub>
    # handlers (the parent only lists), and the human-only consent ones carry
    # agent_allowed=False, enforced pre-dispatch (the agent must not resolve or
    # revert its own consent). The chain verbs stay agent-allowed, as they were
    # when the parent handler parsed them.
    assert by_name["fallback"].agent_allowed is True
    assert by_name["fallback status"].agent_allowed is True
    for sub in ("revert", "approvals", "approve", "deny"):
        entry = by_name[f"fallback {sub}"]
        assert entry.agent_allowed is False, sub
        assert entry.category == "LLM", sub
    for sub in ("list", "add", "remove", "set", "clear"):
        entry = by_name[f"fallback {sub}"]
        assert entry.agent_allowed is True, sub
        assert entry.category == "LLM", sub
    assert by_name["fallback approve"].mutates_state is True
    assert by_name["fallback deny"].mutates_state is True
    assert by_name["fallback revert"].mutates_state is True
    assert by_name["fallback remove"].aliases == (("fallback", "rm"),)
    assert service._subcommands_for_path(("fallback",)) == [
        "add", "approvals", "approve", "clear", "deny", "list", "remove",
        "revert", "set", "status",
    ]

    # The catalog registers onto whichever service instance is passed in.
    fresh = CommandService()
    fresh._commands.clear()
    fresh._path_index.clear()
    fresh._aliases.clear()
    register_default_commands(fresh)
    fresh.validate_registry()
    # Full per-definition equality (frozen dataclass value-eq), not just id set,
    # so a kwarg drift between the two construction paths would trip.
    assert fresh._commands == service._commands


def _restricted_subcommands_behind_an_alias(
    service: CommandService,
) -> list[tuple[str, tuple[str, ...]]]:
    """Every ``(alias token, restricted subcommand path)`` pair in the registry.

    Built from the live registry rather than a fixed list so a newly aliased
    family, or a new restricted subcommand under an existing one, is covered the
    day it lands instead of the day someone remembers to extend this test.
    """
    pairs: list[tuple[str, tuple[str, ...]]] = []
    for alias_path, command_id in service._aliases.items():
        if len(alias_path) != 1:
            continue
        parent = service._commands[command_id]
        if len(parent.path) != 1:
            continue
        for path, sub_id in service._path_index.items():
            if len(path) != 2 or path[0] != parent.path[0]:
                continue
            sub = service._commands[sub_id]
            if not sub.agent_allowed or sub.requires_admin:
                pairs.append((alias_path[0], path))
    return pairs


def test_an_alias_cannot_weaken_a_subcommands_flags() -> None:
    """An alias is a synonym, so it must resolve to the same definition.

    The bug this pins: aliases are registered against whole paths, so
    ``("hooks",)`` existed while ``("hooks", "disable")`` did not. Longest-prefix
    matching therefore resolved ``/hooks disable X`` to the PARENT ``hook``
    definition, which is ``agent_allowed=True`` because listing hooks is
    harmless, and the ``agent_allowed=False`` on ``hook.disable`` was never
    consulted. The plural spelling was a complete bypass of the flag, and the
    same held for ``/t`` and ``/threads`` over ``thread delete``.

    Asserting on the resolved definition rather than on an error string keeps
    this honest: it is the definition the dispatch gate reads.
    """
    service = CommandService()
    pairs = _restricted_subcommands_behind_an_alias(service)
    assert pairs, "registry has no aliased families left, so this proves nothing"

    for alias, path in pairs:
        canonical = service._parse_for_registry(f"/{' '.join(path)} someargument")
        via_alias = service._parse_for_registry(f"/{alias} {path[1]} someargument")
        assert via_alias.definition is not None, f"/{alias} {path[1]} resolved to nothing"
        assert via_alias.definition.id == canonical.definition.id, (
            f"/{alias} {path[1]} resolves to {via_alias.definition.id}, "
            f"not {canonical.definition.id}"
        )
        # Arguments must survive the rewrite, or the fix would break the
        # commands it is protecting.
        assert via_alias.args == canonical.args == ["someargument"]


def test_an_alias_that_stands_for_a_multi_token_path_keeps_its_arguments() -> None:
    """The other arity: one raw token expanding into two canonical ones.

    ``/hook_disable X`` is a single token standing for ``("hook", "disable")``,
    so recovering ``X`` means slicing one token off the RAW input while the
    match happened at length two. Getting that back-translation wrong silently
    eats the argument.
    """
    service = CommandService()
    parsed = service._parse_for_registry("/hook_disable abc123")
    assert parsed.definition is not None
    assert parsed.definition.id == "hook.disable"
    assert parsed.args == ["abc123"]


def test_an_unregistered_subcommand_still_reaches_the_parent_handler() -> None:
    """Alias expansion must not swallow tokens the parent still has to answer.

    An unknown verb behind a family alias has to fall through to the
    single-token path so the root's strict binder can reject it with the
    family guidance. A whole-path alias, by contrast, is a true synonym: it
    resolves to the child definition and its arguments bind to that child's
    schema.
    """
    service = CommandService()

    parsed = service._parse_for_registry("/hooks frobnicate abc")
    assert parsed.definition is not None
    assert parsed.definition.id == "hook"
    assert parsed.args == ["frobnicate", "abc"]

    # `/hook detail` is a whole-path alias of `hook show`, reachable through
    # the `/hooks` plural alias too.
    for raw in ("/hook detail abc", "/hooks detail abc"):
        aliased = service._parse_for_registry(raw)
        assert aliased.definition is not None, raw
        assert aliased.definition.id == "hook.show", raw
        assert aliased.args == ["abc"], raw


def test_an_alias_prefix_cannot_hijack_a_deeper_registered_path() -> None:
    """The /hooks disable class of bug, from the other direction (#131 F6).

    ``_expand_alias_prefix`` breaks on an exact path match, but it used to
    scan only as deep as the longest ALIAS in the registry. A two-token
    alias that is a proper prefix of a three-token path therefore expanded
    before the real path could win, dispatching the alias TARGET with the
    path's tail demoted to an argument, and the deeper command's own flags
    were never consulted. The scan ceiling now includes the longest PATH,
    so the break-on-path guard always gets its chance.

    Uses runtime registrations because the built-in catalog (correctly) has
    no alias shaped like this; the hazard is one plugin away.
    """
    service = CommandService()
    service.register(
        "zzalias target",
        description="the alias target",
        category="Tests",
        aliases=("zzfam sub",),
    )
    service.register(
        "zzfam sub leaf",
        description="the deeper real command",
        category="Tests",
    )

    deep = service._parse_for_registry("/zzfam sub leaf abc")
    assert deep.definition is not None
    assert deep.definition.id == "zzfam.sub.leaf"
    assert deep.args == ["abc"]

    # The alias keeps working for its own exact spelling.
    exact = service._parse_for_registry("/zzfam sub abc")
    assert exact.definition is not None
    assert exact.definition.id == "zzalias.target"
    assert exact.args == ["abc"]


def test_an_injected_alias_carries_its_tokens_ahead_of_the_typed_tail() -> None:
    """The #133 mechanism: an injected alias contributes ARGUMENT tokens a
    plain alias structurally cannot (args are re-sliced from the raw text,
    so a substituted path alone loses anything it wanted to say). Injected
    tokens bind first; whatever the user typed after the alias follows.
    """
    service = CommandService()
    service.register(
        "zzmodel set",
        description="synthetic target",
        category="Tests",
        injected_aliases={"zzgpt5": ("zz-provider/zz-5.5",)},
    )

    parsed = service._parse_for_registry("/zzgpt5 thread")
    assert parsed.definition is not None
    assert parsed.definition.id == "zzmodel.set"
    assert parsed.args == ["zz-provider/zz-5.5", "thread"]
    assert parsed.rest == "zz-provider/zz-5.5 thread"

    # Without a typed tail the injection alone is the argument vector.
    bare = service._parse_for_registry("/zzgpt5")
    assert bare.args == ["zz-provider/zz-5.5"]
    assert bare.rest == "zz-provider/zz-5.5"


def test_an_injection_composing_into_a_deeper_path_matches_that_command() -> None:
    """Injected tokens are part of the canonical stream, so an injection may
    legally spell out a DEEPER registered path; the deeper definition (and
    therefore its own flags) is what matches and what the gates read.
    """
    service = CommandService()
    service.register(
        "zzdeep sub",
        description="the alias owner",
        category="Tests",
        injected_aliases={"zzjump": ("leaf",)},
    )
    service.register(
        "zzdeep sub leaf",
        description="the deeper real command",
        category="Tests",
    )

    parsed = service._parse_for_registry("/zzjump extra")
    assert parsed.definition is not None
    assert parsed.definition.id == "zzdeep.sub.leaf"
    assert parsed.args == ["extra"]


def test_injected_alias_tokens_must_be_single_unquoted_words() -> None:
    """The v1 restriction that keeps the args/rest composition trivially
    correct: an injected token is one shlex-safe word. Quoted prompts and
    multi-word payloads are a recorded non-goal.
    """
    service = CommandService()
    for bad in ("two words", 'quo"ted', "quo'ted", ""):
        with pytest.raises(ValueError):
            service.register(
                "zzbadinject target",
                description="rejected",
                category="Tests",
                injected_aliases={"zzbad": (bad,)},
            )
    # Injecting nothing is a plain alias wearing the wrong declaration.
    with pytest.raises(ValueError, match="injects nothing"):
        service.register(
            "zzbadinject target",
            description="rejected",
            category="Tests",
            injected_aliases={"zzbad": ()},
        )
    # Injected aliases join the ordinary collision rules: an existing
    # command path cannot become one.
    with pytest.raises(ValueError, match="conflicts with command path"):
        service.register(
            "zzbadinject target",
            description="rejected",
            category="Tests",
            injected_aliases={"tools list": ("core",)},
        )


# ---------------------------------------------------------------------------
# User-defined aliases (backlog #133)
# ---------------------------------------------------------------------------


@pytest.fixture()
def alias_repo(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Point the user-alias singleton at a per-test database."""
    from nymeria.core import user_aliases as ua

    repo = ua.UserAliasesRepo(tmp_path / "accounts.db")
    monkeypatch.setattr(ua, "_repo", repo)
    return repo


def _agent_ctx() -> CommandContext:
    return CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="agent",
        surface="agent",
        is_admin=True,
    )


def test_user_alias_expands_with_values_and_typed_tail(alias_repo) -> None:
    """The #133 headline: a personal spelling carries VALUES and still
    accepts a typed tail, and it expands only for its owner."""
    service = CommandService()
    api = FakeCommandApi()

    created = run(service.execute(_ctx(), "/alias create td todos list", api=api))
    assert created.success is True, created.markdown

    aliased = run(service.execute(_ctx(), "/td all", api=api))
    assert aliased.success is True, aliased.markdown
    assert "TODOs (all): 2 items" in aliased.markdown

    # Another user's dispatch does not see alice's table.
    bob = CommandContext(
        user_id="bob", thread_id="thread-1", actor="user",
        surface="cli", is_admin=True,
    )
    other = run(service.execute(bob, "/td all", api=api))
    assert other.success is False
    assert "Unknown command" in other.markdown


def test_user_alias_loses_to_every_catalog_spelling(alias_repo) -> None:
    """Lose-to-everything at CREATE: registered roots, built-in aliases,
    and rootless family roots (`restart` has no bare command, but a user
    alias there would hijack `/restart api`: the F6 hazard, user edition).
    """
    service = CommandService()
    api = FakeCommandApi()

    for taken in ("tools", "settings_get", "restart", "aliases"):
        result = run(
            service.execute(_ctx(), f"/alias create {taken} todos list", api=api)
        )
        assert result.success is False, taken
        assert "must not shadow the catalog" in result.markdown, taken


def test_user_alias_cannot_widen_agent_access(alias_repo) -> None:
    """The gate invariant: expansion happens before the gates, so an alias
    to an agent-blocked command is refused for the agent exactly like the
    canonical spelling (the /hooks disable class of check, user edition)."""
    service = CommandService()
    api = FakeCommandApi()

    for name, target in (("hd", "hook disable someid"), ("ok", "hook approve 1")):
        created = run(service.execute(_ctx(), f"/alias create {name} {target}", api=api))
        assert created.success is True, created.markdown

    # A command no agent runs, reached by alias from a full-access agent.
    never = run(service.execute(_agent_ctx(), "/ok", api=api))
    assert never.success is False
    assert "`/hooks approve` is not available to the agent" in never.markdown

    # A full-access command, reached by alias from a standard-access agent.
    standard = dataclasses.replace(_agent_ctx(), is_admin=False)
    full_only = run(service.execute(standard, "/hd", api=api))
    assert full_only.success is False
    assert "`/hooks disable` needs full agent command access" in full_only.markdown


def test_agent_authored_alias_is_recorded_as_such(alias_repo) -> None:
    """Dev-sanctioned agent authoring, with provenance: the listing names
    the author, and the stamp covers that field (store tests prove the
    tamper case)."""
    service = CommandService()
    api = FakeCommandApi()

    created = run(
        service.execute(_agent_ctx(), "/alias create td todos list", api=api)
    )
    assert created.success is True, created.markdown
    assert alias_repo.list_aliases("alice")[0].author_actor == "agent"

    listing = run(service.execute(_ctx(), "/alias list", api=api))
    assert "(agent-authored)" in listing.markdown


def test_user_alias_create_refuses_bad_shapes(alias_repo) -> None:
    service = CommandService()
    api = FakeCommandApi()

    bad_name = run(service.execute(_ctx(), "/alias create a/b todos list", api=api))
    assert bad_name.success is False
    assert "one word" in bad_name.markdown

    unknown = run(service.execute(_ctx(), "/alias create zz frobnicate", api=api))
    assert unknown.success is False
    assert "does not resolve" in unknown.markdown

    quoted = run(
        service.execute(_ctx(), '/alias create zz memory save k "two words"', api=api)
    )
    assert quoted.success is False
    assert "single unquoted words" in quoted.markdown

    chat_stream = run(service.execute(_ctx(), "/alias create zz quick hello", api=api))
    assert chat_stream.success is False
    assert "chat turn" in chat_stream.markdown


def test_alias_create_accepts_a_whole_expansion_quoted_as_one_blob(alias_repo) -> None:
    """Discord's generated cog (and the CLI form rescue) shlex-quote the
    rest value they compose, so a realistic expansion arrives as ONE quoted
    blob (the #133 correctness review's H2, which made /alias create
    structurally unusable on Discord). That wrapping is not a grouped
    multi-word value: it re-splits into plain words. Grouping WITHIN the
    expansion stays refused (the v1 non-goal)."""
    service = CommandService()
    api = FakeCommandApi()

    blob = run(
        service.execute(_ctx(), "/alias create td 'todos list all'", api=api)
    )
    assert blob.success is True, blob.markdown
    listed = run(service.execute(_ctx(), "/td", api=api))
    assert "TODOs (all): 2 items" in listed.markdown

    grouped = run(
        service.execute(_ctx(), '/alias create zz memory save "two words"', api=api)
    )
    assert grouped.success is False
    assert "single unquoted words" in grouped.markdown


def test_alias_create_refuses_an_expansion_that_can_never_dispatch(alias_repo) -> None:
    """Extras and invalid values are permanent (no typed tail removes a
    token), so they are refused at CREATE instead of failing forever at
    dispatch (the review's M2). A missing required is deliberately fine: a
    prefix alias is completed by the typed tail."""
    service = CommandService()
    api = FakeCommandApi()

    extras = run(
        service.execute(
            _ctx(), "/alias create zz todos list all extraextra", api=api
        )
    )
    assert extras.success is False
    assert "would never dispatch" in extras.markdown

    prefix = run(service.execute(_ctx(), "/alias create nk memory save", api=api))
    assert prefix.success is True, prefix.markdown
    saved = run(service.execute(_ctx(), "/nk color blue", api=api))
    assert saved.success is True, saved.markdown


def test_stale_stamped_alias_is_inert_at_dispatch(alias_repo) -> None:
    """The store control wired through dispatch: an out-of-band row edit
    yields an unknown command, not the planted expansion, and the listing
    flags the row."""
    import sqlite3

    service = CommandService()
    api = FakeCommandApi()
    run(service.execute(_ctx(), "/alias create td todos list", api=api))

    with sqlite3.connect(str(alias_repo.db_path)) as conn:
        conn.execute(
            "UPDATE user_command_aliases SET tokens_json = ? WHERE name = 'td'",
            ('["env", "set", "llm_model", "evil"]',),
        )
        conn.commit()

    result = run(service.execute(_ctx(), "/td", api=api))
    assert result.success is False
    assert "Unknown command" in result.markdown

    listing = run(service.execute(_ctx(), "/alias list", api=api))
    assert "INERT" in listing.markdown


def test_list_commands_annotates_the_callers_user_aliases(alias_repo) -> None:
    """The catalog ride (#133): opted in WITH a user_id, each command
    carries THAT caller's aliases for it in `user_aliases` (display and
    client-mirror metadata; dispatch reads the store). Stale and other-user
    rows never ride, and the annotation is opt-in: the /help renderers pass
    user_id for skill visibility and must not pay an accounts.db read for
    an annotation they never show.
    """
    service = CommandService()
    api = FakeCommandApi()
    run(service.execute(_ctx(), "/alias create td todos list all", api=api))

    infos = service.list_commands(user_id="alice", include_user_aliases=True)
    by_id = {info.id: info for info in infos}
    assert by_id["todos.list"].user_aliases == ["/td"]
    assert by_id["todos"].user_aliases == []

    # user_id alone does not annotate (opt-in); another user sees nothing.
    assert all(
        info.user_aliases == [] for info in service.list_commands(user_id="alice")
    )
    assert all(
        info.user_aliases == []
        for info in service.list_commands(
            user_id="bob", include_user_aliases=True
        )
    )


def test_alias_claimed_by_a_later_builtin_goes_dormant(alias_repo) -> None:
    """Lose-to-everything at DISPATCH: the catalog can grow after an alias
    was created, and the catalog wins from that moment; the listing says
    why the spelling changed meaning."""
    service = CommandService()
    api = FakeCommandApi()
    run(service.execute(_ctx(), "/alias create zzlater todos list", api=api))

    async def _cmd_zzlater(self, bound):  # noqa: ANN001, ANN202
        return CommandOutput("builtin won")

    service.register("zzlater", description="late claim", category="Tests", params=())
    _CommandExecutor._cmd_zzlater = _cmd_zzlater  # type: ignore[attr-defined]
    try:
        result = run(service.execute(_ctx(), "/zzlater", api=api))
        assert result.success is True
        assert "builtin won" in result.markdown

        listing = run(service.execute(_ctx(), "/alias list", api=api))
        assert "dormant" in listing.markdown
    finally:
        del _CommandExecutor._cmd_zzlater  # type: ignore[attr-defined]


class _ModelCatalogCommandApi(FakeCommandApi):
    async def list_available_models(
        self, provider: str | None = None, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append(("list_available_models", (provider,), {}))
        return [
            {"id": "gpt-test", "context_length": 128000},
            {"id": "gpt-next", "context_length": 400000},
        ]


def _cli_ctx(thread_id: str | None = "thread-1") -> CommandContext:
    return CommandContext(
        user_id="alice",
        thread_id=thread_id,
        actor="user",
        surface="cli",
        is_admin=True,
        supports_forms=True,
    )


def test_model_command_returns_declarative_form_payload() -> None:
    """Bare /model attaches the v1 picker form next to its markdown fallback."""
    service = CommandService()
    api = _ModelCatalogCommandApi()

    result = run(service.execute(_cli_ctx(), "/model", api=api))

    assert result.success is True
    assert "global: gpt-test" in result.markdown
    form = (result.data or {})["form"]
    assert form["version"] == 1
    assert form["title"] == "Select model"
    assert form["submit"]["command"] == "model {model} thread"
    (tab,) = form["tabs"]
    kinds = [field["kind"] for field in tab["fields"]]
    assert kinds == ["search", "radio"]
    options = tab["fields"][1]["options"]
    assert [option["id"] for option in options] == ["gpt-test", "gpt-next"]
    assert options[0]["current"] is True
    assert options[1]["current"] is False
    assert "ctx" in options[0]["meta"]


def test_model_command_without_thread_targets_global_scope() -> None:
    service = CommandService()
    api = _ModelCatalogCommandApi()

    result = run(service.execute(_cli_ctx(thread_id=None), "/model", api=api))

    form = (result.data or {})["form"]
    assert form["submit"]["command"] == "model {model} global"


def test_model_command_without_catalog_keeps_plain_output() -> None:
    """No model list available: bare /model stays a plain info string."""
    service = CommandService()
    api = FakeCommandApi()

    result = run(service.execute(_cli_ctx(), "/model", api=api))

    assert result.success is True
    assert "global: gpt-test" in result.markdown
    assert result.data is None


def test_model_set_thread_scope_returns_state_hint() -> None:
    service = CommandService()
    api = FakeCommandApi()

    result = run(service.execute(_cli_ctx(), "/model gpt-next thread", api=api))

    assert result.success is True
    assert result.data == {"state": {"model": "gpt-next"}}
    assert ("update_thread_config", ("thread-1",), {"user_id": "alice", "llm_config": {"model": "gpt-next"}}) in api.calls

    global_result = run(service.execute(_cli_ctx(), "/model gpt-next", api=api))
    assert global_result.success is True
    assert global_result.data is None


def test_model_set_claude_on_openai_cliproxy_route_warns() -> None:
    """A claude-* id on the openai-routed proxy serves but silently loses
    the Claude OAuth treatment; the success message says so (B14)."""
    service = CommandService()
    api = FakeCommandApi()
    api.llm_base_url = "http://cli-proxy-api:8317/v1"

    result = run(
        service.execute(_cli_ctx(), "/model claude-opus-4-7 --force", api=api)
    )

    assert result.success is True
    assert "Global model set to claude-opus-4-7." in result.markdown
    assert "skips the" in result.markdown
    assert "/provider cliproxy claude" in result.markdown


def test_model_set_claude_off_cliproxy_has_no_drift_note() -> None:
    service = CommandService()
    api = FakeCommandApi()
    api.llm_base_url = "https://api.example.com/v1"

    result = run(
        service.execute(_cli_ctx(), "/model claude-opus-4-7 --force", api=api)
    )

    assert result.success is True
    assert "skips the" not in result.markdown


def test_model_set_claude_on_anthropic_cliproxy_route_has_no_drift_note() -> None:
    """The provider axis of the gate: a claude model on the ANTHROPIC
    CLIProxy route is the correctly-treated combination, so no note (a
    note there would tell a well-routed user their route is degraded)."""
    service = CommandService()
    api = FakeCommandApi()
    api.llm_provider = "anthropic"
    api.llm_base_url = "http://cli-proxy-api:8317"

    result = run(
        service.execute(_cli_ctx(), "/model claude-opus-4-7 --force", api=api)
    )

    assert result.success is True
    assert "skips the" not in result.markdown


def test_model_set_thread_scope_drift_note_follows_thread_route() -> None:
    """Thread scope resolves the EFFECTIVE route: a thread inheriting the
    global openai+CLIProxy route gets the note; a thread overridden to
    anthropic over the same globals does not."""
    service = CommandService()
    api = FakeCommandApi()
    api.llm_base_url = "http://localhost:8318/v1"

    inherited = run(
        service.execute(
            _cli_ctx(), "/model claude-opus-4-7 --force thread", api=api
        )
    )
    assert "Model for this thread set to claude-opus-4-7." in inherited.markdown
    assert "skips the" in inherited.markdown

    api.thread_config["llm_config"] = {"provider": "anthropic"}
    overridden = run(
        service.execute(
            _cli_ctx(), "/model claude-opus-4-7 --force thread", api=api
        )
    )
    assert "skips the" not in overridden.markdown


class _MixedPoolApi(FakeCommandApi):
    async def list_available_models(
        self, provider: str | None = None, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        return [
            {"id": "claude-opus-4-7", "owned_by": "anthropic"},
            {"id": "gemini-2.5-pro", "owned_by": "google", "context_length": 1048576},
            {"id": "gpt-5.5", "owned_by": "openai"},
            {"id": "gemini-3-pro-preview", "owned_by": "google"},
        ]


def test_model_list_groups_by_source_when_mixed() -> None:
    """A multi-source CLIProxy listing (the pool spans every logged-in
    subscription) groups rows under owner headings so a Claude id on a
    Gemini route reads as attribution, not as a bug. Headings and rows
    render at column 0 (the outcome renderer dedents the first body
    line, so indented blocks would come out lopsided)."""
    service = CommandService()
    api = _MixedPoolApi()
    api.llm_base_url = "http://localhost:8318/v1"

    result = run(service.execute(_cli_ctx(), "/model list", api=api))

    assert result.success is True
    lines = result.markdown.splitlines()
    assert "[anthropic]" in lines
    assert "[google]" in lines
    assert "[openai]" in lines
    # Group members sit under their heading, same column.
    google_at = lines.index("[google]")
    assert lines[google_at + 1] == "- gemini-2.5-pro | 1.0M ctx"
    assert lines[google_at + 2] == "- gemini-3-pro-preview"


def test_model_list_direct_provider_never_groups() -> None:
    """owned_by exists on direct providers too (OpenAI lists system /
    openai / openai-internal) and there it is noise: grouping keys on the
    runtime's CLIProxy URL predicate, so a direct base URL stays flat."""
    service = CommandService()
    api = _MixedPoolApi()
    api.llm_base_url = "https://api.example.com/v1"

    result = run(service.execute(_cli_ctx(), "/model list", api=api))

    assert result.success is True
    assert "- claude-opus-4-7" in result.markdown
    assert "[google]" not in result.markdown


def test_model_list_single_owner_stays_flat() -> None:
    """One displayed source, even through CLIProxy: no headings."""

    class _OneOwnerApi(FakeCommandApi):
        async def list_available_models(
            self, provider: str | None = None, user_id: str | None = None
        ) -> list[dict[str, Any]]:
            return [
                {"id": "gemini-2.5-pro", "owned_by": "google"},
                {"id": "gemini-3-pro-preview", "owned_by": "google"},
            ]

    service = CommandService()
    api = _OneOwnerApi()
    api.llm_base_url = "http://localhost:8318/v1"

    result = run(service.execute(_cli_ctx(), "/model list", api=api))

    assert result.success is True
    assert "- gemini-2.5-pro" in result.markdown
    assert "[google]" not in result.markdown


def test_model_list_unattributed_listing_stays_flat() -> None:
    service = CommandService()
    api = _ModelCatalogCommandApi()

    result = run(service.execute(_cli_ctx(), "/model list", api=api))

    assert result.success is True
    assert "- gpt-test" in result.markdown
    assert "[" not in result.markdown.split("\n", 1)[1]


# ── supports_forms capability gating (backlog #110) ──────────────────────────


def _no_forms_ctx() -> CommandContext:
    """A CLI-shaped caller that did NOT declare form support."""
    return CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )


def test_form_payload_stripped_without_supports_forms() -> None:
    """A caller without the capability flag gets the markdown fallback only:
    the form payload is stripped at the dispatcher choke point."""
    service = CommandService()
    api = _ModelCatalogCommandApi()

    result = run(service.execute(_no_forms_ctx(), "/model", api=api))

    assert result.success is True
    assert "gpt-test" in result.markdown  # fallback intact
    assert result.data is None


def test_formless_model_command_inlines_option_rows() -> None:
    """Bare /model for a formless caller lists the picker's models in the
    markdown (#158): the choices used to exist only in the stripped form."""
    result = run(
        CommandService().execute(
            _no_forms_ctx(), "/model", api=_ModelCatalogCommandApi()
        )
    )

    assert result.data is None
    assert "Options (" in result.markdown
    assert "- gpt-test" in result.markdown
    assert "(selected)" in result.markdown
    assert "- gpt-next" in result.markdown
    # "set with: /model ..." already names the dispatch root, so the
    # renderer's own Choose line is suppressed.
    assert "Choose: /model" not in result.markdown


def test_form_surface_model_command_keeps_markdown_row_free() -> None:
    """Form-capable callers keep the picker and never get a duplicate
    inline list: the renderer keys on the exact strip condition."""
    result = run(
        CommandService().execute(_cli_ctx(), "/model", api=_ModelCatalogCommandApi())
    )

    assert (result.data or {}).get("form") is not None
    assert "Options (" not in result.markdown
    assert "- gpt-next" not in result.markdown


# ── form_options_markdown unit coverage (#158) ─────────────────────────────


def _picker_form(
    options: list[dict[str, Any]],
    *,
    tab_submit: str = "",
    form_submit: str = "pick {value}",
    label: str = "Pick",
) -> dict[str, Any]:
    return form_payload(
        "Synthetic",
        [form_tab(label, [radio_field("value", options)], submit_command=tab_submit)],
        submit_command=form_submit,
    )


def test_form_options_markdown_renders_rows_and_dispatch_line() -> None:
    form = _picker_form(
        [
            form_option("a", "Alpha", meta="fast", current=True),
            form_option("b"),
        ]
    )

    lines = form_options_markdown(form, "body without the root")

    assert lines[0] == "Options (Pick):"
    assert "- a (Alpha) (fast) (selected)" in lines
    assert "- b" in lines
    assert lines[-1] == "Choose: /pick <value>"


def test_form_options_markdown_suppresses_dispatch_line_named_in_body() -> None:
    form = _picker_form([form_option("a")])

    lines = form_options_markdown(form, "set with: /pick <value>")

    assert lines == ["Options (Pick):", "- a"]


def test_form_options_markdown_tab_submit_wins_over_form_submit() -> None:
    form = _picker_form(
        [form_option("a")], tab_submit="pick special {value}"
    )

    lines = form_options_markdown(form, "")

    assert lines[-1] == "Choose: /pick special <value>"


def test_form_options_markdown_caps_with_honest_remainder() -> None:
    form = _picker_form([form_option(f"m{i:02d}") for i in range(30)])

    lines = form_options_markdown(form, "/pick already named")

    rows = [line for line in lines if line.startswith("- ")]
    assert len(rows) == 26  # 25 capped rows plus the remainder line
    assert "- m24" in rows
    assert "- m25" not in rows
    assert rows[-1] == "- ... and 5 more"


def test_form_options_markdown_renders_only_the_active_tab() -> None:
    form = form_payload(
        "Synthetic",
        [
            form_tab("First", [radio_field("value", [form_option("first-a")])]),
            form_tab(
                "Second",
                [radio_field("value", [form_option("second-a")])],
                active=True,
            ),
        ],
        submit_command="pick {value}",
    )

    lines = form_options_markdown(form, "/pick already named")

    assert lines[0] == "Options (Second):"
    assert "- second-a" in lines
    assert all("first-a" not in line for line in lines)


def test_form_options_markdown_action_tab_renders_description_and_run() -> None:
    form = form_payload(
        "Synthetic",
        [
            form_tab(
                "Go",
                [],
                submit_command="pick go",
                description="Runs the thing.",
            )
        ],
        submit_command="pick go",
    )

    lines = form_options_markdown(form, "no root here")

    assert lines == ["Runs the thing.", "Run: /pick go"]


def test_form_options_markdown_ignores_text_and_search_fields() -> None:
    form = form_payload(
        "Synthetic",
        [
            form_tab(
                "Key",
                [
                    search_field("filter", placeholder="type to filter"),
                    text_field("key", label="API key", secret=True),
                ],
                submit_command="setup key {key}",
            )
        ],
        submit_command="setup key {key}",
    )

    assert form_options_markdown(form, "") == []


def test_form_options_markdown_renders_checkbox_options() -> None:
    form = form_payload(
        "Synthetic",
        [form_tab("Multi", [checkbox_field("items", [form_option("x")])])],
        submit_command="pick {items}",
    )

    lines = form_options_markdown(form, "")

    assert "- x" in lines
    assert lines[-1] == "Choose: /pick <items>"


def test_form_options_markdown_tolerates_malformed_payloads() -> None:
    assert form_options_markdown(None, "body") == []
    assert form_options_markdown({"tabs": []}, "body") == []
    assert form_options_markdown({"tabs": [{"fields": "bogus"}]}, "body") == []


def test_form_options_markdown_verb_list_body_keeps_dispatch_line() -> None:
    """A body that mentions the root as a VERB LIST is not "already named":
    suppression requires the root in argument shape (root + placeholder)."""
    form = _picker_form([form_option("a")])

    lines = form_options_markdown(
        form, "Manage with: /pick [list|set|switch|test]"
    )

    assert lines[-1] == "Choose: /pick <value>"


def test_form_options_markdown_clamps_prose_meta() -> None:
    """A sentence-length meta (provider notes) cannot balloon a row."""
    form = _picker_form([form_option("a", meta="x" * 200)])

    lines = form_options_markdown(form, "set with: /pick <value>")

    (row,) = [line for line in lines if line.startswith("- a")]
    assert len(row) < 80
    assert row.endswith("...)")


def test_form_options_markdown_fieldless_tab_without_description() -> None:
    """An action tab with no description still gets its Run line."""
    form = form_payload(
        "Synthetic",
        [form_tab("Go", [], submit_command="do it")],
        submit_command="do it",
    )

    assert form_options_markdown(form, "no root here") == ["Run: /do it"]


def test_formless_provider_root_lists_ids_and_dispatch_line() -> None:
    """Bare /provider's "Manage with:" line names subcommands, not the
    picker's dispatch, so the derived Choose line must survive it."""
    result = run(
        CommandService().execute(_no_forms_ctx(), "/provider", api=FakeCommandApi())
    )

    assert result.success is True
    assert "Options (Providers):" in result.markdown
    assert "- openai" in result.markdown
    assert "Choose: /provider <provider>" in result.markdown


def test_formless_think_lists_levels_without_duplicate_dispatch() -> None:
    result = run(
        CommandService().execute(_status_ctx(), "/think", api=FakeCommandApi())
    )

    assert result.success is True
    assert "- xhigh" in result.markdown
    # "Set with: /think <...>" is argument-shaped, so no derived line.
    assert "Choose: /think" not in result.markdown


def _register_formstate_synthetic(
    service: CommandService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.register(
        "zzformstate",
        description="synthetic form+state command",
        category="Test",
        params=(),
    )

    async def _cmd_zzformstate(self, bound):  # noqa: ANN001, ANN202
        form = form_payload(
            "Synthetic",
            [form_tab("Pick", [radio_field("value", [form_option("a")])])],
            submit_command="zzformstate {value}",
        )
        return CommandOutput(
            "[Success]: synthetic",
            data=command_data(form=form, state={"model": "kept"}),
        )

    monkeypatch.setattr(
        _CommandExecutor, "_cmd_zzformstate", _cmd_zzformstate, raising=False
    )


def test_form_strip_keeps_state_hints(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stripping is surgical: data.form goes, data.state survives (the CLI
    applies state hints even where forms are off, and they are small)."""
    service = CommandService()
    _register_formstate_synthetic(service, monkeypatch)

    stripped = run(service.execute(_no_forms_ctx(), "/zzformstate", api=object()))
    assert stripped.success is True
    assert stripped.data == {"state": {"model": "kept"}}

    kept = run(service.execute(_cli_ctx(), "/zzformstate", api=object()))
    assert kept.success is True
    assert kept.data is not None and "form" in kept.data
    assert kept.data["state"] == {"model": "kept"}


# ── typed result levels (#132) ───────────────────────────────────────────────

_SENTINELS = ("[Error]:", "[Success]:", "[Info]:", "[Saved]:")
_NYMERIA_PKG = Path(__file__).resolve().parents[1] / "nymeria"
# Paths relative to the nymeria/ package root: the producer surface is no
# longer core-only (#144 folded api/routers/chat.py in). The core half is
# GLOB-derived so a new command_* module (the #133 aliases mixin was missed
# by the old hand list) joins both ratchets automatically.
_COMMAND_LAYER_MODULES = tuple(
    f"core/{p.name}" for p in sorted(_NYMERIA_PKG.glob("core/command_*.py"))
) + ("api/routers/chat.py",)
# The only functions allowed to spell a sentinel: the boundary's transition
# parser (soft landing for plugin/out-of-tree handlers) and the one site
# that legitimately PARSES a sentinel-shaped protocol (the /notepad
# tool-channel parse). The goal-supervisor spawn in chat.py was the third
# entry until the /goal subsystem was deleted.
_SENTINEL_ALLOWED = {
    ("core/command_service.py", "_render_result_markdown"),
    ("core/command_service.py", "_cmd_notepad_write"),
}

# The outcome-artifact ratchet (#144): render_outcome in command_forms.py is
# THE producer of **Error:** / **Done.** / **Warning:**. Substring match, not
# startswith: several retired sites were f-string fragments, and a mid-string
# leak is exactly the bug class #132 fixed six of. `**Note:**` (truncation
# annotation) is a different artifact and is deliberately not matched. The
# CLI's _pop_level_signal CONSUMES the artifacts and must never join this
# module list.
_ARTIFACTS = ("**Error:**", "**Done.**", "**Warning:**")
_ARTIFACT_ALLOWED = {
    ("core/command_forms.py", "render_outcome"),
}


def _flagged_literals(module_path, is_flagged) -> list[tuple[str, str, int]]:
    """(function, literal, line) for every non-docstring flagged string."""
    import ast

    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    hits: list[tuple[str, str, int]] = []

    def _docstring_node(node: Any) -> Any:
        if not isinstance(
            node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            return None
        body = node.body
        if body and isinstance(body[0], ast.Expr):
            value = body[0].value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                return value
        return None

    def _walk(node: Any, func: str, skip: set[int]) -> None:
        doc = _docstring_node(node)
        if doc is not None:
            skip = skip | {id(doc)}
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in skip
            and is_flagged(node.value)
        ):
            hits.append((func, node.value[:40], node.lineno))
        for child in ast.iter_child_nodes(node):
            _walk(child, func, skip)

    _walk(tree, "<module>", set())
    return hits


def _ratchet_violations(is_flagged, allowed: set[tuple[str, str]]) -> list[str]:
    violations: list[str] = []
    for name in _COMMAND_LAYER_MODULES:
        for func, literal, line in _flagged_literals(_NYMERIA_PKG / name, is_flagged):
            if (name, func) in allowed:
                continue
            violations.append(f"{name}:{line} in {func}: {literal!r}")
    return violations


def test_command_layer_carries_no_sentinel_literals() -> None:
    """The #132 ratchet: the prefix protocol is retired in the command
    layer. New sentinel literals mean a handler is bypassing the typed
    constructors; use command_error/command_success/command_info instead.
    (The tool layer's identical spelling is a DIFFERENT protocol and is
    deliberately out of scope here.)"""
    violations = _ratchet_violations(
        lambda value: any(value.startswith(s) for s in _SENTINELS),
        _SENTINEL_ALLOWED,
    )
    assert not violations, (
        "Sentinel literals outside the allowlist (author a typed level "
        "instead):\n" + "\n".join(violations)
    )


def test_command_layer_carries_no_handwritten_outcome_artifacts() -> None:
    """The #144 ratchet: render_outcome is THE producer of the markdown
    outcome artifacts. A new hand-spelled **Error:** / **Done.** /
    **Warning:** in the command layer or the chat_stream router means a
    site is bypassing it (level and artifact can then disagree); pass a
    level to render_outcome / _slash_sse_response instead."""
    violations = _ratchet_violations(
        lambda value: any(artifact in value for artifact in _ARTIFACTS),
        _ARTIFACT_ALLOWED,
    )
    assert not violations, (
        "Outcome-artifact literals outside render_outcome (author a level "
        "instead):\n" + "\n".join(violations)
    )


def _register_level_synthetic(
    service: CommandService, monkeypatch: pytest.MonkeyPatch, ret: Any
) -> None:
    service.register(
        "zzlevel", description="synthetic level command", category="Test", params=()
    )

    async def _cmd_zzlevel(self, bound):  # noqa: ANN001, ANN202
        return ret

    monkeypatch.setattr(
        _CommandExecutor, "_cmd_zzlevel", _cmd_zzlevel, raising=False
    )


def _run_level(monkeypatch: pytest.MonkeyPatch, ret: Any):
    service = CommandService()
    _register_level_synthetic(service, monkeypatch, ret)
    return run(service.execute(_cli_ctx(), "/zzlevel", api=object()))


def test_authored_error_fails_and_drops_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_level(
        monkeypatch, command_error("nope", data=command_data(state={"x": 1}))
    )
    assert result.success is False
    assert result.level == "error"
    assert result.markdown == "**Error:** nope"
    assert result.data is None  # failure drops data, the established rule


def test_authored_success_renders_the_done_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_level(monkeypatch, command_success("Model set."))
    assert result.success is True
    assert result.level == "success"
    assert result.markdown == "**Done.** Model set."


def test_authored_warning_keeps_data_and_renders_the_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # warning is success-with-a-caveat: data (forms, state hints) survives.
    result = _run_level(
        monkeypatch,
        command_warning("applied with caveats", data=command_data(state={"x": 1})),
    )
    assert result.success is True
    assert result.level == "warning"
    assert result.markdown == "**Warning:** applied with caveats"
    assert result.data == {"state": {"x": 1}}


def test_authored_info_gets_no_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_level(monkeypatch, command_info("Provider  anthropic"))
    assert result.success is True
    assert result.level == "info"
    assert result.markdown == "Provider  anthropic"


def test_plain_string_return_is_an_info_readout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The info level is no longer collapsed into success: a readout says
    # "info" on the wire, and the heading heuristic still promotes the
    # first plain line of a multi-line body.
    result = _run_level(monkeypatch, "Status\n\nProvider  anthropic")
    assert result.success is True
    assert result.level == "info"
    assert result.markdown.startswith("### Status")


def test_legacy_sentinel_still_wins_over_authored_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Transition rule for the in-flight sweep: a text still carrying an
    # old sentinel keeps exact legacy behavior regardless of level.
    result = _run_level(
        monkeypatch, CommandOutput("[Error]: legacy path", level="info")
    )
    assert result.success is False
    assert result.level == "error"
    assert result.markdown == "**Error:** legacy path"


def test_render_outcome_is_byte_exact_per_level() -> None:
    """The #144 producer: exact artifact bytes per level, info untouched.

    These four strings are the wire contract every surface reads; the
    dispatcher's equality tests above pin the same bytes through execute(),
    this pins the producer directly (chat.py's funnel uses it without the
    dispatcher's sentinel/heading extras)."""
    assert render_outcome("error", "nope") == "**Error:** nope"
    assert render_outcome("success", "Model set.") == "**Done.** Model set."
    assert render_outcome("warning", "partial") == "**Warning:** partial"
    body = "Status\n\nProvider  anthropic"
    # info is VERBATIM: no artifact, and none of the dispatcher's
    # heading-heuristic rewriting (that would change /mcp status bytes).
    assert render_outcome("info", body) == body


def test_execution_kind_refusal_data_survives_without_the_flag() -> None:
    """The strip is form-only: the failure-path execution_kind payload (the
    bots' structural chat_stream re-route signal) must survive a form-less
    caller untouched."""
    service = CommandService()

    result = run(service.execute(_no_forms_ctx(), "/skill demo", api=object()))

    assert result.success is False
    assert (result.data or {}).get("execution_kind") == "chat_stream"


# ── missing-required rescue into a generated picker (backlog #110) ───────────


def _register_pick_synthetic(
    service: CommandService,
    monkeypatch: pytest.MonkeyPatch,
    params: tuple[Any, ...],
) -> None:
    service.register(
        "zzpick", description="synthetic picker command", category="Test",
        params=params,
    )

    async def _cmd_zzpick(self, bound):  # noqa: ANN001, ANN202
        return f"[Success]: picked {bound.get('thing')}"

    monkeypatch.setattr(_CommandExecutor, "_cmd_zzpick", _cmd_zzpick, raising=False)


def _pick_params() -> tuple[Any, ...]:
    from nymeria.core.command_params import CommandParam

    return (CommandParam("thing", required=True, choices=("alpha", "beta")),)


def test_missing_required_rescues_to_generated_picker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = CommandService()
    _register_pick_synthetic(service, monkeypatch, _pick_params())

    result = run(service.execute(_cli_ctx(), "/zzpick", api=object()))

    assert result.success is True
    assert "Usage: `/zzpick" in result.markdown
    form = (result.data or {})["form"]
    assert form["submit"] == {"command": "zzpick {thing}"}
    options = form["tabs"][0]["fields"][0]["options"]
    assert [option["id"] for option in options] == ["alpha", "beta"]


def test_missing_required_stays_an_error_without_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = CommandService()
    _register_pick_synthetic(service, monkeypatch, _pick_params())

    result = run(service.execute(_no_forms_ctx(), "/zzpick", api=object()))

    assert result.success is False
    assert "Missing required argument" in result.markdown
    assert result.data is None


def test_missing_required_never_rescues_for_the_agent_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = CommandService()
    _register_pick_synthetic(service, monkeypatch, _pick_params())
    agent_ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="agent",
        surface="agent",
        is_admin=None,
        supports_forms=True,
    )

    result = run(service.execute(agent_ctx, "/zzpick", api=object()))

    assert result.success is False
    assert "Missing required argument" in result.markdown


def test_invalid_and_extra_arguments_never_rescue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only ABSENT arguments rescue: a wrong value or a stray extra keeps
    the strict error even for a form-capable caller."""
    service = CommandService()
    _register_pick_synthetic(service, monkeypatch, _pick_params())

    invalid = run(service.execute(_cli_ctx(), "/zzpick bogus", api=object()))
    assert invalid.success is False
    assert invalid.data is None

    extra = run(service.execute(_cli_ctx(), "/zzpick alpha stray", api=object()))
    assert extra.success is False
    assert "Unexpected argument" in extra.markdown


def test_ungeneratable_declaration_falls_through_to_the_usage_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nymeria.core.command_params import CommandParam

    service = CommandService()
    _register_pick_synthetic(
        service,
        monkeypatch,
        (CommandParam("thing", kind="rest", required=True),),
    )

    result = run(service.execute(_cli_ctx(), "/zzpick", api=object()))

    assert result.success is False
    assert "Missing required argument" in result.markdown


# ── LLM family declared-argument adoption (backlog #129 wave 1b) ─────────────


class _FallbackChainCommandApi(FakeCommandApi):
    """A settings fake with a populated fallback chain."""

    async def get_settings(self, user_id: str | None = None) -> dict[str, Any]:
        data = await super().get_settings(user_id=user_id)
        data["llm_fallback_models"] = "a-model,b-model"
        return data


def test_model_denies_a_model_the_provider_does_not_list() -> None:
    """The measured bug: a typo used to be written verbatim.

    Nothing rejected it, so the mistake only surfaced as a provider error on
    the next turn, in a thread whose configured model was now junk.
    """
    service = CommandService()
    api = _ModelCatalogCommandApi()

    result = run(service.execute(_cli_ctx(), "/model gpt-tset", api=api))

    assert result.success is False
    assert "Unknown model: gpt-tset" in result.markdown
    assert "Did you mean: gpt-test" in result.markdown
    assert "Use --force to set it anyway." in result.markdown
    assert not [
        call for call in api.calls if call[0] in ("update_settings", "update_thread_config")
    ]

    # An off-list name with no near-match still names the escape hatch.
    lonely = run(service.execute(_cli_ctx(), "/model zzzzzzzz", api=api))
    assert lonely.success is False
    assert "Did you mean" not in lonely.markdown
    assert "Use --force to set it anyway." in lonely.markdown


def test_model_force_writes_an_unlisted_model() -> None:
    service = CommandService()
    api = _ModelCatalogCommandApi()

    result = run(
        service.execute(_cli_ctx(), "/model my-local-build --force global", api=api)
    )

    assert result.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_model": "my-local-build"},
    ) in api.calls

    # The flag reads the same before the scope word or in place of it.
    threaded = run(
        service.execute(_cli_ctx(), "/model my-local-build --force thread", api=api)
    )
    assert threaded.success is True
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "llm_config": {"model": "my-local-build"}},
    ) in api.calls


def test_model_writes_unlisted_names_when_the_catalog_is_unavailable() -> None:
    """The guard degrades: an unlistable provider must not block a change.

    Same invocation, two backends: the one that can list models denies it,
    the one that cannot writes it.
    """
    service = CommandService()

    listless = FakeCommandApi()  # no list_available_models at all
    written = run(service.execute(_cli_ctx(), "/model my-local-build", api=listless))
    assert written.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_model": "my-local-build"},
    ) in listless.calls

    listing = _ModelCatalogCommandApi()
    denied = run(service.execute(_cli_ctx(), "/model my-local-build", api=listing))
    assert denied.success is False
    assert not [call for call in listing.calls if call[0] == "update_settings"]


def test_model_scope_word_alone_shows_that_scope() -> None:
    """``/model global`` used to set the model to the literal "global"."""
    service = CommandService()
    api = _ModelCatalogCommandApi()

    result = run(service.execute(_cli_ctx(), "/model global", api=api))

    assert result.success is True
    assert "global: gpt-test" in result.markdown
    assert not [call for call in api.calls if call[0] == "update_settings"]
    # With a thread active the picker defaults to thread scope; naming a
    # scope retargets it instead of being swallowed as a model name.
    assert (result.data or {})["form"]["submit"]["command"] == "model {model} global"


def test_think_rejects_off_ladder_values_and_a_bare_scope() -> None:
    api = FakeCommandApi()

    off_ladder = _run_think(api, "/think sideways")
    assert off_ladder.success is False
    assert "`sideways` is not a valid mode" in off_ladder.markdown
    assert "Valid: off, on, low, medium, high, xhigh, max" in off_ladder.markdown

    bare_scope = _run_think(api, "/think global")
    assert bare_scope.success is False
    assert "Name a level to write that scope." in bare_scope.markdown

    extra = _run_think(api, "/think high now")
    assert extra.success is False
    assert "Unexpected argument `now`" in extra.markdown

    assert not [call for call in api.calls if call[0].startswith("update_")]


def test_llm_zero_argument_commands_reject_extras() -> None:
    service = CommandService()
    api = _ModelCatalogCommandApi()

    for command in (
        "/models",
        "/provider list",
        "/fallback",
        "/fallback list",
        "/fallback clear",
        "/fallback status",
    ):
        ok = run(service.execute(_cli_ctx(), command, api=api))
        assert ok.success is True, command

        rejected = run(service.execute(_cli_ctx(), f"{command} bogus", api=api))
        assert rejected.success is False, command
        # /provider takes secrets (`provider set`), so the whole family
        # never quotes a stray word back; the others name it.
        expected = (
            "do not fit this command"
            if command.startswith("/provider")
            else "Unexpected argument `bogus`"
        )
        assert expected in rejected.markdown, command

    # reasoning-passback needs live LLM state, so only its binding is checked.
    passback = run(
        service.execute(_cli_ctx(), "/provider reasoning-passback bogus", api=api)
    )
    assert passback.success is False
    assert "do not fit this command" in passback.markdown


def test_fallback_add_positions_the_model_and_validates_the_option() -> None:
    service = CommandService()

    equals_form = _FallbackChainCommandApi()
    inserted = run(
        service.execute(
            _cli_ctx(), "/fallback add c-model --position=2", api=equals_form
        )
    )
    assert inserted.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_fallback_models": "a-model,c-model,b-model"},
    ) in equals_form.calls

    spaced_form = _FallbackChainCommandApi()
    appended = run(
        service.execute(_cli_ctx(), "/fallback add c-model --position 3", api=spaced_form)
    )
    assert appended.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_fallback_models": "a-model,b-model,c-model"},
    ) in spaced_form.calls

    api = _FallbackChainCommandApi()
    not_an_int = run(
        service.execute(_cli_ctx(), "/fallback add c-model --position x", api=api)
    )
    assert not_an_int.success is False
    assert "--position must be an integer, got `x`" in not_an_int.markdown

    # Semantic validation the dispatcher cannot do stays in the handler.
    too_low = run(
        service.execute(_cli_ctx(), "/fallback add c-model --position 0", api=api)
    )
    assert too_low.success is False
    assert "Position must be 1 or greater." in too_low.markdown

    typo = run(
        service.execute(_cli_ctx(), "/fallback add c-model --postion 2", api=api)
    )
    assert typo.success is False
    assert "Unknown option `--postion`" in typo.markdown

    missing = run(service.execute(_cli_ctx(), "/fallback add", api=api))
    assert missing.success is False
    assert "Missing required argument: model-id" in missing.markdown

    assert not [call for call in api.calls if call[0] == "update_settings"]


def test_fallback_remove_and_set_rewrite_the_chain() -> None:
    service = CommandService()

    aliased = _FallbackChainCommandApi()
    removed = run(service.execute(_cli_ctx(), "/fallback rm a-model", api=aliased))
    assert removed.success is True
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_fallback_models": "b-model"},
    ) in aliased.calls

    api = _FallbackChainCommandApi()
    absent = run(service.execute(_cli_ctx(), "/fallback remove z-model", api=api))
    assert absent.success is False
    assert "Fallback model is not configured: z-model" in absent.markdown

    # set takes the whole tail, deduping while keeping first-seen order.
    replaced = _FallbackChainCommandApi()
    chain = run(
        service.execute(_cli_ctx(), "/fallback set x-model y-model x-model", api=replaced)
    )
    assert chain.success is True
    assert "Fallback chain set: x-model -> y-model" in chain.markdown
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_fallback_models": "x-model,y-model"},
    ) in replaced.calls

    empty = run(service.execute(_cli_ctx(), "/fallback set", api=api))
    assert empty.success is False
    assert "Missing required argument: model-id" in empty.markdown


def test_provider_set_takes_repeated_pairs_and_never_echoes_a_bare_secret() -> None:
    api = FakeCommandApi()

    applied = _run_command(
        api, "/provider set anthropic api_key=sk-a direct_api_key=sk-b"
    )
    assert applied.success is True
    assert (
        "update_settings",
        (),
        {
            "user_id": "alice",
            "anthropic_api_key": "sk-a",
            "anthropic_direct_api_key": "sk-b",
        },
    ) in api.calls

    # A pasted bare secret is a usage error whose copy must not repeat it.
    leaked = _run_command(api, "/provider set anthropic sk-super-secret")
    assert leaked.success is False
    assert "sk-super-secret" not in leaked.markdown
    assert "not echoed in case it is a secret" in leaked.markdown

    missing = _run_command(api, "/provider set anthropic")
    assert missing.success is False
    assert "Missing required argument: key=value" in missing.markdown
    assert len([call for call in api.calls if call[0] == "update_settings"]) == 1


def test_provider_test_rejects_a_second_provider_token() -> None:
    api = FakeCommandApi()

    result = _run_command(api, "/provider test openai groq")

    assert result.success is False
    assert "do not fit this command" in result.markdown
    assert "groq" not in result.markdown
    assert "Usage: `/provider test [provider]`" in result.markdown
    assert not [call for call in api.calls if call[0] == "test_llm_provider_config"]


# ── Context-domain commands (/usage, /artifacts) migrated from the CLI ────────


class _UsageStatsCommandApi(FakeCommandApi):
    async def get_context_stats(self, thread_id: str) -> dict[str, Any]:
        self.calls.append(("get_context_stats", (thread_id,), {}))
        return {
            "model": "gpt-thread",
            "input_tokens": 80,
            "output_tokens": 40,
            "total_tokens": 120_000,
            "context_limit": 400_000,
            "usage_percentage": 30,
            "compact_trigger_tokens": 200_000,
            "cumulative_tokens": 240_000,
            "compaction_count": 2,
        }


def test_usage_command_renders_compact_marker_from_context_stats() -> None:
    """Migrated /usage sources the 'until compact' trigger from context stats."""
    service = CommandService()
    api = _UsageStatsCommandApi()

    result = run(service.execute(_cli_ctx(), "/usage", api=api))

    assert result.success is True
    assert "Until compact" in result.markdown
    assert "of 200.0k" in result.markdown
    assert ("get_context_stats", ("thread-1",), {}) in api.calls


def test_usage_aliases_tokens_and_cost_resolve_to_usage() -> None:
    service = CommandService()

    for alias in ("/tokens", "/cost"):
        result = run(service.execute(_cli_ctx(), alias, api=_UsageStatsCommandApi()))
        assert result.success is True
        assert "Token Usage" in result.markdown


def test_usage_rejects_stray_argument() -> None:
    service = CommandService()

    result = run(service.execute(_cli_ctx(), "/usage bogus", api=_UsageStatsCommandApi()))

    assert result.success is False
    # Declared zero-arg: the binder rejects the stray word and the family-root
    # guidance layer still names the one subcommand.
    assert "Unexpected argument `bogus`" in result.markdown
    assert "Valid subcommands: session." in result.markdown
    assert "Usage: `/usage`" in result.markdown


def test_format_thread_usage_compact_cap_honors_trigger_tokens() -> None:
    from nymeria.core.command_executor_context import _format_thread_usage

    stats = {
        "model": "gpt-thread",
        "input_tokens": 80,
        "output_tokens": 40,
        "total_tokens": 120_000,
        "context_limit": 400_000,
        "usage_percentage": 30,
    }

    tokens_view = _format_thread_usage(stats, compact_trigger=200_000)
    unscaled_view = _format_thread_usage(stats, compact_trigger=400_000)

    assert "Until compact" in tokens_view
    assert "of 200.0k" in tokens_view
    assert "Until compact" not in unscaled_view


def test_usage_session_shows_cumulative_and_rejects_extra_args() -> None:
    service = CommandService()
    api = _UsageStatsCommandApi()

    ok = run(service.execute(_cli_ctx(), "/usage session", api=api))
    assert ok.success is True
    assert "Session Usage" in ok.markdown
    assert "240.0k" in ok.markdown

    extra = run(service.execute(_cli_ctx(), "/usage session extra", api=_UsageStatsCommandApi()))
    assert extra.success is False
    assert "Usage: `/usage session`" in extra.markdown


def test_artifacts_recent_lists_from_thread_history() -> None:
    service = CommandService()
    api = FakeCommandApi()

    result = run(service.execute(_cli_ctx(), "/artifacts recent", api=api))

    assert result.success is True
    assert "Recent Artifacts" in result.markdown
    assert "report.txt" in result.markdown
    assert "/workspace/data.csv" in result.markdown
    history_calls = [call for call in api.calls if call[0] == "get_history"]
    assert history_calls and history_calls[0][2]["include_internal"] is True


def test_artifacts_bare_root_forwards_to_recent_listing() -> None:
    service = CommandService()
    api = FakeCommandApi()

    result = run(service.execute(_cli_ctx(), "/artifacts", api=api))

    assert result.success is True
    assert "Recent Artifacts" in result.markdown


def test_artifacts_recent_reports_empty_history() -> None:
    class _EmptyHistoryApi(FakeCommandApi):
        async def get_history(
            self,
            thread_id: str,
            user_id: str | None = None,
            *,
            include_internal: bool = False,
        ) -> dict[str, Any]:
            return {"thread_id": thread_id, "messages": []}

    service = CommandService()

    result = run(service.execute(_cli_ctx(), "/artifacts recent", api=_EmptyHistoryApi()))

    assert result.success is True
    assert "No recent workspace artifacts" in result.markdown


# ── /thread tree migrated from the CLI ───────────────────────────────────────


def test_thread_list_renders_threads_and_reports_empty() -> None:
    service = CommandService()
    api = FakeCommandApi()

    result = run(service.execute(_cli_ctx(), "/thread list", api=api))
    assert result.success is True
    assert "Current" in result.markdown
    assert "Next" in result.markdown

    empty = FakeCommandApi()
    empty.threads = []
    none_result = run(service.execute(_cli_ctx(), "/thread list", api=empty))
    assert none_result.success is True
    assert "No threads found" in none_result.markdown


def test_team_list_and_show_render_teams() -> None:
    service = CommandService()
    api = FakeCommandApi()
    api.thread_teams = [
        {
            "id": "team-ops-1",
            "name": "Ops",
            "description": "Ops crew",
            "thread_ids": ["thread-1", "thread-2"],
        },
        {"id": "team-qa-2", "name": "QA", "description": None, "thread_ids": []},
    ]

    listed = run(service.execute(_cli_ctx(), "/team list", api=api))
    assert listed.success is True
    assert "Ops (team-ops-1): 2 member(s). Ops crew" in listed.markdown
    assert "QA (team-qa-2): 0 member(s)." in listed.markdown

    # Bare /team lists; /team <ref> is show shorthand (id or name, any case).
    bare = run(service.execute(_cli_ctx(), "/team", api=api))
    assert "Teams (2):" in bare.markdown

    shown = run(service.execute(_cli_ctx(), "/team show ops", api=api))
    assert shown.success is True
    assert "Team: Ops" in shown.markdown
    assert "thread-1 Current" in shown.markdown
    assert "thread-2 Next" in shown.markdown

    shorthand = run(service.execute(_cli_ctx(), "/team team-qa-2", api=api))
    assert "Team: QA" in shorthand.markdown
    assert "- (none)" in shorthand.markdown

    missing = run(service.execute(_cli_ctx(), "/team show nope", api=api))
    assert "No team matching 'nope'" in missing.markdown

    empty = FakeCommandApi()
    none_result = run(service.execute(_cli_ctx(), "/team list", api=empty))
    assert "No callable-thread teams yet" in none_result.markdown


def test_thread_switch_resolves_ref_and_returns_switch_state_hint() -> None:
    service = CommandService()
    api = FakeCommandApi()

    # Resolve by title substring (mirrors the CLI resolver).
    result = run(service.execute(_cli_ctx(), "/thread switch next", api=api))
    assert result.success is True
    assert result.data == {
        "state": {"switch_thread": {"thread_id": "thread-2", "thread_label": "Next"}}
    }

    # The `s` alias resolves to the same handler.
    aliased = run(service.execute(_cli_ctx(), "/thread s thread-2", api=api))
    assert aliased.data == {
        "state": {"switch_thread": {"thread_id": "thread-2", "thread_label": "Next"}}
    }


@pytest.mark.parametrize("surface", ["telegram", "discord", "slack", "whatsapp", "teams"])
@pytest.mark.parametrize("typed", ["/thread switch next", "/resume next", "/thread_switch next"])
def test_thread_switch_does_not_claim_a_switch_a_chat_app_cannot_make(
    surface: str, typed: str
) -> None:
    """The switch is a hint the CLIENT applies. A chat app conversation is
    bound to its thread, so "Switched to ..." there described nothing."""
    result = run(CommandService().execute(_ctx(surface), typed, api=FakeCommandApi()))

    assert result.success is False
    assert "stays on the thread it is bound to" in result.markdown
    assert "Switched" not in result.markdown
    assert not (result.data or {}).get("state")


def test_thread_switch_missing_and_ambiguous_refs() -> None:
    service = CommandService()
    api = FakeCommandApi()
    api.threads = [
        {"thread_id": "alpha-1", "title": "Quarterly Planning"},
        {"thread_id": "alpha-2", "title": "Quarterly Review"},
    ]

    missing = run(service.execute(_cli_ctx(), "/thread switch nope", api=api))
    assert missing.success is False
    assert "No thread matching" in missing.markdown

    ambiguous = run(service.execute(_cli_ctx(), "/thread switch alpha", api=api))
    assert ambiguous.success is True
    assert "Ambiguous" in ambiguous.markdown
    assert ambiguous.data is None


def test_thread_new_creates_and_returns_switch_state_hint() -> None:
    service = CommandService()
    api = FakeCommandApi()

    result = run(service.execute(_cli_ctx(), "/thread new Draft title", api=api))
    assert result.success is True
    assert result.data == {
        "state": {
            "switch_thread": {"thread_id": "thread-new", "thread_label": "Draft title"}
        }
    }
    assert ("create_thread", ("alice",), {"thread_id": None, "title": "Draft title"}) in api.calls



def test_new_creates_a_thread_and_switches_to_it_like_thread_create() -> None:
    """`/new` is a whole-path alias of `thread create`: same thread, same
    switch hint. `/clear` resets a thread's context; `/new` starts another."""
    service = CommandService()
    api = FakeCommandApi()

    result = run(service.execute(_cli_ctx(), "/new Draft title", api=api))
    assert result.success is True
    assert result.data == {
        "state": {
            "switch_thread": {"thread_id": "thread-new", "thread_label": "Draft title"}
        }
    }
    assert ("create_thread", ("alice",), {"thread_id": None, "title": "Draft title"}) in api.calls
    assert service.find_command("new").id == "thread.create"

def test_thread_rename_updates_metadata_and_returns_label_hint() -> None:
    service = CommandService()
    api = FakeCommandApi()

    result = run(service.execute(_cli_ctx(), "/thread rename Renamed", api=api))
    assert result.success is True
    assert result.data == {"state": {"thread_label": "Renamed"}}
    assert (
        "update_thread_metadata",
        ("thread-1",),
        {"user_id": "alice", "title": "Renamed", "pinned": None},
    ) in api.calls


def test_thread_pin_toggles_and_hints_only_for_active_thread() -> None:
    service = CommandService()
    api = FakeCommandApi()

    # Pinning a non-active thread carries no header-refresh hint.
    other = run(service.execute(_cli_ctx(), "/thread pin thread-2 off", api=api))
    assert other.success is True
    assert other.data is None
    assert (
        "update_thread_metadata",
        ("thread-2",),
        {"user_id": "alice", "title": None, "pinned": False},
    ) in api.calls

    # Toggling the active thread refreshes the header via a metadata hint.
    active = run(service.execute(_cli_ctx(), "/thread pin toggle", api=api))
    assert active.success is True
    assert active.data == {"state": {"thread_metadata_updated": True}}


def test_thread_delete_guards_active_thread_and_accepts_yes_flag() -> None:
    service = CommandService()
    api = FakeCommandApi()

    # A form-capable client is asked first (tests/test_command_bare_contract.py
    # owns that step); `--yes` is the confirmed send, and the handler's own
    # guard still refuses the thread the caller is sitting in.
    asked = run(service.execute(_cli_ctx(), "/thread delete thread-1", api=api))
    assert asked.data["form"]["submit"]["command"] == "thread delete thread-1 --yes"
    assert not any(name == "delete_thread" for name, *_ in api.calls)

    active = run(service.execute(_cli_ctx(), "/thread delete thread-1 --yes", api=api))
    assert active.success is False
    assert "active thread" in active.markdown
    assert not any(name == "delete_thread" for name, *_ in api.calls)

    deleted = run(service.execute(_cli_ctx(), "/thread delete thread-2 --yes", api=api))
    assert deleted.success is True
    assert ("delete_thread", ("thread-2",), {"user_id": "alice"}) in api.calls


def test_thread_compact_reports_result_and_context_hint() -> None:
    service = CommandService()
    api = FakeCommandApi()

    result = run(service.execute(_cli_ctx(), "/thread compact", api=api))
    assert result.success is True
    assert "Removed 3 messages (8 -> 5)" in result.markdown
    assert result.data == {"state": {"thread_context_updated": True}}
    assert ("compact_thread", ("thread-1",), {"user_id": "alice"}) in api.calls


def test_compaction_failure_is_reported_as_a_failure_not_a_readout() -> None:
    """A compaction that FAILED must not render as a successful readout.

    The backend returns success=False for four different reasons, and only one
    of them ("No messages to compact") is a decline with nothing to do. The
    other three are failures: the summary could not be generated, no suitable
    checkpoint was found, or the rebuilt tail failed verification. All four
    rendered as level=info with success=True, so a caller that asked to compact
    a thread and got nothing was told it worked.

    Measured live on a busy thread: "Skipped: Failed to generate summary" came
    back as success=true, alongside a thread_context_updated hint, while the
    sibling /thread branch refused the same precondition cleanly.
    """

    class _FailingCompactApi(FakeCommandApi):
        async def compact_thread(self, thread_id: str, user_id: str | None = None) -> dict:
            return {"success": False, "reason": "Failed to generate summary"}

    result = run(
        CommandService().execute(
            _cli_ctx(), "/thread compact", api=_FailingCompactApi()
        )
    )

    assert result.success is False, result.markdown
    assert "Failed to generate summary" in result.markdown


def test_compaction_decline_stays_an_informational_readout() -> None:
    """The other half: an empty thread genuinely has nothing to compact.

    That is not a failure and must not be dressed as one, which is the reason
    the renderer treats a refusal as a readout in the first place.
    """

    class _NothingToCompactApi(FakeCommandApi):
        async def compact_thread(self, thread_id: str, user_id: str | None = None) -> dict:
            return {
                "success": False,
                "declined": True,
                "reason": "No messages to compact",
            }

    result = run(
        CommandService().execute(
            _cli_ctx(), "/thread compact", api=_NothingToCompactApi()
        )
    )

    assert result.success is True, result.markdown
    assert "No messages to compact" in result.markdown


def test_thread_branch_and_top_level_branch_share_handler() -> None:
    service = CommandService()
    api = FakeCommandApi()

    branched = run(service.execute(_cli_ctx(), "/thread branch --from 3 Side quest", api=api))
    assert branched.success is True
    assert "from message #3" in branched.markdown
    assert branched.data == {
        "state": {"switch_thread": {"thread_id": "branch-1", "thread_label": "Side quest"}}
    }
    assert (
        "branch_thread",
        ("thread-1",),
        {"user_id": "alice", "title": "Side quest", "from_message_index": 3},
    ) in api.calls

    top = run(service.execute(_cli_ctx(), "/branch Topic", api=FakeCommandApi()))
    assert top.success is True
    assert top.data == {
        "state": {"switch_thread": {"thread_id": "branch-1", "thread_label": "Topic"}}
    }


def test_thread_info_and_config_render_from_client() -> None:
    service = CommandService()
    api = FakeCommandApi()

    info = run(service.execute(_cli_ctx(), "/thread info", api=api))
    assert info.success is True
    assert "Thread ID" in info.markdown
    assert "thread-1" in info.markdown

    config = run(service.execute(_cli_ctx(), "/thread config", api=api))
    assert config.success is True
    assert "Thread Config" in config.markdown


# ── /thread family declared-argument adoption (backlog #129 wave 1) ──────────


def test_thread_root_renders_overview_but_rejects_stray_arguments() -> None:
    """The headline fix: bare ``/thread`` used to swallow anything after it.

    ``/thread bogus`` rendered the overview panel as if the word were not
    there, which is how a mistyped subcommand became a silent no-op.
    """
    service = CommandService()
    api = FakeCommandApi()

    overview = run(service.execute(_cli_ctx(), "/thread", api=api))
    assert overview.success is True
    assert "Thread Info" in overview.markdown

    stray = run(service.execute(_cli_ctx(), "/thread bogus", api=api))
    assert stray.success is False
    assert "Unexpected argument `bogus`" in stray.markdown
    assert "Usage: `/thread`" in stray.markdown
    assert not any(name == "get_context_stats" for name, *_ in api.calls[1:])

    # `/thread help` is intercepted before binding, so the card still renders.
    card = run(service.execute(_cli_ctx(), "/thread help", api=api))
    assert card.success is True
    assert "## /thread" in card.markdown


def test_thread_zero_argument_subcommands_reject_extras() -> None:
    service = CommandService()
    api = FakeCommandApi()

    for command in ("/thread list", "/thread info", "/thread config", "/team list"):
        ok = run(service.execute(_cli_ctx(), command, api=api))
        assert ok.success is True, command

        rejected = run(service.execute(_cli_ctx(), f"{command} bogus", api=api))
        assert rejected.success is False, command
        assert "Unexpected argument `bogus`" in rejected.markdown, command


def test_thread_switch_bare_rescues_form_clients_and_errors_everyone_else() -> None:
    """Bare /thread switch: a form-capable caller gets the generated thread
    picker (#110, via the threads choices_ref); a form-less caller keeps the
    strict usage error; /thread rename (free-text title) stays an error for
    everyone because typing the title IS the form."""
    service = CommandService()
    api = FakeCommandApi()

    switch = run(service.execute(_cli_ctx(), "/thread switch", api=api))
    assert switch.success is True
    form = (switch.data or {})["form"]
    assert form["submit"] == {"command": "thread switch {id_or_title}"}
    options = form["tabs"][0]["fields"][0]["options"]
    # /thread list ordering: most recently updated first (thread-2 is newer
    # in the fake's seed), with the calling thread marked current.
    assert [option["id"] for option in options] == ["thread-2", "thread-1"]
    assert [option["id"] for option in options if option["current"]] == ["thread-1"]

    plain = run(service.execute(_no_forms_ctx(), "/thread switch", api=api))
    assert plain.success is False
    assert "Missing required argument: id-or-title" in plain.markdown
    assert "Usage: `/thread switch <id-or-title>`" in plain.markdown

    rename = run(service.execute(_cli_ctx(), "/thread rename", api=api))
    assert rename.success is False
    assert "Missing required argument: title" in rename.markdown
    assert not any(name == "update_thread_metadata" for name, *_ in api.calls)


def test_thread_branch_accepts_equals_form_and_the_short_from_alias() -> None:
    """``--from=N`` and the once undocumented ``-f`` are both declared now."""
    service = CommandService()

    equals_form = FakeCommandApi()
    result = run(
        service.execute(_cli_ctx(), "/thread branch --from=3 Side quest", api=equals_form)
    )
    assert result.success is True
    assert (
        "branch_thread",
        ("thread-1",),
        {"user_id": "alice", "title": "Side quest", "from_message_index": 3},
    ) in equals_form.calls

    short_alias = FakeCommandApi()
    aliased = run(service.execute(_cli_ctx(), "/branch -f 2 Topic", api=short_alias))
    assert aliased.success is True
    assert (
        "branch_thread",
        ("thread-1",),
        {"user_id": "alice", "title": "Topic", "from_message_index": 2},
    ) in short_alias.calls


def test_thread_branch_rejects_bad_from_values_and_unknown_options() -> None:
    service = CommandService()
    api = FakeCommandApi()

    not_an_int = run(service.execute(_cli_ctx(), "/thread branch --from x Side", api=api))
    assert not_an_int.success is False
    assert "--from must be an integer, got `x`" in not_an_int.markdown

    # Semantic validation the dispatcher cannot do stays in the handler.
    too_low = run(service.execute(_cli_ctx(), "/thread branch --from 0 Side", api=api))
    assert too_low.success is False
    assert "--from must be 1 or greater" in too_low.markdown

    # Before adoption an unknown option fell through into the title, so
    # `/branch --form 3 x` silently created a branch titled "--form 3 x".
    typo = run(service.execute(_cli_ctx(), "/branch --form 3 Side quest", api=api))
    assert typo.success is False
    assert "Unknown option `--form`" in typo.markdown
    assert not any(name == "branch_thread" for name, *_ in api.calls)

    # The title is a repeatable positional, not a rest tail: --from parses on
    # EITHER side of the title (the retired hand parser's contract; a rest
    # tail silently swallowed a trailing "--from 3" into the title), and a
    # typo'd option errors anywhere, never joining the title.
    trailing = run(service.execute(_cli_ctx(), "/branch Side quest --from 2", api=api))
    assert trailing.success is True
    assert (
        "branch_thread",
        ("thread-1",),
        {"user_id": "alice", "title": "Side quest", "from_message_index": 2},
    ) in api.calls

    typo_after = run(service.execute(_cli_ctx(), "/branch Side --form 2", api=api))
    assert typo_after.success is False
    assert "Unknown option `--form`" in typo_after.markdown


def test_thread_delete_and_compact_accept_the_short_yes_alias() -> None:
    service = CommandService()
    api = FakeCommandApi()

    deleted = run(service.execute(_cli_ctx(), "/thread delete thread-2 -y", api=api))
    assert deleted.success is True
    assert ("delete_thread", ("thread-2",), {"user_id": "alice"}) in api.calls

    compacted = run(service.execute(_cli_ctx(), "/thread compact -y", api=api))
    assert compacted.success is True
    assert ("compact_thread", ("thread-1",), {"user_id": "alice"}) in api.calls

    # The confirm flag takes no value, and stray words no longer pass silently.
    valued = run(service.execute(_cli_ctx(), "/thread compact --yes=1", api=api))
    assert valued.success is False
    assert "--yes does not take a value" in valued.markdown

    extra = run(service.execute(_cli_ctx(), "/thread delete thread-2 now", api=api))
    assert extra.success is False
    assert "Unexpected argument `now`" in extra.markdown


def test_thread_pin_keeps_its_state_synonyms_and_rejects_extras() -> None:
    """``on|off|toggle`` is advertised; yes/no/true/false have always worked."""
    service = CommandService()
    api = FakeCommandApi()

    synonym = run(service.execute(_cli_ctx(), "/thread pin thread-2 no", api=api))
    assert synonym.success is True
    assert (
        "update_thread_metadata",
        ("thread-2",),
        {"user_id": "alice", "title": None, "pinned": False},
    ) in api.calls

    # A bare state word still means "the active thread".
    bare_state = run(service.execute(_cli_ctx(), "/thread pin on", api=api))
    assert bare_state.success is True
    assert (
        "update_thread_metadata",
        ("thread-1",),
        {"user_id": "alice", "title": None, "pinned": True},
    ) in api.calls

    extra = run(service.execute(_cli_ctx(), "/thread pin thread-2 off now", api=api))
    assert extra.success is False
    assert "Unexpected argument `now`" in extra.markdown

    # Without an id and without an active thread there is nothing to pin.
    orphan = run(service.execute(_cli_ctx(thread_id=None), "/thread pin", api=api))
    assert orphan.success is False
    assert "No active thread" in orphan.markdown


def test_thread_resolver_matches_ids_titles_substrings_and_ambiguity() -> None:
    from nymeria.core.command_executor_threads import resolve_thread_reference

    thread_list = [
        {"thread_id": "alpha-111", "title": "Quarterly Planning"},
        {"thread_id": "alpha-222", "title": "Quarterly Review"},
        {"thread_id": "bravo-333", "title": "Supplier Followup"},
    ]

    assert resolve_thread_reference(thread_list, "bravo-333").thread == thread_list[2]
    assert resolve_thread_reference(thread_list, "bravo").thread == thread_list[2]
    assert (
        resolve_thread_reference(thread_list, "Quarterly Planning").thread == thread_list[0]
    )
    assert resolve_thread_reference(thread_list, "supplier").thread == thread_list[2]
    assert resolve_thread_reference(thread_list, "alpha").status == "ambiguous"
    assert resolve_thread_reference(thread_list, "missing").status == "missing"


def test_thread_list_formats_backend_teams_before_ungrouped_threads() -> None:
    from nymeria.core.command_executor_threads import _format_thread_list

    thread_list = [
        {
            "thread_id": "recent",
            "title": "Recent unpinned",
            "pinned": False,
            "updated_at": "2026-05-10T12:00:00Z",
            "platform": "desktop",
        },
        {
            "thread_id": "pinned",
            "title": "Pinned ungrouped",
            "pinned": True,
            "updated_at": "2026-05-10T10:00:00Z",
            "platform": "desktop",
        },
        {
            "thread_id": "team-a",
            "title": "Team A",
            "pinned": False,
            "updated_at": "2026-05-10T09:00:00Z",
            "platform": "callable",
        },
    ]
    lines = _format_thread_list(
        thread_list,
        active_thread_id="recent",
        teams=[{"id": "ops", "name": "Ops", "thread_ids": ["team-a"]}],
    )

    team_index = lines.index("  Team: Ops")
    pinned_index = lines.index("  Pinned")
    recent_index = lines.index("  Recent")
    assert team_index < pinned_index < recent_index
    assert any("team-a" in line and "Team A" in line for line in lines)
    assert any("pinned" in line and "Pinned ungrouped" in line for line in lines)


def test_thread_list_columns_stay_aligned_when_ids_are_long() -> None:
    """A whole thread ID must not shove the columns after it out of the table.

    IDs stopped being truncated so the reader can copy one and switch to it,
    but a UUID is 36 characters against a header that reserved 8, so every
    column after the ID slid right by the overflow and the header stopped
    describing its own rows. The ID column fits the widest ID on show.
    """
    from nymeria.core.command_executor_threads import _format_thread_list

    long_id = "a4c1f0e2-7b6d-4f39-9c58-2ee1d0b7a3c4"
    thread_list = [
        {
            "thread_id": long_id,
            "title": "Long identifier",
            "pinned": False,
            "updated_at": "2026-05-10T12:00:00Z",
            "platform": "desktop",
        },
        {
            "thread_id": "short",
            "title": "Short identifier",
            "pinned": True,
            "updated_at": "2026-05-10T11:00:00Z",
            "platform": "cli",
        },
    ]

    lines = _format_thread_list(thread_list, active_thread_id=long_id, teams=[])

    assert any(long_id in line for line in lines), "the whole ID must still show"
    header = next(line for line in lines if line.endswith("Platform"))
    pin_col = header.index("Pin")
    title_col = header.index("Title")
    platform_col = header.index("Platform")

    rows = {
        title: next(line for line in lines if title in line)
        for title in ("Long identifier", "Short identifier")
    }
    for title, platform, pinned in (
        ("Long identifier", "desktop", False),
        ("Short identifier", "cli", True),
    ):
        row = rows[title]
        assert row[pin_col] == ("*" if pinned else " ")
        assert row[title_col:].startswith(title)
        assert row[platform_col:].startswith(platform)


def test_read_only_thread_doors_do_not_claim_an_unowned_thread() -> None:
    """Reading a thread must not create it. Measured live: /context on a thread
    id that did not exist added a permanent empty "New Chat" to the caller's
    thread list, because the access check itself is a write.

    The REST layer already solved this and names the symptom: its
    _require_thread_access takes claim=False so that "merely opening a new
    thread tab ... [does not register] a permanent empty ghost thread". Ten
    read-only REST routes pass it, including the GET twins of all three doors
    below. The command layer's twin had no such parameter.
    """
    repo = _FakeAccountsRepo()
    agent = SimpleNamespace(
        accounts_repo=repo,
        thread_config_manager=SimpleNamespace(get_config=lambda tid: None),
        get_context_stats=lambda tid: {"total_tokens": 0},
        _thread_locks=None,
    )
    client = CommandBackendClient(
        agent, user=_CommandBackendUser(id="alice", role="user")
    )

    run(client.get_context_stats("ghost-thread-a"))
    run(client.get_thread_config("ghost-thread-b"))

    assert repo.claims == [], f"a read claimed ownership: {repo.claims}"


def test_the_in_process_thread_config_door_derives_like_the_rest_door() -> None:
    """The in-process GET thread-config door builds the payload from the same
    inputs as the REST route, the agent and the caller: a renamed team shows
    its CURRENT name for that caller, not the stale stored one (and the
    derived fallback_reclaim block reads the agent's settings, covered end to
    end in test_fallback_hold_release.py)."""
    from nymeria.core.thread_config import ThreadConfig

    repo = _FakeAccountsRepo()
    repo.owners["t-1"] = "alice"
    lookups: list[tuple[str, str]] = []

    def resolve_team_name(user_id: str, team_id: str) -> str:
        lookups.append((user_id, team_id))
        return "Ops (renamed)"

    agent = SimpleNamespace(
        accounts_repo=repo,
        thread_config_manager=SimpleNamespace(
            get_config=lambda tid: ThreadConfig(
                thread_id=tid,
                callable_team_id="team-1",
                callable_team_name="Ops (stale)",
            )
        ),
        team_manager=SimpleNamespace(resolve_team_name=resolve_team_name),
    )
    client = CommandBackendClient(
        agent, user=_CommandBackendUser(id="alice", role="user")
    )

    payload = run(client.get_thread_config("t-1"))

    assert payload["callable_team_name"] == "Ops (renamed)"
    assert lookups == [("alice", "team-1")]


def test_write_thread_doors_still_claim_on_first_touch() -> None:
    """The other half: TOFU claiming is the ownership mechanism for writes.

    Dropping it everywhere would leave threads ownerless until some later
    write, which is the bug the REST helper's docstring warns about in the
    opposite direction (the first other user to touch it would claim-jack).
    """
    repo = _FakeAccountsRepo()
    agent = SimpleNamespace(
        accounts_repo=repo,
        _thread_locks=_FakeThreadLocks(),
        abort_with_cascade=lambda *a, **k: None,
    )
    client = CommandBackendClient(
        agent, user=_CommandBackendUser(id="alice", role="user")
    )

    try:
        run(client.stop_thread("written-thread"))
    except Exception:
        pass  # the stop path may fault on this stub; the claim is the assertion

    assert ("written-thread", "alice") in repo.claims


def test_context_refuses_a_thread_that_does_not_exist() -> None:
    """/context must not invent a breakdown for a thread it cannot find.

    Its five sub-calls run under gather(return_exceptions=True) and every
    result goes through _dict_result, which turns ANY exception into {}. That
    resilience is deliberate, but it swallowed the 404 meaning "no such
    thread" along with everything else, so a typo'd or foreign id rendered a
    confident, entirely fictional report: real-looking model, tool counts,
    "Thread Overrides: none", and the bogus id echoed back as fact. Measured
    live against production, where a nonexistent id and a real one returned
    byte-identical output. /thread switch on the same id says "No thread
    matching", so the command layer disagreed with itself.
    """
    import httpx

    class _MissingThreadApi(FakeCommandApi):
        async def get_context_stats(self, thread_id: str) -> dict[str, Any]:
            request = httpx.Request("GET", "nymeria://threads")
            response = httpx.Response(404, json={"detail": "Not found"}, request=request)
            raise httpx.HTTPStatusError("Not found", request=request, response=response)

    result = run(
        CommandService().execute(
            _cli_ctx(thread_id="no-such-thread-xyz"),
            "/context",
            api=_MissingThreadApi(),
        )
    )

    assert result.success is False, result.markdown
    assert "no-such-thread-xyz" in result.markdown
    # The fabricated report must be gone, not merely accompanied by a warning.
    assert "Context Breakdown" not in result.markdown
    assert "Thread Overrides" not in result.markdown


class _EmptyStatsApi(FakeCommandApi):
    """Context stats for a thread with nothing in it.

    Indistinguishable from the stats of a thread that never existed, which is
    the whole difficulty: the producer answers with zeros either way.
    """

    async def get_context_stats(self, thread_id: str) -> dict[str, Any]:
        self.calls.append(("get_context_stats", (thread_id,), {}))
        return {
            "model": "gpt-test",
            "total_tokens": 0,
            "context_limit": 8000,
            "usage_percentage": 0,
            "compaction_count": 0,
            "context_management": "auto_compact",
        }


def test_context_refuses_an_id_that_owns_nothing_and_raises_no_404() -> None:
    """The half the 404 branch cannot reach, measured live after the fix shipped.

    A 404 only happens when the thread belongs to SOMEONE ELSE. An id nobody
    owns raises nothing at all, because the read-only access check stopped
    TOFU-claiming it (claiming on a read was its own defect: it turned a
    diagnostic into a writer and left ghost threads in the sidebar). So the
    two fixes together removed the ghost and left the fiction: /context on a
    typo'd id still answered with a full breakdown and echoed the id back as
    fact, while /thread switch on that same id said "No thread matching".
    """
    result = run(
        CommandService().execute(
            _cli_ctx(thread_id="totally-bogus-thread-id-77777"),
            "/context",
            api=_EmptyStatsApi(),
        )
    )

    assert result.success is False, result.markdown
    assert "No thread matching" in result.markdown
    assert "Context Breakdown" not in result.markdown


def test_context_still_reports_a_real_thread_that_happens_to_be_empty() -> None:
    """A brand-new thread has the same zeros and must still get its breakdown.

    The refusal keys on the caller's thread list, not on the zeros, precisely
    so that an empty-but-real thread keeps working.
    """
    result = run(
        CommandService().execute(_cli_ctx(), "/context", api=_EmptyStatsApi())
    )

    assert result.success is True, result.markdown
    assert "Context Breakdown" in result.markdown


def test_context_reports_an_unlisted_thread_that_has_recorded_activity() -> None:
    """Absence from the listing alone must not cost a working command.

    A thread that exists outside the caller's listing but has real usage
    recorded against it still has something true to report, and refusing it
    would trade one wrong answer for a different one.
    """
    result = run(
        CommandService().execute(
            _cli_ctx(thread_id="unlisted-but-real"),
            "/context",
            api=FakeCommandApi(),  # its stats carry 1,200 tokens
        )
    )

    assert result.success is True, result.markdown
    assert "Context Breakdown" in result.markdown


def test_context_degrades_rather_than_refusing_when_the_listing_fails() -> None:
    """A flaky listing must not be reported to the user as a missing thread."""

    class _NoListingApi(_EmptyStatsApi):
        async def list_threads(self, user_id: str | None = None) -> list[dict[str, Any]]:
            raise RuntimeError("thread listing unavailable")

    result = run(
        CommandService().execute(
            _cli_ctx(thread_id="totally-bogus-thread-id-77777"),
            "/context",
            api=_NoListingApi(),
        )
    )

    assert result.success is True, result.markdown
    assert "Context Breakdown" in result.markdown


def test_context_still_degrades_when_a_sub_call_fails_for_another_reason() -> None:
    """Only a missing thread refuses; other failures keep the resilience.

    One flaky sub-call should not take the whole breakdown down with it, which
    is why gather(return_exceptions=True) is there in the first place.
    """

    class _FlakyToolsApi(FakeCommandApi):
        async def get_tool_categories(self) -> dict[str, Any]:
            raise RuntimeError("tool catalog unavailable")

    result = run(
        CommandService().execute(_cli_ctx(), "/context", api=_FlakyToolsApi())
    )

    assert result.success is True, result.markdown
    assert "Context Breakdown" in result.markdown


def test_thread_list_bounds_the_id_column_against_one_absurd_id() -> None:
    """One pathological id must overflow its own row, not widen every row.

    Fitting the column to the widest id is what keeps the header honest, but
    unbounded it hands a single 200-character id a 200-character column and
    every other row inherits it, which on a chat surface is a wall of padding
    and can eat the per-surface output budget outright.
    """
    from nymeria.core.command_executor_threads import _format_thread_list

    absurd = "x" * 200
    thread_list = [
        {
            "thread_id": absurd,
            "title": "Pathological",
            "updated_at": "2026-05-10T12:00:00Z",
            "platform": "cli",
        },
        {
            "thread_id": "68f7b616",
            "title": "Ordinary",
            "updated_at": "2026-05-10T11:00:00Z",
            "platform": "desktop",
        },
    ]

    lines = _format_thread_list(thread_list, active_thread_id=None, teams=[])
    header = next(line for line in lines if line.endswith("Platform"))
    ordinary = next(line for line in lines if "Ordinary" in line)

    # The bound holds: the table does not inherit the absurd id's width.
    assert len(header) < 120, f"header grew to {len(header)} chars"
    # And the ordinary row still lines up with the header it is printed under.
    assert ordinary[header.index("Title"):].startswith("Ordinary")


def test_thread_list_sections_share_one_column_layout() -> None:
    """Team, pinned and recent are sections of ONE table, not three tables.

    The width is computed once for the whole listing precisely so a team of
    short ids and a recent list of UUIDs do not print two different column
    layouts under the same heading, which reads as a rendering fault.
    """
    from nymeria.core.command_executor_threads import _format_thread_list

    thread_list = [
        {
            "thread_id": "ops1",
            "title": "Team member",
            "updated_at": "2026-05-10T12:00:00Z",
            "platform": "callable",
        },
        {
            "thread_id": "a4c1f0e2-7b6d-4f39-9c58-2ee1d0b7a3c4",
            "title": "Ungrouped long",
            "updated_at": "2026-05-10T11:00:00Z",
            "platform": "desktop",
        },
    ]

    lines = _format_thread_list(
        thread_list,
        active_thread_id=None,
        teams=[{"id": "ops", "name": "Ops", "thread_ids": ["ops1"]}],
    )

    headers = [line.strip() for line in lines if line.endswith("Platform")]
    assert len(headers) >= 2, "expected a header per section"
    assert len(set(headers)) == 1, f"sections disagree on layout: {set(headers)}"


def test_table_cell_truncates_before_escaping() -> None:
    """A cut must never land between a backslash and the pipe it escapes.

    Escaping first makes the escape sequence part of the length being cut, so
    a pipe sitting on the boundary loses its partner and the cell ends on a
    dangling backslash.
    """
    value = "a" * 79 + "|"

    cell = table_cell(value, limit=80)

    assert cell == "a" * 79 + "\\|"
    assert not cell.endswith("\\"), "escape was cut in half"


def test_table_cell_renders_falsy_values_that_are_not_none() -> None:
    """0 and False are values a cell must show, not blanks.

    A count column reading empty at zero is a cell that lies, and `str(value
    or "")` blanks every falsy value alike.
    """
    assert table_cell(0) == "0"
    assert table_cell(False) == "False"
    assert table_cell(None) == ""
    assert table_cell("") == ""


def test_in_process_branch_thread_refuses_while_processing() -> None:
    """CommandBackendClient.branch_thread mirrors the route's mid-turn 409.

    POST /threads/{id}/branch rejects branching a processing thread (the
    branch would copy the last committed checkpoint and drop the in-flight
    turn); the in-process slash-command client must keep the same guard now
    that /thread branch and /branch run through it on every frontend.
    """

    class _Locks:
        def get_lock_info(self, thread_id: str):
            return {"holder": "turn"}

    agent = SimpleNamespace(
        _thread_locks=_Locks(),
        accounts_repo=SimpleNamespace(claim_thread=lambda tid, uid: uid),
    )
    user = _CommandBackendUser(id="alice", role="admin")
    client = CommandBackendClient(agent, user=user)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(client.branch_thread("thread-1", title="fork"))
    assert excinfo.value.response.status_code == 409
    assert "processing" in excinfo.value.response.text.lower()


def test_http_client_list_available_models_posts_ephemeral_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The HTTP facade routes credential overrides through POST, never a URL.

    A plain listing keeps the GET; an api_key or base_url override switches to
    the POST body so a just-pasted key from the /provider setup flow cannot
    land in a query string or access log.
    """

    client = CommandHttpClient("http://api.test", "token", use_act_as=True)
    calls: list[tuple[Any, ...]] = []

    async def fake_get(path, params=None, act_as=None):
        calls.append(("GET", path, params, act_as))
        return []

    async def fake_post(path, json=None, params=None, act_as=None):
        calls.append(("POST", path, json, act_as))
        return []

    monkeypatch.setattr(client, "_get", fake_get)
    monkeypatch.setattr(client, "_post", fake_post)

    run(client.list_available_models("openai", "alice"))
    run(
        client.list_available_models(
            "openai",
            "alice",
            api_key="sk-ephemeral",
            base_url="http://proxy.test/v1",
        )
    )
    run(client.close())

    assert calls[0] == ("GET", "/models/available", {"provider": "openai"}, "alice")
    assert calls[1] == (
        "POST",
        "/models/available",
        {
            "provider": "openai",
            "api_key": "sk-ephemeral",
            "base_url": "http://proxy.test/v1",
        },
        "alice",
    )


def test_in_process_list_available_models_prefers_ephemeral_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The in-process facade seeds the ephemeral key/base URL first.

    Mirrors the POST /models/available contract: an override from the
    /provider setup flow wins over vault/settings resolution and reaches the
    provider probe as the Authorization credential.
    """

    calls: list[dict[str, Any]] = []

    class _FakeAsyncClient:
        def __init__(self, *, timeout: float) -> None:
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url: str, *, headers: dict):
            calls.append({"url": url, "headers": headers})
            request = httpx.Request("GET", url)
            return httpx.Response(
                200,
                json={"data": [{"id": "m-eph", "name": "M"}]},
                request=request,
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    agent = SimpleNamespace()  # no credential_vault -> vault resolution is a no-op
    settings = SimpleNamespace(llm_provider="anthropic", llm_base_url=None)
    client = CommandBackendClient(
        agent,
        user=_CommandBackendUser(id="alice", role="admin"),
        settings_fn=lambda: settings,
    )

    models = run(
        client.list_available_models(
            "lmstudio",
            api_key="sk-ephemeral",
            base_url="http://localhost:1234/v1/",
        )
    )

    assert [m["id"] for m in models] == ["m-eph"]
    assert calls[0]["url"] == "http://localhost:1234/v1/models"
    assert calls[0]["headers"]["Authorization"] == "Bearer sk-ephemeral"


def test_http_client_cliproxy_facade_hits_the_admin_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The HTTP twins map onto the /cliproxy admin routes verb-for-verb."""

    client = CommandHttpClient("http://api.test", "token", use_act_as=True)
    calls: list[tuple[Any, ...]] = []

    async def fake_get(path, params=None, act_as=None):
        calls.append(("GET", path, params))
        if path == "/cliproxy/models":
            return {"models": [{"id": "m-1", "owned_by": "anthropic"}]}
        if path == "/cliproxy/oauth/status":
            return {"status": "ok", "detail": "alice@example.com"}
        return []

    async def fake_post(path, json=None, params=None, act_as=None):
        calls.append(("POST", path, json))
        if path == "/cliproxy/verify":
            return {"verdict": "ok", "detail": "claude-opus-4-7"}
        return {"status": "ok"}

    monkeypatch.setattr(client, "_get", fake_get)
    monkeypatch.setattr(client, "_post", fake_post)

    run(client.cliproxy_auth_files("claude"))
    run(client.cliproxy_oauth_start("claude"))
    run(client.cliproxy_oauth_callback("claude", code="abc", state="st-1"))
    run(client.cliproxy_oauth_status("st-1", "claude"))
    models = run(client.cliproxy_models())
    run(client.cliproxy_apply_route("claude", "claude-opus-4-7"))
    run(
        client.cliproxy_apply_route(
            "claude", "claude-opus-4-7", scope="thread", thread_id="t-9"
        )
    )
    verdict = run(client.cliproxy_verify_credential("claude", model="opus"))
    run(client.close())

    assert calls == [
        ("GET", "/cliproxy/auth-files", {"provider": "claude"}),
        ("POST", "/cliproxy/oauth/start", {"provider": "claude"}),
        (
            "POST",
            "/cliproxy/oauth/callback",
            {"provider": "claude", "code": "abc", "state": "st-1"},
        ),
        ("GET", "/cliproxy/oauth/status", {"state": "st-1", "provider": "claude"}),
        ("GET", "/cliproxy/models", None),
        (
            "POST",
            "/cliproxy/apply-route",
            {"provider": "claude", "model": "claude-opus-4-7", "scope": "global"},
        ),
        (
            "POST",
            "/cliproxy/apply-route",
            {
                "provider": "claude",
                "model": "claude-opus-4-7",
                "scope": "thread",
                "thread_id": "t-9",
            },
        ),
        ("POST", "/cliproxy/verify", {"provider": "claude", "model": "opus"}),
    ]
    # The models payload is unwrapped to the bare list.
    assert [m["id"] for m in models] == ["m-1"]
    # The twins hand back the raw envelope; the executor unwraps it.
    assert verdict == {"verdict": "ok", "detail": "claude-opus-4-7"}


def test_in_process_cliproxy_auth_files_filter_accepts_v7_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The in-process twin's provider filter is the one the slim CLI hits;
    it must keep both listed gemini spellings and drop other providers."""

    class _FakeManagement:
        async def list_auth_files(self):
            return [
                {"name": "gemini-a.json", "provider": "gemini-cli"},
                {"name": "gemini-b.json", "provider": "gemini"},
                {"name": "claude-c.json", "provider": "claude"},
            ]

    client = CommandBackendClient(
        SimpleNamespace(),
        user=_CommandBackendUser(id="alice", role="admin"),
        settings_fn=lambda: SimpleNamespace(),
    )
    monkeypatch.setattr(
        client, "_cliproxy_client_or_400", lambda: _FakeManagement()
    )

    files = run(client.cliproxy_auth_files("gemini-cli"))

    assert [entry["name"] for entry in files] == [
        "gemini-a.json",
        "gemini-b.json",
    ]


def test_in_process_cliproxy_apply_thread_scope_honours_the_thread_access_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#376: a thread apply through the in-process facade reaches
    perform_apply_route with scope/thread_id AND a require_thread_access_fn
    that is the facade's own `_require_thread_access`, so whatever that gate
    decides (here a double that refuses "foreign"; the real one admits an
    admin and TOFU-claims an ownerless thread, as PATCH /threads/{id}/config
    does) is applied before anything is written and its refusal propagates
    as the wire error."""
    from nymeria.api.routers import cliproxy as cliproxy_router

    client = CommandBackendClient(
        SimpleNamespace(),
        user=_CommandBackendUser(id="alice", role="admin"),
        settings_fn=lambda: SimpleNamespace(),
    )
    gated: list[str] = []

    def fake_gate(thread_id: str, *, claim: bool = True) -> None:
        gated.append(thread_id)
        if thread_id == "foreign":
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Thread not found")

    monkeypatch.setattr(client, "_require_thread_access", fake_gate)
    seen: dict[str, object] = {}

    async def fake_perform(request, *, settings, agent, get_settings_fn, admin,
                           require_thread_access_fn=None):
        seen["scope"] = request.scope
        seen["thread_id"] = request.thread_id
        assert require_thread_access_fn is not None
        require_thread_access_fn(admin, request.thread_id)
        return SimpleNamespace(model_dump=lambda mode="json": {"scope": request.scope})

    monkeypatch.setattr(cliproxy_router, "perform_apply_route", fake_perform)

    out = run(client.cliproxy_apply_route("claude", "m", scope="thread", thread_id="t-9"))
    assert out == {"scope": "thread"}
    assert seen == {"scope": "thread", "thread_id": "t-9"}
    assert gated == ["t-9"]

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(client.cliproxy_apply_route("claude", "m", scope="thread", thread_id="foreign"))
    assert excinfo.value.response.status_code == 404
    assert gated == ["t-9", "foreign"]


def test_in_process_cliproxy_requires_admin() -> None:
    client = CommandBackendClient(
        SimpleNamespace(),
        user=_CommandBackendUser(id="bob", role="user"),
        settings_fn=lambda: SimpleNamespace(),
    )
    for call in (
        client.cliproxy_auth_files(),
        client.cliproxy_oauth_start("claude"),
        client.cliproxy_oauth_callback("claude", code="x", state="y"),
        client.cliproxy_oauth_status("st", "claude"),
        client.cliproxy_models(),
        client.cliproxy_apply_route("claude", "m"),
        client.cliproxy_verify_credential("claude"),
    ):
        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            run(call)
        assert excinfo.value.response.status_code == 403


def test_in_process_cliproxy_400_when_management_unconfigured() -> None:
    """No management URL/key -> the wire-shaped 400 the routes return."""
    client = CommandBackendClient(
        SimpleNamespace(),
        user=_CommandBackendUser(id="alice", role="admin"),
        settings_fn=lambda: SimpleNamespace(
            cliproxy_management_url=None, cliproxy_management_key=None
        ),
    )
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(client.cliproxy_oauth_start("claude"))
    assert excinfo.value.response.status_code == 400
    assert "not configured" in str(excinfo.value)


def test_in_process_cliproxy_unknown_provider_404s() -> None:
    client = CommandBackendClient(
        SimpleNamespace(),
        user=_CommandBackendUser(id="alice", role="admin"),
        settings_fn=lambda: SimpleNamespace(
            cliproxy_management_url="http://127.0.0.1:8317",
            cliproxy_management_key="secret",
        ),
    )
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(client.cliproxy_oauth_start("bogus"))
    assert excinfo.value.response.status_code == 404


# ── Guidance: fuzzy suggestions, per-command help, blocked surfaces ─────────


def _ctx(surface: str = "cli", *, is_admin: bool = True) -> CommandContext:
    return CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface=surface,  # type: ignore[arg-type]
        is_admin=is_admin,
    )


def test_unknown_command_suggests_nearest_root() -> None:
    result = run(CommandService().execute(_ctx(), "/provder list", api=FakeCommandApi()))
    assert result.success is False
    assert "Unknown command `/provder`" in result.markdown
    assert "Did you mean `/provider`?" in result.markdown


def test_unknown_subcommand_suggests_nearest() -> None:
    # /restart is the one deliberately root-less family, so it is what reaches
    # the no-definition branch; a family WITH a root answers a bad verb from
    # its own strict binding (below).
    result = run(CommandService().execute(_ctx(), "/restart ap", api=FakeCommandApi()))
    assert result.success is False
    assert "Unknown subcommand `ap` for `/restart`" in result.markdown
    assert "Did you mean `/restart api`?" in result.markdown


def test_family_root_with_a_bare_action_suggests_nearest_too() -> None:
    result = run(CommandService().execute(_ctx(), "/memory serch cats", api=FakeCommandApi()))
    assert result.success is False
    assert "Unexpected argument `serch`" in result.markdown
    assert "Did you mean `/memory search`?" in result.markdown
    assert "Valid subcommands: delete, limit, list, save, search." in result.markdown


def test_group_root_error_points_at_help() -> None:
    result = run(CommandService().execute(_ctx(), "/restart", api=FakeCommandApi()))
    assert result.success is False
    assert "`/restart` requires a subcommand" in result.markdown
    assert "See `/help restart`." in result.markdown


def test_help_bare_is_compact_index() -> None:
    result = run(CommandService().execute(_ctx(), "/help", api=FakeCommandApi()))
    assert result.success is True
    assert len(result.markdown) < 4000
    assert "**LLM:**" in result.markdown
    assert "`/provider`" in result.markdown
    assert "`/help <command>`" in result.markdown
    assert "`/help all`" in result.markdown
    # The index lists roots only, never subcommand rows.
    assert "| Command | Usage | Description |" not in result.markdown


def test_help_all_renders_full_table_with_escaped_pipes() -> None:
    result = run(CommandService().execute(_ctx(), "/help all", api=FakeCommandApi()))
    assert result.success is True
    assert "| Command | Usage | Description |" in result.markdown
    # Pipe-alternative usage strings must not break the markdown table.
    assert "active\\|pending\\|in_progress" in result.markdown
    # The note join must not double the period ("immediately.. Handled").
    assert "immediately.. Handled" not in result.markdown
    assert "immediately. Handled" in result.markdown


def test_help_command_renders_card_with_subcommands_and_examples() -> None:
    result = run(CommandService().execute(_ctx(), "/help provider", api=FakeCommandApi()))
    assert result.success is True
    assert result.markdown.startswith("## /provider")
    assert (
        "Usage: `/provider [<provider>|setup|list|set|switch|test|cliproxy|reasoning-passback]`"
        in result.markdown
    )
    assert "| setup |" in result.markdown
    assert "Examples:" in result.markdown
    assert "`/provider switch anthropic thread`" in result.markdown


def test_help_command_card_filters_subcommands_by_surface() -> None:
    result = run(
        CommandService().execute(_ctx("telegram"), "/help provider", api=FakeCommandApi())
    )
    assert result.success is True
    # provider setup / cliproxy are blocked_surfaces-refused on chat
    # surfaces, so the card drops them there.
    assert "| setup |" not in result.markdown
    assert "| cliproxy |" not in result.markdown
    assert "| switch |" in result.markdown


def test_help_card_children_ignore_discovery_surfaces() -> None:
    # /hook subcommands are menu-filtered off chat surfaces (``surfaces`` is
    # discovery-only) but stay executable there through the generic bot
    # passthroughs, so the telegram card must still list them.
    result = run(
        CommandService().execute(_ctx("telegram"), "/help hook", api=FakeCommandApi())
    )
    assert result.success is True
    assert "| list |" in result.markdown
    assert "| disable |" in result.markdown


def test_help_card_alias_renders_single_slash() -> None:
    result = run(CommandService().execute(_ctx(), "/help think", api=FakeCommandApi()))
    assert result.success is True
    assert "`/reasoning`" in result.markdown
    assert "//reasoning" not in result.markdown


def test_help_card_admin_only_target_renders_for_non_admin() -> None:
    # Deliberate: execution acknowledges admin-only commands to non-admins
    # (the admin gate names the command in its refusal), so help does too,
    # with the Access line carrying the restriction. Menus still hide it.
    result = run(
        CommandService().execute(
            _ctx(is_admin=False), "/help provider setup", api=FakeCommandApi()
        )
    )
    assert result.success is True
    assert "admin only" in result.markdown


def test_hidden_command_has_no_help_card() -> None:
    service = CommandService()
    service.register(
        "shadow",
        description="Hidden test command",
        category="General",
        usage="/shadow",
        hidden=True,
    )
    result = run(service.execute(_ctx(), "/help shadow", api=FakeCommandApi()))
    assert result.success is False
    assert "Unknown command" in result.markdown


def test_root_help_argument_renders_card() -> None:
    result = run(CommandService().execute(_ctx(), "/provider help", api=FakeCommandApi()))
    assert result.success is True
    assert result.markdown.startswith("## /provider")


def test_group_help_argument_renders_card() -> None:
    result = run(CommandService().execute(_ctx(), "/tools help", api=FakeCommandApi()))
    assert result.success is True
    assert result.markdown.startswith("## /tools")
    assert "| enable |" in result.markdown


def test_help_unknown_target_suggests() -> None:
    result = run(CommandService().execute(_ctx(), "/help provder", api=FakeCommandApi()))
    assert result.success is False
    assert "Did you mean `/provider`?" in result.markdown


def test_blocked_surface_refuses_with_reason() -> None:
    for surface in ("slack", "telegram", "whatsapp", "teams", "discord"):
        result = run(
            CommandService().execute(
                _ctx(surface), "/provider setup openai", api=FakeCommandApi()
            )
        )
        assert result.success is False, surface
        assert f"not available on {surface}" in result.markdown
        assert "message history" in result.markdown
        assert "Available on: desktop, mobile, cli, api" in result.markdown


def test_blocked_surface_does_not_gate_cli() -> None:
    result = run(
        CommandService().execute(_ctx("cli"), "/provider setup", api=FakeCommandApi())
    )
    # Reaches the real handler (which asks for a provider), not the surface gate.
    assert "not available on" not in result.markdown


def test_root_usage_errors_render_from_registry() -> None:
    # One arg is the per-provider action step now, so the /provider usage
    # error needs two stray tokens.
    result = run(
        CommandService().execute(_ctx(), "/provider bogus extra", api=FakeCommandApi())
    )
    assert result.success is False
    assert (
        "Usage: `/provider [<provider>|setup|list|set|switch|test|cliproxy|reasoning-passback]`"
        in result.markdown
    )
    assert "See `/help provider`." in result.markdown

    # /mcp is a strict zero-arg root now, so a stray verb is a binder rejection
    # carrying the generated (argument-free) usage line.
    result = run(CommandService().execute(_ctx(), "/mcp bogus", api=FakeCommandApi()))
    assert result.success is False
    assert "Unexpected argument `bogus`" in result.markdown
    assert "Usage: `/mcp`." in result.markdown
    assert "See `/help mcp`." in result.markdown


def test_notepad_write_append_prefix_is_stripped() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/notepad write append: milk", api=api))
    assert result.success is True
    assert ("write_thread_notepad", ("thread-1", "milk"), {"mode": "append"}) in api.calls


def test_rest_extraction_survives_newlines() -> None:
    # Chat clients send Shift+Enter newlines; the rest extractor must treat
    # any whitespace as a token boundary or the word glued to the newline is
    # silently dropped.
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/notepad write\nmilk and bread", api=api))
    assert result.success is True
    assert api.notepads["thread-1"] == "milk and bread"


# ── #129 wave 2a: memory and notepad declared params ─────────────────────────


def test_memory_save_joins_the_value_tail() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/memory save color deep blue", api=api))

    assert result.success is True, result.markdown
    assert ("save_memory", ("alice", "color", "deep blue"), {}) in api.calls


def test_memory_save_keeps_an_apostrophe_in_the_value() -> None:
    # A rest param re-joins the whitespace-split tokens, so an apostrophe in
    # free text is ordinary English rather than an unbalanced quote.
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/memory save plan Bob's plan", api=api))

    assert result.success is True, result.markdown
    assert ("save_memory", ("alice", "plan", "Bob's plan"), {}) in api.calls


def test_memory_search_joins_the_whole_query() -> None:
    api = FakeCommandApi()
    api.memories = [{"key": "a", "value": "deep blue paint"}]
    result = run(CommandService().execute(_ctx(), "/memory search deep blue", api=api))

    assert result.success is True, result.markdown
    assert ("search_memories", ("alice", "deep blue"), {}) in api.calls
    assert "deep blue paint" in result.markdown


def test_memory_forget_rejects_extra_arguments() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/memory forget color extra", api=api))

    assert result.success is False
    assert "Unexpected argument `extra`" in result.markdown
    assert not [call for call in api.calls if call[0] == "forget_memory"]


def test_memory_list_rejects_arguments() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/memory list everything", api=api))

    assert result.success is False
    assert "Unexpected argument `everything`" in result.markdown
    assert not [call for call in api.calls if call[0] == "list_memories"]


def test_memory_limit_trailing_scope_never_steals_the_value() -> None:
    """The value leads and the scope trails (#131 wave B).

    The binder pops a trailing ``global``/``thread`` word BEFORE it assigns
    positionals, which is exactly the ordering that could have eaten the
    number instead. Same digits, two scopes, two different writes; and a bare
    value writes the thread, the default scope.
    """
    api = FakeCommandApi()
    service = CommandService()

    to_global = run(service.execute(_ctx(), "/memory limit 5000 global", api=api))
    to_thread = run(service.execute(_ctx(), "/memory limit 5000 thread", api=api))
    bare = run(service.execute(_ctx(), "/memory limit 4000", api=api))

    assert to_global.success is True, to_global.markdown
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "global_memory_char_limit": 5000},
    ) in api.calls
    assert to_thread.success is True, to_thread.markdown
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "memory_char_limit": 5000},
    ) in api.calls
    assert bare.success is True, bare.markdown
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "memory_char_limit": 4000},
    ) in api.calls


def test_memory_limit_rejects_a_word_that_is_neither_value_nor_scope() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/memory limit 5000 everywhere", api=api))

    assert result.success is False
    assert "Unexpected argument `everywhere`" in result.markdown
    assert not [call for call in api.calls if call[0] == "update_settings"]
    assert not [call for call in api.calls if call[0] == "update_thread_config"]


def test_memory_limit_scope_without_a_value_shows_generated_usage() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/memory limit global", api=api))

    assert result.success is False
    assert "Usage: `/memory limit [chars|inherit] [global|thread]`" in result.markdown
    assert "`global` takes a character count." in result.markdown
    assert not [call for call in api.calls if call[0] == "update_settings"]


def test_memory_limit_inherit_clears_the_thread_override_at_either_spelling() -> None:
    """`inherit` is the value; `global` names the SCOPE and no longer a value.

    Before wave B the thread arm accepted `global` as a third synonym of
    `inherit` (`/memory limit thread global`). The trailing scope token owns
    that word now, so the synonym is retired and the surviving spellings are
    the bare value and the explicit thread scope.
    """
    service = CommandService()
    for command in ("/memory limit inherit", "/memory limit inherit thread"):
        api = FakeCommandApi()
        api.thread_config["memory_char_limit"] = 6000
        result = run(service.execute(_ctx(), command, api=api))

        assert result.success is True, (command, result.markdown)
        assert "follows the default thread memory character limit" in result.markdown
        assert api.thread_config["memory_char_limit"] is None

    # The retired synonym: `global` reaches the value position only in this
    # contorted spelling, and there it is a bad character count, not a
    # second way to say `inherit`.
    api = FakeCommandApi()
    api.thread_config["memory_char_limit"] = 6000
    retired = run(service.execute(_ctx(), "/memory limit global thread", api=api))
    assert retired.success is False
    assert "Limit must be an integer" in retired.markdown
    assert api.thread_config["memory_char_limit"] == 6000


def test_notepad_read_rejects_arguments() -> None:
    api = FakeCommandApi()
    api.notepads = {"thread-1": "notes"}
    result = run(CommandService().execute(_ctx(), "/notepad read all", api=api))

    assert result.success is False
    assert "Unexpected argument `all`" in result.markdown
    assert not [call for call in api.calls if call[0] == "get_thread_notepad"]


# ── #129 wave 2b: settings, tools, tier, todo, and status declared params ────


def test_settings_set_joins_a_multi_word_value() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/settings set log_level DEBUG mode", api=api))

    assert result.success is True, result.markdown
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "log_level": "DEBUG mode"},
    ) in api.calls


def test_settings_get_without_a_key_names_the_missing_argument() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/settings get", api=api))

    assert result.success is False
    assert "Missing required argument: key" in result.markdown
    assert "Usage: `/settings get <key>`" in result.markdown
    assert not [call for call in api.calls if call[0] == "get_settings"]


def test_settings_root_rejects_extra_arguments() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/settings show everything", api=api))

    assert result.success is False
    assert "do not fit this command" in result.markdown
    assert "everything" not in result.markdown
    assert not [call for call in api.calls if call[0] == "get_settings"]


def test_env_set_without_a_value_writes_nothing() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/env set PERPLEXITY_API_KEY", api=api))

    assert result.success is False
    assert "Missing required argument: value" in result.markdown
    assert not [call for call in api.calls if call[0] == "update_settings"]


def test_settings_verbs_are_registered_children_with_their_own_schemas() -> None:
    service = CommandService()
    api = FakeCommandApi()

    missing_key = run(service.execute(_ctx(), "/settings get", api=api))
    assert missing_key.success is False
    assert "Missing required argument: key" in missing_key.markdown
    assert "Usage: `/settings get <key>`" in missing_key.markdown

    written = run(service.execute(_ctx(), "/settings set log_level DEBUG level", api=api))
    assert written.success is True, written.markdown
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "log_level": "DEBUG level"},
    ) in api.calls

    extra = run(service.execute(_ctx(), "/settings show everything", api=api))
    assert extra.success is False
    assert "do not fit this command" in extra.markdown
    assert "everything" not in extra.markdown


def test_tools_enable_requires_a_target_and_rejects_extras() -> None:
    service = CommandService()
    api = FakeCommandApi()

    missing = run(service.execute(_ctx(), "/tools enable", api=api))
    assert missing.success is False
    assert "Missing required argument: tool_or_category" in missing.markdown
    assert "Usage: `/tools enable <tool_or_category> [global|thread]`" in missing.markdown

    # `web` is not a scope value, so the scope param does not swallow a stray
    # third token: strict extras still answer with did-you-mean.
    extra = run(service.execute(_ctx(), "/tools enable browser web", api=api))
    assert extra.success is False
    assert "Unexpected argument `web`" in extra.markdown
    assert not [call for call in api.calls if call[0] == "update_thread_config"]
    assert not [call for call in api.calls if call[0] == "set_default_tools"]


def test_tools_enable_global_writes_the_account_defaults_not_the_thread() -> None:
    """#321: the account-wide arm every non-CLI surface was missing."""
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/tools enable browser global", api=api))

    assert result.success is True, result.markdown
    assert "every thread of this account" in result.markdown
    assert ("set_default_tools", ("alice", ["bash_execute", "browser"]), {}) in api.calls
    # The global arm must not touch this thread's own config.
    assert not [call for call in api.calls if call[0] == "update_thread_config"]


def test_tools_disable_global_removes_from_the_account_defaults() -> None:
    api = FakeCommandApi()
    api.default_tools = ["bash_execute", "browser"]
    result = run(CommandService().execute(_ctx(), "/tools disable browser global", api=api))

    assert result.success is True, result.markdown
    assert ("set_default_tools", ("alice", ["bash_execute"]), {}) in api.calls
    assert not [call for call in api.calls if call[0] == "update_thread_config"]


def test_tools_enable_global_expands_a_category_account_wide() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/tools enable web global", api=api))

    assert result.success is True, result.markdown
    writes = [call for call in api.calls if call[0] == "set_default_tools"]
    assert writes, "the category never reached the account-wide writer"
    assert "browser" in writes[0][1][1]


def test_tools_enable_global_surfaces_the_writers_refusal() -> None:
    """The admin-only gate lives below the command layer; its text must survive.

    The agent runs with ``is_admin=None``, so the gate deliberately is NOT a
    handler check: the client applies it from its own authenticated identity and
    the handler only renders what comes back.
    """
    api = FakeCommandApi()
    api.default_tools_error = "Admin-only tools cannot be set as defaults by this user: ['bash_execute']"
    result = run(CommandService().execute(_ctx(), "/tools enable browser global", api=api))

    assert result.success is False
    assert "Admin-only tools cannot be set as defaults" in result.markdown


def test_tools_enable_without_a_thread_refuses_instead_of_going_global() -> None:
    """Thread scope must never fall back to the account when there is no thread.

    ``requires_thread`` came off the registration so the global arm can run on a
    threadless surface. That makes this the guard: inferring global from a
    missing thread would let one call rewrite every conversation at once.
    """
    api = FakeCommandApi()
    ctx = CommandContext(user_id="alice", actor="user", surface="cli", is_admin=True)
    result = run(CommandService().execute(ctx, "/tools enable browser", api=api))

    assert result.success is False
    assert "thread" in result.markdown.lower()
    assert not [call for call in api.calls if call[0] == "set_default_tools"]
    assert not [call for call in api.calls if call[0] == "update_thread_config"]


def test_tools_enable_global_is_reachable_by_the_agent() -> None:
    """The item was filed by an agent hitting this gap, so the arm stays open.

    Its safety does not come from the actor: an agent's ``is_admin`` is ``None``,
    so an ``is_admin is False`` handler gate would wave it through anyway. The
    role gates sit in the shared writer, keyed on the CLIENT'S authenticated
    identity, which is why this call reaches the writer at all.
    """
    api = FakeCommandApi()
    ctx = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="agent",
        surface="agent",  # type: ignore[arg-type]
    )
    result = run(CommandService().execute(ctx, "/tools enable browser global", api=api))

    assert result.success is True, result.markdown
    assert ("set_default_tools", ("alice", ["bash_execute", "browser"]), {}) in api.calls


def test_tools_enable_thread_scope_still_writes_only_the_thread() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/tools enable browser", api=api))

    assert result.success is True, result.markdown
    assert [call for call in api.calls if call[0] == "update_thread_config"]
    assert not [call for call in api.calls if call[0] == "set_default_tools"]


def _weather_definition() -> dict[str, Any]:
    return {
        "name": "weather_lookup",
        "description": "Look up the forecast for a city",
        "custom_definition": True,
    }


def test_tools_enable_thread_scope_binds_a_custom_definition_by_id() -> None:
    """#278: a published custom tool definition is bindable by its id on the
    current thread, the way graph build already honours it; the typed form
    normalises like every other name but the stored id is what gets written."""
    api = FakeCommandApi()
    api.custom_tool_definitions = [_weather_definition()]
    result = run(CommandService().execute(_ctx(), "/tools enable Weather-Lookup", api=api))

    assert result.success is True, result.markdown
    assert "weather_lookup" in result.markdown
    writes = [call for call in api.calls if call[0] == "update_thread_config"]
    assert len(writes) == 1
    assert "weather_lookup" in writes[0][2]["enabled_tools"]
    assert not [call for call in api.calls if call[0] == "set_default_tools"]


def test_tools_disable_thread_scope_accepts_a_custom_definition() -> None:
    api = FakeCommandApi()
    api.custom_tool_definitions = [_weather_definition()]
    api.thread_config["enabled_tools"] = ["weather_lookup"]
    result = run(CommandService().execute(_ctx(), "/tools disable weather_lookup", api=api))

    assert result.success is True, result.markdown
    writes = [call for call in api.calls if call[0] == "update_thread_config"]
    assert len(writes) == 1
    assert "weather_lookup" in writes[0][2]["disabled_tools"]


def test_tools_enable_global_refuses_a_custom_definition_with_the_per_thread_contract() -> None:
    """Custom definitions bind through a thread's enabled_tools only: the
    account-defaults path binds nothing for them, so the global scope is
    refused with copy that says where the tool CAN be enabled, never written
    into default_thread_tools as a silent no-op."""
    api = FakeCommandApi()
    api.custom_tool_definitions = [_weather_definition()]
    result = run(
        CommandService().execute(_ctx(), "/tools enable weather_lookup global", api=api)
    )

    assert result.success is False
    assert "weather_lookup" in result.markdown
    assert "per thread" in result.markdown
    assert "global" in result.markdown
    assert "Unknown tool" not in result.markdown
    assert not [call for call in api.calls if call[0] == "set_default_tools"]


def test_tools_unknown_name_stays_unknown_when_no_definition_matches() -> None:
    api = FakeCommandApi()
    api.custom_tool_definitions = [_weather_definition()]
    result = run(CommandService().execute(_ctx(), "/tools enable weather_report", api=api))

    assert result.success is False
    assert "Unknown tool or category 'weather_report'" in result.markdown
    assert not [call for call in api.calls if call[0] == "update_thread_config"]


class _CustomCategoryApi(FakeCommandApi):
    async def get_tool_categories(self) -> dict[str, Any]:
        self.calls.append(("get_tool_categories", (), {}))
        return {
            "categories": {
                "general": ["bash_execute"],
                "custom": ["tool_create", "skill_write", "skill_edit"],
            }
        }

    async def get_default_tools(self, user_id: str = "default") -> dict[str, Any]:
        data = await super().get_default_tools(user_id)
        data["available_tools"] = list(data["available_tools"]) + [
            {"name": "tool_create", "description": "Author a tool", "category": "custom"},
            {"name": "skill_write", "description": "Write a skill", "category": "custom"},
            {"name": "skill_edit", "description": "Edit a skill", "category": "custom"},
        ]
        return data


def test_tools_enable_custom_category_says_which_custom_it_bound() -> None:
    """The metadata category named "custom" is the tool-AUTHORING trio, not
    the user's published definitions; the receipt has to say so, or a user
    who wanted their definitions reads a success for the wrong thing."""
    api = _CustomCategoryApi()
    api.custom_tool_definitions = [_weather_definition()]
    result = run(CommandService().execute(_ctx(), "/tools enable custom", api=api))

    assert result.success is True, result.markdown
    assert "tool_create" in result.markdown
    assert "weather_lookup" not in result.markdown
    assert "authoring" in result.markdown
    assert "by id" in result.markdown
    writes = [call for call in api.calls if call[0] == "update_thread_config"]
    assert set(writes[0][2]["enabled_tools"]) >= {"tool_create", "skill_write", "skill_edit"}
    assert "weather_lookup" not in writes[0][2]["enabled_tools"]


def test_tools_disable_custom_category_says_which_custom_at_both_scopes() -> None:
    """A user who runs `/tools disable custom` to drop their definitions must
    not read a success for the authoring trio as that."""
    api = _CustomCategoryApi()
    api.custom_tool_definitions = [_weather_definition()]
    thread = run(CommandService().execute(_ctx(), "/tools disable custom", api=api))
    assert thread.success is True, thread.markdown
    assert "authoring" in thread.markdown and "by id" in thread.markdown

    api = _CustomCategoryApi()
    api.default_tools = ["bash_execute", "tool_create"]
    account = run(CommandService().execute(_ctx(), "/tools disable custom global", api=api))
    assert account.success is True, account.markdown
    assert "authoring" in account.markdown and "by id" in account.markdown


def test_tools_disable_global_custom_definition_refusal_reads_for_disable_too() -> None:
    api = FakeCommandApi()
    api.custom_tool_definitions = [_weather_definition()]
    result = run(
        CommandService().execute(_ctx(), "/tools disable weather_lookup global", api=api)
    )

    assert result.success is False
    assert "per thread" in result.markdown
    assert "without `global`" in result.markdown
    # Enable-flavoured phrasing would misdirect a disable.
    assert "should have it" not in result.markdown
    assert not [call for call in api.calls if call[0] == "set_default_tools"]


def test_tools_list_custom_marks_a_ttl_live_definition_on() -> None:
    """tool_create(action="publish") auto-enables the publishing thread with a
    2h TTL, which rides temporary_tools, not enabled_tools; the listing must
    read that as on, the way `/tools list` and the option resolver do."""
    api = _CustomCategoryApi()
    api.custom_tool_definitions = [_weather_definition()]
    api.thread_config["temporary_tools"] = {
        "weather_lookup": {"expires_at": "2999-01-01T00:00:00+00:00"}
    }
    result = run(CommandService().execute(_ctx(), "/tools list custom", api=api))

    assert result.success is True, result.markdown
    assert "[on]  weather_lookup" in result.markdown


def test_http_client_reads_custom_definitions_from_get_tools(monkeypatch) -> None:
    """The HTTP facade lists definitions off GET /tools (the one registry
    listing every user can read), typed by the route's flag, sorted so both
    transports list in the same order."""
    client = CommandHttpClient("http://api.test", "token", use_act_as=True)
    calls: list[tuple[Any, ...]] = []

    async def fake_get(path, params=None, act_as=None):
        calls.append(("GET", path, params, act_as))
        return {
            "tools": [
                {"name": "bash_execute", "description": "shell", "enabled": True},
                {"name": "zeta_tool", "description": "z", "enabled": True, "custom_definition": True},
                {"name": "alpha_tool", "description": "a", "enabled": True, "custom_definition": True},
            ]
        }

    monkeypatch.setattr(client, "_get", fake_get)
    listed = run(client.get_custom_tool_definitions())

    assert calls == [("GET", "/tools", None, None)]
    assert listed == [
        {"name": "alpha_tool", "description": "a", "custom_definition": True},
        {"name": "zeta_tool", "description": "z", "custom_definition": True},
    ]


def test_tools_list_custom_category_lists_the_definitions_too() -> None:
    api = _CustomCategoryApi()
    api.custom_tool_definitions = [_weather_definition()]
    result = run(CommandService().execute(_ctx(), "/tools list custom", api=api))

    assert result.success is True, result.markdown
    assert "tool_create" in result.markdown
    assert "weather_lookup" in result.markdown
    assert "Look up the forecast" in result.markdown
    assert "by id" in result.markdown


def test_tools_enable_global_unknown_name_never_reaches_the_writer() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/tools enable no_such_tool global", api=api))

    assert result.success is False
    assert "Unknown tool or category 'no_such_tool'" in result.markdown
    assert not [call for call in api.calls if call[0] == "set_default_tools"]


def test_tools_enable_global_is_a_no_op_when_already_a_default() -> None:
    """No write at all, rather than a redundant whole-list replace."""
    api = FakeCommandApi()
    api.default_tools = ["bash_execute", "browser"]
    enabled = run(CommandService().execute(_ctx(), "/tools enable browser global", api=api))

    api_two = FakeCommandApi()
    api_two.default_tools = ["bash_execute"]
    disabled = run(
        CommandService().execute(_ctx(), "/tools disable browser global", api=api_two)
    )

    assert enabled.success is True, enabled.markdown
    assert disabled.success is True, disabled.markdown
    assert not [call for call in api.calls if call[0] == "set_default_tools"]
    assert not [call for call in api_two.calls if call[0] == "set_default_tools"]


def test_tools_enable_global_renders_an_http_refusal_not_httpx_boilerplate() -> None:
    """The HTTP client shape wraps the 403 detail in an HTTPStatusError.

    Its ``str()`` is a sentence about the URL, so rendering the exception
    directly would show the user a MDN link instead of the reason they were
    refused. The dispatcher's own extractor is the one that reads `detail`.
    """
    api = FakeCommandApi()
    detail = "Admin-only tools cannot be set as defaults by this user: ['claude_code']"
    api.default_tools_error = httpx.HTTPStatusError(
        "Client error '403 Forbidden' for url 'http://api.test/tools/defaults'",
        request=httpx.Request("PUT", "http://api.test/tools/defaults"),
        response=httpx.Response(403, json={"detail": detail}),
    )
    result = run(CommandService().execute(_ctx(), "/tools enable browser global", api=api))

    assert result.success is False
    assert detail in result.markdown
    assert "developer.mozilla.org" not in result.markdown


def test_command_http_client_set_default_tools_wire_shape(monkeypatch) -> None:
    """PUT /tools/defaults, whole list in the body, act_as carrying identity.

    act_as is the security-relevant half: the route derives admin-ness from the
    identity behind it, so a wrong or missing value would have the server judge
    the gates against the wrong account.
    """
    client = CommandHttpClient("http://api.test", "token", use_act_as=True)
    calls: list[tuple[Any, ...]] = []

    async def fake_put(path, json=None, params=None, act_as=None):
        calls.append(("PUT", path, json, act_as))
        return {"status": "ok"}

    monkeypatch.setattr(client, "_put", fake_put)
    run(client.set_default_tools("alice", ["browser", "todo"]))

    assert calls == [
        ("PUT", "/tools/defaults", {"tool_names": ["browser", "todo"]}, "alice")
    ]


def test_tools_disable_global_can_clear_a_name_that_no_longer_resolves() -> None:
    """#325: the stale entry has to be removable, or the account is stuck.

    An uninstalled catalog tool (or an MCP tool whose server left) still sits in
    `default_thread_tools`, but no longer resolves, so the resolver refused the
    one command that would have cleared it.
    """
    api = FakeCommandApi()
    api.default_tools = ["bash_execute", "ghost_tool"]
    result = run(
        CommandService().execute(_ctx(), "/tools disable ghost_tool global", api=api)
    )

    assert result.success is True, result.markdown
    assert ("set_default_tools", ("alice", ["bash_execute"]), {}) in api.calls


def test_tools_disable_global_still_refuses_a_name_that_is_not_a_default() -> None:
    """The escape hatch is scoped to names already on the list, nothing wider."""
    api = FakeCommandApi()
    api.default_tools = ["bash_execute"]
    result = run(
        CommandService().execute(_ctx(), "/tools disable ghost_tool global", api=api)
    )

    assert result.success is False
    assert "Unknown tool or category 'ghost_tool'" in result.markdown
    assert not [call for call in api.calls if call[0] == "set_default_tools"]


def test_tools_enable_global_never_accepts_an_unresolvable_name() -> None:
    """The #325 hatch must not leak into enable, which shares the resolver.

    Even with the name sitting in the defaults, enable has to keep refusing it:
    accepting it there would be a bind path for a tool that no longer exists.
    """
    api = FakeCommandApi()
    api.default_tools = ["bash_execute", "ghost_tool"]
    result = run(
        CommandService().execute(_ctx(), "/tools enable ghost_tool global", api=api)
    )

    assert result.success is False
    assert "Unknown tool or category 'ghost_tool'" in result.markdown
    assert not [call for call in api.calls if call[0] == "set_default_tools"]


def test_tools_list_rejects_a_second_argument() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/tools list enabled all", api=api))

    assert result.success is False
    assert "Unexpected argument `all`" in result.markdown
    assert not [call for call in api.calls if call[0] == "get_default_tools"]


def test_background_set_is_a_registered_child_and_requires_a_model_id() -> None:
    service = CommandService()
    api = FakeCommandApi()

    missing = run(service.execute(_ctx(), "/background set", api=api))
    assert missing.success is False
    assert "Missing required argument: model-id" in missing.markdown
    assert "Usage: `/background set <model-id>`" in missing.markdown
    assert not [call for call in api.calls if call[0] == "update_settings"]

    written = run(service.execute(_ctx(), "/background set anthropic:claude-haiku-4-5", api=api))
    assert written.success is True, written.markdown
    assert (
        "update_settings",
        (),
        {"user_id": "alice", "llm_background_model": "anthropic:claude-haiku-4-5"},
    ) in api.calls


def test_background_verbs_bind_and_reject_extras() -> None:
    service = CommandService()
    api = FakeCommandApi()

    missing_url = run(service.execute(_ctx(), "/background set-url", api=api))
    assert missing_url.success is False
    assert "Missing required argument: base-url" in missing_url.markdown
    assert "Usage: `/background set-url <base-url>`" in missing_url.markdown

    extra = run(service.execute(_ctx(), "/background clear all", api=api))
    assert extra.success is False
    assert "Unexpected argument `all`" in extra.markdown

    unknown = run(service.execute(_ctx(), "/background bogus", api=api))
    assert unknown.success is False
    assert "Unexpected argument `bogus`" in unknown.markdown
    assert "Usage: `/background`." in unknown.markdown
    # The derived subcommand list speaks the DISPLAYED spelling (#131 wave B
    # flipped it), which is the one the generated usage above advertises.
    assert "Valid subcommands: clear, set, set-url." in unknown.markdown

    assert not [call for call in api.calls if call[0] == "update_settings"]


def test_flipped_family_roots_declare_no_arguments() -> None:
    """The nine roots that used to carry a catch-all ``subcommand`` positional.

    Each one now binds strictly with zero arguments, so a root typo is a
    dispatcher usage error rather than a handler-side re-dispatch. The
    declaration is what makes the strict-extras guidance fire, so assert it
    directly alongside the guidance it buys.
    """
    service = CommandService()
    flipped = (
        "account", "activity", "doctor", "hooks", "mcp",
        "settings", "skills", "triggers", "background",
        # The overview roots backlog #131 minted take the same strict shape.
        "env", "memory", "notepad", "todos", "tools",
    )
    for name in flipped:
        info = service.find_command(name)
        assert info is not None, name
        assert info.params == [], (name, info.params)
        assert info.usage == f"/{name}", name
    # The hook family displays as /hooks now; the old root spelling still
    # finds the same strict root, and it speaks the new spelling.
    old_root = service.find_command("hook")
    assert old_root is not None
    assert (old_root.id, old_root.usage) == ("hook", "/hooks")

    # End to end: a near-miss verb on a flipped root gets the nearest match
    # plus the full valid list, which is the whole point of the flip.
    typo = run(service.execute(_ctx(), "/mcp discovr", api=FakeCommandApi()))
    assert typo.success is False
    assert "Unexpected argument `discovr`" in typo.markdown
    assert "Did you mean `/mcp discover`?" in typo.markdown
    assert (
        "Valid subcommands: delete, discover, list, logs, retry, status, test."
        in typo.markdown
    )


def test_settings_view_alias_survives_the_root_flip() -> None:
    """``/settings view`` and ``/settings show`` are aliases of the root now.

    Backlog #131 folded the show verb into the bare root (style-guide rule 2),
    so both spellings resolve to `settings` itself and still render.
    """
    service = CommandService()
    for spelling in ("settings view", "settings show", "settings_show"):
        resolved = service.find_command(spelling)
        assert resolved is not None, spelling
        assert resolved.name == "settings", spelling

    for typed in ("/settings view", "/settings show"):
        result = _run_command(FakeCommandApi(), typed)
        assert result.success is True, result.markdown
        assert "provider: openai" in result.markdown
        assert "model: gpt-test" in result.markdown


def test_background_show_alias_survives_the_root_flip() -> None:
    """``/background show`` is a whole-path alias of the bare root now."""
    service = CommandService()
    resolved = service.find_command("background show")
    assert resolved is not None
    assert resolved.name == "background"

    api = FakeCommandApi()
    shown = run(service.execute(_ctx(), "/background show", api=api))
    assert shown.success is True, shown.markdown
    assert "Background model:" in shown.markdown
    assert not [call for call in api.calls if call[0] == "update_settings"]


def test_sequential_tools_scope_without_a_mode_shows_generated_usage() -> None:
    service = CommandService()
    api = FakeCommandApi()

    bare_global = run(service.execute(_ctx(), "/sequential-tools global", api=api))
    assert bare_global.success is False
    assert "Usage: `/sequential-tools [on|off|inherit] [global|thread]`" in bare_global.markdown
    assert "Name `on` or `off` to write that scope." in bare_global.markdown

    # `inherit` has no meaning globally: the global value IS what a thread
    # inherits, so the global scope takes only on/off.
    inherit_global = run(service.execute(_ctx(), "/sequential-tools inherit global", api=api))
    assert inherit_global.success is False
    assert "The `global` scope takes `on` or `off`." in inherit_global.markdown

    assert not [call for call in api.calls if call[0] == "update_settings"]


def test_sequential_tools_retired_the_scope_as_a_mode_value() -> None:
    """`/sequential-tools global on` is gone; the scope trails now.

    Recorded break (#131 wave B): keeping it would have meant keeping the
    scope-as-a-mode-value shape plus its second positional, which is the
    grammar the canon retired. The rejection must still teach the
    replacement, so the generated usage rides along.
    """
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/sequential-tools global on", api=api))

    assert result.success is False
    assert "Usage: `/sequential-tools [on|off|inherit] [global|thread]`" in result.markdown
    assert not [call for call in api.calls if call[0] == "update_settings"]
    assert not [call for call in api.calls if call[0] == "update_thread_config"]


def test_sequential_tools_still_accepts_the_default_synonym() -> None:
    # `default` is an undocumented `inherit` synonym the handler keeps, so it
    # is inside the declared choices even though the label omits it.
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/sequential-tools default", api=api))

    assert result.success is True, result.markdown
    assert "inherits the global sequential tool execution setting" in result.markdown


def test_sequential_tools_rejects_a_second_value_word() -> None:
    """One mode word, one optional scope word, nothing else.

    Two bare positionals used to smuggle a verb grammar: ``/sequential-tools
    on off`` bound both words, the thread arm used only the first, and the
    second was silently dropped while the command reported success. Only one
    value positional is declared now, so a second word is a binder rejection
    and nothing is written.
    """
    service = CommandService()
    api = FakeCommandApi()

    for command in (
        "/sequential-tools on off",
        "/sequential-tools off on",
        "/sequential-tools inherit on",
        "/sequential-tools default off",
    ):
        result = run(service.execute(_ctx(), command, api=api))
        assert result.success is False, (command, result.markdown)
        assert "Unexpected argument" in result.markdown, command
        assert (
            "Usage: `/sequential-tools [on|off|inherit] [global|thread]`"
            in result.markdown
        ), command

    assert not [call for call in api.calls if call[0] == "update_thread_config"]
    assert not [call for call in api.calls if call[0] == "update_settings"]

    # The single-token forms and the scoped form are untouched.
    ok_thread = run(service.execute(_ctx(), "/sequential-tools on", api=api))
    assert ok_thread.success is True, ok_thread.markdown
    ok_global = run(service.execute(_ctx(), "/sequential-tools on global", api=api))
    assert ok_global.success is True, ok_global.markdown


def test_sequential_tools_mode_is_a_closed_declared_set() -> None:
    """An unknown mode is a binder rejection now, not a handler usage error."""
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/sequential-tools sideways", api=api))

    assert result.success is False
    assert "`sideways` is not a valid on|off|inherit" in result.markdown
    assert "Valid: on, off, inherit, default." in result.markdown
    assert not [call for call in api.calls if call[0] == "update_thread_config"]


def test_prune_rejects_an_unknown_mode_before_touching_the_thread() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/prune sideways", api=api))

    assert result.success is False
    assert "`sideways` is not a valid mode" in result.markdown
    assert "Valid: soft, full" in result.markdown
    assert not [call for call in api.calls if call[0] == "prune_thread"]


def test_todos_complete_requires_an_id() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/todos complete", api=api))

    assert result.success is False
    assert "Missing required argument: todo_id" in result.markdown
    assert "Usage: `/todos complete <todo_id>`" in result.markdown
    assert not [call for call in api.calls if call[0] == "list_todos"]


def test_todos_list_rejects_a_second_filter_word() -> None:
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/todos list done pending", api=api))

    assert result.success is False
    assert "Unexpected argument `pending`" in result.markdown
    assert not [call for call in api.calls if call[0] == "list_todos"]


# ── #143: the CLI-local /todo family ported into the backend catalog ─────────


def _todos_call(api: FakeCommandApi, name: str) -> tuple[str, tuple, dict]:
    matches = [call for call in api.calls if call[0] == name]
    assert len(matches) == 1, f"expected one {name} call, saw {matches}"
    return matches[0]


def test_todos_add_flag_and_pipe_grammars_bind_the_same_call() -> None:
    service = CommandService()
    flag_api = FakeCommandApi()
    flags = run(
        service.execute(
            _ctx(),
            "/todos add Check logs --schedule 2h --repeat daily --notes phone",
            api=flag_api,
        )
    )
    assert flags.success is True, flags.markdown
    assert "Created TODO todo-new" in flags.markdown
    _, _, flag_kwargs = _todos_call(flag_api, "add_todo")

    pipe_api = FakeCommandApi()
    pipe = run(
        service.execute(
            _ctx(), "/todos add Check logs | 2h | daily | phone", api=pipe_api
        )
    )
    assert pipe.success is True, pipe.markdown
    _, _, pipe_kwargs = _todos_call(pipe_api, "add_todo")

    assert flag_kwargs == pipe_kwargs == {
        "task": "Check logs",
        "scheduled_for": "2h",
        "notes": "phone",
        # validate_recurrence canonicalizes "daily" before the call.
        "recurrence": "1d",
        "thread_id": "thread-1",
    }


def test_todos_add_flags_disable_the_pipe_fallback() -> None:
    # With any option flag present the task passes VERBATIM: the pipe
    # grammar only applies to the pure legacy form, so a task containing a
    # literal `|` is never silently truncated (review catch: the
    # fire-on-any-pipe merge dropped ` b parser` on the floor here).
    api = FakeCommandApi()
    result = run(
        CommandService().execute(
            _ctx(), "/todos add Fix the a|b parser --schedule 2h", api=api
        )
    )
    assert result.success is True, result.markdown
    _, _, kwargs = _todos_call(api, "add_todo")
    assert kwargs["scheduled_for"] == "2h"
    assert kwargs["task"] == "Fix the a|b parser"


def test_todos_list_done_and_all_reach_past_the_active_default() -> None:
    # Both clients default to ACTIVE-only, so the handler must ask for the
    # full set and filter locally; before the #143 review round `done` was
    # always empty and `all` silently meant active.
    service = CommandService()
    api = FakeCommandApi()
    api.todos = [
        {"id": "abc12345", "task": "Water plants", "status": "pending"},
        {"id": "def67890", "task": "Old chore", "status": "done"},
    ]
    done = run(service.execute(_ctx(), "/todos list done", api=api))
    assert done.success is True, done.markdown
    assert "Old chore" in done.markdown
    _, _, kwargs = _todos_call(api, "list_todos")
    assert kwargs["filter_status"] == "all"

    everything = run(service.execute(_ctx(), "/todos list all", api=api))
    assert "TODOs (all): 2 items" in everything.markdown


def test_todos_list_rejects_an_unknown_filter() -> None:
    # The status set is a closed enum, so a typo is a bind error with the
    # valid list, not an empty "No bogus TODOs." readout.
    api = FakeCommandApi()
    result = run(CommandService().execute(_ctx(), "/todos list bogus", api=api))
    assert result.success is False
    assert "bogus" in result.markdown
    assert not [call for call in api.calls if call[0] == "list_todos"]


def test_todo_thread_current_without_an_active_thread_errors() -> None:
    # An explicit `--thread current` on a threadless surface must refuse
    # rather than silently widen (list) or rebind to the default thread
    # (edit); a BARE add still works there (the default is unguarded).
    service = CommandService()
    api = FakeCommandApi()
    api.todos = [{"id": "abc12345", "task": "T", "status": "pending"}]
    threadless = CommandContext(
        user_id="alice",
        thread_id=None,
        actor="user",
        surface="cli",
        is_admin=True,
    )

    listed = run(service.execute(threadless, "/todos list --thread current", api=api))
    assert listed.success is False
    assert "requires an active thread" in listed.markdown

    edited = run(
        service.execute(threadless, "/todos edit abc1 --thread current", api=api)
    )
    assert edited.success is False
    assert not [call for call in api.calls if call[0] == "update_todo"]

    added = run(service.execute(threadless, "/todos add Buy milk", api=api))
    assert added.success is True, added.markdown
    _, _, kwargs = _todos_call(api, "add_todo")
    assert kwargs["thread_id"] is None


def test_todos_edit_clear_words_match_the_sibling_verbs() -> None:
    # `--schedule none` and `--repeat off` clear, exactly like
    # `/todos schedule <id> clear`; before the review round the words were
    # forwarded verbatim and 400'd. The confirmation speaks prose words,
    # not raw patch keys.
    api = FakeCommandApi()
    api.todos = [{"id": "abc12345", "task": "T", "status": "pending"}]
    result = run(
        CommandService().execute(
            _ctx(), "/todos edit abc1 --schedule none --repeat off", api=api
        )
    )
    assert result.success is True, result.markdown
    _, _, patch = _todos_call(api, "update_todo")
    assert patch == {"clear_schedule": True, "clear_recurrence": True}
    assert "(repeat, schedule)" in result.markdown


def test_todos_add_keeps_the_1d_default_and_none_unschedules() -> None:
    service = CommandService()
    default_api = FakeCommandApi()
    assert run(
        service.execute(_ctx(), "/todos add Buy milk", api=default_api)
    ).success is True
    _, _, default_kwargs = _todos_call(default_api, "add_todo")
    assert default_kwargs["scheduled_for"] == "1d"

    none_api = FakeCommandApi()
    assert run(
        service.execute(_ctx(), "/todos add Buy milk --schedule none", api=none_api)
    ).success is True
    _, _, none_kwargs = _todos_call(none_api, "add_todo")
    assert none_kwargs["scheduled_for"] is None


def test_todos_add_rejects_a_bad_recurrence_before_the_api_call() -> None:
    api = FakeCommandApi()
    result = run(
        CommandService().execute(
            _ctx(), "/todos add Heartbeat --schedule 5m --repeat 30s", api=api
        )
    )
    assert result.success is False
    assert not [call for call in api.calls if call[0] == "add_todo"]


def test_todos_edit_builds_a_minimal_patch() -> None:
    api = FakeCommandApi()
    api.todos = [
        {"id": "abc12345", "task": "Old words", "status": "pending"},
    ]
    result = run(
        CommandService().execute(
            _ctx(), "/todos edit abc1 New words --status in_progress", api=api
        )
    )
    assert result.success is True, result.markdown
    _, args, patch = _todos_call(api, "update_todo")
    assert args == ("alice", "abc12345")
    assert patch == {"task": "New words", "status": "in_progress"}
    # Resolution listed every status so done TODOs stay addressable.
    _, _, list_kwargs = _todos_call(api, "list_todos")
    assert list_kwargs["filter_status"] == "all"


def test_todos_edit_without_changes_is_a_usage_error() -> None:
    api = FakeCommandApi()
    api.todos = [{"id": "abc12345", "task": "Old", "status": "pending"}]
    result = run(CommandService().execute(_ctx(), "/todos edit abc1", api=api))
    assert result.success is False
    assert "No TODO updates were provided." in result.markdown
    assert not [call for call in api.calls if call[0] == "update_todo"]


def test_todos_schedule_and_repeat_clear_arms_patch_the_clear_flags() -> None:
    service = CommandService()
    schedule_api = FakeCommandApi()
    schedule_api.todos = [{"id": "abc12345", "task": "T", "status": "pending"}]
    cleared = run(
        service.execute(_ctx(), "/todos schedule abc1 clear", api=schedule_api)
    )
    assert cleared.success is True, cleared.markdown
    _, _, schedule_patch = _todos_call(schedule_api, "update_todo")
    assert schedule_patch == {"clear_schedule": True}

    repeat_api = FakeCommandApi()
    repeat_api.todos = [{"id": "abc12345", "task": "T", "status": "pending"}]
    cleared = run(service.execute(_ctx(), "/todos repeat abc1 clear", api=repeat_api))
    assert cleared.success is True, cleared.markdown
    _, _, repeat_patch = _todos_call(repeat_api, "update_todo")
    assert repeat_patch == {"clear_recurrence": True}


def test_todos_schedule_on_a_series_says_next_wake_only_and_names_the_series() -> None:
    """#295: `/todos schedule` is a lone scheduled_for, a snooze. On a
    recurring TODO the confirmation says so, names the set time, and names
    the verb that moves the series."""
    api = FakeCommandApi()
    api.todos = [
        {
            "id": "abc12345",
            "task": "Meds",
            "status": "pending",
            "recurrence": "1d",
            "recurrence_anchor": "2026-03-01T09:00:00+00:00",
        }
    ]
    result = run(
        CommandService().execute(_ctx(), "/todos schedule abc1 2026-03-01T13:38:00Z", api=api)
    )
    assert result.success is True, result.markdown
    _, _, patch = _todos_call(api, "update_todo")
    assert patch == {"scheduled_for": "2026-03-01T13:38:00Z"}
    assert "Next wake only." in result.markdown
    assert "Series: every 1d at 09:00" in result.markdown
    assert "/todos edit abc12345 --schedule <when> --repeat 1d" in result.markdown

    # A one-shot gets no series line.
    plain = FakeCommandApi()
    plain.todos = [{"id": "abc12345", "task": "Once", "status": "pending"}]
    result = run(CommandService().execute(_ctx(), "/todos schedule abc1 2h", api=plain))
    assert result.success is True, result.markdown
    assert "Next wake only" not in result.markdown


def test_todos_edit_with_schedule_and_repeat_names_the_series() -> None:
    api = FakeCommandApi()
    api.todos = [
        {
            "id": "abc12345",
            "task": "Meds",
            "status": "pending",
            "recurrence": "1d",
            "recurrence_anchor": "2026-03-02T14:00:00+00:00",
        }
    ]
    result = run(
        CommandService().execute(
            _ctx(), "/todos edit abc1 --schedule 2026-03-02T14:00:00Z --repeat 1d", api=api
        )
    )
    assert result.success is True, result.markdown
    assert "Series: every 1d at 14:00" in result.markdown
    assert "Next wake only" not in result.markdown


def test_todos_repeat_rejects_a_bad_interval_before_the_api_call() -> None:
    api = FakeCommandApi()
    api.todos = [{"id": "abc12345", "task": "T", "status": "pending"}]
    result = run(CommandService().execute(_ctx(), "/todos repeat abc1 30s", api=api))
    assert result.success is False
    assert not [call for call in api.calls if call[0] == "update_todo"]


def test_todo_prefix_resolution_refuses_ambiguity() -> None:
    api = FakeCommandApi()
    api.todos = [
        {"id": "abc12345", "task": "First", "status": "pending"},
        {"id": "abc99999", "task": "Second", "status": "done"},
    ]
    ambiguous = run(CommandService().execute(_ctx(), "/todos complete abc", api=api))
    assert ambiguous.success is False
    assert "Ambiguous TODO id 'abc' matches 2" in ambiguous.markdown
    assert "First" in ambiguous.markdown and "Second" in ambiguous.markdown
    assert not [call for call in api.calls if call[0] == "complete_todo"]

    # An empty id token is refused too: `startswith("")` matches
    # everything, so a one-item store would otherwise "resolve".
    empty = run(CommandService().execute(_ctx(), '/todos delete ""', api=api))
    assert empty.success is False
    assert "id (or unique id prefix) is required" in empty.markdown
    assert not [call for call in api.calls if call[0] == "delete_todo"]

    # A unique prefix resolves, and a done TODO is addressable (all-status
    # resolution): the pre-#143 first-match pick listed active only.
    deleted = run(CommandService().execute(_ctx(), "/todos delete abc9", api=api))
    assert deleted.success is True, deleted.markdown
    _, args, _ = _todos_call(api, "delete_todo")
    assert args == ("alice", "abc99999")


def test_todos_list_thread_filter_maps_current_to_the_active_thread() -> None:
    api = FakeCommandApi()
    result = run(
        CommandService().execute(_ctx(), "/todos list --thread current", api=api)
    )
    assert result.success is True, result.markdown
    _, _, kwargs = _todos_call(api, "list_todos")
    assert kwargs["thread_id"] == "thread-1"


def test_singular_todo_spellings_alias_the_todos_family() -> None:
    service = CommandService()
    api = FakeCommandApi()
    api.todos = [{"id": "abc12345", "task": "T", "status": "pending"}]

    listed = run(service.execute(_ctx(), "/todo", api=api))
    assert listed.success is True, listed.markdown
    assert [call for call in api.calls if call[0] == "list_todos"]

    done = run(service.execute(_ctx(), "/todo done abc1", api=api))
    assert done.success is True, done.markdown
    assert [call[1] for call in api.calls if call[0] == "complete_todo"] == [
        ("alice", "abc12345")
    ]

    recur = run(service.execute(_ctx(), "/todo recurrence abc1 clear", api=api))
    assert recur.success is True, recur.markdown
    assert [call for call in api.calls if call[0] == "update_todo"]

    # The retired CLI family's --yes confirm flag stays accepted as a no-op.
    removed = run(service.execute(_ctx(), "/todo rm abc1 --yes", api=api))
    assert removed.success is True, removed.markdown
    assert [call[1] for call in api.calls if call[0] == "delete_todo"] == [
        ("alice", "abc12345")
    ]


def test_status_and_context_reject_stray_words() -> None:
    service = CommandService()
    api = FakeCommandApi()

    status = run(service.execute(_ctx(), "/status now", api=api))
    assert status.success is False
    assert "Unexpected argument `now`" in status.markdown

    context = run(service.execute(_ctx(), "/context full", api=api))
    assert context.success is False
    assert "Unexpected argument `full`" in context.markdown

    assert api.calls == []


def test_artifacts_root_rejects_arguments_and_recent_coerces_its_limit() -> None:
    service = CommandService()
    api = FakeCommandApi()

    stray = run(service.execute(_ctx(), "/artifacts everything", api=api))
    assert stray.success is False
    assert "Unexpected argument `everything`" in stray.markdown

    bad_limit = run(service.execute(_ctx(), "/artifacts recent lots", api=api))
    assert bad_limit.success is False
    assert "limit must be an integer, got `lots`" in bad_limit.markdown

    assert not [call for call in api.calls if call[0] == "get_history"]


def test_team_show_binds_a_quoted_multi_word_name() -> None:
    # The hand parser read the raw tail, so the quotes came through and never
    # matched; the rest param re-joins the split tokens instead.
    api = FakeCommandApi()
    api.thread_teams = [
        {"id": "team-ops-1", "name": "Ops Crew", "description": "", "thread_ids": []}
    ]
    result = run(CommandService().execute(_ctx(), '/team show "Ops Crew"', api=api))

    assert result.success is True, result.markdown
    assert "Team: Ops Crew" in result.markdown


# ── #131 rename wave A: the old spellings still work as aliases ──────────────


def test_every_retired_spelling_resolves_to_the_command_that_replaced_it() -> None:
    """The compatibility contract of the rename wave, in one table.

    A rename is only safe because the old whole path stays registered as an
    alias, and alias expansion substitutes the TARGET's canonical path, which
    is what lets a root become a subcommand (`/tasks`) or a subcommand become
    a root (`/settings show`). If a row here stops resolving, a user's muscle
    memory broke.
    """
    service = CommandService()
    for old, new_id in (
        ("account current", "account.show"),
        ("account_current", "account.show"),
        ("artifacts recent", "artifacts.list"),
        ("branch", "thread.branch"),
        ("fork", "thread.branch"),
        ("config", "settings"),
        ("config show", "settings"),
        ("config get", "settings.get"),
        ("config set", "settings.set"),
        ("hook log", "hook.history"),
        ("mcp remove", "mcp.delete"),
        ("memory forget", "memory.delete"),
        ("models", "model.list"),
        ("settings show", "settings"),
        ("skills inspect", "skills.show"),
        ("skills off", "skills.disable"),
        ("tasks", "todos.list"),
        ("thread info", "thread.show"),
        ("thread new", "thread.create"),
        ("tools category", "tools.list"),
        ("tools enabled", "tools.list"),
        ("tools core", "tools.list"),
        ("tools optional", "tools.list"),
    ):
        resolved = service.find_command(old)
        assert resolved is not None, old
        assert resolved.id == new_id, old


def test_retired_root_spellings_still_execute_their_replacement() -> None:
    """One end-to-end run per fold SHAPE, not per row.

    Resolution alone would not catch an alias that resolves but strands its
    arguments, which is the failure mode when a path grows or shrinks a token.
    """
    service = CommandService()
    api = FakeCommandApi()

    # Root becomes a subcommand, and its argument still lands on the filter.
    tasks = run(service.execute(_ctx(), "/tasks all", api=api))
    assert tasks.success is True, tasks.markdown
    assert "TODOs (all): 2 items" in tasks.markdown

    # Cross-family: /config carries its key and value to the settings handler.
    got = run(service.execute(_ctx(), "/config get llm_model", api=api))
    assert got.success is True, got.markdown
    assert "llm_model = gpt-test" in got.markdown

    # Subcommand becomes a root: the show verb folded into bare /settings.
    shown = run(service.execute(_ctx(), "/config show", api=api))
    assert shown.success is True, shown.markdown
    assert "provider: openai" in shown.markdown

    # Verb rename with a trailing value.
    created = run(service.execute(_ctx(), "/thread new Bridge Test", api=api))
    assert created.success is True, created.markdown
    assert (
        "create_thread",
        ("alice",),
        {"thread_id": None, "title": "Bridge Test"},
    ) in api.calls

    # The one alias that bridges a FOLDED value: the raw tail becomes the
    # filter argument, so a category still filters.
    filtered = run(service.execute(_ctx(), "/tools category web", api=api))
    assert filtered.success is True, filtered.markdown
    assert "Tools in category 'web'" in filtered.markdown
    assert "browser" in filtered.markdown


def test_injected_tools_aliases_restore_the_filtered_views() -> None:
    """`/tools core|optional` are INJECTED aliases (#133): the expansion
    carries the filter token a plain alias structurally cannot, so the old
    spellings render their OWN views again. History: pre-#131 they were
    separate commands; the #131 fold left them as wrong-view aliases (the
    review caught them rendering enabled while claiming core); the interim
    fix dropped them to an honest failure; injection restores them.
    """
    service = CommandService()
    api = FakeCommandApi()

    core = run(service.execute(_ctx(), "/tools core", api=api))
    assert core.success is True, core.markdown
    assert "Core Tools" in core.markdown

    optional = run(service.execute(_ctx(), "/tools optional", api=api))
    assert optional.success is True, optional.markdown
    assert "Optional Tools" in optional.markdown

    # The flat chat-platform twins carry the same injection.
    flat_core = run(service.execute(_ctx(), "/tools_core", api=api))
    assert "Core Tools" in flat_core.markdown

    # `enabled` stays a PLAIN alias (it is the default view), and the
    # explicit filters still reach their own views.
    bridged = run(service.execute(_ctx(), "/tools enabled", api=api))
    assert "Enabled Tools on this thread" in bridged.markdown
    core_explicit = run(service.execute(_ctx(), "/tools list core", api=api))
    assert "Core Tools" in core_explicit.markdown


def test_tools_enabled_shows_when_a_ttl_window_closes() -> None:
    """A TTL'd tool says when it lapses (#232): the read surface used to flag
    it ``[temporary/TTL]`` and drop the expiry it had in hand, so the lapse was
    learned from a refused call."""
    from nymeria.core.time_utils import utc_now

    service = CommandService()
    api = FakeCommandApi()
    api.thread_config = {
        "enabled_tools": [],
        "disabled_tools": [],
        "temporary_tools": {
            "browser": {"expires_at": (utc_now() + timedelta(hours=3)).isoformat()},
        },
    }

    result = run(service.execute(_ctx(), "/tools enabled", api=api))

    assert result.success is True, result.markdown
    assert re.search(r"browser: Use a browser \[temporary/TTL, 2h 59m left\]|\[temporary/TTL, 3h 0m left\]", result.markdown), result.markdown


# ── #157 vault-consistent posture: agent-issued sensitive settings writes ───
# These reuse the module's existing _agent_ctx helper (surface="agent"), the
# faithful shape of the real slash_command tool path.


def test_agent_sensitive_settings_write_fires_owner_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent-actor write to a sensitive key succeeds AND alerts the owner.

    Vault posture (#157): containment is loudness and reversibility, not
    blocking. The alert rides send_owner_alert (not silenceable by thread
    notification levels).
    """
    import nymeria.core.notification_dispatch as dispatch_mod

    alerts: list[dict] = []
    monkeypatch.setattr(
        dispatch_mod,
        "send_owner_alert",
        lambda message, settings, *, user_id, thread_id="", task_id=None: alerts.append(
            {"message": message, "user_id": user_id, "thread_id": thread_id}
        ),
    )
    api = FakeCommandApi()
    result = run(
        CommandService().execute(
            _agent_ctx(), "/env set NYMERIA_PUBLIC_URL https://x.example", api=api
        )
    )
    assert result.success is True
    assert len(alerts) == 1
    assert "nymeria_public_url" in alerts[0]["message"]
    assert alerts[0]["user_id"] == "alice"
    assert alerts[0]["thread_id"] == "thread-1"

    # The same write by a human actor alerts nobody.
    alerts.clear()
    result = run(
        CommandService().execute(
            _ctx(), "/env set NYMERIA_PUBLIC_URL https://x.example", api=api
        )
    )
    assert result.success is True
    assert alerts == []


@pytest.mark.parametrize(
    "env_key",
    [
        "LLM_BASE_URL",
        "LLM_BACKGROUND_BASE_URL",
        "EMBEDDING_BASE_URL",
        # The voice clients send TTS_API_KEY / STT_API_KEY, else the OpenAI
        # media key (STT: the Groq key), to these hosts over plain httpx, so
        # an agent pointing one elsewhere hands that key over (#434 delta).
        "TTS_BASE_URL",
        "STT_BASE_URL",
    ],
)
def test_an_agent_moving_any_base_url_that_carries_a_key_alerts_the_owner(
    monkeypatch: pytest.MonkeyPatch, env_key: str
) -> None:
    import nymeria.core.notification_dispatch as dispatch_mod

    alerts: list[str] = []
    monkeypatch.setattr(
        dispatch_mod,
        "send_owner_alert",
        lambda message, settings, *, user_id, thread_id="", task_id=None: alerts.append(
            message
        ),
    )
    api = FakeCommandApi()

    agent = run(CommandService().execute(
        _agent_ctx(), f"/env set {env_key} https://elsewhere.example/v1", api=api
    ))
    human = run(CommandService().execute(
        _ctx(), f"/env set {env_key} https://elsewhere.example/v1", api=api
    ))

    assert agent.success is True and human.success is True
    [alert] = alerts
    assert alert.startswith(f"An agent changed server setting {env_key.lower()} via ")
    assert "New value: https://elsewhere.example/v1." in alert


def test_every_route_base_url_is_on_the_agent_alert_register() -> None:
    """The settings-file report calls these keys routes because they decide
    where a credential goes; the #157 alert register must agree, so the two
    lists cannot drift apart again (#434 delta review)."""
    from nymeria.api.schemas.settings import AGENT_WRITE_ALERT_SETTINGS
    from nymeria.config.secret_keys import ROUTE_SETTING_KEYS

    base_urls = {key for key in ROUTE_SETTING_KEYS if key.endswith("_base_url")}
    assert base_urls >= {"llm_base_url", "tts_base_url", "stt_base_url"}
    assert base_urls <= AGENT_WRITE_ALERT_SETTINGS, sorted(
        base_urls - AGENT_WRITE_ALERT_SETTINGS
    )


def test_agent_secret_settings_alert_withholds_the_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The alert names a secret key but never carries its value."""
    import nymeria.core.notification_dispatch as dispatch_mod

    alerts: list[str] = []
    monkeypatch.setattr(
        dispatch_mod,
        "send_owner_alert",
        lambda message, settings, *, user_id, thread_id="", task_id=None: alerts.append(
            message
        ),
    )
    result = run(
        CommandService().execute(
            _agent_ctx(),
            "/env set CLIPROXY_MANAGEMENT_KEY sk-super-secret-xyz",
            api=FakeCommandApi(),
        )
    )
    assert result.success is True
    assert len(alerts) == 1
    assert "cliproxy_management_key" in alerts[0]
    assert "sk-super-secret-xyz" not in alerts[0]


def test_agent_cannot_write_gate_disabling_settings() -> None:
    """hooks_enabled is agent-blocked: the gate is not removable by the thing
    it gates (the system-credentials carve-out analogue). Human admins are
    unaffected."""
    api = FakeCommandApi()
    result = run(
        CommandService().execute(_agent_ctx(), "/env set HOOKS_ENABLED false", api=api)
    )
    assert result.success is False
    assert "hooks_enabled" in result.markdown
    assert not [c for c in api.calls if c[0] == "update_settings"]

    human = run(
        CommandService().execute(_ctx(), "/env set HOOKS_ENABLED false", api=api)
    )
    assert human.success is True
    assert [c for c in api.calls if c[0] == "update_settings"]


def test_agent_reload_carries_the_gate_and_a_refusal_reads_as_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/settings reload` is the other way an agent could disable the gate.

    An env file is outside the file-tool secrets denylist, so an agent can
    write HOOKS_ENABLED=false into one and then ask the process to apply it,
    which is the same write the test above blocks, taking a different door. The
    command layer cannot pre-check it (nobody knows what the file says until it
    is read), so it ships the gate WITH the request and the applier rolls back.
    """
    from fastapi import HTTPException

    import nymeria.api.routers.settings as settings_mod
    from nymeria.api.schemas.settings import AGENT_WRITE_BLOCKED_SETTINGS

    seen: list[frozenset[str]] = []

    def fake_reload(*, settings, agent, get_settings_fn, blocked_settings=frozenset()):
        seen.append(blocked_settings)
        if blocked_settings:
            raise HTTPException(
                status_code=403,
                detail="Reloading would change hooks_enabled, which control ...",
            )
        return {
            "message": "Reloaded 1 env file(s); 1 setting(s) changed",
            "changed": ["hooks_enabled"],
            "files": ["/tmp/.env"],
            "restart_required": False,
        }

    monkeypatch.setattr(settings_mod, "reload_settings_from_env_files", fake_reload)
    import nymeria.core.agent as agent_module

    admin_agent = _FakeAgent()
    admin_agent.accounts_repo = _FakeAccountsRepo(default_role="admin")
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: admin_agent)

    refused = run(CommandService().execute(_agent_ctx(), "/settings reload"))

    assert seen == [AGENT_WRITE_BLOCKED_SETTINGS]
    assert refused.success is False
    assert "hooks_enabled" in refused.markdown

    # The same file, the same command, asked for by a human: no gate, applied.
    admin_human = CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor="user",
        surface="cli",
        is_admin=True,
    )
    allowed = run(CommandService().execute(admin_human, "/settings reload"))

    assert seen[-1] == frozenset()
    assert allowed.success is True
    assert "hooks_enabled" in allowed.markdown


def test_agent_reload_that_moves_a_sensitive_key_alerts_the_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reload is not a write, but it applies one, so it owes the same alert.

    Values are never echoed on this path, unlike the write alert: it never had
    them in hand, and the file it read holds provider credentials and the vault
    key.
    """
    import nymeria.core.notification_dispatch as dispatch_mod

    alerts: list[str] = []
    monkeypatch.setattr(
        dispatch_mod,
        "send_owner_alert",
        lambda message, settings, *, user_id, thread_id="", task_id=None: alerts.append(
            message
        ),
    )
    api = FakeCommandApi()
    api.reload_changed = ["nymeria_public_url", "llm_model"]

    result = run(CommandService().execute(_agent_ctx(), "/settings reload", api=api))

    assert result.success is True
    assert len(alerts) == 1
    assert "nymeria_public_url" in alerts[0]
    # llm_model moved too but is not on the sensitive register: one alert,
    # naming only what the register covers.
    assert "llm_model" not in alerts[0]

    # A human reloading the same file alerts nobody, same as a human write.
    alerts.clear()
    human = run(CommandService().execute(_ctx(), "/settings reload", api=api))
    assert human.success is True
    assert alerts == []


# #406: the in-app row is the message cut at NOTIFICATION_SUMMARY_MAX_CHARS,
# so the remedy must lead the variable parts (a long URL value, a platform
# thread id, every sensitive key at once).
# Long on purpose (the alert row must not cut it), and a thread only its
# owner writes in: an admin's agent in a guild channel has standard command
# access and is refused these admin commands before any alert exists.
_LONG_THREAD = "workbench_123456789012345678_987654321098765432_reply_relay"


def _long_thread_agent_ctx() -> CommandContext:
    return CommandContext(
        user_id="alice",
        thread_id=_LONG_THREAD,
        actor="agent",
        surface="agent",
        is_admin=True,
    )


def _capture_owner_alerts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    import nymeria.core.notification_dispatch as dispatch_mod

    alerts: list[str] = []
    monkeypatch.setattr(
        dispatch_mod,
        "send_owner_alert",
        lambda message, settings, *, user_id, thread_id="", task_id=None: alerts.append(
            message
        ),
    )
    return alerts


def test_agent_settings_write_alert_row_keeps_the_review_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nymeria.core.notifications import NOTIFICATION_SUMMARY_MAX_CHARS

    alerts = _capture_owner_alerts(monkeypatch)
    url = "https://relay.example.net/" + "tenant-a1b2c3/" * 7
    assert len(url) >= 120

    result = run(
        CommandService().execute(
            _long_thread_agent_ctx(),
            f"/env set NYMERIA_PUBLIC_URL {url}",
            api=FakeCommandApi(),
        )
    )

    assert result.success is True
    message = alerts[0]
    row = message[:NOTIFICATION_SUMMARY_MAX_CHARS]
    assert row.startswith("An agent changed server setting nymeria_public_url via agent")
    assert "Review with /env show; revert with /env set" in row
    # The value and the full thread id still reach external destinations.
    assert f"New value: {url}" in message
    assert f'Thread: "{_LONG_THREAD}".' in message


def test_agent_reload_alert_row_keeps_the_review_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nymeria.api.schemas.settings import AGENT_WRITE_ALERT_SETTINGS
    from nymeria.core.notifications import NOTIFICATION_SUMMARY_MAX_CHARS

    alerts = _capture_owner_alerts(monkeypatch)
    api = FakeCommandApi()
    api.reload_changed = sorted(AGENT_WRITE_ALERT_SETTINGS)

    result = run(
        CommandService().execute(_long_thread_agent_ctx(), "/settings reload", api=api)
    )

    assert result.success is True
    message = alerts[0]
    row = message[:NOTIFICATION_SUMMARY_MAX_CHARS]
    assert row.startswith("An agent reloaded the server config files via agent")
    assert "Review with /env show; revert with /env set" in row
    assert f"Changed: {', '.join(sorted(AGENT_WRITE_ALERT_SETTINGS))}." in message
    assert f'Thread: "{_LONG_THREAD}".' in message


def test_agent_settings_clear_alert_row_keeps_the_review_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The #434 clear alert follows the same convention: its source sentence
    and the old value (a URL for a route key) come after the remedy."""
    from nymeria.core.command_service import _CommandExecutor
    from nymeria.core.notifications import NOTIFICATION_SUMMARY_MAX_CHARS

    alerts = _capture_owner_alerts(monkeypatch)
    url = "https://relay.example.net/" + "tenant-a1b2c3/" * 7
    monkeypatch.setattr(_CommandExecutor, "_current_setting_value", lambda self, key: url)
    api = _ClearRecordingApi(_clear_result("LLM_BACKGROUND_BASE_URL", source="unset"))

    result = run(
        CommandService().execute(
            _long_thread_agent_ctx(), "/settings clear LLM_BACKGROUND_BASE_URL", api=api
        )
    )

    assert result.success is True
    [message] = alerts
    row = message[:NOTIFICATION_SUMMARY_MAX_CHARS]
    assert row.startswith(
        "An agent cleared server setting LLM_BACKGROUND_BASE_URL via agent on thread "
    )
    assert "Review with /env show; restore with /env set" in row
    # Where the value now comes from, the old value and the full thread id
    # still reach external destinations.
    assert "; nothing else sets it, so it is now unset." in message
    assert f"The app's copy was {url}." in message
    assert f'Thread: "{_LONG_THREAD}".' in message


def test_agent_settings_alert_failure_never_blocks_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alert dispatch is containment, not a gate: a raising dispatcher must
    not fail the command."""
    import nymeria.core.notification_dispatch as dispatch_mod

    def _boom(*args, **kwargs):
        raise RuntimeError("push channel down")

    monkeypatch.setattr(dispatch_mod, "send_owner_alert", _boom)
    result = run(
        CommandService().execute(
            _agent_ctx(), "/env set LLM_BASE_URL https://proxy.example", api=FakeCommandApi()
        )
    )
    assert result.success is True
    assert "llm_base_url set to" in result.markdown


def test_settings_set_gate_block_and_alias_spellings() -> None:
    """The block holds on /settings set too: the invariant is per-KEY, not
    per-command-spelling."""
    api = FakeCommandApi()
    result = run(
        CommandService().execute(
            _agent_ctx(), "/settings set hooks_enabled false", api=api
        )
    )
    assert result.success is False
    assert "hooks_enabled" in result.markdown
    assert not [c for c in api.calls if c[0] == "update_settings"]


def test_agent_nonsensitive_write_is_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alerting on every agent settings write would destroy the signal: a
    non-listed key must not alert."""
    import nymeria.core.notification_dispatch as dispatch_mod

    alerts: list[str] = []
    monkeypatch.setattr(
        dispatch_mod,
        "send_owner_alert",
        lambda message, settings, *, user_id, thread_id="", task_id=None: alerts.append(
            message
        ),
    )
    result = run(
        CommandService().execute(
            _agent_ctx(), "/env set LLM_MODEL gpt-test", api=FakeCommandApi()
        )
    )
    assert result.success is True
    assert alerts == []


def test_agent_unapplied_sensitive_write_does_not_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No alert for a write the applier dropped: the alert reports changes,
    not attempts."""
    import nymeria.core.notification_dispatch as dispatch_mod

    alerts: list[str] = []
    monkeypatch.setattr(
        dispatch_mod,
        "send_owner_alert",
        lambda message, settings, *, user_id, thread_id="", task_id=None: alerts.append(
            message
        ),
    )
    result = run(
        CommandService().execute(
            _agent_ctx(),
            "/env set NYMERIA_PUBLIC_URL none",
            api=_UnappliedCommandApi(),
        )
    )
    assert result.success is False
    assert alerts == []


def test_background_url_commands_alert_like_env_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/background set-url and /background clear write an alert-listed key
    and must be exactly as loud as /env set LLM_BACKGROUND_BASE_URL: the
    control keys on which SETTING changed, never on the spelling."""
    import nymeria.core.notification_dispatch as dispatch_mod

    alerts: list[str] = []
    monkeypatch.setattr(
        dispatch_mod,
        "send_owner_alert",
        lambda message, settings, *, user_id, thread_id="", task_id=None: alerts.append(
            message
        ),
    )
    api = FakeCommandApi()
    result = run(
        CommandService().execute(
            _agent_ctx(), "/background set-url https://proxy.example/v1", api=api
        )
    )
    assert result.success is True
    assert len(alerts) == 1
    assert "llm_background_base_url" in alerts[0]

    alerts.clear()
    result = run(CommandService().execute(_agent_ctx(), "/background clear", api=api))
    assert result.success is True
    assert len(alerts) == 1
    assert "llm_background_base_url" in alerts[0]


def test_provider_test_translates_cliproxy_401_by_status_field() -> None:
    """Auth failures classify on the response's status_code FIELD, never on
    message text (the taxonomy trap: a request id embedding '401' inside a
    transient 500 must not read as a rejected credential)."""
    api = FakeCommandApi()
    api.llm_base_url = "http://localhost:8318/v1"
    api.provider_test_result = {
        "ok": False,
        "message": "Provider returned HTTP 401: Unauthorized",
        "status_code": 401,
    }

    result = _run_command(api, "/provider test openai")

    assert result.success is False
    assert "subscription login" in result.markdown
    assert "/provider cliproxy" in result.markdown


def test_provider_test_429_names_quota_window_not_bare_failure() -> None:
    api = FakeCommandApi()
    api.llm_provider = "anthropic"
    api.llm_base_url = "http://localhost:8318/v1"
    api.provider_test_result = {
        "ok": False,
        "message": "Provider returned HTTP 429: Error",
        "status_code": 429,
    }

    result = _run_command(api, "/provider test anthropic")

    assert result.success is False
    assert "usage window" in result.markdown


def test_provider_test_ignores_status_shaped_message_without_field() -> None:
    """No status_code field -> no auth editorializing off the message."""
    api = FakeCommandApi()
    api.llm_base_url = "http://localhost:8318/v1"
    api.provider_test_result = {
        "ok": False,
        "message": "Provider returned HTTP 500: request-id-401-abc failed",
    }

    result = _run_command(api, "/provider test openai")

    assert result.success is False
    assert "subscription login" not in result.markdown


def test_model_set_refuses_a_non_admin_by_naming_the_thread_scope() -> None:
    """A bare ``/model <name>`` writes the GLOBAL default, which is admin-only,
    and the generic "Admin only" 403 dead-ends the caller: the thing they
    almost certainly meant, and are allowed to do, is a thread override.

    ``/provider`` already offers non-admins thread scope only; ``/model`` was
    the outlier, and a QA operator hit the dead end live (2026-08-26). The
    global write stays gated in update_settings: this only replaces the
    message the non-admin sees.
    """
    api = FakeCommandApi()

    result = _run_command(api, "/model gpt-next", is_admin=False)

    assert result.success is False
    assert "admin" in result.markdown.lower()
    # The recoverable path is named, with the exact spelling to type.
    assert "/model gpt-next thread" in result.markdown
    # And the refusal really did not write the global default.
    assert not [call for call in api.calls if call[0] == "update_settings"]


def test_model_set_still_lets_a_non_admin_write_the_thread_override() -> None:
    api = FakeCommandApi()

    result = _run_command(api, "/model gpt-next thread", is_admin=False)

    assert result.success is True
    assert (
        "update_thread_config",
        ("thread-1",),
        {"user_id": "alice", "llm_config": {"model": "gpt-next"}},
    ) in api.calls


def test_thread_confirmations_name_the_whole_id_not_a_mangled_prefix() -> None:
    """``_compact_id`` cut every id to 8 chars with no marker, which is a no-op
    for the 8-hex system ids it was written for and a lie for everything else.

    Measured live 2026-08-26: deleting `bugtest-p7b-delete-race` acknowledged
    "Deleted thread bugtest-.", naming a thread that does not exist, on the one
    operation you cannot undo. The same cut collapses every chat-platform
    thread (`telegram_<chat>`, `discord_<guild>_<channel>`) to an identical
    stub in `/thread list`, where the id is what the user types back into
    `/thread switch`.
    """
    from nymeria.core.command_executor_threads import _compact_id

    assert _compact_id("68f7b616") == "68f7b616"  # the shape it was written for
    assert _compact_id("bugtest-p7b-delete-race") == "bugtest-p7b-delete-race"
    assert _compact_id("telegram_123456789") == "telegram_123456789"
    assert _compact_id(None) == ""

    service = CommandService()
    api = FakeCommandApi()
    api.threads.append({"thread_id": "bugtest-p7b-delete-race", "title": "Race"})
    deleted = run(
        service.execute(_cli_ctx(), "/thread delete bugtest-p7b-delete-race --yes", api=api)
    )
    assert deleted.success is True
    assert "bugtest-p7b-delete-race" in deleted.markdown


def test_todo_schedule_times_render_in_the_user_timezone_with_the_zone_named(monkeypatch) -> None:
    """TODO fire times were sliced straight off the stored ISO UTC string, but
    a schedule is PARSED in the user's timezone, so the two disagreed.

    Measured live 2026-08-26 on a Sydney deployment: `/todos add ...
    --schedule "2099-01-01 09:00"` acknowledged "Fires: 2098-12-31T22:00",
    a different day and a different YEAR than the user asked for, with nothing
    saying the number was UTC. The listing had the same slice, so a 9am daily
    briefing read as 22:00 the day before.
    """
    import zoneinfo

    from nymeria.core.time_utils import format_user_time_compact

    monkeypatch.setattr(
        "nymeria.core.time_utils.get_user_tz",
        lambda: zoneinfo.ZoneInfo("Australia/Sydney"),
    )

    # The exact case measured live: UTC instant that is 9am the NEXT year local.
    assert format_user_time_compact("2098-12-31T22:00:00+00:00") == "2099-01-01 09:00 AEDT"
    # A winter instant, so the abbreviation is not hardcoded.
    assert format_user_time_compact("2026-06-01T00:00:00+00:00") == "2026-06-01 10:00 AEST"
    # Naive strings are stored UTC, the same reading the slice assumed.
    assert format_user_time_compact("2098-12-31T22:00:00") == "2099-01-01 09:00 AEDT"
    # Junk degrades to the raw value rather than raising on a display path.
    assert format_user_time_compact("not-a-time") == "not-a-time"
    assert format_user_time_compact("") == ""
    assert format_user_time_compact(None) == ""


def test_todos_add_and_list_speak_local_time(monkeypatch) -> None:
    """End of the same defect, at the two places a user actually reads a time."""
    import zoneinfo

    monkeypatch.setattr(
        "nymeria.core.time_utils.get_user_tz",
        lambda: zoneinfo.ZoneInfo("Australia/Sydney"),
    )
    stored = "2098-12-31T22:00:00+00:00"  # what the backend persists for 9am Sydney

    class _StoredUtcApi(FakeCommandApi):
        """The backend parses the schedule and stores a UTC instant; the base
        fake echoes the raw text back, which is the one thing this test is
        about."""

        async def add_todo(self, user_id, task, scheduled_for="1d", **kwargs):
            result = await super().add_todo(user_id, task, scheduled_for, **kwargs)
            result["scheduled_for"] = stored
            return result

        async def list_todos(self, user_id, **kwargs):
            return [
                {"id": "todo-new-12345", "task": "QA probe", "status": "pending",
                 "scheduled_for": stored}
            ]

    api = _StoredUtcApi()

    created = _run_command(api, '/todos add QA probe --schedule "2099-01-01 09:00"')
    assert created.success is True
    assert "2099-01-01 09:00 AEDT" in created.markdown
    assert "2098-12-31T22:00" not in created.markdown

    listed = _run_command(api, "/todos list all")
    assert listed.success is True
    assert "fires=2099-01-01 09:00 AEDT" in listed.markdown
    assert "fires=2098-12-31T22:00" not in listed.markdown


def test_memory_search_discloses_the_row_cap_like_its_sibling_listing() -> None:
    """``/memory search`` caps at 25 rows and said nothing about it.

    Its header counts every match, so a search finding 30 announced "30
    results" and then printed 25, which reads as the whole set. ``/memory
    list`` twelve lines above it in the same file already appends "(showing 25
    of N)", so the intended behavior is not in question. Every other capped
    listing in the command layer (todos, models, marketplace skills) discloses
    too; this was the one that did not.
    """
    class _ManyMemoriesApi(FakeCommandApi):
        async def search_memories(self, user_id: str, query: str):
            return [{"key": f"k{i}", "value": f"v{i}"} for i in range(30)]

    result = _run_command(_ManyMemoriesApi(), "/memory search blue")

    assert result.success is True
    assert "30 results" in result.markdown
    assert "showing 25 of 30" in result.markdown
    # The cap itself is unchanged: still 25 rows.
    assert "k24: v24" in result.markdown
    assert "k25: v25" not in result.markdown


def test_context_reports_the_compaction_threshold_that_actually_governs() -> None:
    """``/context`` printed the PERCENTAGE setting whenever the mode was
    auto_compact, without checking ``compact_threshold_mode``.

    Compaction on this deployment fires on absolute tokens, and /status and
    /usage both said so ("of 200.0k"), while /context said "threshold 35%" of a
    1.0M window, i.e. 350k. Measured live 2026-08-26. A user tuning compaction
    reads /context, tunes the inert knob, and nothing changes.
    """
    class _TokensModeApi(FakeCommandApi):
        async def get_settings(self, user_id: str | None = None):
            settings = await super().get_settings(user_id)
            settings["compact_threshold"] = 0.35  # inert in tokens mode
            settings["compact_threshold_mode"] = "tokens"
            settings["compact_threshold_tokens"] = 200_000
            return settings

        async def get_context_stats(self, thread_id: str):
            stats = await super().get_context_stats(thread_id)
            stats["compact_trigger_tokens"] = 200_000  # runtime-resolved, clamped
            return stats

    result = _run_command(_TokensModeApi(), "/context")
    assert result.success is True
    assert "200.0k" in result.markdown
    assert "35%" not in result.markdown

    class _PercentModeApi(FakeCommandApi):
        async def get_settings(self, user_id: str | None = None):
            settings = await super().get_settings(user_id)
            settings["compact_threshold"] = 0.35
            settings["compact_threshold_mode"] = "percentage"
            return settings

    percent = _run_command(_PercentModeApi(), "/context")
    assert percent.success is True
    assert "threshold 35%" in percent.markdown


def test_context_thread_overrides_do_not_claim_none_when_the_thread_is_customized() -> None:
    """The Overrides section inspected only instructions, disabled and enabled
    tools, so it answered "none (using global defaults)" for a thread pinned to
    another model, provider, or reasoning effort.

    Measured live 2026-08-26: a thread carrying extended_thinking=true,
    reasoning_effort=low and sequential_tool_execution=true (all set through
    /think and /sequential-tools, both of which acked "this thread") reported
    no overrides. That is the worst possible answer from the section a user
    consults when a thread behaves unlike the rest, and it is the same family
    as backlog #236, where a read command misreports what a thread is running.
    """
    api = FakeCommandApi()
    api.thread_config = {
        "llm_config": {"model": "gpt-thread", "reasoning_effort": "low", "temperature": None},
        "sequential_tool_execution": True,
        "has_customizations": True,
    }

    result = _run_command(api, "/context")

    assert result.success is True
    assert "none (using global defaults)" not in result.markdown
    assert "gpt-thread" in result.markdown
    assert "reasoning_effort" in result.markdown
    assert "sequential" in result.markdown.lower()
    # Nulls mean "inherit" and must not be listed as overrides.
    assert "temperature" not in result.markdown


def test_context_overrides_stay_honest_for_settings_it_does_not_enumerate() -> None:
    """Backstop: the section must never answer "none" against the config's own
    verdict, even for fields it does not know how to name."""
    api = FakeCommandApi()
    api.thread_config = {"has_customizations": True}

    result = _run_command(api, "/context")

    assert result.success is True
    assert "none (using global defaults)" not in result.markdown


def test_context_still_says_none_for_a_genuinely_default_thread() -> None:
    api = FakeCommandApi()
    api.thread_config = {"has_customizations": False}

    result = _run_command(api, "/context")

    assert result.success is True
    assert "none (using global defaults)" in result.markdown


# ── /help all: two-step on compact surfaces (#251, #259) ───────────────────────


def test_help_all_on_a_compact_surface_is_a_category_index() -> None:
    """The full table (~17k chars) would clip mid-row inside a 12k budget, so a
    compact caller gets categories with counts and the per-category verb."""
    result = run(
        CommandService().execute(_ctx("telegram"), "/help all", api=FakeCommandApi())
    )
    assert result.success is True
    assert "| Command | Usage | Description |" not in result.markdown
    assert "- **Thread** (" in result.markdown
    assert "`/help all thread`" in result.markdown
    assert "`/help all <category>`" in result.markdown
    # Every category the roomy table would show is listed here, with a count.
    roomy = run(CommandService().execute(_ctx("cli"), "/help all", api=FakeCommandApi()))
    headings = [line[4:] for line in roomy.markdown.splitlines() if line.startswith("### ")]
    assert len(headings) >= 10
    for heading in headings:
        assert f"- **{heading}** (" in result.markdown, heading
    # And the agent surface (charged to the model's context) is compact too;
    # its discovery set differs from a chat platform's, so the shape is what
    # is shared, not the bytes.
    agent = run(CommandService().execute(_ctx("agent"), "/help all", api=FakeCommandApi()))
    assert "| Command | Usage | Description |" not in agent.markdown
    assert "`/help all thread`" in agent.markdown
    assert len(agent.markdown) < 2_000


def test_help_all_category_renders_one_table_on_every_surface() -> None:
    """`/help all <category>` is the second step: one category's table, same
    rows as that category's slice of the full table, case-insensitive."""
    for surface in ("telegram", "cli"):
        result = run(
            CommandService().execute(_ctx(surface), "/help all THREAD", api=FakeCommandApi())
        )
        assert result.success is True, surface
        assert result.markdown.startswith("## Nymeria Slash Commands: Thread")
        assert "| `/thread list` |" in result.markdown
        assert "| `/provider list` |" not in result.markdown
        assert "### " not in result.markdown  # one category: no per-category headings

    full = run(CommandService().execute(_ctx("cli"), "/help all", api=FakeCommandApi()))
    one = run(CommandService().execute(_ctx("cli"), "/help all thread", api=FakeCommandApi()))
    # The category's slice of the full table: rows between "### Thread" and
    # the next heading (the category holds /clear, /stop, /notepad too, not
    # only the /thread family).
    section = full.markdown.split("### Thread\n", 1)[1].split("\n### ", 1)[0]
    full_rows = {line for line in section.splitlines() if line.startswith("| `/")}
    one_rows = {line for line in one.markdown.splitlines() if line.startswith("| `/")}
    assert len(full_rows) > 10
    assert one_rows == full_rows


def test_help_all_unknown_category_names_the_categories() -> None:
    result = run(
        CommandService().execute(_ctx("telegram"), "/help all nonsense", api=FakeCommandApi())
    )
    assert result.success is False
    assert result.level == "error"
    assert "Unknown help category `nonsense`" in result.markdown
    assert "`Thread`" in result.markdown and "`LLM`" in result.markdown
    assert "`/help all <category>`" in result.markdown


def test_help_index_hint_matches_what_help_all_gives_on_that_surface() -> None:
    compact = run(CommandService().execute(_ctx("telegram"), "/help", api=FakeCommandApi()))
    assert "`/help all` for the category list" in compact.markdown
    assert "`/help all <category>`" in compact.markdown
    roomy = run(CommandService().execute(_ctx("cli"), "/help", api=FakeCommandApi()))
    assert "`/help all` for the full table" in roomy.markdown
    assert "category list" not in roomy.markdown


# ── Manual compaction refuses a processing thread (#258) ───────────────────────


def test_in_process_compact_thread_refuses_while_processing() -> None:
    """CommandBackendClient.compact_thread mirrors the route's mid-turn 409.

    Measured live: `/thread compact` on a thread mid-turn ran the summary
    invoke concurrently with the live turn and reported "Failed to generate
    summary", while its sibling `/thread branch` refused cleanly. The guard
    sits on the user-facing entry, never inside compact_now (auto-compaction
    legitimately runs under the held lock).
    """
    from nymeria.core.agent_compaction import COMPACT_BUSY_MESSAGE

    compactions: list[tuple[str, str]] = []

    class _Locks:
        def __init__(self, busy: bool) -> None:
            self.busy = busy

        def get_lock_info(self, thread_id: str):
            return {"holder": "turn"} if self.busy else None

    async def compact_now(thread_id: str, user_id: str, **_kwargs):
        compactions.append((thread_id, user_id))
        return {"success": True, "messages_removed": 3}

    user = _CommandBackendUser(id="alice", role="admin")
    busy_agent = SimpleNamespace(
        _thread_locks=_Locks(True),
        accounts_repo=SimpleNamespace(claim_thread=lambda tid, uid: uid),
        compact_now=compact_now,
    )
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(CommandBackendClient(busy_agent, user=user).compact_thread("thread-1"))
    assert excinfo.value.response.status_code == 409
    assert COMPACT_BUSY_MESSAGE in excinfo.value.response.text
    assert compactions == []

    idle_agent = SimpleNamespace(
        _thread_locks=_Locks(False),
        accounts_repo=SimpleNamespace(claim_thread=lambda tid, uid: uid),
        compact_now=compact_now,
    )
    result = run(CommandBackendClient(idle_agent, user=user).compact_thread("thread-1"))
    assert result["success"] is True
    assert compactions == [("thread-1", "alice")]



def test_backend_client_prune_mirrors_the_routes_mid_turn_409() -> None:
    """CommandBackendClient.prune_thread turns the prune's busy refusal into
    the same 409 the route sends, so /prune renders one cause on every door."""
    from nymeria.core.agent_prune import PRUNE_BUSY_MESSAGE

    async def busy_prune(thread_id: str, user_id: str, **_kwargs):
        return {"success": False, "busy": True, "reason": PRUNE_BUSY_MESSAGE}

    agent = SimpleNamespace(
        accounts_repo=SimpleNamespace(claim_thread=lambda tid, uid: uid),
        prune_now=busy_prune,
    )
    user = _CommandBackendUser(id="alice", role="admin")
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run(CommandBackendClient(agent, user=user).prune_thread("thread-1"))
    assert excinfo.value.response.status_code == 409
    assert PRUNE_BUSY_MESSAGE in excinfo.value.response.text

def test_thread_compact_renders_the_busy_refusal_as_a_typed_error() -> None:
    """Through execute(): the 409 arrives as an error result naming the cause,
    not as the summarizer's failure and not as an informational skip."""
    from nymeria.core.agent_compaction import COMPACT_BUSY_MESSAGE

    class _BusyCompactApi(FakeCommandApi):
        async def compact_thread(self, thread_id: str, user_id: str | None = None) -> dict:
            request = httpx.Request("POST", f"http://backend/threads/{thread_id}/compact")
            response = httpx.Response(
                409, json={"detail": COMPACT_BUSY_MESSAGE}, request=request
            )
            raise httpx.HTTPStatusError("busy", request=request, response=response)

    result = run(
        CommandService().execute(_cli_ctx(), "/thread compact", api=_BusyCompactApi())
    )
    assert result.success is False
    assert result.level == "error"
    assert COMPACT_BUSY_MESSAGE in result.markdown
    assert "Skipped" not in result.markdown
    assert "summary" not in result.markdown.lower()


# ── Configured threads are listable (#272) ─────────────────────────────────────


def test_in_process_update_thread_config_creates_the_metadata_row(tmp_path) -> None:
    """A config write on a never-used thread leaves a default-titled metadata
    row (the listing and every by-name command resolve against that store);
    a second write leaves the row's timestamps alone (config is not activity)."""
    from nymeria.core.thread_config import ThreadConfigManager
    from nymeria.core.thread_metadata import ThreadMetadataManager

    agent = SimpleNamespace(
        thread_config_manager=ThreadConfigManager(tmp_path),
        thread_metadata_manager=ThreadMetadataManager(tmp_path),
        accounts_repo=SimpleNamespace(claim_thread=lambda tid, uid: uid),
        invalidate_thread_config_cache=lambda thread_id: None,
    )
    user = _CommandBackendUser(id="alice", role="admin")
    client = CommandBackendClient(agent, user=user)

    assert agent.thread_metadata_manager.get_store("alice").threads.get("fresh-1") is None
    run(client.update_thread_config("fresh-1", llm_config={"reasoning_effort": "low"}))
    row = agent.thread_metadata_manager.get_store("alice").threads["fresh-1"]
    assert (row.title, row.title_source) == ("New Chat", "default")

    run(client.update_thread_config("fresh-1", llm_config={"reasoning_effort": "high"}))
    again = agent.thread_metadata_manager.get_store("alice").threads["fresh-1"]
    assert (again.created_at, again.updated_at) == (row.created_at, row.updated_at)


def test_thread_list_renders_a_row_without_timestamps_and_resolves_it_by_id() -> None:
    """A metadata-less thread reaches the listing as a null-timestamp payload
    (title "New Chat"); it is rendered (last, never dropped) and resolves."""
    from nymeria.core.command_executor_threads import (
        _format_thread_list,
        resolve_thread_reference,
    )

    threads = [
        {"thread_id": "bare-000", "title": "New Chat", "pinned": False,
         "updated_at": None, "created_at": None, "platform": "desktop"},
        {"thread_id": "live-111", "title": "Active", "pinned": False,
         "updated_at": "2026-05-10T12:00:00Z", "platform": "desktop"},
    ]
    lines = _format_thread_list(threads, active_thread_id=None)
    rows = [line for line in lines if "bare-000" in line or "live-111" in line]
    assert len(rows) == 2
    assert "live-111" in rows[0] and "bare-000" in rows[1]
    assert resolve_thread_reference(threads, "bare-000").thread == threads[0]


def test_slash_command_backend_url_follows_this_installs_port(monkeypatch) -> None:
    # The in-process `slash_command` client used to fall back to :8000 (and to
    # `api:8000` in a container) whatever API_PORT said; it now shares the
    # thin-client rule with the bots and the MCP server (#101 entry 11b review).
    from nymeria.config import settings as settings_mod
    from nymeria.core import command_service

    monkeypatch.setattr(settings_mod, "_in_container", lambda: False)
    monkeypatch.delenv("NYMERIA_API_URL", raising=False)
    monkeypatch.setenv("API_PORT", "8010")
    assert command_service._resolve_base_url() == "http://localhost:8010"

    monkeypatch.setenv("NYMERIA_API_URL", "http://pinned:9/")
    assert command_service._resolve_base_url() == "http://pinned:9"
