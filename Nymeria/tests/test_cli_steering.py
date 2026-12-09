"""Mid-turn steering in the Rich REPL.

A plain message submitted while a turn runs goes to the backend at once, so
the running turn absorbs it at its next tool boundary (what the desktop app
does). It used to wait in a client-side queue until the whole turn ended.

These tests drive the real app, runtime and shell wiring against a client
whose streams the test advances by hand, so each interleaving of the running
turn's stream and the queued message's own stream is explicit.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from cli_fixtures import ChatRequest, FakeAgentClient, run
from test_cli_lifecycle import make_shell_harness

from nymeria.core.pending_prompt_queue import (
    RESTORED_ERROR_CODE,
    RESTORED_ERROR_CONTENT,
)
from nymeria.triggers.cli import repl_runtime, steering
from nymeria.triggers.cli.commands.base import CommandResult
from nymeria.triggers.cli.events import (
    PROMPT_QUEUE_PROMOTED,
    PromptQueueEvent,
    normalize_stream_event,
)
from nymeria.triggers.cli.input import ComposerSubmission
from nymeria.triggers.cli.rendering import form_panel
from nymeria.triggers.cli.transport.api import APIAgentClient
from nymeria.triggers.cli.transport.base import queue_observer_events

THREAD = "thread-1"
PROMOTED = PromptQueueEvent(kind=PROMPT_QUEUE_PROMOTED)
RESTORED = {"type": "error", "code": RESTORED_ERROR_CODE, "content": RESTORED_ERROR_CONTENT}
DONE = {"type": "done", "tool_call_count": 0}
# What a stopped turn's stream ends with. The backend mirrors the error into
# the stream of every queued message that turn had already absorbed.
CANCELLED = {"type": "error", "code": "cancelled", "content": "Operation was cancelled."}
STOPPED = (CANCELLED, DONE)
# What the backend sends a queued message's stream when a client withdraws it.
WITHDRAWN = {"type": "error", "code": "withdrawn", "content": "Queued prompt withdrawn."}
WAITING_FOR_THREAD = {"type": "queued", "content": "Waiting for current turn to finish..."}


class Feed:
    """A stream the test advances by hand."""

    def __init__(self) -> None:
        self._items: asyncio.Queue[Any] = asyncio.Queue()
        self.closed = False

    def push(self, *events: Any) -> None:
        for event in events:
            self._items.put_nowait(
                normalize_stream_event(event, default_thread_id=THREAD)
            )

    def end(self) -> None:
        self._items.put_nowait(None)

    def finish(self, *events: Any) -> None:
        self.push(*events)
        self.end()

    async def stream(self) -> AsyncIterator[Any]:
        try:
            while (item := await self._items.get()) is not None:
                yield item
        finally:
            self.closed = True


class SteeringClient(FakeAgentClient):
    """Hand-driven turns, plus the stream of each message sent mid-turn.

    ``stream_queued_prompt`` runs the pushed wire events through the same
    filter the real transports use, so a test can push what the backend
    actually sends a queued request (mirrored output of the running turn
    included) and see what the REPL does with it.
    """

    def __init__(self) -> None:
        super().__init__()
        self.turns: dict[str, Feed] = {}
        self.observers: dict[str, list[Feed]] = {}
        self.steered: list[str] = []
        self.restored_prompts: list[dict[str, Any]] = []
        # Hold the answer to the first stop request, and to the one after it
        # (the stop for a turn that began after the first), until set.
        self.hold_stop: asyncio.Event | None = None
        self.hold_late_stop: asyncio.Event | None = None
        # Prompt ids the backend still holds in its queue. Withdrawing one of
        # them takes it out; withdrawing anything else finds it gone.
        self.backend_queue: set[str] = set()
        self.withdrawals: list[tuple[str, str]] = []
        self.hold_withdraw: asyncio.Event | None = None
        self.backend_unreachable = False
        # Stop requests after this many never reach the backend.
        self.unreachable_after_stops: int | None = None

    def turn(self, message: str) -> Feed:
        return self.turns.setdefault(message, Feed())

    def observer(self, message: str, nth: int = 0) -> Feed:
        """The stream of the ``nth`` message with this text sent mid-turn."""

        feeds = self.observers.setdefault(message, [])
        while len(feeds) <= nth:
            feeds.append(Feed())
        return feeds[nth]

    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Mapping[str, Any]] | None = None,
        **options: Any,
    ) -> AsyncIterator[Any]:
        self.chat_requests.append(
            ChatRequest(
                message=message,
                thread_id=thread_id,
                user_id=user_id,
                attachments=tuple(attachments or ()),
                options=options,
            )
        )
        async for event in self.turn(message).stream():
            yield event

    async def stream_queued_prompt(
        self, message: str, thread_id: str, user_id: str = "default"
    ) -> AsyncIterator[Any]:
        nth = self.steered.count(message)
        self.steered.append(message)
        async for event in queue_observer_events(
            self.observer(message, nth).stream(), thread_id=thread_id
        ):
            yield event

    async def withdraw_queued_prompt(
        self, thread_id: str, prompt_id: str, user_id: str | None = None
    ) -> bool:
        self.withdrawals.append((thread_id, prompt_id))
        if self.hold_withdraw is not None:
            await self.hold_withdraw.wait()
        if self.backend_unreachable:
            raise ConnectionError("backend unreachable")
        if prompt_id in self.backend_queue:
            self.backend_queue.discard(prompt_id)
            return True
        return False

    async def stop(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        result = await super().stop(thread_id, user_id)
        if self.unreachable_after_stops is not None and (
            len(self.stop_requests) > self.unreachable_after_stops
        ):
            raise ConnectionError("backend unreachable")
        # A stop takes the queue as it finds it; the next one finds it empty.
        restored, self.restored_prompts = self.restored_prompts, []
        holds = {1: self.hold_stop, 2: self.hold_late_stop}
        if (held := holds.get(len(self.stop_requests))) is not None:
            await held.wait()
        return {**result, "status": "stopping", "restored_prompts": restored}


class Rig:
    """The REPL under test: app, runtime, shell and the composer buffer."""

    def __init__(self, client: FakeAgentClient, tmp_path: Path) -> None:
        self.client = client
        self.app, self.runtime, self.shell, self.buffer = make_shell_harness(
            client, tmp_path
        )

    async def start_turn(
        self, message: str, *, holds_thread: bool = True
    ) -> asyncio.Task[bool]:
        """Submit ``message`` on an idle prompt; its turn starts rendering.

        By default the backend then says the request took the thread, which
        is what a turn on an idle thread does first.
        """

        await self.submit(message)
        task = self.runtime.current_turn_task
        assert task is not None
        await settle()
        assert self.runtime.busy is True
        if holds_thread:
            self.client.turn(message).push(PROMOTED)
            await settle()
        return task

    async def submit(self, message: str | ComposerSubmission) -> None:
        submission = (
            message
            if isinstance(message, ComposerSubmission)
            else ComposerSubmission(message)
        )
        await self.app._submit_rich_submission_async(
            submission, self.shell.renderer, runtime=self.runtime
        )
        await settle()

    def transcript(self) -> list[tuple[str, str]]:
        return [
            (message.role, message.content)
            for message in self.shell.renderer.state.messages
        ]

    def panel(self) -> str:
        return "".join(text for _style, text in self.runtime.queued_panel_fragments())

    def notice(self) -> str:
        notice = self.runtime._status_notice
        return notice.message if notice is not None else ""

    def sent(self) -> list[str]:
        return [request.message for request in self.client.chat_requests]


async def settle() -> None:
    """Let every task that can run without new input run."""

    for _ in range(50):
        await asyncio.sleep(0)


def receipt(prompt_id: str) -> list[dict[str, Any]]:
    """What the backend answers a request it queued behind a running turn."""

    return [
        {"type": "queued", "content": "Waiting for current turn to halt..."},
        {
            "type": "prompt_queued",
            "prompt_id": prompt_id,
            "queue_thread_id": THREAD,
            "position": 1,
            "source": "user",
        },
    ]


def injected(*prompts: tuple[str, str]) -> dict[str, Any]:
    """The running turn absorbing ``(prompt_id, text)`` user messages."""

    return {
        "type": "prompt_injected",
        "batch_id": "batch-1",
        "count": len(prompts),
        "prompt_ids": [prompt_id for prompt_id, _text in prompts],
        "sources": ["user" for _prompt in prompts],
        "prompts": [
            {"prompt_id": prompt_id, "source": "user", "text": text}
            for prompt_id, text in prompts
        ],
    }


def response(text: str) -> dict[str, Any]:
    return {"type": "response", "content": text}


def test_the_restored_code_matches_the_backend() -> None:
    assert steering.RESTORED_CODE == RESTORED_ERROR_CODE


# --------------------------------------------------------------------------
# Delivery
# --------------------------------------------------------------------------


def test_a_message_sent_mid_turn_reaches_the_running_turn(tmp_path: Path) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        client.turn("first").push(response("Working on it.\n\n"))

        await rig.submit("second")

        # Sent now, not held until the turn is over.
        assert client.steered == ["second"]
        assert rig.runtime.queued_count == 1
        assert "queued 1: second" in rig.panel()
        assert rig.notice() == "Queued message (1)"

        client.observer("second").push(*receipt("p1"))
        await settle()
        assert rig.runtime.queued_count == 1

        # The running turn picks it up at its next tool boundary.
        batch = injected(("p1", "second"))
        client.turn("first").push(
            {"type": "turn_halted", "reason": "pending_prompts", "count": 1}, batch
        )
        await settle()
        assert rig.runtime.queued_count == 0
        assert rig.panel() == ""
        assert rig.notice() == ""

        # The queued request's own stream mirrors the running turn from the
        # injection on; that output already renders from the turn's stream.
        client.observer("second").finish(
            batch, response("Second handled."), {"type": "prompt_absorbed"}, DONE
        )
        client.turn("first").finish(response("Second handled."), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first"]
    assert rig.transcript() == [
        ("user", "first"),
        ("assistant", "Working on it.\n\n"),
        ("user", "second"),
        ("assistant", "Second handled."),
    ]
    assert rig.runtime.busy is False
    assert rig.buffer.text == ""


def test_the_queued_notice_counts_what_is_still_waiting(tmp_path: Path) -> None:
    async def exercise() -> None:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")

        await rig.submit("second")
        await rig.submit("third")
        client.observer("second").push(*receipt("p1"))
        client.observer("third").push(*receipt("p2"))
        await settle()
        assert rig.runtime.queued_count == 2
        assert rig.notice() == "Queued messages (2)"
        assert "queued 1: second" in rig.panel()
        assert "queued 2: third" in rig.panel()

        client.turn("first").push(injected(("p1", "second")))
        await settle()
        assert rig.runtime.queued_count == 1
        assert rig.notice() == "Queued message (1)"
        assert "queued 1: third" in rig.panel()

        client.turn("first").finish(injected(("p2", "third")), DONE)
        client.observer("second").end()
        client.observer("third").end()
        await task
        assert rig.runtime.queued_count == 0

    run(exercise())


def test_a_message_stays_listed_until_the_transcript_shows_it(tmp_path: Path) -> None:
    """Its own stream and the running turn's stream travel separately.

    Whichever says "absorbed" first, the message leaves the queued panel at
    the moment the transcript shows it, never before.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        batch = injected(("p1", "second"))

        client.observer("second").push(*receipt("p1"), batch)
        await settle()
        assert ("user", "second") not in rig.transcript()
        assert "queued 1: second" in rig.panel()

        client.turn("first").push(batch)
        await settle()
        assert ("user", "second") in rig.transcript()
        assert rig.panel() == ""

        client.observer("second").finish({"type": "prompt_absorbed"}, DONE)
        client.turn("first").finish(response("Second handled."), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.transcript().count(("user", "second")) == 1
    assert rig.buffer.text == ""
    assert rig.notice() == ""


def test_a_message_the_turn_showed_before_its_receipt_arrived_is_done(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        batch = injected(("p1", "second"))

        # The running turn's stream is ahead of the message's own: the
        # transcript shows it before this terminal knows its id.
        client.turn("first").push(batch, response("Second handled."))
        await settle()
        assert ("user", "second") in rig.transcript()

        client.observer("second").push(*receipt("p1"))
        await settle()
        assert rig.runtime.queued_count == 0

        client.observer("second").finish(batch, {"type": "prompt_absorbed"}, DONE)
        client.turn("first").finish(DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.transcript().count(("user", "second")) == 1
    assert rig.buffer.text == ""
    assert rig.notice() == ""
    assert rig.client.withdrawals == []


def test_what_one_turn_showed_is_remembered_when_the_next_starts_before_the_receipt(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        await rig.submit("third")
        batch = injected(("p1", "second"))

        # The turn on screen absorbs "second" before the receipt naming it has
        # arrived, and ends. "third" waited locally behind the unanswered one.
        client.turn("first").push(batch, response("Second handled."))
        client.turn("first").finish(DONE)
        await settle()
        assert client.steered == ["second"]

        client.observer("second").finish(
            *receipt("p1"), batch, {"type": "prompt_absorbed"}, DONE
        )
        await settle()
        assert "second" not in rig.panel()

        # Then "third" runs as the next turn.
        client.turn("third").finish(response("Third reply."), DONE)
        await task
        assert rig.transcript()[-2:] == [("user", "third"), ("assistant", "Third reply.")]
        return rig

    rig = run(exercise())

    assert rig.transcript().count(("user", "second")) == 1
    assert rig.notice() == ""
    assert rig.buffer.text == ""


@pytest.mark.parametrize(
    "submission",
    [
        ComposerSubmission("look at this", attachments=({"file_name": "a.txt"},)),
        ComposerSubmission("@helper summarize the logs"),
    ],
    ids=["attachment", "thread mention"],
)
def test_what_the_backend_queue_cannot_carry_waits_for_the_turn_to_end(
    tmp_path: Path, submission: ComposerSubmission
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")

        await rig.submit(submission)

        assert client.steered == []
        assert rig.runtime.queued_count == 1
        assert rig.sent() == ["first"]

        client.turn(submission.message).finish(DONE)
        client.turn("first").finish(response("ok"), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first", submission.message]
    assert rig.client.chat_requests[1].attachments == submission.attachments


def test_nothing_overtakes_a_message_that_is_waiting_locally(tmp_path: Path) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        with_file = ComposerSubmission(
            "look at this", attachments=({"file_name": "a.txt"},)
        )

        await rig.submit(with_file)
        await rig.submit("and then compare it")

        # Sending the second one now would put it ahead of the file it is about.
        assert client.steered == []
        assert rig.runtime.queued_count == 2

        client.turn("look at this").finish(DONE)
        client.turn("and then compare it").finish(DONE)
        client.turn("first").finish(response("ok"), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first", "look at this", "and then compare it"]


def test_a_message_for_another_thread_is_not_sent_into_the_running_turn(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        rig.app.state.thread_id = "thread-2"

        await rig.submit("for the other thread")

        assert client.steered == []

        client.turn("for the other thread").finish(DONE)
        client.turn("first").finish(DONE)
        await task
        return rig

    rig = run(exercise())

    assert [(r.message, r.thread_id) for r in rig.client.chat_requests] == [
        ("first", "thread-1"),
        ("for the other thread", "thread-2"),
    ]


def test_a_client_without_a_backend_queue_keeps_the_local_one(tmp_path: Path) -> None:
    class LocalOnlyClient(SteeringClient):
        stream_queued_prompt = None  # type: ignore[assignment]

    async def exercise() -> Rig:
        client = LocalOnlyClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")

        await rig.submit("second")

        assert rig.runtime.queued_count == 1
        assert rig.sent() == ["first"]

        client.turn("second").finish(DONE)
        client.turn("first").finish(DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first", "second"]


@pytest.mark.parametrize(
    "rendered_turn",
    [
        [],
        [*receipt("r1"), injected(("r1", "first")), response("Working. ")],
        [WAITING_FOR_THREAD],
        [
            {"type": "dispatched", "target_thread_id": "side-1", "title": "Side"},
            PROMOTED,
            response("Working. "),
        ],
    ],
    ids=[
        "has not been answered yet",
        "rides another turn",
        "waits for the thread",
        "runs on another thread",
    ],
)
def test_a_message_waits_until_the_turn_on_screen_is_known_to_hold_the_thread(
    tmp_path: Path, rendered_turn: list[Any]
) -> None:
    """Only the turn that holds the thread absorbs a message and shows it.

    Until the request on screen has said it is that turn, a message sent now
    could take the free thread ahead of it, or be absorbed by another
    client's turn where this terminal cannot show it. It waits for the turn
    on screen to end and then runs as a turn of its own.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first", holds_thread=False)
        client.turn("first").push(*rendered_turn)
        await settle()

        await rig.submit("second")

        assert client.steered == []
        assert rig.runtime.queued_count == 1
        assert rig.sent() == ["first"]

        client.turn("second").finish(response("Second handled."), DONE)
        client.turn("first").finish(response("First done."), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first", "second"]
    transcript = rig.transcript()
    assert transcript[-2:] == [("user", "second"), ("assistant", "Second handled.")]
    assert rig.buffer.text == ""


def test_a_message_typed_while_a_command_runs_no_turn_waits_for_it_to_finish(
    tmp_path: Path,
) -> None:
    """``/compact`` rewrites the thread without holding it.

    A message sent while it summarizes would start a turn beside it, and one
    of the two would overwrite the other's work.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        compaction = asyncio.create_task(
            rig.app._send_message_async(
                "/compact", rig.shell.renderer, runtime=rig.runtime
            )
        )
        await settle()
        client.turn("/compact").push({"type": "compacting", "message": "Compacting..."})
        await settle()

        await rig.submit("next question")

        assert client.steered == []
        assert rig.sent() == ["/compact"]
        assert "queued 1: next question" in rig.panel()

        client.turn("/compact").finish(
            {"type": "compacted", "messages_removed": 10},
            response("Conversation compacted."),
            DONE,
        )
        await compaction
        # It goes out once the compaction is over, without another keypress.
        await settle()
        assert rig.sent() == ["/compact", "next question"]
        client.turn("next question").finish(PROMOTED, response("Answer."), DONE)
        await rig.runtime.current_turn_task
        return rig

    rig = run(exercise())

    assert rig.transcript()[-2:] == [
        ("user", "next question"),
        ("assistant", "Answer."),
    ]
    assert rig.runtime.queued_count == 0
    assert rig.runtime.busy is False


def test_a_message_typed_as_a_waiting_one_is_sent_stays_behind_it(
    tmp_path: Path,
) -> None:
    """The moment the queue hands a waiting message on, nothing is ahead of it.

    A message typed right then must still not reach the backend first.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        with_file = ComposerSubmission(
            "look at this", attachments=({"file_name": "a.txt"},)
        )
        await rig.submit(with_file)
        client.turn("first").finish(response("First reply."), DONE)
        await settle()
        # "look at this" is on its way; the backend has not answered it.
        assert rig.sent() == ["first", "look at this"]

        await rig.submit("and then compare it")
        assert client.steered == []

        client.turn("look at this").finish(PROMOTED, response("Looked."), DONE)
        client.turn("and then compare it").finish(PROMOTED, response("Compared."), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first", "look at this", "and then compare it"]


@pytest.mark.parametrize("hears_of_it", ["before the turn on screen ends", "after"])
def test_a_message_absorbed_where_this_terminal_cannot_show_it_is_reported(
    tmp_path: Path, hears_of_it: str
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        client.turn("first").push(response("Working. "))
        # The turn on screen is over on the backend and another client's turn
        # has the thread, while this terminal still reads the end of the
        # first: "second" is queued behind that other turn.
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        await settle()

        # That turn picks "second" up. No stream rendered here is its stream,
        # so only the message's own stream says so.
        end_of_first = (DONE,)
        absorbed = (
            injected(("p1", "second")),
            response("Second handled."),
            {"type": "prompt_absorbed"},
            DONE,
        )
        if hears_of_it == "after":
            client.turn("first").finish(*end_of_first)
            await settle()
            # The backend no longer queues it and nothing has said why yet:
            # the prompt stays busy rather than guess.
            assert rig.runtime.busy is True
            assert "queued 1: second" in rig.panel()
            client.observer("second").finish(*absorbed)
        else:
            client.observer("second").finish(*absorbed)
            await settle()
            assert "queued 1: second" in rig.panel()
            client.turn("first").finish(*end_of_first)
        await task
        return rig

    rig = run(exercise())

    # Delivered, so not handed back (resending would deliver it twice), and
    # not left listed as if it were still waiting.
    assert rig.buffer.text == ""
    assert rig.runtime.queued_count == 0
    assert rig.panel() == ""
    assert "not showing" in rig.notice()
    assert rig.runtime._status_notice.level == "warning"
    assert rig.sent() == ["first"]
    assert ("user", "second") not in rig.transcript()
    assert rig.runtime.busy is False


def test_a_message_typed_after_stop_is_not_sent_into_the_stopping_turn(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")

        await rig.shell._stop_current_turn()
        # The stop is acknowledged but the turn is still winding down.
        assert rig.runtime.busy is True
        await rig.submit("new plan")

        assert client.steered == []
        assert rig.sent() == ["first"]

        client.turn("new plan").finish(DONE)
        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first", "new plan"]
    assert rig.buffer.text == ""


def test_a_command_typed_after_stop_does_not_reopen_the_stopping_turn(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.shell._stop_current_turn()

        client.turn("/done later").finish(response("Follow-up armed."), DONE)
        await rig.shell._handle_submission_async(ComposerSubmission("/done later"))
        await settle()
        await rig.submit("new plan")

        assert client.steered == []

        client.turn("new plan").finish(DONE)
        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first", "/done later", "new plan"]


# --------------------------------------------------------------------------
# Over the real HTTP transport
# --------------------------------------------------------------------------


class WireFeed:
    """One POST /chat response: raw SSE events the test sends by hand."""

    def __init__(self) -> None:
        self._items: asyncio.Queue[Any] = asyncio.Queue()

    def push(self, *events: dict[str, Any]) -> None:
        for event in events:
            self._items.put_nowait({"thread_id": THREAD, **event})

    def finish(self, *events: dict[str, Any]) -> None:
        self.push(*events)
        self._items.put_nowait(None)

    async def stream(self) -> AsyncIterator[dict[str, Any]]:
        while (item := await self._items.get()) is not None:
            yield item


class WireAPI:
    """The backend's HTTP API as ``APIAgentClient`` calls it."""

    base_url = "http://api"

    def __init__(self) -> None:
        self.posted: list[str] = []
        self.responses: dict[str, WireFeed] = {}

    def response_to(self, message: str) -> WireFeed:
        return self.responses.setdefault(message, WireFeed())

    async def chat_stream(self, *, message: str, **_request: Any):
        self.posted.append(message)
        async for event in self.response_to(message).stream():
            yield event


def test_the_wire_says_when_a_turn_can_take_more_messages(tmp_path: Path) -> None:
    """The REPL and the transport agree on what the backend actually sends.

    A turn's stream opens with ``turn_started``. Until it has arrived a typed
    message is held; after it, the message is POSTed into that turn.
    """

    async def exercise() -> tuple[Rig, WireAPI]:
        api = WireAPI()
        rig = Rig(APIAgentClient(api), tmp_path)  # type: ignore[arg-type]
        await rig.submit("first")
        await rig.submit("too early")
        # Nothing has come back for "first" yet: the thread may still be free.
        assert api.posted == ["first"]

        api.response_to("first").push(
            {"type": "turn_started", "turn_id": "turn-1", "seq": 1},
            {"type": "response", "content": "Working. ", "seq": 2},
        )
        api.response_to("too early").finish(
            {"type": "turn_started", "turn_id": "turn-2", "seq": 1},
            {"type": "response", "content": "Early handled.", "seq": 2},
            {"type": "done", "seq": 3},
        )
        await settle()
        # An earlier message waits locally, so order still rules: no steering.
        await rig.submit("held back")
        assert api.posted == ["first"]

        api.response_to("first").finish({"type": "done", "seq": 3})
        api.response_to("held back").push(
            {"type": "turn_started", "turn_id": "turn-3", "seq": 1}
        )
        await settle()
        assert api.posted == ["first", "too early", "held back"]

        # "held back" holds the thread now: this one goes out at once.
        await rig.submit("steered")
        assert api.posted[-1] == "steered"
        batch = {
            "type": "prompt_injected",
            "prompt_ids": ["p1"],
            "prompts": [{"prompt_id": "p1", "source": "user", "text": "steered"}],
        }
        api.response_to("steered").finish(
            {"type": "queued", "content": "Waiting for current turn to halt..."},
            {"type": "prompt_queued", "prompt_id": "p1"},
            batch,
            {"type": "response", "content": "Steered handled."},
            {"type": "done"},
        )
        api.response_to("held back").finish(
            {**batch, "seq": 2},
            {"type": "response", "content": "Steered handled.", "seq": 3},
            {"type": "done", "seq": 4},
        )
        await rig.runtime.current_turn_task
        return rig, api

    rig, api = run(exercise())

    assert api.posted == ["first", "too early", "held back", "steered"]
    assert rig.transcript()[-4:] == [
        ("user", "held back"),
        ("assistant", ""),
        ("user", "steered"),
        ("assistant", "Steered handled."),
    ]
    assert rig.buffer.text == ""
    assert rig.runtime.busy is False


# --------------------------------------------------------------------------
# A queued message that becomes a turn of its own
# --------------------------------------------------------------------------


def test_a_message_that_takes_the_thread_renders_as_the_next_turn(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")

        await rig.submit("second")
        # The running turn was already past its last drain: the backend holds
        # the request for the lock and then runs it as a normal turn. That
        # turn can start before this client has read the end of the first.
        client.observer("second").push(
            {"type": "queued", "content": "Waiting for current turn to finish..."},
            PROMOTED,
            response("Second reply."),
        )
        await settle()
        assert rig.transcript() == [("user", "first"), ("assistant", "")]
        assert rig.runtime.queued_count == 1

        client.turn("first").finish(response("First reply."), DONE)
        await settle()
        assert rig.runtime.busy is True
        assert rig.runtime.queued_count == 0
        assert rig.transcript() == [
            ("user", "first"),
            ("assistant", "First reply."),
            ("user", "second"),
            ("assistant", "Second reply."),
        ]

        client.observer("second").finish(DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first"]
    assert rig.runtime.busy is False
    assert rig.shell.renderer.state.turn_status == "complete"


def test_a_message_typed_during_the_turn_a_message_became_is_sent_into_it(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        client.observer("second").push(
            WAITING_FOR_THREAD, PROMOTED, response("Second reply. ")
        )
        client.turn("first").finish(response("First reply."), DONE)
        await settle()
        # The turn on screen is now the one "second" became.
        assert rig.transcript()[-1] == ("assistant", "Second reply. ")

        await rig.submit("third")
        assert client.steered == ["second", "third"]

        client.observer("third").push(*receipt("p3"))
        batch = injected(("p3", "third"))
        client.observer("second").finish(batch, response("Third handled."), DONE)
        client.observer("third").finish(batch, {"type": "prompt_absorbed"}, DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first"]
    assert rig.transcript()[-2:] == [("user", "third"), ("assistant", "Third handled.")]


def test_a_turn_already_running_goes_before_messages_that_wait_locally(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")

        await rig.submit("second")
        await rig.submit(
            ComposerSubmission("third", attachments=({"file_name": "a.txt"},))
        )
        assert client.steered == ["second"]

        # The backend is holding "second" for the thread. That says nothing
        # yet about whether it will be absorbed or run as a turn of its own.
        client.observer("second").push(
            {"type": "queued", "content": "Waiting for current turn to finish..."}
        )
        client.turn("third").finish(response("Third reply."), DONE)
        client.turn("first").finish(response("First reply."), DONE)
        await settle()
        # Until the backend answers that, "third" must not be sent ahead of it.
        assert rig.sent() == ["first"]

        client.observer("second").finish(PROMOTED, response("Second reply."), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first", "third"]
    assert [text for role, text in rig.transcript() if role == "user"] == [
        "first",
        "second",
        "third",
    ]


def test_a_message_sent_during_a_slash_command_turn_is_steered_too(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        # Chat-stream commands (/skill, /orchestrate, ...) run a full turn
        # straight through the turn seam, outside the submission chain.
        task = asyncio.create_task(
            rig.app._send_message_async(
                "/skill deploy", rig.shell.renderer, runtime=rig.runtime
            )
        )
        await settle()
        assert rig.runtime.busy is True
        client.turn("/skill deploy").push(PROMOTED)
        await settle()

        await rig.submit("second")
        assert client.steered == ["second"]

        client.observer("second").finish(PROMOTED, response("Second reply."), DONE)
        client.turn("/skill deploy").finish(response("Deployed."), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.transcript() == [
        ("user", "/skill deploy"),
        ("assistant", "Deployed."),
        ("user", "second"),
        ("assistant", "Second reply."),
    ]
    assert rig.runtime.busy is False


def test_a_message_queued_behind_the_turn_rendered_next_is_left_for_it(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        await rig.submit("third")
        # "second" arrived too late for the first turn and took the thread;
        # "third" was then queued behind the turn "second" became.
        client.observer("second").push(
            WAITING_FOR_THREAD, PROMOTED, response("Second reply. ")
        )
        client.observer("third").push(*receipt("p3"))
        client.backend_queue = {"p3"}
        client.turn("first").finish(response("First reply."), DONE)
        await settle()

        batch = injected(("p3", "third"))
        client.observer("second").finish(batch, response("Third handled."), DONE)
        client.observer("third").finish(batch, {"type": "prompt_absorbed"}, DONE)
        await task
        return rig

    rig = run(exercise())

    # Still in the backend's queue when the first turn ended, and rightly so.
    assert rig.client.backend_queue == {"p3"}
    assert rig.transcript() == [
        ("user", "first"),
        ("assistant", "First reply."),
        ("user", "second"),
        ("assistant", "Second reply. "),
        ("user", "third"),
        ("assistant", "Third handled."),
    ]
    assert rig.buffer.text == ""


def test_a_stranded_message_older_than_the_next_turn_is_taken_back_first(
    tmp_path: Path,
) -> None:
    """Left in the queue, the newer message's turn would absorb it out of order."""

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        await rig.submit("third")
        # Another client stopped the turn. "second" reached its queue too late
        # to be drained; "third" arrived once it had let go of the thread.
        client.observer("second").push(*receipt("p2"))
        client.backend_queue = {"p2"}
        client.observer("third").push(
            WAITING_FOR_THREAD, PROMOTED, response("Third reply.")
        )
        client.turn("first").finish(*STOPPED)
        await settle()
        assert rig.buffer.text == "second"

        client.observer("third").finish(DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.client.backend_queue == set()
    assert rig.buffer.text == "second"
    assert [text for role, text in rig.transcript() if role == "user"] == [
        "first",
        "third",
    ]
    assert rig.transcript()[-1] == ("assistant", "Third reply.")


def test_a_message_typed_before_the_previous_one_is_answered_waits_and_keeps_its_place(
    tmp_path: Path,
) -> None:
    """Typed while the turn is in its closing phase (its queue shut, the thread
    still held, e.g. by post-turn compaction), two requests in flight would each
    poll for the thread and race. Only one is ever out unanswered: the next
    waits locally, so they run as typed.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        await rig.submit("third")

        assert client.steered == ["second"]
        assert "queued 1: second" in rig.panel()
        assert "queued 2: third" in rig.panel()

        # The backend has no queue left to put "second" in: it waits for the
        # thread, which says nothing on the wire yet.
        client.observer("second").push(WAITING_FOR_THREAD)
        client.turn("first").finish(response("First reply."), DONE)
        await settle()
        assert client.steered == ["second"]

        # "second" wins the thread and renders; "third" runs after it, as
        # everything that waited locally does.
        client.observer("second").push(PROMOTED, response("Second reply. "))
        await settle()
        assert rig.transcript()[-2:] == [
            ("user", "second"),
            ("assistant", "Second reply. "),
        ]
        client.observer("second").finish(DONE)
        client.turn("third").finish(response("Third reply."), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.transcript()[-4:] == [
        ("user", "second"),
        ("assistant", "Second reply. "),
        ("user", "third"),
        ("assistant", "Third reply."),
    ]
    assert rig.client.steered == ["second"]
    assert rig.sent() == ["first", "third"]
    assert rig.buffer.text == ""
    assert rig.client.withdrawals == []
    assert rig.runtime.busy is False


def test_leaving_the_repl_sends_nothing_more_and_takes_nothing_back(
    tmp_path: Path,
) -> None:
    """Closing the steering view must not act on the backend's queue.

    Cancelling the watchers ends each message's wait; that must neither send
    the next message waiting locally nor withdraw one the backend still holds.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        client.observer("second").push(*receipt("p2"))
        client.backend_queue.add("p2")
        await settle()
        await rig.submit("third")
        await rig.submit("fourth")
        assert client.steered == ["second", "third"]

        # The turn ends (stopped elsewhere) without draining "second"; the
        # chain waits for "third" to be answered before settling the queue.
        client.turn("first").finish(*STOPPED)
        await settle()
        assert not task.done()

        await rig.runtime.steering.aclose()
        await settle()
        return rig

    rig = run(exercise())

    assert rig.client.steered == ["second", "third"]
    assert rig.client.withdrawals == []


def test_a_message_answered_while_others_wait_locally_lets_the_oldest_go(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        for message in ("second", "third", "fourth"):
            await rig.submit(message)
        assert client.steered == ["second"]

        client.observer("second").push(*receipt("p2"))
        await settle()
        assert client.steered == ["second", "third"]
        client.observer("third").push(*receipt("p3"))
        await settle()
        assert client.steered == ["second", "third", "fourth"]

        client.observer("fourth").push(*receipt("p4"))
        batch = injected(("p2", "second"), ("p3", "third"), ("p4", "fourth"))
        client.turn("first").finish(batch, response("All three."), DONE)
        for message in ("second", "third", "fourth"):
            client.observer(message).finish(batch, {"type": "prompt_absorbed"}, DONE)
        await task
        return rig

    rig = run(exercise())

    assert [text for role, text in rig.transcript() if role == "user"] == [
        "first",
        "second",
        "third",
        "fourth",
    ]
    assert rig.sent() == ["first"]
    assert rig.runtime.queued_count == 0


# --------------------------------------------------------------------------
# A command typed while a turn runs
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "reply"),
    [
        ("/done run the tests", "Follow-up armed."),
        ("/compact", "Cannot compact while the thread is processing."),
    ],
    ids=["a follow-up is armed", "a compaction is refused"],
)
def test_a_command_answered_mid_turn_leaves_the_turn_its_queued_messages(
    tmp_path: Path, command: str, reply: str
) -> None:
    """The command's reply is over in a moment; the turn it was typed into is not."""

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        client.turn("first").push(response("Running a long tool. "))
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        await settle()

        client.turn(command).finish(response(reply), DONE)
        await rig.shell._handle_submission_async(ComposerSubmission(command))
        await settle()

        # "second" is still the running turn's to pick up.
        assert client.withdrawals == []
        assert client.backend_queue == {"p1"}
        assert rig.buffer.text == ""
        assert "queued 1: second" in rig.panel()
        assert rig.runtime.busy is True
        # And the turn still takes new messages.
        await rig.submit("third")
        assert client.steered == ["second", "third"]
        client.observer("third").push(*receipt("p2"))

        batch = injected(("p1", "second"), ("p2", "third"))
        client.turn("first").finish(batch, response("Both handled."), DONE)
        client.observer("second").finish(batch, {"type": "prompt_absorbed"}, DONE)
        client.observer("third").finish(batch, {"type": "prompt_absorbed"}, DONE)
        await task
        return rig

    rig = run(exercise())

    users = [text for role, text in rig.transcript() if role == "user"]
    assert users[-2:] == ["second", "third"]
    assert rig.transcript()[-1] == ("assistant", "Both handled.")
    assert rig.buffer.text == ""
    assert rig.runtime.busy is False


def test_a_message_that_waited_through_a_command_turn_is_sent_when_it_ends(
    tmp_path: Path,
) -> None:
    """A chat-stream command runs its turn outside the chain that drains the queue."""

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        command = asyncio.create_task(
            rig.app._send_message_async(
                "/skill deploy", rig.shell.renderer, runtime=rig.runtime
            )
        )
        await settle()
        client.turn("/skill deploy").push(PROMOTED)
        with_file = ComposerSubmission(
            "look at this", attachments=({"file_name": "a.txt"},)
        )
        await rig.submit(with_file)
        assert rig.sent() == ["/skill deploy"]

        client.turn("/skill deploy").finish(response("Deployed."), DONE)
        await command
        await settle()
        assert rig.sent() == ["/skill deploy", "look at this"]
        assert rig.client.chat_requests[1].attachments == with_file.attachments

        client.turn("look at this").finish(PROMOTED, response("Looked."), DONE)
        await rig.runtime.current_turn_task
        return rig

    rig = run(exercise())

    assert rig.transcript()[-2:] == [("user", "look at this"), ("assistant", "Looked.")]
    assert rig.panel() == ""
    assert rig.runtime.busy is False


def test_a_stop_during_a_command_turn_returns_what_waited_instead_of_sending_it(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        command = asyncio.create_task(
            rig.app._send_message_async(
                "/skill deploy", rig.shell.renderer, runtime=rig.runtime
            )
        )
        await settle()
        await rig.submit(
            ComposerSubmission("look at this", attachments=({"file_name": "a.txt"},))
        )

        # The stopped turn ends before the stop request has been answered.
        client.hold_stop = asyncio.Event()
        assert rig.shell._request_stop() is True
        await settle()
        client.turn("/skill deploy").finish(*STOPPED)
        await command
        await settle()
        assert rig.sent() == ["/skill deploy"]

        client.hold_stop.set()
        await rig.runtime._stop_task
        await settle()
        return rig

    rig = run(exercise())

    assert rig.sent() == ["/skill deploy"]
    assert rig.buffer.text == "look at this"
    assert rig.runtime.queued_count == 0


# --------------------------------------------------------------------------
# Stop
# --------------------------------------------------------------------------


@pytest.mark.parametrize("stream_reports_first", [False, True])
def test_stop_hands_a_backend_queued_message_back_exactly_once(
    tmp_path: Path, stream_reports_first: bool
) -> None:
    """The stop response and the message's own stream both report the restore.

    They travel on different connections, so either can arrive first.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        await settle()
        client.restored_prompts = [
            {"text": "second", "prompt_id": "p1", "source_label": "U", "user_id": "u"}
        ]

        if stream_reports_first:
            client.hold_stop = asyncio.Event()
            stop = asyncio.create_task(rig.shell._stop_current_turn())
            await settle()
            client.observer("second").finish(RESTORED)
            await settle()
            client.hold_stop.set()
            await stop
        else:
            await rig.shell._stop_current_turn()
            client.observer("second").finish(RESTORED)
            await settle()

        assert rig.buffer.text == "second"
        assert rig.runtime.queued_count == 0
        assert rig.notice() == (
            "Stop requested; 1 queued message returned to the composer."
        )

        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    # Handed back, never auto-sent.
    assert rig.sent() == ["first"]
    assert rig.buffer.text == "second"


def test_a_message_another_stop_took_while_ours_was_on_its_way_still_comes_back(
    tmp_path: Path,
) -> None:
    """Two clients press stop; the other one's gets there first.

    The message's stream reports the restore while this terminal's stop is
    out, and that stop's answer names nothing: the queue was already empty.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        await settle()

        client.hold_stop = asyncio.Event()
        stop = asyncio.create_task(rig.shell._stop_current_turn())
        await settle()
        client.observer("second").finish(RESTORED)
        await settle()
        client.hold_stop.set()
        await stop

        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second"
    assert rig.notice() == "Stop requested; 1 queued message returned to the composer."
    assert rig.runtime.queued_count == 0
    assert rig.sent() == ["first"]


def test_stop_restores_a_message_whose_receipt_had_not_arrived(tmp_path: Path) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        # The backend queued it, but its receipt is still on the wire when the
        # stop response (which names it) comes back.
        client.restored_prompts = [{"text": "second", "prompt_id": "p9"}]

        await rig.shell._stop_current_turn()
        assert rig.buffer.text == "second"

        # The receipt is what ties the message to what the stop handed back.
        client.observer("second").push(*receipt("p9"))
        await settle()
        assert rig.runtime.queued_count == 0
        assert rig.panel() == ""

        client.observer("second").finish(RESTORED)
        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second"
    assert rig.sent() == ["first"]
    assert rig.notice() == "Stop requested; 1 queued message returned to the composer."


def test_a_stop_that_restores_another_clients_identical_message_keeps_ours_tracked(
    tmp_path: Path,
) -> None:
    """Two clients queued the same words; the stop response names only one.

    Matching ours to it by text would write ours off while it is still on its
    way to the backend. Ours has a fate of its own: here it reaches the thread
    once the stopped turn has let go of it, and is stopped in turn.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("continue")
        client.restored_prompts = [{"text": "continue", "prompt_id": "desktop-1"}]

        await rig.shell._stop_current_turn()
        # The other client's message goes to whoever pressed stop (#16) ...
        assert rig.buffer.text == "continue"
        # ... and ours is still out there.
        assert "queued 1: continue" in rig.panel()

        client.turn("first").finish(*STOPPED)
        client.observer("continue").finish(PROMOTED, *STOPPED)
        await task
        return rig

    rig = run(exercise())

    # Theirs and ours, each once.
    assert rig.buffer.text == "continue\n---\ncontinue"
    assert ("user", "continue") not in rig.transcript()
    assert rig.runtime.queued_count == 0
    assert rig.runtime.busy is False


def test_stop_returns_only_the_one_of_two_identical_messages_still_queued(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("ok")
        await rig.submit("ok")
        client.observer("ok", 0).push(*receipt("p1"))
        client.observer("ok", 1).push(*receipt("p2"))
        await settle()
        assert client.steered == ["ok", "ok"]
        assert rig.runtime.queued_count == 2

        # The turn absorbs the first; the second is still queued at the stop.
        batch = injected(("p1", "ok"))
        client.turn("first").push(batch, response("Noted. "))
        client.observer("ok", 0).push(batch, response("Noted. "))
        await settle()
        assert rig.runtime.queued_count == 1
        client.restored_prompts = [{"text": "ok", "prompt_id": "p2"}]

        await rig.shell._stop_current_turn()
        client.observer("ok", 0).finish(CANCELLED, DONE)
        client.observer("ok", 1).finish(RESTORED)
        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "ok"
    assert rig.transcript().count(("user", "ok")) == 1
    assert rig.runtime.queued_count == 0
    assert rig.notice() == "Stop requested; 1 queued message returned to the composer."
    assert rig.sent() == ["first"]


def test_stop_tells_two_identical_messages_apart_before_either_receipt(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("ok")
        await rig.submit("ok")
        # The first is on its way, unanswered; the second waits locally. The
        # stop finds nothing queued and returns the local one.
        assert client.steered == ["ok"]

        await rig.shell._stop_current_turn()
        assert rig.buffer.text == "ok"
        assert rig.runtime.queued_count == 1

        client.turn("first").finish(*STOPPED)
        # The first then finds the thread free, and the stop catches up with it.
        client.observer("ok", 0).finish(PROMOTED, *STOPPED)
        await task
        await settle()
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "ok\n---\nok"
    assert ("user", "ok") not in rig.transcript()
    assert rig.runtime.queued_count == 0
    assert rig.runtime.busy is False


def test_stopping_a_turn_does_not_return_a_message_it_already_absorbed(
    tmp_path: Path,
) -> None:
    """The backend mirrors the stop into the stream of every absorbed message.

    The message is in the transcript and in the thread by then, so handing it
    back would invite the user to send it a second time.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        batch = injected(("p1", "second"))
        client.turn("first").push(batch, response("On it. "))
        client.observer("second").push(batch, response("On it. "))
        await settle()

        # Nothing is queued any more, so the stop hands nothing back.
        await rig.shell._stop_current_turn()
        client.observer("second").finish(CANCELLED, DONE)
        client.turn("first").finish(*STOPPED)
        await task
        await settle()
        return rig

    rig = run(exercise())

    assert rig.buffer.text == ""
    assert rig.transcript().count(("user", "second")) == 1
    assert rig.notice() == "Stop requested."
    assert rig.runtime.queued_count == 0
    assert rig.sent() == ["first"]


@pytest.mark.parametrize("own_stream_reported_the_absorption", [True, False])
def test_a_failure_after_the_turn_absorbed_a_message_is_not_the_messages(
    tmp_path: Path, own_stream_reported_the_absorption: bool
) -> None:
    """Once the transcript shows a message, no later error hands it back.

    The message's own copy of the absorption can be missing (the backend
    drops fan-out events for a reader that falls behind); the turn's stream
    showing it is proof enough.
    """

    failure = {
        "type": "error",
        "code": "inject_failed",
        "content": "Failed to inject queued prompt: provider error",
    }

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        batch = injected(("p1", "second"))
        client.turn("first").push(batch)
        if own_stream_reported_the_absorption:
            client.observer("second").push(batch)
        await settle()

        client.observer("second").finish(failure, DONE)
        client.turn("first").finish(failure, DONE)
        await task
        await settle()
        return rig

    rig = run(exercise())

    assert rig.buffer.text == ""
    assert rig.transcript().count(("user", "second")) == 1
    assert "returned to the composer" not in rig.notice()
    assert rig.runtime.queued_count == 0


def test_stop_puts_backend_messages_before_locally_waiting_ones(tmp_path: Path) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        await rig.submit(
            ComposerSubmission("third", attachments=({"file_name": "a.txt"},))
        )
        client.observer("second").push(*receipt("p1"))
        await settle()
        client.restored_prompts = [{"text": "second", "prompt_id": "p1"}]

        await rig.shell._stop_current_turn()

        client.observer("second").finish(RESTORED)
        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second\n---\nthird"
    assert rig.runtime.queued_count == 0
    assert rig.sent() == ["first"]


def test_a_stop_from_another_client_returns_the_message_here_too(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        rig.buffer.text = "half-typed draft"
        await rig.submit("second")

        client.observer("second").finish(*receipt("p1"), RESTORED)
        await settle()

        assert rig.buffer.text == "half-typed draft\n---\nsecond"
        assert rig.runtime.queued_count == 0
        assert "returned to the composer" in rig.notice()

        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first"]


# --------------------------------------------------------------------------
# A message the stop was too early for
# --------------------------------------------------------------------------


async def stop_overtakes(rig: Rig, *messages: str) -> asyncio.Task[bool]:
    """A turn is stopped while ``messages`` are still on their way to it.

    The stop reaches the backend first and finds nothing queued; the stopped
    turn then lets go of the thread.
    """

    task = await rig.start_turn("first")
    rig.client.turn("first").push(response("Working. "))
    for message in messages:
        await rig.submit(message)
    await rig.shell._stop_current_turn()
    rig.client.turn("first").finish(*STOPPED)
    await settle()
    assert len(rig.client.stop_requests) == 1
    return task


def test_a_message_that_reaches_the_thread_after_the_stop_is_stopped_and_returned(
    tmp_path: Path,
) -> None:
    """It finds the thread free and starts a turn of its own.

    The user asked for everything to stop, so that turn is stopped as well
    and the text comes back, instead of running unasked.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await stop_overtakes(rig, "second")

        client.observer("second").push(WAITING_FOR_THREAD, PROMOTED)
        await settle()
        assert len(client.stop_requests) == 2
        # Neither shown nor returned until its stream says how it ended.
        assert ("user", "second") not in rig.transcript()
        assert rig.buffer.text == ""
        assert rig.runtime.busy is True

        client.observer("second").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second"
    assert ("user", "second") not in rig.transcript()
    assert "returned to the composer" in rig.notice()
    assert rig.sent() == ["first"]
    assert rig.runtime.queued_count == 0
    assert rig.runtime.busy is False


@pytest.mark.parametrize(
    "ending", [STOPPED, (DONE,)], ids=["stopped mid-answer", "finished first"]
)
def test_a_late_turn_that_ran_before_the_stop_reached_it_is_shown(
    tmp_path: Path, ending: tuple[Any, ...]
) -> None:
    """What it did is on the thread. Handing the text back would hide that."""

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await stop_overtakes(rig, "second")

        client.observer("second").finish(
            WAITING_FOR_THREAD, PROMOTED, response("Ran anyway. "), *ending
        )
        await task
        return rig

    rig = run(exercise())

    assert len(rig.client.stop_requests) == 2
    shown = [entry for entry in rig.transcript() if entry[0] != "system"]
    (echo_role, echo), (reply_role, reply) = shown[-2:]
    assert (echo_role, echo) == ("user", "second")
    assert reply_role == "assistant"
    assert reply == "Ran anyway. "
    # The first turn was stopped; so was this one if the stop caught it
    # mid-answer. Each says so once, where it ended.
    stops = [entry for entry in rig.transcript() if entry == ("system", "Stopped.")]
    assert len(stops) == (2 if ending is STOPPED else 1)
    assert (rig.transcript()[-1] == ("system", "Stopped.")) is (ending is STOPPED)
    assert rig.buffer.text == ""
    assert rig.runtime.busy is False


def test_a_late_turn_that_failed_on_its_own_is_shown_with_its_error(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await stop_overtakes(rig, "second")

        client.observer("second").finish(
            WAITING_FOR_THREAD,
            PROMOTED,
            {"type": "error", "code": "provider_error", "content": "Model unavailable."},
            DONE,
        )
        await settle()
        # The stop for it found nothing to stop; the prompt is not left busy.
        assert rig.runtime.busy is False
        await task
        return rig

    rig = run(exercise())

    echo, reply = rig.transcript()[-2:]
    assert echo == ("user", "second")
    assert "Model unavailable." in reply[1]
    assert rig.buffer.text == ""


def test_a_late_turn_is_shown_when_the_stop_for_it_cannot_be_sent(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await stop_overtakes(rig, "second")
        client.unreachable_after_stops = 1

        client.observer("second").push(WAITING_FOR_THREAD, PROMOTED)
        await settle()
        # Nothing will stop it now, so it is on screen from the start.
        assert rig.transcript()[-2:] == [("user", "second"), ("assistant", "")]

        client.observer("second").finish(response("Second reply."), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.transcript()[-1] == ("assistant", "Second reply.")
    assert rig.buffer.text == ""


def test_stopping_returns_a_waiting_message_and_the_late_one_before_it_once_each(
    tmp_path: Path,
) -> None:
    """The stop overtakes "second"; "third" waited locally behind it.

    The stop returns "third" at once. "second" then takes the free thread and
    is stopped too, and comes back after it. Neither runs, neither twice.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await stop_overtakes(rig, "second", "third")
        assert client.steered == ["second"]
        assert rig.buffer.text == "third"

        client.observer("second").push(WAITING_FOR_THREAD, PROMOTED)
        await settle()
        assert len(client.stop_requests) == 2
        client.observer("second").finish(*STOPPED)
        await task
        await settle()
        return rig

    rig = run(exercise())

    assert sorted(rig.buffer.text.split("\n---\n")) == ["second", "third"]
    assert [text for role, text in rig.transcript() if role == "user"] == ["first"]
    assert rig.sent() == ["first"]
    assert rig.runtime.queued_count == 0


def test_two_stops_in_flight_still_return_each_message_once(tmp_path: Path) -> None:
    """The first stop's answer can arrive after a late turn was stopped too.

    What the first stop took out of the queue is still its answer's to return.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        await rig.submit("third")
        client.observer("second").push(*receipt("p1"))
        await settle()
        client.restored_prompts = [{"text": "second", "prompt_id": "p1"}]
        client.hold_stop = asyncio.Event()
        stop = asyncio.create_task(rig.shell._stop_current_turn())
        await settle()

        client.observer("second").finish(RESTORED)
        client.turn("first").finish(*STOPPED)
        # "third" reaches the free thread before the first stop is answered.
        client.observer("third").finish(WAITING_FOR_THREAD, PROMOTED, *STOPPED)
        await settle()
        assert len(client.stop_requests) == 2

        client.hold_stop.set()
        await stop
        await task
        return rig

    rig = run(exercise())

    assert sorted(rig.buffer.text.split("\n---\n")) == ["second", "third"]
    assert rig.runtime.queued_count == 0


# --------------------------------------------------------------------------
# A message that comes back while a form has the composer
# --------------------------------------------------------------------------


def approval_form() -> form_panel.FormSpec:
    async def on_confirm(_result: form_panel.FormResult) -> CommandResult:
        return CommandResult()

    return form_panel.FormSpec(
        title="Approve tool call?",
        tabs=(
            form_panel.FormTab(
                label="Decision",
                fields=(form_panel.FormField(kind="text", key="reason"),),
            ),
        ),
        on_confirm=on_confirm,
    )


@pytest.mark.parametrize("stopped_by", ["another client", "this terminal"])
@pytest.mark.parametrize("draft", ["half-typed draft", ""], ids=["a draft", "no draft"])
def test_a_message_returned_while_a_form_is_open_shows_when_the_form_closes(
    tmp_path: Path, stopped_by: str, draft: str
) -> None:
    """A form borrows the composer and gives the chat draft back when it closes.

    Text returned in between belongs to the chat draft, not to the form's
    input, which the form discards.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        await settle()
        rig.buffer.text = draft
        rig.buffer.cursor_position = len(draft)
        rig.runtime.open_form(approval_form())
        rig.buffer.text = "because"

        if stopped_by == "this terminal":
            client.restored_prompts = [{"text": "second", "prompt_id": "p1"}]
            await rig.shell._stop_current_turn()
        client.observer("second").finish(RESTORED)
        await settle()

        # What is being typed into the form is left alone ...
        assert rig.buffer.text == "because"
        assert rig.runtime.queued_count == 0
        rig.runtime.close_form()
        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    # ... and neither the draft nor the message is lost.
    assert rig.buffer.text == (f"{draft}\n---\nsecond" if draft else "second")
    assert rig.sent() == ["first"]


# --------------------------------------------------------------------------
# A turn that ends with a message still queued behind it
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "backend_tells_the_stream", ["before answering", "after answering", "never"]
)
def test_a_message_left_queued_on_a_turn_stopped_elsewhere_comes_back_once(
    tmp_path: Path, backend_tells_the_stream: str
) -> None:
    """A turn that is stopping still takes a message into its queue, then never drains it.

    Whoever stopped it (another client, a /stop command) did not tell this
    terminal, so the message was sent. Left there, the NEXT turn would absorb
    it, after that turn's own newer message.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("change of plan")
        client.observer("change of plan").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        answer = asyncio.Event()
        if backend_tells_the_stream == "before answering":
            client.hold_withdraw = answer

        client.turn("first").finish(*STOPPED)
        await settle()
        # Taking it back also ends the message's own stream, on another
        # connection: the two reports can arrive in either order.
        if backend_tells_the_stream == "before answering":
            client.observer("change of plan").finish(WITHDRAWN)
            await settle()
            answer.set()
        elif backend_tells_the_stream == "after answering":
            client.observer("change of plan").finish(WITHDRAWN)
        await task
        await settle()
        return rig

    rig = run(exercise())

    assert rig.client.backend_queue == set()
    assert rig.buffer.text == "change of plan"
    assert rig.runtime.queued_count == 0
    assert rig.panel() == ""
    assert rig.notice() == (
        "Message returned to the composer: the turn ended before it could pick it up."
    )
    assert rig.runtime._status_notice.level == "warning"
    assert rig.sent() == ["first"]
    assert rig.runtime.busy is False


def test_once_a_stop_from_elsewhere_is_known_nothing_more_is_sent_into_the_turn(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        # Another client stops the turn: the backend hands "second" back.
        client.observer("second").finish(*receipt("p1"), RESTORED)
        await settle()
        assert rig.buffer.text == "second"

        # Typed while the stopped turn winds down: it runs next, as a message
        # typed after this terminal's own stop does.
        await rig.submit("new plan")
        assert client.steered == ["second"]
        assert rig.sent() == ["first"]

        client.turn("new plan").finish(response("On the new plan."), DONE)
        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first", "new plan"]
    assert rig.buffer.text == "second"
    assert rig.transcript()[-2:] == [
        ("user", "new plan"),
        ("assistant", "On the new plan."),
    ]


def test_a_stop_from_elsewhere_returns_a_message_after_this_terminal_stopped_too(
    tmp_path: Path,
) -> None:
    """This terminal's own stop is over once it is answered.

    A turn stopped from another client afterwards reports the restore on the
    message's own stream alone; nothing else is coming to return the text.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.shell._stop_current_turn()
        client.turn("first").finish(*STOPPED)
        await task

        task = await rig.start_turn("again")
        await rig.submit("second")
        client.observer("second").finish(*receipt("p1"), RESTORED)
        await settle()
        assert rig.buffer.text == "second"
        assert rig.runtime.queued_count == 0

        client.turn("again").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second"
    assert rig.sent() == ["first", "again"]


def test_a_message_that_arrives_after_the_stop_emptied_the_queue_comes_back(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        # Ctrl-C overtakes the message: the backend's queue is empty when the
        # stop clears it, so the stop has nothing to hand back.
        await rig.shell._stop_current_turn()
        assert rig.buffer.text == ""

        # The message then lands on the turn that is winding down.
        client.observer("second").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    assert rig.client.backend_queue == set()
    assert rig.buffer.text == "second"
    assert rig.runtime.queued_count == 0
    assert rig.sent() == ["first"]


def test_a_queued_message_a_stop_took_back_first_is_returned_by_its_own_stream(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))

        # Another client's stop restored it; the turn's end reaches this
        # terminal before the message's own stream says so.
        client.turn("first").finish(*STOPPED)
        await settle()
        assert rig.buffer.text == ""
        assert rig.runtime.busy is True

        client.observer("second").finish(RESTORED)
        await task
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second"
    assert rig.runtime.queued_count == 0
    assert rig.notice() == "Message returned to the composer: the turn was stopped."
    assert rig.sent() == ["first"]


def test_a_queued_message_comes_back_with_a_warning_when_the_backend_cannot_be_asked(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        client.backend_unreachable = True

        client.turn("first").finish(*STOPPED)
        await task
        return rig

    rig = run(exercise())

    # It may still be in the backend's queue, so the user is told to look.
    assert rig.buffer.text == "second"
    assert rig.runtime.queued_count == 0
    assert "Check the thread before resending" in rig.notice()
    assert rig.sent() == ["first"]


# --------------------------------------------------------------------------
# Failures never lose the text
# --------------------------------------------------------------------------


def test_a_refused_message_returns_to_the_composer_with_the_reason(
    tmp_path: Path,
) -> None:
    refusal = "This thread is busy with another user's turn. Retry once the current turn finishes."

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")

        client.observer("second").finish(
            *receipt("p1"),
            {
                "type": "error",
                "code": "cross_user_queue_unsupported",
                "content": refusal,
            },
        )
        await settle()

        assert rig.buffer.text == "second"
        assert rig.runtime.queued_count == 0
        assert refusal in rig.notice()
        assert rig.runtime._status_notice.level == "warning"

        client.turn("first").finish(DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.sent() == ["first"]
    # The refusal belongs to the queued message, not to the running turn.
    assert rig.shell.renderer.state.errors == ()


def test_a_connection_lost_before_any_receipt_returns_the_message(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")

        client.observer("second").end()
        await settle()

        assert rig.buffer.text == "second"
        assert rig.runtime.queued_count == 0
        assert "Check the thread before resending" in rig.notice()

        client.turn("first").finish(DONE)
        await task
        return rig

    run(exercise())


def test_a_connection_lost_after_the_receipt_still_clears_when_the_turn_absorbs_it(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")

        client.observer("second").finish(*receipt("p1"))
        await settle()
        # Losing the observer does not lose the queued message: the backend
        # still holds it, so it stays listed.
        assert rig.runtime.queued_count == 1
        assert rig.buffer.text == ""

        client.turn("first").finish(injected(("p1", "second")), response("Got it."), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.runtime.queued_count == 0
    assert rig.buffer.text == ""
    assert ("user", "second") in rig.transcript()


@pytest.mark.parametrize(
    ("backend", "proven_unread"),
    [("still queues it", True), ("no longer queues it", False), ("unreachable", False)],
)
def test_a_message_whose_stream_was_lost_comes_back_when_the_turn_ends(
    tmp_path: Path, backend: str, proven_unread: bool
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        client.observer("second").finish(*receipt("p1"))
        await settle()
        if backend == "still queues it":
            client.backend_queue = {"p1"}
        client.backend_unreachable = backend == "unreachable"

        client.turn("first").finish(response("Done."), DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second"
    assert rig.runtime.queued_count == 0
    assert rig.sent() == ["first"]
    # Only taking it back out of the backend's queue proves no turn read it.
    assert ("Check the thread before resending" in rig.notice()) is not proven_unread
    assert "returned to the composer" in rig.notice()


def test_leaving_the_repl_stops_watching_queued_messages(tmp_path: Path) -> None:
    async def exercise() -> SteeringClient:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        assert client.observer("second").closed is False

        await rig.runtime.steering.aclose()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return client

    client = run(exercise())

    assert client.observer("second").closed is True


# --------------------------------------------------------------------------
# Taking queued messages back (Down in the composer)
# --------------------------------------------------------------------------


async def queue_behind_a_turn(
    rig: Rig, client: SteeringClient, *, still_queued: bool = True
) -> asyncio.Task[bool]:
    """``first`` runs; ``second`` is queued in the backend as ``p1``."""

    task = await rig.start_turn("first")
    await rig.submit("second")
    client.observer("second").push(*receipt("p1"))
    await settle()
    if still_queued:
        client.backend_queue = {"p1"}
    return task


def test_recall_returns_backend_and_local_messages_oldest_first(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await queue_behind_a_turn(rig, client)
        # A leading @ may address another thread, so it waits locally.
        await rig.submit("@notes third")
        assert client.steered == ["second"]
        assert rig.runtime.queued_count == 2

        await rig.shell._recall_queued()

        assert [prompt_id for _thread, prompt_id in client.withdrawals] == ["p1"]
        assert rig.buffer.text == "second\n---\n@notes third"
        assert rig.runtime.queued_count == 0
        assert rig.panel() == ""
        assert rig.notice() == "2 queued messages returned to the composer."

        # The backend then closes the withdrawn message's own stream.
        client.observer("second").finish(WITHDRAWN, DONE)
        client.turn("first").finish(response("Done."), DONE)
        await task
        return rig

    rig = run(exercise())

    # Neither ran as a turn, and neither came back a second time.
    assert rig.sent() == ["first"]
    assert rig.buffer.text == "second\n---\n@notes third"
    assert ("user", "second") not in rig.transcript()


def test_recall_leaves_a_message_the_turn_already_took(tmp_path: Path) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await queue_behind_a_turn(rig, client, still_queued=False)

        await rig.shell._recall_queued()

        assert rig.buffer.text == ""
        assert rig.runtime.queued_count == 1
        assert "already" in rig.notice()

        batch = injected(("p1", "second"))
        client.turn("first").finish(batch, response("Got it."), DONE)
        client.observer("second").finish(batch, {"type": "prompt_absorbed"}, DONE)
        await task
        return rig

    rig = run(exercise())

    assert rig.buffer.text == ""
    assert ("user", "second") in rig.transcript()
    assert rig.runtime.queued_count == 0


def test_recall_appends_after_a_draft_already_in_the_composer(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        await queue_behind_a_turn(rig, client)
        rig.buffer.text = "half-typed"

        await rig.shell._recall_queued()
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "half-typed\n---\nsecond"
    assert rig.notice() == "1 queued message returned to the composer."


def test_recall_keeps_a_message_queued_when_the_backend_cannot_be_asked(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        await queue_behind_a_turn(rig, client)
        client.backend_unreachable = True

        await rig.shell._recall_queued()
        return rig

    rig = run(exercise())

    # Not proven out of the queue: it may still run, so it is not handed back
    # to be sent a second time.
    assert rig.buffer.text == ""
    assert rig.runtime.queued_count == 1
    assert "queued 1: second" in rig.panel()
    assert "still queued" in rig.notice()


def test_a_second_recall_while_one_is_out_asks_the_backend_once(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        await queue_behind_a_turn(rig, client)
        client.hold_withdraw = asyncio.Event()

        assert rig.shell._request_recall() is True
        await settle()
        assert rig.shell._request_recall() is True
        await settle()
        assert len(client.withdrawals) == 1
        assert rig.buffer.text == ""

        client.hold_withdraw.set()
        await settle()
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second"
    assert rig.runtime.queued_count == 0


@pytest.mark.parametrize("request_answered", [True, False])
def test_recall_returns_a_message_once_when_its_stream_reports_first(
    tmp_path: Path, request_answered: bool
) -> None:
    """The withdrawal's answer and the message's stream race on two connections."""

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        await queue_behind_a_turn(rig, client)
        client.hold_withdraw = asyncio.Event()
        client.backend_unreachable = not request_answered

        rig.shell._request_recall()
        await settle()
        client.observer("second").finish(WITHDRAWN, DONE)
        await settle()
        client.hold_withdraw.set()
        await settle()
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second"
    assert rig.runtime.queued_count == 0
    assert rig.notice() == "1 queued message returned to the composer."


def test_recall_waits_for_the_receipt_of_a_message_just_sent(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        await rig.start_turn("first")
        await rig.submit("second")
        client.backend_queue = {"p1"}

        rig.shell._request_recall()
        await settle()
        # No id to withdraw yet: the backend has not answered the request.
        assert client.withdrawals == []

        client.observer("second").push(*receipt("p1"))
        await settle()
        return rig

    rig = run(exercise())

    assert [prompt_id for _thread, prompt_id in rig.client.withdrawals] == ["p1"]
    assert rig.buffer.text == "second"


def test_a_message_typed_during_a_recall_is_sent_after_it(tmp_path: Path) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        await queue_behind_a_turn(rig, client)
        client.hold_withdraw = asyncio.Event()

        rig.shell._request_recall()
        await settle()
        await rig.submit("third")
        # Held back: a message sent now could be queued behind the one the
        # recall is still taking out.
        assert client.steered == ["second"]

        client.hold_withdraw.set()
        await settle()
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second"
    assert rig.client.steered == ["second", "third"]
    assert "queued 1: third" in rig.panel()


def test_recall_does_nothing_while_a_stop_is_returning_the_queue(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await queue_behind_a_turn(rig, client)
        client.restored_prompts = [{"prompt_id": "p1", "text": "second"}]
        client.hold_stop = asyncio.Event()

        rig.shell._request_stop()
        await settle()
        rig.shell._request_recall()
        await settle()
        assert client.withdrawals == []
        # The key is ignored outright: the stop's own notice stands.
        assert rig.notice() == "Stopping..."

        client.hold_stop.set()
        client.observer("second").finish(RESTORED, DONE)
        client.turn("first").finish(*STOPPED)
        await task
        await settle()
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second"
    assert rig.client.withdrawals == []


@pytest.mark.parametrize("way_back", ["recall", "stop"])
def test_a_locally_queued_message_comes_back_as_it_was_typed(
    tmp_path: Path, way_back: str
) -> None:
    """The parsed message has lost its ``@file`` tokens; the typed text has not."""

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        rig.runtime.queue_submission(
            ComposerSubmission(
                message="look at this",
                attachments=({"filename": "notes.txt"},),
                raw_text="look at this @notes.txt",
            )
        )
        if way_back == "recall":
            await rig.shell._recall_queued()
        else:
            await rig.shell._stop_current_turn()
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "look at this @notes.txt"
    assert rig.runtime.queued_count == 0


# --------------------------------------------------------------------------
# Typing /stop
# --------------------------------------------------------------------------


def test_typing_stop_takes_the_same_path_as_the_stop_key(tmp_path: Path) -> None:
    """``/stop`` used to go to the backend as a command, past this terminal.

    The stop still happened, but nothing here knew: what waited locally was
    sent as soon as the stopped turn ended, and the reply printed the stop a
    further time.
    """

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await queue_behind_a_turn(rig, client)
        await rig.submit("@notes third")
        client.restored_prompts = [{"prompt_id": "p1", "text": "second"}]

        await rig.shell._handle_submission_async(ComposerSubmission("/stop"))
        await settle()

        assert len(client.stop_requests) == 1
        assert rig.notice() == (
            "Stop requested; 2 queued messages returned to the composer."
        )

        client.observer("second").finish(RESTORED, DONE)
        client.turn("first").finish(*STOPPED)
        await task
        await settle()
        return rig

    rig = run(exercise())

    # Only the first turn ever ran: no command request, no queued message.
    assert rig.sent() == ["first"]
    assert rig.buffer.text == "second\n---\n@notes third"
    stops = [
        message.content
        for message in rig.shell.renderer.state.messages
        if getattr(message, "kind", "") == "turn_stopped"
    ]
    assert stops == ["Stopped."]


class IdleStopClient(FakeAgentClient):
    async def stop(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        result = await super().stop(thread_id, user_id)
        return {**result, "status": "idle", "restored_prompts": []}


class UnreachableStopClient(FakeAgentClient):
    async def stop(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        await super().stop(thread_id, user_id)
        raise ConnectionError("backend unreachable")


@pytest.mark.parametrize(
    ("client_type", "typed", "expected"),
    [
        (FakeAgentClient, "/stop", "Stop requested."),
        # Trailing words never block a stop.
        (FakeAgentClient, "/STOP right now", "Stop requested."),
        (IdleStopClient, "/stop", "Nothing is running on this thread."),
        (
            UnreachableStopClient,
            "/stop",
            "Could not reach the backend to stop the turn.",
        ),
    ],
)
def test_a_stop_reports_what_the_backend_made_of_it(
    tmp_path: Path, client_type: type[FakeAgentClient], typed: str, expected: str
) -> None:
    async def exercise() -> Rig:
        rig = Rig(client_type(), tmp_path)
        await rig.shell._handle_submission_async(ComposerSubmission(typed))
        await settle()
        return rig

    rig = run(exercise())

    assert len(rig.client.stop_requests) == 1
    assert rig.notice() == expected
    assert rig.sent() == []


# --------------------------------------------------------------------------
# A recall racing everything else that returns or sends a message
# --------------------------------------------------------------------------


class GatedWithdrawClient(SteeringClient):
    """The backend decides each withdrawal the moment it arrives (atomic, in
    send order); each answer then travels back on its own connection and is
    released by the test, in any order. The withdrawn message's own stream is
    told at decision time, as the real queue does."""

    def __init__(self) -> None:
        super().__init__()
        self.gates: list[asyncio.Event] = []
        self.stream_of: dict[str, str] = {}
        self.notify_streams = True

    async def withdraw_queued_prompt(
        self, thread_id: str, prompt_id: str, user_id: str | None = None
    ) -> bool:
        self.withdrawals.append((thread_id, prompt_id))
        decided = prompt_id in self.backend_queue
        self.backend_queue.discard(prompt_id)
        if decided and self.notify_streams and prompt_id in self.stream_of:
            self.observer(self.stream_of[prompt_id]).finish(WITHDRAWN, DONE)
        gate = asyncio.Event()
        self.gates.append(gate)
        await gate.wait()
        return decided


def test_messages_returned_during_a_recall_keep_their_queue_order(
    tmp_path: Path,
) -> None:
    """The turn ends while a recall's request is out and takes the rest back."""

    async def exercise() -> tuple[Rig, list[Any]]:
        client = GatedWithdrawClient()
        rig = Rig(client, tmp_path)
        task = await rig.start_turn("first")
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        await settle()
        await rig.submit("third")
        await settle()
        client.observer("third").push(*receipt("p2"))
        await settle()
        assert client.steered == ["second", "third"]
        client.backend_queue = {"p1", "p2"}
        client.stream_of = {"p1": "second", "p2": "third"}

        # Down: the recall's withdrawal of p1 reaches the backend first (True),
        # its answer is slow.
        rig.shell._request_recall()
        await settle()
        assert [p for _t, p in client.withdrawals] == ["p1"]

        # The turn ends (stopped elsewhere, say) while that answer is out:
        # next_turn takes back what it finds stranded, p1 then p2.
        client.turn("first").finish(
            response("Partial."),
            {"type": "error", "code": "provider_error", "content": "Upstream failed."},
            DONE,
        )
        await settle()
        assert [p for _t, p in client.withdrawals] == ["p1", "p1"]
        client.gates[1].set()  # take_back's p1: False (the recall had it)
        await settle()
        assert [p for _t, p in client.withdrawals] == ["p1", "p1", "p2"]
        client.gates[2].set()  # take_back's p2: True
        await settle()
        client.gates[0].set()  # the recall's own answer for p1 finally lands
        await settle()
        await task
        return rig, client.withdrawals

    rig, _withdrawals = run(exercise())

    # Each message came back once, the older one first.
    assert rig.buffer.text == "second\n---\nthird"


class LateDecisionClient(SteeringClient):
    """Each withdrawal reaches the backend only when the test releases it, so
    a later request can be decided first."""

    def __init__(self) -> None:
        super().__init__()
        self.gates: list[asyncio.Event] = []
        self.stream_of: dict[str, str] = {}

    async def withdraw_queued_prompt(
        self, thread_id: str, prompt_id: str, user_id: str | None = None
    ) -> bool:
        self.withdrawals.append((thread_id, prompt_id))
        gate = asyncio.Event()
        self.gates.append(gate)
        await gate.wait()
        decided = prompt_id in self.backend_queue
        self.backend_queue.discard(prompt_id)
        if decided and prompt_id in self.stream_of:
            self.observer(self.stream_of[prompt_id]).finish(WITHDRAWN, DONE)
            await settle()  # the stream's event lands before this answer
        return decided


def test_take_back_winning_during_a_recall_returns_the_message_once(
    tmp_path: Path,
) -> None:
    """The turn ends mid-recall and its own take-back gets the message first."""

    async def exercise() -> Rig:
        client = LateDecisionClient()
        rig = Rig(client, tmp_path)
        task = await queue_behind_a_turn(rig, client)
        client.stream_of = {"p1": "second"}

        rig.shell._request_recall()  # recall's withdraw(p1): not decided yet
        await settle()
        client.turn("first").finish(
            {"type": "error", "code": "provider_error", "content": "Upstream failed."},
            DONE,
        )
        await settle()  # next_turn -> take_back's withdraw(p1)
        assert [p for _t, p in client.withdrawals] == ["p1", "p1"]
        client.gates[1].set()  # take_back's request decided first: True
        await settle()
        client.gates[0].set()  # then the recall's: False
        await settle()
        await task
        return rig

    rig = run(exercise())
    assert rig.buffer.text == "second"


def test_a_turn_ending_mid_recall_does_not_send_what_was_taken_back(
    tmp_path: Path,
) -> None:
    """What waits locally is part of the recall from the key press on."""

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await queue_behind_a_turn(rig, client)
        await rig.submit("@notes third")  # waits locally
        client.hold_withdraw = asyncio.Event()

        rig.shell._request_recall()  # withdraw(p1) out
        await settle()
        # The turn absorbs p1 and ends while the recall's request is out.
        batch = {
            "type": "prompt_injected",
            "batch_id": "b",
            "count": 1,
            "prompt_ids": ["p1"],
            "sources": ["user"],
            "prompts": [{"prompt_id": "p1", "source": "user", "text": "second"}],
        }
        client.turn("first").finish(batch, response("Got it."), DONE)
        client.observer("second").finish(batch, DONE)
        await settle()
        client.backend_queue = set()
        client.hold_withdraw.set()
        await settle()
        client.turn("@notes third").finish(response("ran"), DONE)
        await settle()
        await task
        return rig

    rig = run(exercise())
    assert rig.sent() == ["first"]
    assert rig.buffer.text == "@notes third"


def test_local_messages_stay_listed_while_a_recall_waits_for_a_receipt(
    tmp_path: Path,
) -> None:
    """A message just sent has no id to withdraw yet, and its receipt can take
    until the turn's closing phase is over. What waits locally must not
    disappear for that long: neither listed nor in the composer."""

    async def exercise() -> tuple[Rig, dict[str, Any]]:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        await rig.start_turn("first")
        await rig.submit("second")  # sent; its receipt has not arrived
        await rig.submit("third")  # waits locally behind the unanswered one
        assert client.steered == ["second"]
        assert rig.runtime.queued_count == 2
        before = rig.panel()

        rig.shell._request_recall()
        await settle()
        during = {
            "panel": rig.panel(),
            "buffer": rig.buffer.text,
            "queued": rig.runtime.queued_count,
            "notice": rig.notice(),
            "before_panel": before,
        }
        return rig, during

    _rig, during = run(exercise())

    assert "third" in during["panel"]
    assert during["queued"] == 2
    assert during["notice"] == "Taking queued messages back..."
    assert during["buffer"] == ""


def test_a_stop_during_a_recall_returns_the_queue_in_order(tmp_path: Path) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await queue_behind_a_turn(rig, client)
        await rig.submit("@notes third")  # waits locally
        client.hold_withdraw = asyncio.Event()
        client.hold_stop = asyncio.Event()
        client.restored_prompts = [{"prompt_id": "p1", "text": "second"}]

        rig.shell._request_recall()  # Down
        await settle()
        rig.shell._request_stop()  # then Escape
        await settle()
        # The stop reached the backend first and took p1; its stream says so.
        client.backend_queue = set()
        client.observer("second").finish(RESTORED, DONE)
        await settle()
        client.hold_withdraw.set()  # the recall's answer: not queued any more
        await settle()
        client.hold_stop.set()
        await settle()
        client.turn("first").finish(
            {"type": "error", "code": "cancelled", "content": "x"}, DONE
        )
        await task
        await settle()
        return rig

    rig = run(exercise())
    assert rig.buffer.text == "second\n---\n@notes third"


def test_a_recall_held_for_a_receipt_returns_everything_once_it_arrives(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        await rig.start_turn("first")
        await rig.submit("second")
        await rig.submit("third")
        client.backend_queue = {"p1"}

        rig.shell._request_recall()
        await settle()
        client.observer("second").push(*receipt("p1"))
        await settle()
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second\n---\nthird"
    assert rig.runtime.queued_count == 0
    assert rig.client.steered == ["second"]
    assert rig.notice() == "2 queued messages returned to the composer."


def test_a_message_typed_during_a_recall_runs_if_the_turn_ended_meanwhile(
    tmp_path: Path,
) -> None:
    """The chain holds off while a recall is out, and here it ends first:
    the turn absorbs the queued message and finishes with the recall's request
    still unanswered. The recall then has to start what was typed meanwhile."""

    async def exercise() -> Rig:
        client = SteeringClient()
        rig = Rig(client, tmp_path)
        task = await queue_behind_a_turn(rig, client)
        client.hold_withdraw = asyncio.Event()

        rig.shell._request_recall()
        await settle()
        await rig.submit("third")
        batch = {
            "type": "prompt_injected",
            "batch_id": "b",
            "count": 1,
            "prompt_ids": ["p1"],
            "sources": ["user"],
            "prompts": [{"prompt_id": "p1", "source": "user", "text": "second"}],
        }
        client.turn("first").finish(batch, response("Got it."), DONE)
        client.observer("second").finish(batch, DONE)
        await settle()
        await asyncio.wait_for(task, timeout=2)
        # The turn and its chain are over and nothing has sent "third".
        assert rig.sent() == ["first"]

        client.backend_queue = set()
        client.hold_withdraw.set()
        await settle()
        client.turn("third").finish(response("Third done."), DONE)
        await settle()
        return rig

    rig = run(exercise())

    assert rig.buffer.text == ""
    assert rig.sent() == ["first", "third"]
    assert rig.transcript()[-1] == ("assistant", "Third done.")


# --------------------------------------------------------------------------
# A background turn on the active thread (rendered from the autonomous feed)
# --------------------------------------------------------------------------


class BackgroundClient(SteeringClient):
    """A client whose background feed the test advances by hand."""

    def __init__(self) -> None:
        super().__init__()
        self.supports_autonomous_stream = True
        self.feeds: list[Feed] = [Feed()]

    @property
    def feed(self) -> Feed:
        """The connection the terminal is reading now."""

        return self.feeds[-1]

    async def stream_autonomous(
        self, user_id: str = "default", *, client_id: str | None = None
    ) -> AsyncIterator[Any]:
        feed = self.feeds[-1]
        async for event in feed.stream():
            yield event
        # The next connection (the monitor reconnects) reads a fresh feed.
        self.feeds.append(Feed())


TASK_STARTED = {
    "type": "task_started",
    "task_id": "task-1",
    "prompt": "A credential request completed.",
    "source": "credential_request",
}
TASK_COMPLETED = {"type": "task_completed", "task_id": "task-1", "content": ""}


async def background_turn(tmp_path: Path) -> tuple[BackgroundClient, Rig]:
    """A background turn has started rendering on the active thread."""

    client = BackgroundClient()
    rig = Rig(client, tmp_path)
    rig.runtime.start_autonomous_listener()
    await settle()
    client.feed.push(TASK_STARTED, response("Working on it.\n\n"))
    await settle()
    return client, rig


def spoken(rig: Rig) -> list[tuple[str, str]]:
    """The transcript without the notice that announces a background turn."""

    return [entry for entry in rig.transcript() if entry[0] != "system"]


async def leave(rig: Rig) -> None:
    await rig.runtime.stop_autonomous_listener_async()
    task = rig.runtime.current_turn_task
    if task is not None:
        await asyncio.wait_for(task, timeout=2)


def test_a_message_typed_during_a_background_turn_waits_for_that_turn_to_take_it(
    tmp_path: Path,
) -> None:
    """The reported bug: the message was echoed at once and the reply doubled.

    The turn on screen was a background one (a credential request completing).
    The terminal did not count it as a running turn, so the message took the
    idle path: echoed immediately, three seconds before the backend injected
    it, and its own stream then replayed the turn the feed was rendering.
    """

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        await rig.submit("second")

        # Queued in the backend, listed, and not in the transcript yet.
        assert client.steered == ["second"]
        assert rig.sent() == []
        assert "queued 1: second" in rig.panel()
        assert spoken(rig) == [("assistant", "Working on it.\n\n")]

        client.observer("second").push(*receipt("p1"))
        await settle()
        assert spoken(rig) == [("assistant", "Working on it.\n\n")]

        # The turn picks it up at its next tool boundary. The feed says so,
        # and the request's own stream mirrors the turn from there on.
        batch = injected(("p1", "second"))
        client.feed.push(
            {"type": "turn_halted", "reason": "pending_prompts", "count": 1}, batch
        )
        await settle()
        assert rig.panel() == ""
        assert spoken(rig)[-1] == ("user", "second")

        client.observer("second").push(batch, response("Second "), response("handled."))
        client.feed.push(response("Second "), response("handled."))
        await settle()
        client.observer("second").finish({"type": "prompt_absorbed"}, DONE)
        client.feed.push(TASK_COMPLETED)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert spoken(rig) == [
        ("assistant", "Working on it.\n\n"),
        ("user", "second"),
        ("assistant", "Second handled."),
    ]
    assert rig.runtime.queued_count == 0
    assert rig.runtime.busy is False
    assert rig.buffer.text == ""


def test_a_message_too_late_for_a_background_turn_renders_as_the_next_turn(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        await rig.submit("second")
        # Past the turn's last drain: the request waits for the thread and
        # then runs as a turn of its own.
        client.observer("second").push(WAITING_FOR_THREAD)
        client.feed.push(response("Done."), TASK_COMPLETED)
        await settle()
        assert ("user", "second") not in spoken(rig)

        client.observer("second").push(PROMOTED, response("Second reply."))
        await settle()
        assert rig.runtime.busy is True
        assert rig.runtime.queued_count == 0

        client.observer("second").finish(DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.sent() == []
    assert spoken(rig) == [
        ("assistant", "Working on it.\n\nDone."),
        ("user", "second"),
        ("assistant", "Second reply."),
    ]
    assert rig.runtime.busy is False
    assert rig.runtime.queued_count == 0


def test_a_message_steered_into_a_background_turn_that_is_already_over_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The terminal can believe a background turn is live after it ended.

    The feed's ``task_completed`` is the only word that it is over, and it can
    be missed. A message steered on that belief takes the idle thread; that
    proves the turn is over, and the message renders as its own turn once the
    feed has had its moment to say so.
    """

    monkeypatch.setattr(repl_runtime, "_BACKGROUND_END_GRACE_SECONDS", 0)

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        await rig.submit("second")
        client.observer("second").push(PROMOTED, response("Second reply."))
        await settle()
        assert rig.runtime.queued_count == 0
        assert spoken(rig)[-2:] == [("user", "second"), ("assistant", "Second reply.")]

        client.observer("second").finish(DONE)
        await settle()
        # No background turn is tracked any more: the next message is a
        # normal turn.
        await rig.submit("third")
        client.turn("third").finish(PROMOTED, response("Third reply."), DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.sent() == ["third"]
    assert rig.runtime.busy is False


def test_a_request_queued_behind_a_background_turn_does_not_render_its_mirror(
    tmp_path: Path,
) -> None:
    """A request sent before the terminal knew a background turn held the thread.

    It took the idle path, so it is echoed already; the backend queued it. Its
    stream mirrors the turn the feed renders, and must not render it again.
    """

    async def exercise() -> Rig:
        client = BackgroundClient()
        rig = Rig(client, tmp_path)
        rig.runtime.start_autonomous_listener()
        await settle()

        await rig.submit("first")
        assert rig.sent() == ["first"]
        client.turn("first").push(*receipt("p1"))
        client.feed.push(TASK_STARTED, response("Working. "))
        await settle()

        batch = injected(("p1", "first"))
        client.feed.push(batch, response("First "), response("handled."))
        client.turn("first").push(batch, response("First "), response("handled."))
        await settle()
        client.feed.push(TASK_COMPLETED)
        client.turn("first").finish({"type": "prompt_absorbed"}, DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert [entry for entry in spoken(rig) if entry[0] == "user"] == [("user", "first")]
    assert "".join(text for role, text in spoken(rig) if role == "assistant") == (
        "Working. First handled."
    )
    assert rig.runtime.busy is False


def test_a_request_queued_behind_a_turn_the_feed_does_not_show_renders_its_mirror(
    tmp_path: Path,
) -> None:
    """Another client's turn holds the thread: the mirror is the only view of it."""

    async def exercise() -> Rig:
        client = BackgroundClient()
        rig = Rig(client, tmp_path)
        rig.runtime.start_autonomous_listener()
        await settle()

        await rig.submit("first")
        client.turn("first").finish(
            *receipt("p1"),
            injected(("p1", "first")),
            response("First handled."),
            {"type": "prompt_absorbed"},
            DONE,
        )
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert spoken(rig) == [("user", "first"), ("assistant", "First handled.")]


def test_a_refusal_of_a_request_queued_behind_a_background_turn_still_shows(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = BackgroundClient()
        rig = Rig(client, tmp_path)
        rig.runtime.start_autonomous_listener()
        await settle()

        await rig.submit("first")
        client.feed.push(TASK_STARTED, response("Working."))
        client.turn("first").finish(*receipt("p1"), RESTORED, DONE)
        await settle()
        client.feed.push(TASK_COMPLETED)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    errors = [notice.code for notice in rig.shell.renderer.state.errors]
    assert RESTORED_ERROR_CODE in errors


@pytest.mark.parametrize(
    "action",
    [
        {"type": "switch_thread", "thread_id": "thread-2"},
        {"type": "switch_user", "user_id": "someone-else"},
    ],
)
def test_switching_away_settles_what_was_steered_into_a_background_turn(
    tmp_path: Path, action: dict[str, str]
) -> None:
    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        # What the running REPL registers (``CLIApp._run_rich_repl``).
        rig.app._active_rich_runtime = rig.runtime
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        await settle()
        assert rig.runtime.queued_count == 1

        await rig.app._dispatch_repl_action(action)
        await settle()
        # The feed no longer reports on that turn here, so the message is
        # taken back out of its queue instead of staying listed with no one
        # watching.
        assert client.withdrawals == [(THREAD, "p1")]
        assert rig.buffer.text == "second"
        assert rig.runtime.queued_count == 0
        await leave(rig)
        return rig

    run(exercise())


def test_losing_the_feed_settles_what_was_steered_into_a_background_turn(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        await settle()

        client.feed.end()
        await settle()
        assert client.withdrawals == [(THREAD, "p1")]
        assert rig.buffer.text == "second"
        assert rig.runtime.queued_count == 0
        # The turn may well still be running: the notice does not claim it ended.
        assert "can no longer follow the turn" in rig.notice()
        await leave(rig)
        return rig

    run(exercise())


def test_leaving_the_repl_takes_nothing_back_from_a_background_turn(
    tmp_path: Path,
) -> None:
    """Stopping the feed on the way out is not the feed being lost."""

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        await settle()

        await rig.runtime.stop_autonomous_listener_async()
        await settle()
        return rig

    rig = run(exercise())

    assert rig.client.withdrawals == []
    assert rig.buffer.text == ""
    assert rig.client.backend_queue == {"p1"}


def test_a_background_turn_already_running_when_the_terminal_looked_is_steered_into(
    tmp_path: Path,
) -> None:
    """The feed never showed this turn's ``task_started``: its output is enough."""

    async def exercise() -> Rig:
        client = BackgroundClient()
        rig = Rig(client, tmp_path)
        rig.runtime.start_autonomous_listener()
        await settle()
        client.feed.push({**response("Halfway there."), "task_id": "task-1"})
        await settle()

        await rig.submit("second")
        assert client.steered == ["second"]
        assert rig.sent() == []
        client.observer("second").push(*receipt("p1"))
        await settle()

        # Another task ending on the thread is not this turn ending: the
        # next message still goes into it.
        client.feed.push({"type": "task_completed", "task_id": "task-0", "content": ""})
        await settle()
        await rig.submit("third")
        assert client.steered == ["second", "third"]
        assert client.withdrawals == []
        client.observer("third").push(*receipt("p2"))

        batch = injected(("p1", "second"), ("p2", "third"))
        client.feed.push(batch, TASK_COMPLETED)
        for message in ("second", "third"):
            client.observer(message).finish(batch, {"type": "prompt_absorbed"}, DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert [entry for entry in spoken(rig) if entry[0] == "user"] == [
        ("user", "second"),
        ("user", "third"),
    ]
    assert rig.sent() == []
    assert rig.runtime.queued_count == 0


def test_the_tail_of_a_mirror_the_feed_overtook_is_still_not_rendered(
    tmp_path: Path,
) -> None:
    """Two connections carry the turn: the feed can finish before the mirror."""

    async def exercise() -> Rig:
        client = BackgroundClient()
        rig = Rig(client, tmp_path)
        rig.runtime.start_autonomous_listener()
        await settle()

        await rig.submit("first")
        client.turn("first").push(*receipt("p1"))
        client.feed.push(TASK_STARTED)
        await settle()
        batch = injected(("p1", "first"))
        client.turn("first").push(batch, response("First "))
        client.feed.push(batch, response("First "), response("handled."), TASK_COMPLETED)
        await settle()
        client.turn("first").finish(
            response("handled."), {"type": "prompt_absorbed"}, DONE
        )
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert "".join(text for role, text in spoken(rig) if role == "assistant") == (
        "First handled."
    )


def test_a_turn_sent_from_here_is_never_taken_for_a_mirror(tmp_path: Path) -> None:
    """Only a request the backend QUEUED mirrors another turn.

    A turn dispatched to another thread while a background turn runs on this
    one holds that other thread itself. What it absorbs and says is its own
    output, shown here by no other stream.
    """

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        task = asyncio.create_task(
            rig.app._send_message_async(
                "/skill tidy", rig.shell.renderer, runtime=rig.runtime
            )
        )
        await settle()
        client.turn("/skill tidy").finish(
            {"type": "dispatched", "target_thread_id": "side-1", "title": "Side"},
            PROMOTED,
            {
                "type": "prompt_injected",
                "batch_id": "b",
                "count": 1,
                "prompt_ids": ["x1"],
                "sources": ["trigger"],
                "prompts": [{"prompt_id": "x1", "source": "trigger", "text": "[Nudge]"}],
            },
            response("Tidied."),
            DONE,
        )
        await asyncio.wait_for(task, timeout=2)
        assert spoken(rig)[-1] == ("assistant", "Tidied.")

        # That turn held another thread: the background turn is still the
        # one a message typed now goes into.
        await rig.submit("second")
        assert client.steered == ["second"]
        assert rig.sent() == ["/skill tidy"]
        await leave(rig)
        return rig

    run(exercise())


def test_what_the_backend_queue_cannot_carry_does_not_wait_for_a_background_turn(
    tmp_path: Path,
) -> None:
    """Nothing sent from here would end to release it, and the feed can go quiet."""

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        # A leading @ may address another thread: it goes now, as its own turn.
        await rig.submit("@notes summarise this")
        assert client.steered == []
        assert rig.sent() == ["@notes summarise this"]
        client.turn("@notes summarise this").finish(DONE)
        await settle()

        # The background turn is still the one a plain message goes into.
        await rig.submit("second")
        assert client.steered == ["second"]
        client.observer("second").push(*receipt("p1"))
        batch = injected(("p1", "second"))
        client.feed.push(batch, TASK_COMPLETED)
        client.observer("second").finish(batch, {"type": "prompt_absorbed"}, DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.client.withdrawals == []
    assert rig.runtime.queued_count == 0


def test_a_message_typed_after_stopping_a_background_turn_is_sent_when_it_ends(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        rig.shell._request_stop()
        await settle()
        # Nothing more goes into a turn that is winding down.
        await rig.submit("third")
        # Not even what would otherwise go at once overtakes it.
        await rig.submit("@notes after")
        assert client.steered == []
        assert rig.sent() == []
        assert rig.runtime.queued_count == 2

        client.feed.push({**TASK_COMPLETED, "error": True, "content": "Stopped."})
        await settle()
        assert rig.sent() == ["third"]
        client.turn("third").finish(PROMOTED, response("Third reply."), DONE)
        await settle()
        assert rig.sent() == ["third", "@notes after"]
        client.turn("@notes after").finish(DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.runtime.queued_count == 0
    assert ("assistant", "Third reply.") in spoken(rig)


def test_stopping_a_background_turn_returns_what_was_steered_into_it_once(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        await settle()
        client.restored_prompts = [{"prompt_id": "p1", "text": "second"}]

        rig.shell._request_stop()
        await settle()
        client.observer("second").finish(RESTORED, DONE)
        client.feed.push({**TASK_COMPLETED, "error": True, "content": "Stopped."})
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "second"
    assert rig.client.withdrawals == []
    assert rig.runtime.queued_count == 0


def test_a_stop_that_finds_nothing_running_ends_a_background_turn_believed_live(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        async def nothing_running(thread_id: str, user_id: str | None = None) -> dict[str, Any]:
            return {"status": "idle", "restored_prompts": []}

        client.stop = nothing_running  # type: ignore[method-assign]
        rig.shell._request_stop()
        await settle()

        # No turn is on screen any more: the next message is a turn of its own.
        await rig.submit("third")
        assert rig.sent() == ["third"]
        client.turn("third").finish(PROMOTED, response("Third reply."), DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.client.steered == []
    assert rig.runtime.queued_count == 0


def test_what_waited_locally_goes_after_the_turn_a_steered_message_became(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        await rig.submit("second")
        # "second" has no answer yet, so "third" waits here behind it.
        await rig.submit("third")
        assert client.steered == ["second"]
        client.feed.push(TASK_COMPLETED)
        client.observer("second").push(PROMOTED, response("Second reply."))
        await settle()
        assert rig.sent() == []

        client.observer("second").finish(DONE)
        await settle()
        assert rig.sent() == ["third"]
        client.turn("third").finish(PROMOTED, response("Ok."), DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert [entry for entry in spoken(rig) if entry[0] == "user"] == [
        ("user", "second"),
        ("user", "third"),
    ]
    assert rig.runtime.busy is False


def test_a_background_turn_is_busy_from_the_moment_it_ends_until_it_is_settled(
    tmp_path: Path,
) -> None:
    """No gap in which a command could settle the same messages a second time."""

    async def exercise() -> None:
        client, rig = await background_turn(tmp_path)
        await rig.submit("second")
        client.observer("second").push(PROMOTED)
        await settle()

        rig.runtime.end_background_turn()
        assert rig.runtime.busy is True

        client.observer("second").finish(DONE)
        await settle()
        assert rig.runtime.busy is False
        await leave(rig)

    run(exercise())


def test_the_reply_of_a_background_turn_does_not_land_in_the_turn_that_follows(
    tmp_path: Path,
) -> None:
    """``task_completed`` trails the lock release and carries the whole reply.

    A message too late for the background turn takes the thread first. Were
    its turn rendered at once, the completion would complete the wrong reply.
    """

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        await rig.submit("second")
        client.observer("second").push(PROMOTED, response("Second reply."))
        await settle()
        assert ("user", "second") not in spoken(rig)

        client.feed.push({**TASK_COMPLETED, "content": "Working on it.\n\nAll done."})
        await settle()
        client.observer("second").finish(DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert spoken(rig) == [
        ("assistant", "Working on it.\n\nAll done."),
        ("user", "second"),
        ("assistant", "Second reply."),
    ]


def test_a_request_whose_mirror_ends_first_leaves_the_background_turn_its_queue(
    tmp_path: Path,
) -> None:
    """The backend closes a queued request's stream once its batch is absorbed.

    The background turn runs on. What was steered into it meanwhile is still
    in its queue, and what waits here still waits for it.
    """

    async def exercise() -> Rig:
        client = BackgroundClient()
        rig = Rig(client, tmp_path)
        rig.runtime.start_autonomous_listener()
        await settle()

        await rig.submit("first")
        client.turn("first").push(*receipt("p1"))
        client.feed.push(TASK_STARTED)
        await settle()
        batch = injected(("p1", "first"))
        client.feed.push(batch, response("On it. "))
        client.turn("first").push(batch, response("On it. "))
        await settle()

        await rig.submit("second")
        # "second" has no answer yet, so "third" waits here behind it.
        await rig.submit("third")
        assert client.steered == ["second"]

        client.turn("first").finish({"type": "prompt_absorbed"}, DONE)
        await settle()
        assert rig.sent() == ["first"]
        assert rig.runtime.queued_count == 2

        client.observer("second").push(*receipt("p2"))
        client.backend_queue = {"p2"}
        await settle()
        assert client.withdrawals == []
        assert client.steered == ["second", "third"]
        client.observer("third").push(*receipt("p3"))

        both = injected(("p2", "second"), ("p3", "third"))
        client.backend_queue = set()
        client.feed.push(both, response("Both handled."), TASK_COMPLETED)
        for message in ("second", "third"):
            client.observer(message).finish(both, {"type": "prompt_absorbed"}, DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.client.withdrawals == []
    assert rig.sent() == ["first"]
    assert rig.buffer.text == ""
    assert [entry for entry in spoken(rig) if entry[0] == "user"] == [
        ("user", "first"),
        ("user", "second"),
        ("user", "third"),
    ]


def test_another_background_turn_starting_ends_the_one_believed_live(
    tmp_path: Path,
) -> None:
    """A thread has one holder: a new task's output means the old one is over."""

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        # The first turn's task_completed never arrives. A second one runs.
        client.feed.push(
            {**TASK_STARTED, "task_id": "task-2"},
            {**response("Second job."), "task_id": "task-2"},
            {"type": "task_completed", "task_id": "task-2", "content": ""},
        )
        await settle()

        await rig.submit("third")
        assert client.steered == []
        assert rig.sent() == ["third"]
        client.turn("third").finish(PROMOTED, response("Third reply."), DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.runtime.queued_count == 0


def test_output_on_the_feed_while_a_turn_sent_from_here_runs_is_not_a_background_turn(
    tmp_path: Path,
) -> None:
    """This terminal's request holds the thread: nothing else can.

    Taking a straggler for a live background turn would leave what was
    steered into the real turn waiting for an end that never comes.
    """

    async def exercise() -> Rig:
        client = BackgroundClient()
        rig = Rig(client, tmp_path)
        rig.runtime.start_autonomous_listener()
        task = await rig.start_turn("first")
        client.feed.push({**response("late chunk"), "task_id": "task-0"})
        await settle()

        await rig.submit("second")
        assert client.steered == ["second"]
        client.observer("second").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        await settle()

        client.turn("first").finish(response("First reply."), DONE)
        await asyncio.wait_for(task, timeout=2)
        await leave(rig)
        return rig

    rig = run(exercise())

    # The turn ended without reading it: taken back, as after any turn.
    assert rig.client.withdrawals == [(THREAD, "p1")]
    assert rig.buffer.text == "second"


def test_a_mirror_that_lost_its_first_events_is_still_not_rendered(
    tmp_path: Path,
) -> None:
    """The backend's buffer for a queued request drops its oldest events first."""

    async def exercise() -> Rig:
        client = BackgroundClient()
        rig = Rig(client, tmp_path)
        rig.runtime.start_autonomous_listener()
        await settle()

        await rig.submit("first")
        client.turn("first").push(*receipt("p1"))
        client.feed.push(TASK_STARTED, injected(("p1", "first")), response("First handled."))
        await settle()
        client.turn("first").finish(
            {"type": "fanout_dropped", "dropped_count": 3},
            response("handled."),
            {"type": "prompt_absorbed"},
            DONE,
        )
        client.feed.push(TASK_COMPLETED)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert "".join(text for role, text in spoken(rig) if role == "assistant") == (
        "First handled."
    )


def test_replacing_the_client_settles_what_was_steered_into_a_background_turn(
    tmp_path: Path,
) -> None:
    async def exercise() -> None:
        client, rig = await background_turn(tmp_path)

        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        await settle()

        rig.runtime.restart_autonomous_listener()
        await settle()
        assert client.withdrawals == [(THREAD, "p1")]
        assert rig.buffer.text == "second"
        await leave(rig)

    run(exercise())


def test_the_wait_for_one_background_turns_end_does_not_end_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repl_runtime, "_BACKGROUND_END_GRACE_SECONDS", 0.05)

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        await rig.submit("second")
        client.observer("second").push(PROMOTED, response("Second reply."))
        await settle()
        client.feed.push(TASK_COMPLETED)
        client.observer("second").finish(DONE)
        await settle()

        # Another background turn starts before that wait would have run out.
        client.feed.push({**TASK_STARTED, "task_id": "task-2"})
        await settle()
        await asyncio.sleep(0.15)
        await rig.submit("third")
        assert client.steered == ["second", "third"]
        assert rig.sent() == []

        client.observer("third").push(*receipt("p3"))
        batch = injected(("p3", "third"))
        client.feed.push(batch, {"type": "task_completed", "task_id": "task-2", "content": ""})
        client.observer("third").finish(batch, {"type": "prompt_absorbed"}, DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.client.withdrawals == []
    assert rig.runtime.queued_count == 0


def test_a_message_a_later_turn_never_read_is_not_blamed_on_a_lost_feed(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)
        await rig.submit("second")
        client.observer("second").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        await settle()
        client.feed.end()
        await settle()
        assert "can no longer follow the turn" in rig.notice()
        rig.buffer.text = ""

        task = await rig.start_turn("first")
        await rig.submit("third")
        client.observer("third").push(*receipt("p3"))
        client.backend_queue = {"p3"}
        await settle()
        client.turn("first").finish(response("First reply."), DONE)
        await asyncio.wait_for(task, timeout=2)
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.buffer.text == "third"
    assert "the turn ended before it could pick it up" in rig.notice()


def test_a_command_queued_behind_a_background_turn_does_not_release_what_waits(
    tmp_path: Path,
) -> None:
    """A command turn has no chain; its stream ending is not the turn ending."""

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        command = asyncio.create_task(
            rig.app._send_message_async(
                "/skill tidy", rig.shell.renderer, runtime=rig.runtime
            )
        )
        await settle()
        await rig.submit("second")
        # "second" has no answer yet, so "third" waits here behind it.
        await rig.submit("third")
        batch = injected(("c1", "/skill tidy"))
        client.feed.push(batch, response("Tidying. "))
        client.turn("/skill tidy").finish(
            *receipt("c1"), batch, response("Tidying. "), {"type": "prompt_absorbed"}, DONE
        )
        await asyncio.wait_for(command, timeout=2)
        await settle()
        assert rig.sent() == ["/skill tidy"]
        assert client.steered == ["second"]
        assert rig.runtime.queued_count == 2

        client.observer("second").push(*receipt("p2"))
        await settle()
        assert client.steered == ["second", "third"]
        client.observer("third").push(*receipt("p3"))
        both = injected(("p2", "second"), ("p3", "third"))
        client.feed.push(both, response("Done."), TASK_COMPLETED)
        for message in ("second", "third"):
            client.observer(message).finish(both, {"type": "prompt_absorbed"}, DONE)
        await settle()
        assert rig.sent() == ["/skill tidy"]
        await leave(rig)
        return rig

    rig = run(exercise())

    assert "".join(text for role, text in spoken(rig) if role == "assistant").count(
        "Tidying. "
    ) == 1


def test_a_request_from_here_taking_the_thread_ends_a_background_turn_believed_live(
    tmp_path: Path,
) -> None:
    """The thread was free for it to take, whatever the feed last said.

    Still believing in the background turn when this turn ends would leave
    what was steered into THIS turn waiting on the other one's end.
    """

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        task = asyncio.create_task(
            rig.app._send_message_async(
                "/skill tidy", rig.shell.renderer, runtime=rig.runtime
            )
        )
        await settle()
        client.turn("/skill tidy").push(PROMOTED, response("Tidying."))
        await settle()
        await rig.submit("second")
        assert client.steered == ["second"]
        client.observer("second").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        await settle()

        client.turn("/skill tidy").finish(DONE)
        await asyncio.wait_for(task, timeout=2)
        await settle()
        # The turn ended without reading it: taken back, as after any turn.
        assert client.withdrawals == [(THREAD, "p1")]
        assert rig.buffer.text == "second"

        await rig.submit("third")
        assert rig.sent() == ["/skill tidy", "third"]
        client.turn("third").finish(PROMOTED, DONE)
        await settle()
        await leave(rig)
        return rig

    run(exercise())


def test_what_cannot_be_steered_goes_on_when_the_turn_ahead_of_it_was_elsewhere(
    tmp_path: Path,
) -> None:
    """It never was waiting for the background turn, only for its place."""

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        await rig.submit("@notes a")
        client.turn("@notes a").push(
            {"type": "dispatched", "target_thread_id": "side-1", "title": "Side"},
            PROMOTED,
        )
        await rig.submit("@notes b")
        assert rig.sent() == ["@notes a"]

        client.turn("@notes a").finish(DONE)
        await settle()
        assert rig.sent() == ["@notes a", "@notes b"]
        client.turn("@notes b").finish(DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.runtime.queued_count == 0


def test_nothing_goes_into_a_background_turn_that_is_being_stopped(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)

        rig.shell._request_stop()
        await settle()
        # Not even what would otherwise go at once: the backend would queue
        # it behind the stopping turn and hand it straight back.
        await rig.submit("@notes after")
        assert rig.sent() == []
        assert rig.runtime.queued_count == 1

        client.feed.push({**TASK_COMPLETED, "error": True, "content": "Stopped."})
        await settle()
        assert rig.sent() == ["@notes after"]
        client.turn("@notes after").finish(DONE)
        await settle()
        await leave(rig)
        return rig

    run(exercise())


def test_leaving_the_repl_while_waiting_for_a_background_turns_end_settles_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repl_runtime, "_BACKGROUND_END_GRACE_SECONDS", 0.05)

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)
        await rig.submit("second")
        client.observer("second").push(PROMOTED, response("Second reply."))
        await settle()

        await rig.runtime.stop_autonomous_listener_async()
        await asyncio.sleep(0.15)
        await settle()
        return rig

    rig = run(exercise())

    assert rig.runtime.current_turn_task is None
    assert ("user", "second") not in spoken(rig)


def test_a_turn_left_running_on_another_thread_does_not_hide_a_background_turn_here(
    tmp_path: Path,
) -> None:
    async def exercise() -> Rig:
        client = BackgroundClient()
        rig = Rig(client, tmp_path)
        rig.app._active_rich_runtime = rig.runtime
        rig.runtime.start_autonomous_listener()
        task = await rig.start_turn("first")
        await rig.app._dispatch_repl_action(
            {"type": "switch_thread", "thread_id": "thread-2"}
        )
        await settle()

        client.feed.push({**TASK_STARTED, "thread_id": "thread-2"})
        await settle()
        await rig.submit("second")
        assert client.steered == ["second"]

        client.observer("second").push(*receipt("p1"))
        batch = {**injected(("p1", "second")), "thread_id": "thread-2"}
        client.feed.push(batch, {**TASK_COMPLETED, "thread_id": "thread-2"})
        client.observer("second").finish(batch, {"type": "prompt_absorbed"}, DONE)
        client.turn("first").finish(DONE)
        await asyncio.wait_for(task, timeout=2)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.client.withdrawals == []
    assert rig.runtime.queued_count == 0


def test_a_turn_taking_the_thread_it_was_sent_to_says_nothing_about_another_thread(
    tmp_path: Path,
) -> None:
    """The user switched away while a request was still waiting for its thread."""

    async def exercise() -> Rig:
        client = BackgroundClient()
        rig = Rig(client, tmp_path)
        rig.app._active_rich_runtime = rig.runtime
        rig.runtime.start_autonomous_listener()
        task = await rig.start_turn("first", holds_thread=False)
        await rig.app._dispatch_repl_action(
            {"type": "switch_thread", "thread_id": "thread-2"}
        )
        client.feed.push({**TASK_STARTED, "thread_id": "thread-2"})
        await settle()

        await rig.submit("hi")
        assert client.steered == ["hi"]
        client.observer("hi").push(*receipt("p1"))
        client.backend_queue = {"p1"}
        await settle()

        # "first" gets thread-1 and runs there; the background turn on
        # thread-2 is still the one "hi" waits in.
        client.turn("first").finish(PROMOTED, response("First reply."), DONE)
        await asyncio.wait_for(task, timeout=2)
        await settle()
        assert client.withdrawals == []
        assert rig.runtime.queued_count == 1

        batch = {**injected(("p1", "hi")), "thread_id": "thread-2"}
        client.backend_queue = set()
        client.feed.push(batch, {**TASK_COMPLETED, "thread_id": "thread-2"})
        client.observer("hi").finish(batch, {"type": "prompt_absorbed"}, DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.client.withdrawals == []
    assert rig.runtime.queued_count == 0


def test_a_message_taking_another_thread_does_not_end_the_background_turn_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repl_runtime, "_BACKGROUND_END_GRACE_SECONDS", 0)

    async def exercise() -> Rig:
        client = BackgroundClient()
        rig = Rig(client, tmp_path)
        rig.app._active_rich_runtime = rig.runtime
        rig.runtime.start_autonomous_listener()
        task = await rig.start_turn("first")
        await rig.submit("second")
        assert client.steered == ["second"]

        await rig.app._dispatch_repl_action(
            {"type": "switch_thread", "thread_id": "thread-2"}
        )
        client.feed.push({**TASK_STARTED, "thread_id": "thread-2"})
        await settle()
        # Too late for "first", "second" takes thread-1 as its own turn.
        client.observer("second").push(PROMOTED)
        await settle()
        await asyncio.sleep(0.05)

        await rig.submit("hi")
        assert client.steered == ["second", "hi"]

        client.observer("hi").push(*receipt("p2"))
        batch = {**injected(("p2", "hi")), "thread_id": "thread-2"}
        client.feed.push(batch, {**TASK_COMPLETED, "thread_id": "thread-2"})
        client.observer("hi").finish(batch, {"type": "prompt_absorbed"}, DONE)
        client.turn("first").finish(DONE)
        client.observer("second").finish(DONE)
        await asyncio.wait_for(task, timeout=2)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.client.withdrawals == []


def test_a_plain_message_left_at_the_head_of_what_waits_goes_into_the_background_turn(
    tmp_path: Path,
) -> None:
    """It queued behind messages that went elsewhere; nothing else would send it.

    If the background turn is in fact over (its end never reached the feed),
    this is also what finds out: the message takes the thread.
    """

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)
        elsewhere = {"type": "dispatched", "target_thread_id": "side-1", "title": "Side"}

        await rig.submit("@notes a")
        client.turn("@notes a").push(elsewhere, PROMOTED)
        await rig.submit("@notes b")
        await rig.submit("hello")
        assert client.steered == []

        client.turn("@notes a").finish(DONE)
        await settle()
        assert rig.sent() == ["@notes a", "@notes b"]
        client.turn("@notes b").finish(elsewhere, PROMOTED, DONE)
        await settle()
        assert client.steered == ["hello"]
        assert rig.sent() == ["@notes a", "@notes b"]

        client.observer("hello").push(*receipt("p1"))
        batch = injected(("p1", "hello"))
        client.feed.push(batch, TASK_COMPLETED)
        client.observer("hello").finish(batch, {"type": "prompt_absorbed"}, DONE)
        await settle()
        await leave(rig)
        return rig

    rig = run(exercise())

    assert rig.runtime.queued_count == 0
    assert ("user", "hello") in spoken(rig)


def test_a_message_taking_the_thread_after_the_feed_was_stopped_settles_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repl_runtime, "_BACKGROUND_END_GRACE_SECONDS", 0)

    async def exercise() -> Rig:
        client, rig = await background_turn(tmp_path)
        await rig.submit("second")
        await rig.runtime.stop_autonomous_listener_async()

        client.observer("second").push(PROMOTED, response("Second reply."))
        await settle()
        await asyncio.sleep(0.05)
        await settle()
        return rig

    rig = run(exercise())

    assert rig.runtime.current_turn_task is None
    assert ("user", "second") not in spoken(rig)
