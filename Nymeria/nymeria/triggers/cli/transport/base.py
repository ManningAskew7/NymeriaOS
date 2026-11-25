"""Transport protocol for CLI agent clients."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any, Protocol

from ..events import (
    PROMPT_QUEUE_PROMOTED,
    ErrorEvent,
    NormalizedEvent,
    PromptQueueEvent,
)

Attachment = Mapping[str, Any]

# ``ErrorEvent.code`` a queue observer ends with when its stream closed before
# the backend said what became of the request.
QUEUE_OBSERVER_LOST = "queue_observer_lost"


async def queue_observer_events(
    events: AsyncIterator[NormalizedEvent],
    *,
    thread_id: str,
) -> AsyncIterator[NormalizedEvent]:
    """Reduce a busy thread's reply to a new request to what the sender acts on.

    Behind every transport's ``stream_queued_prompt``. That and
    ``withdraw_queued_prompt(thread_id, prompt_id, user_id)`` are the two
    optional client methods of a transport with a backend queue: the second
    takes a still-queued request back out (True), or reports that the backend
    no longer queues it (False), atomically against a turn absorbing it.

    A request sent to a thread whose turn is running is queued and absorbed by
    that turn at its next tool boundary, and its stream then MIRRORS the
    running turn, starting with the ``prompt_injected`` of its own batch. That
    turn's own stream already renders all of it, so only the request's fate
    passes through: a receipt, then the one outcome that ends it.

    - ``prompt_queued`` (the receipt): the backend holds it, and
      ``prompt_id`` names it
    - ``prompt_injected``: a turn picked it up (``prompt_absorbed`` instead
      when the backend's fan-out dropped that event). What the turn then
      does, failing or being stopped included, is the turn's story: the
      backend mirrors those errors here too, and they are not about the
      request
    - an ``ErrorEvent``: refused, stopped, or dropped before any turn picked
      it up; nothing of it ran

    The exception is a request that arrived past the running turn's last
    drain: it waits for the thread and runs as a normal turn. The transport
    marks that point with ``PROMPT_QUEUE_PROMOTED``, and from there the stream
    is that turn and passes through whole.

    A stream that ends with none of those outcomes yields one final
    ``QUEUE_OBSERVER_LOST`` error, so a consumer always learns how it ended.
    """

    promoted = False
    settled = False
    async for event in events:
        if promoted:
            yield event
        elif settled:
            continue  # the mirrored turn, or the ``done`` that trails an error
        elif isinstance(event, ErrorEvent):
            settled = True
            yield event
        elif isinstance(event, PromptQueueEvent):
            if event.kind == PROMPT_QUEUE_PROMOTED:
                promoted = True
            elif event.kind in ("prompt_injected", "prompt_absorbed"):
                settled = True
            elif event.kind != "prompt_queued":
                continue
            yield event
    if not (promoted or settled):
        yield ErrorEvent(
            thread_id=thread_id,
            code=QUEUE_OBSERVER_LOST,
            content=(
                "The connection closed before the backend reported what "
                "happened to this queued message."
            ),
        )


class AgentClient(Protocol):
    """Common async-facing client interface for CLI transports."""

    supports_autonomous_stream: bool
    """Whether ``stream_autonomous`` yields a live background event stream.

    Transports that only expose a no-op ``stream_autonomous`` (e.g. the
    disconnected placeholder) leave this falsy so the autonomous monitor never
    starts against them.
    """

    @property
    def connection_label(self) -> str:
        """Short human-readable transport label for status surfaces."""

    def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Attachment] | None = None,
        **options: Any,
    ) -> AsyncIterator[NormalizedEvent]:
        """Stream normalized chat events for a user message.

        A transport with a backend queue also takes ``mark_thread_taken``:
        when true the stream carries one ``PROMPT_QUEUE_PROMOTED`` event at
        the point the request takes the thread and its turn starts. A caller
        that sends more messages into a running turn needs that proof: a
        request can also be queued behind another turn, wait for the thread,
        or be answered without any turn, and none of those absorbs anything.
        """

    def stream_autonomous(
        self,
        user_id: str = "default",
        *,
        client_id: str | None = None,
    ) -> AsyncIterator[NormalizedEvent]:
        """Stream normalized autonomous/background events when supported."""

    async def stop(
        self,
        thread_id: str,
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        """Abort in-flight work for a thread."""

    async def get_history(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        include_internal: bool = False,
        **options: Any,
    ) -> Mapping[str, Any]:
        """Return conversation history for a thread."""

    async def list_threads(
        self,
        user_id: str = "default",
    ) -> Sequence[Mapping[str, Any]]:
        """List threads visible to a user."""

    async def list_thread_teams(
        self,
        user_id: str = "default",
    ) -> Sequence[Mapping[str, Any]]:
        """List backend-visible callable thread teams for a user."""

    async def list_todos(
        self,
        user_id: str = "default",
        *,
        filter_status: str | None = None,
        thread_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """List TODOs visible to a user, optionally filtered."""

    async def list_triggers(
        self,
        user_id: str = "default",
        *,
        enabled_only: bool = False,
        thread_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """List event triggers visible to a user."""

    async def get_context_stats(
        self,
        thread_id: str,
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        """Return context-window usage stats for a thread."""

    async def create_thread(
        self,
        user_id: str = "default",
        *,
        thread_id: str | None = None,
        title: str | None = None,
    ) -> Mapping[str, Any]:
        """Create or claim thread metadata."""

    async def update_thread_metadata(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        title: str | None = None,
        pinned: bool | None = None,
    ) -> Mapping[str, Any]:
        """Update thread title/pin metadata."""

    async def delete_thread(
        self,
        thread_id: str,
        user_id: str | None = None,
    ) -> Mapping[str, Any]:
        """Delete a thread through the transport boundary."""

    async def branch_thread(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        title: str | None = None,
        from_message_index: int | None = None,
    ) -> Mapping[str, Any]:
        """Create a branch thread from an existing thread."""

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
        """Execute a backend global slash command.

        ``supports_forms`` declares the CALLER renders declarative form
        payloads; only the Rich renderer passes True."""

    async def list_commands(
        self,
        *,
        source: str | None = None,
        actor: str | None = None,
        surface: str | None = None,
        user_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """List backend global slash commands visible to this transport."""


__all__ = [
    "QUEUE_OBSERVER_LOST",
    "AgentClient",
    "Attachment",
    "queue_observer_events",
]
