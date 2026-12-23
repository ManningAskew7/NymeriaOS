"""In-process CLI transport backed by a local ``NymeriaAgent`` instance."""

from __future__ import annotations

import asyncio
import copy
import logging
import threading
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from queue import Empty
from typing import Any, cast

from ....core.checkpoint_cleanup import delete_thread_checkpoints
from ....core.checkpointer_config import enumerate_checkpoint_thread_ids
from ....core.chrome_subscribers import CHROME_ONLY_EVENT_TYPES
from ....core.event_bus import (
    AutonomousEvent,
    autonomous_event_to_payload,
    get_event_bus,
)
from ....core.stream_bridge import iter_agent_astream
from ....core.thread_classification import classify_platform
from ..events import (
    PROMPT_QUEUE_PROMOTED,
    DoneEvent,
    ErrorEvent,
    NormalizedEvent,
    PromptQueueEvent,
    normalize_stream_event,
)
from .base import Attachment, queue_observer_events

logger = logging.getLogger(__name__)

_STREAM_DONE = object()


class InProcessAgentClient:
    """Local transport that isolates direct ``NymeriaAgent`` access."""

    connection_label = "local agent"
    supports_autonomous_stream = True

    def __init__(self, agent: Any, *, default_user_id: str = "default") -> None:
        self.agent = agent
        self.default_user_id = default_user_id
        self._stop_lock = threading.Lock()
        self._stopping_threads: set[str] = set()

    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Attachment] | None = None,
        *,
        mark_thread_taken: bool = False,
        **options: Any,
    ) -> AsyncIterator[NormalizedEvent]:
        """Stream local ``agent.astream()`` chunks as normalized CLI events.

        ``mark_thread_taken`` adds one ``PROMPT_QUEUE_PROMOTED`` event where
        the request takes the thread (see ``AgentClient.stream_chat``).
        """

        with self._stop_lock:
            self._stopping_threads.discard(thread_id)
        async for event in self._stream_astream(
            thread_id,
            _astream_kwargs(
                message=message,
                thread_id=thread_id,
                user_id=user_id or self.default_user_id,
                attachments=attachments,
                options=options,
            ),
            mark_thread_taken=mark_thread_taken,
        ):
            yield event

    async def stream_queued_prompt(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
    ) -> AsyncIterator[NormalizedEvent]:
        """Send ``message`` to a thread whose turn is running and report its fate.

        The in-process agent owns the same prompt queue the API route feeds,
        so a second ``astream()`` on a busy thread queues and is absorbed by
        the running turn exactly as over HTTP. What comes back is narrowed by
        ``queue_observer_events`` (see it for the contract).
        """

        async for event in queue_observer_events(
            self._stream_astream(
                thread_id,
                _astream_kwargs(
                    message=message,
                    thread_id=thread_id,
                    user_id=user_id or self.default_user_id,
                    attachments=None,
                    options={},
                ),
                mark_thread_taken=True,
            ),
            thread_id=thread_id,
        ):
            yield event

    async def _stream_astream(
        self,
        thread_id: str,
        kwargs: dict[str, Any],
        *,
        mark_thread_taken: bool = False,
    ) -> AsyncIterator[NormalizedEvent]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[NormalizedEvent | object] = asyncio.Queue()
        cancel_event = threading.Event()

        def publish(item: NormalizedEvent | object) -> None:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:
                pass  # Event loop closed while worker was winding down.

        if mark_thread_taken:

            def took_the_thread() -> None:
                # astream() calls this once the request holds the thread. A
                # request that waited for it is a turn of its own now, so a
                # stop that ended the previous turn must not swallow one
                # aimed at this turn.
                with self._stop_lock:
                    self._stopping_threads.discard(thread_id)
                publish(
                    PromptQueueEvent(thread_id=thread_id, kind=PROMPT_QUEUE_PROMOTED)
                )

            kwargs["_on_turn_started"] = took_the_thread

        def worker() -> None:
            try:
                for raw_event in iter_agent_astream(self.agent, **kwargs):
                    if cancel_event.is_set():
                        break
                    publish(
                        normalize_stream_event(
                            raw_event,
                            default_thread_id=thread_id,
                        )
                    )
            except Exception as exc:  # noqa: BLE001 - stream path must report errors.
                logger.exception("Local CLI transport stream failed")
                publish(
                    ErrorEvent(
                        thread_id=thread_id,
                        content=str(exc) or exc.__class__.__name__,
                        code="local_transport_error",
                        details={"error_type": exc.__class__.__name__},
                    )
                )
            finally:
                publish(_STREAM_DONE)

        thread = threading.Thread(
            target=worker,
            name=f"NymeriaCLILocalStream-{thread_id}",
            daemon=True,
        )
        thread.start()

        terminal_seen = False
        try:
            while True:
                item = await queue.get()
                if item is _STREAM_DONE:
                    break
                if getattr(item, "type", "") in ("done", "error"):
                    terminal_seen = True
                yield cast(NormalizedEvent, item)
            if not terminal_seen:
                # agent.astream() never emits a ``done`` event itself (the
                # chat route appends one on the API path), so without a
                # synthetic terminal here the reducer's last assistant
                # message stays status="streaming" and the status-bar
                # spinner sticks on "Streaming..." after every local turn.
                yield DoneEvent(thread_id=thread_id, status="complete")
        finally:
            cancel_event.set()

    async def stream_autonomous(
        self,
        user_id: str = "default",
        *,
        client_id: str | None = None,
    ) -> AsyncIterator[NormalizedEvent]:
        """Stream the process-global event bus as normalized CLI events.

        The in-process ("fat") transport runs the ticker, callable-thread
        handoffs, and the dream sweeper inside the CLI process; all of them
        publish to the same in-memory event bus the API's ``/autonomous/stream``
        serves. Subscribing to that bus directly (no HTTP, no SSE) gives
        ``--transport local`` the same live autonomous output the thin client
        gets over SSE. Foreground turns stream straight from ``agent.astream``
        and never touch the bus, so there is no echo of the user's own active
        turn. The wire shape is shared with the API via
        ``autonomous_event_to_payload`` so the two paths cannot drift.
        """

        # Origin-client dedup is irrelevant with a single in-process client.
        del client_id
        selected_user_id = user_id or self.default_user_id

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[NormalizedEvent | object] = asyncio.Queue()
        cancel_event = threading.Event()

        bus = get_event_bus()
        subscriber_id = uuid.uuid4().hex
        bus_queue = bus.subscribe(subscriber_id)

        def publish(item: NormalizedEvent | object) -> None:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:
                pass  # Event loop closed while worker was winding down.

        def worker() -> None:
            try:
                while not cancel_event.is_set():
                    try:
                        event = bus_queue.get(timeout=0.5)
                    except Empty:
                        continue
                    if not isinstance(event, AutonomousEvent):
                        continue
                    # Mirror the API's per-user filter so a multi-user local DB
                    # never leaks another user's autonomous output to the CLI.
                    if event.user_id != selected_user_id:
                        continue
                    # And its kind filter: only the browser extension can act
                    # on these, and it never rides this transport (it
                    # subscribes over HTTP). Normalizing one copies the whole
                    # envelope, an upload's base64 included, to drop it.
                    if event.event_type in CHROME_ONLY_EVENT_TYPES:
                        continue
                    publish(normalize_stream_event(autonomous_event_to_payload(event)))
            except Exception:  # noqa: BLE001 - background stream is best effort.
                logger.exception("Local CLI autonomous stream failed")
            finally:
                publish(_STREAM_DONE)

        thread = threading.Thread(
            target=worker,
            name=f"NymeriaCLILocalAutonomous-{subscriber_id[:8]}",
            daemon=True,
        )
        thread.start()

        try:
            while True:
                item = await queue.get()
                if item is _STREAM_DONE:
                    break
                yield cast(NormalizedEvent, item)
        finally:
            cancel_event.set()
            bus.unsubscribe(subscriber_id)

    async def stop(
        self,
        thread_id: str,
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        """Abort local generation once per active stop request.

        Mirrors the REST stop route: only a thread whose turn holds its lock
        is aborted (an abort flag left on an idle thread would stand until
        its next turn and drop every completion delivered meanwhile), and a
        running ``/code`` job, which holds no lock, is cancelled either way.
        """

        from nymeria.core.claude_code_delivery import cancel_active_job
        from nymeria.core.pending_prompt_queue import restored_prompts_payload

        thread_locks = getattr(self.agent, "_thread_locks", None)
        code_job = cancel_active_job(thread_id)
        if thread_locks is not None and not thread_locks.get_lock_info(thread_id):
            return {
                "ok": True,
                "thread_id": thread_id,
                "user_id": user_id,
                "status": "stopping" if code_job is not None else "idle",
                "restored_prompts": [],
            }

        with self._stop_lock:
            if thread_id in self._stopping_threads:
                return {
                    "ok": True,
                    "thread_id": thread_id,
                    "user_id": user_id,
                    "status": "already_stopping",
                    "restored_prompts": [],
                }
            self._stopping_threads.add(thread_id)

        # User-initiated stop: hand queued user prompts back instead of
        # discarding them, mirroring the REST stop route.
        restored = self.agent.abort_with_cascade(thread_id, restore_queue=True)
        return {
            "ok": True,
            "thread_id": thread_id,
            "user_id": user_id,
            "status": "stopping",
            "restored_prompts": restored_prompts_payload(restored),
        }

    async def withdraw_queued_prompt(
        self,
        thread_id: str,
        prompt_id: str,
        user_id: str | None = None,
    ) -> bool:
        """Take a queued prompt back out of the agent's queue.

        The call the REST withdrawal route makes: True when it was still
        queued (no turn will read it now), False when the queue no longer
        holds it. ``user_id`` is unused: this process serves one user.
        """

        from nymeria.core.pending_prompt_queue import get_pending_queue

        del user_id
        return get_pending_queue().withdraw(thread_id, prompt_id)

    async def get_history(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        include_internal: bool = False,
        **options: Any,
    ) -> Mapping[str, Any]:
        """Return local history in the same top-level shape as the API."""

        history_options = {
            key: value
            for key, value in options.items()
            if key in {"show_autonomous_prompts", "show_prompt_metadata"}
        }
        messages = self.agent.get_conversation_history(
            thread_id,
            include_internal=include_internal,
            **history_options,
        )
        return {"thread_id": thread_id, "messages": copy.deepcopy(messages)}

    async def list_threads(
        self,
        user_id: str = "default",
    ) -> Sequence[Mapping[str, Any]]:
        """Return checkpoint and metadata-backed threads for ``user_id``."""

        user_id = user_id or self.default_user_id
        checkpoint_ids = enumerate_checkpoint_thread_ids(_settings_for_agent(self.agent))
        checkpoint_set = set(checkpoint_ids)
        metadata_manager = self.agent.thread_metadata_manager
        store = metadata_manager.get_store(user_id)

        threads: list[dict[str, Any]] = []
        seen: set[str] = set()

        for thread_id in checkpoint_ids:
            meta = store.threads.get(thread_id)
            threads.append(_thread_payload(self.agent, thread_id, meta))
            seen.add(thread_id)

        for thread_id, meta in store.threads.items():
            if thread_id in checkpoint_set or thread_id in seen:
                continue
            threads.append(_thread_payload(self.agent, thread_id, meta))
            seen.add(thread_id)

        return threads

    async def list_thread_teams(
        self,
        user_id: str = "default",
    ) -> Sequence[Mapping[str, Any]]:
        """Return callable team groupings visible to ``user_id``.

        Delegates to the one shared serializer (core/team_manager.py) with
        this transport's own thread universe (the local metadata listing, not
        the accounts repo).
        """

        from ....core.team_manager import serialize_thread_teams

        user_id = user_id or self.default_user_id
        thread_ids = [
            thread_id
            for thread in await self.list_threads(user_id)
            if (thread_id := str(thread.get("thread_id") or thread.get("id") or ""))
        ]
        return serialize_thread_teams(self.agent, user_id, thread_ids=thread_ids)[
            "teams"
        ]

    async def list_todos(
        self,
        user_id: str = "default",
        *,
        filter_status: str | None = None,
        thread_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """Return local TODOs with API-compatible filtering."""

        from ....core.todo_constants import STATUS_ORDER

        user_id = user_id or self.default_user_id
        todo_manager = getattr(self.agent, "todo_manager", None)
        if todo_manager is None:
            from ....core.todo_manager import TodoManager

            todo_manager = TodoManager(_settings_for_agent(self.agent).data_dir)
        todo_list = todo_manager.get_todos(user_id)
        if filter_status == "all":
            items = list(todo_list.items)
        elif filter_status:
            items = [
                item
                for item in todo_list.items
                if str(getattr(item.status, "value", item.status)) == filter_status
            ]
        else:
            items = list(todo_list.get_active_todos())
        if thread_id:
            items = [item for item in items if getattr(item, "thread_id", None) == thread_id]
        items.sort(
            key=lambda item: (
                cast(dict[Any, int], STATUS_ORDER).get(getattr(item, "status", None), 3),
                getattr(item, "created_at", ""),
            )
        )
        return [_model_dump(item) for item in items]

    async def list_triggers(
        self,
        user_id: str = "default",
        *,
        enabled_only: bool = False,
        thread_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """Return local triggers with API-compatible filtering."""

        user_id = user_id or self.default_user_id
        manager = getattr(self.agent, "trigger_manager", None)
        if manager is None:
            from ....core.trigger_manager import TriggerManager

            manager = TriggerManager(_settings_for_agent(self.agent).data_dir)
        triggers = manager.get_triggers(user_id)
        if enabled_only:
            triggers = [trigger for trigger in triggers if bool(trigger.enabled)]
        if thread_id:
            triggers = [
                trigger for trigger in triggers if str(trigger.thread_id or "") == thread_id
            ]
        return [_model_dump(trigger) for trigger in triggers]

    async def get_context_stats(
        self,
        thread_id: str,
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        """Return local context stats."""

        return copy.deepcopy(self.agent.get_context_stats(thread_id))

    async def create_thread(
        self,
        user_id: str = "default",
        *,
        thread_id: str | None = None,
        title: str | None = None,
    ) -> Mapping[str, Any]:
        """Create thread metadata locally and return the created payload."""

        user_id = user_id or self.default_user_id
        selected_thread_id = thread_id or str(uuid.uuid4())[:8]
        fields: dict[str, Any] = {"platform": "cli"}
        if title:
            fields["title"] = title
            fields["title_source"] = "user"
        meta = self.agent.thread_metadata_manager.upsert_thread(
            user_id,
            selected_thread_id,
            **fields,
        )
        return _thread_payload(self.agent, selected_thread_id, meta)

    async def update_thread_metadata(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        title: str | None = None,
        pinned: bool | None = None,
    ) -> Mapping[str, Any]:
        """Update local thread metadata."""

        selected_user_id = user_id or self.default_user_id
        fields: dict[str, Any] = {}
        if title is not None:
            fields["title"] = title.strip()
            fields["title_source"] = "user"
        if pinned is not None:
            fields["pinned"] = pinned
        meta = self.agent.thread_metadata_manager.upsert_thread(
            selected_user_id,
            thread_id,
            **fields,
        )
        return _thread_payload(self.agent, thread_id, meta)

    async def delete_thread(
        self,
        thread_id: str,
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        """Delete local thread metadata, checkpoints, and thread config."""

        selected_user_id = user_id or self.default_user_id
        metadata_deleted = self.agent.thread_metadata_manager.delete_thread(
            selected_user_id,
            thread_id,
        )
        checkpoint_counts = delete_thread_checkpoints(
            _settings_for_agent(self.agent),
            thread_id,
        )

        config_deleted = False
        callable_deleted = False
        thread_config_manager = getattr(self.agent, "thread_config_manager", None)
        if thread_config_manager is not None:
            config = thread_config_manager.get_config(thread_id)
            callable_deleted = bool(config and getattr(config, "callable", False))
            if config is not None:
                thread_config_manager.delete_config(thread_id)
                config_deleted = True
                invalidate = getattr(self.agent, "invalidate_thread_config_cache", None)
                if callable(invalidate):
                    invalidate(thread_id)
                if callable_deleted:
                    sync_tools = getattr(self.agent, "sync_agent_tools", None)
                    if callable(sync_tools):
                        sync_tools()

        with self._stop_lock:
            self._stopping_threads.discard(thread_id)

        return {
            "ok": True,
            "thread_id": thread_id,
            "user_id": selected_user_id,
            "metadata_deleted": metadata_deleted,
            "config_deleted": config_deleted,
            "callable_deleted": callable_deleted,
            "checkpoints": checkpoint_counts,
        }

    async def branch_thread(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        title: str | None = None,
        from_message_index: int | None = None,
    ) -> Mapping[str, Any]:
        """Create a local branch by cloning checkpoints and thread config."""

        from ....core.thread_branch import branch_thread

        selected_user_id = user_id or self.default_user_id
        return await asyncio.to_thread(
            branch_thread,
            agent=self.agent,
            settings=_settings_for_agent(self.agent),
            user_id=selected_user_id,
            source_thread_id=thread_id,
            title=title,
            from_message_index=from_message_index,
        )

    async def execute_command(
        self,
        command: str,
        *,
        thread_id: str | None = None,
        source: str = "cli",
        actor: str | None = None,
        surface: str | None = None,
        user_id: str | None = None,
        supports_forms: bool = False,
    ) -> Mapping[str, Any]:
        """Execute a backend slash command against the local agent."""

        from ....core.command_service import (
            CommandActor,
            CommandBackendClient,
            CommandContext as BackendCommandContext,
            CommandSource,
            CommandSurface,
            get_command_service,
        )

        selected_user_id = user_id or self.default_user_id
        ctx = BackendCommandContext(
            user_id=selected_user_id,
            thread_id=thread_id,
            source=cast(CommandSource, source),
            actor=cast("CommandActor | None", actor),
            surface=cast("CommandSurface | None", surface),
            is_admin=True,
            supports_forms=supports_forms,
        )
        api = CommandBackendClient.from_context(ctx, agent=self.agent)
        result = await get_command_service().execute(ctx, command, api=api)
        return {
            "success": result.success,
            "markdown": result.markdown,
            "command": result.command,
            "level": result.level,
            "data": copy.deepcopy(result.data),
        }

    async def list_commands(
        self,
        *,
        source: str | None = None,
        actor: str | None = None,
        surface: str | None = None,
        user_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """Return the local backend slash-command catalog."""

        from dataclasses import asdict

        from ....core.command_service import get_command_service

        return [
            asdict(info)
            for info in get_command_service().list_commands(
                source=source,
                actor=actor,
                surface=surface,
                is_admin=True,
                # Carries the caller's user-defined aliases into the CLI
                # mirror (#133); the schema itself is user-independent.
                user_id=user_id,
                include_user_aliases=True,
            )
        ]

    async def post_cli_config_result(
        self,
        command_id: str,
        result: Mapping[str, Any],
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        """Ack a ``cli_config`` event by resolving the in-process future.

        The slim CLI shares the process with the agent runtime, so no HTTP
        round trip is needed: this is the same resolve the REST endpoint
        performs for thin clients.
        """

        from ....core.cli_config_coordinator import get_cli_config_coordinator

        del user_id
        delivered = get_cli_config_coordinator().resolve(command_id, dict(result))
        return {"received": True, "delivered": delivered}


def _astream_kwargs(
    *,
    message: str,
    thread_id: str,
    user_id: str,
    attachments: Sequence[Attachment] | None,
    options: Mapping[str, Any],
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "message": message,
        "thread_id": thread_id,
        "user_id": user_id,
        # The CLI renders a fallback-hold reclaim offer (#439), so its turns
        # may spend one (the API transport sends supports_reclaim_offers).
        "_reclaim_offer_surface": True,
        "client": "cli",
    }
    if attachments is not None:
        kwargs["attachments"] = copy.deepcopy(list(attachments))

    option_aliases = {
        "is_self_invoke": "_is_self_invoke",
        "trigger_override": "_trigger_override",
    }
    for key, value in options.items():
        if value is None:
            continue
        kwargs[option_aliases.get(key, key)] = copy.deepcopy(value)
    return kwargs


def _thread_payload(agent: Any, thread_id: str, meta: Any) -> dict[str, Any]:
    if meta is not None:
        payload = _model_dump(meta)
    else:
        payload = {
            "thread_id": thread_id,
            "title": "New Chat",
            "pinned": False,
            "platform": classify_platform(thread_id),
            "platform_meta": None,
            "created_at": None,
            "updated_at": None,
            "title_source": "default",
        }

    thread_config_manager = getattr(agent, "thread_config_manager", None)
    config = (
        thread_config_manager.get_config(thread_id)
        if thread_config_manager is not None
        else None
    )
    is_callable = bool(config and getattr(config, "callable", False))
    payload["callable"] = is_callable
    if is_callable and getattr(config, "callable_name", ""):
        payload["title"] = config.callable_name
        payload["title_source"] = "callable"
    return payload


def _model_dump(value: Any) -> dict[str, Any]:
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        result = dump(mode="json")
        return result  # type: ignore[return-value]  # getattr-based dispatch; model_dump returns dict
    if isinstance(value, Mapping):
        return copy.deepcopy(dict(value))
    return copy.deepcopy(vars(value))


def _settings_for_agent(agent: Any) -> Any:
    settings = getattr(agent, "settings", None)
    if settings is not None:
        return settings
    from ....config.settings import get_settings

    return get_settings()


__all__ = ["InProcessAgentClient"]
