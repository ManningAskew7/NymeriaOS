"""Mid-turn steering for the Rich REPL: messages sent while a turn is running.

A plain message submitted while a turn runs is handed to the backend at once
through the client's ``stream_queued_prompt``. The backend queues it and the
running turn absorbs it at its next tool boundary, where that turn's own
stream reports ``prompt_injected`` and the transcript shows the message.

``SteeringQueue`` tracks each such message from the moment it is sent until it
has landed somewhere the user can see: in the transcript (absorbed, or run as
a turn of its own) or back in the composer (stopped, refused, lost, or left
behind by a turn that ended first). The queued panel lists whatever is still
tracked. ``repl_runtime`` owns the UI around it and decides which submissions
take this path.

Two streams report on every message, on separate connections and so in either
order: its own (``transport.base.queue_observer_events``) and the rendered
turn's. Each fact therefore has one authority:

- "the transcript shows it" is the rendered stream's alone (``note_injected``)
- "a turn absorbed it" can come from either; after it, no error is about the
  message any more (the backend mirrors a turn's errors to what it absorbed)
- "the composer has it back" happens here, once per message, whichever of a
  stop, a withdrawal, or the message's own stream reports it first
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .events import (
    PROMPT_QUEUE_PROMOTED,
    ErrorEvent,
    PromptQueueEvent,
    ResponseEvent,
    ToolCallEvent,
    ToolResultEvent,
)
from .transport.base import QUEUE_OBSERVER_LOST

logger = logging.getLogger(__name__)

# core/pending_prompt_queue.RESTORED_ERROR_CODE: a user stop took the prompt
# back out of the queue. Not imported: the thin client never loads nymeria.core.
RESTORED_CODE = "restored"
# The error a stopped turn's own stream reports before its plain ``done``
# (core/agent_streaming.drive).
CANCELLED = "cancelled"
# What a queued message's stream ends with once a client has withdrawn it
# (core/pending_prompt_queue.InMemoryPendingPromptQueue.withdraw).
WITHDRAWN_CODE = "withdrawn"

_TURN_END = object()

_STOPPED = "the turn was stopped."
_TURN_ENDED = "the turn ended before it could pick it up."
_LOST_SIGHT = "this terminal can no longer follow the turn it was queued behind."
_UNCONFIRMED = (
    "the turn ended without confirming it was delivered. "
    "Check the thread before resending."
)


@dataclass(eq=False, slots=True)
class SteeredPrompt:
    """One message sent to the backend while a turn was running."""

    message: str
    # Where it went, for taking it back out of the backend's queue.
    client: Any
    thread_id: str
    user_id: str
    # The backend has said what the message is: queued behind the running
    # turn, a turn of its own, or not accepted.
    answered: bool = False
    # The backend's id for it, from the ``prompt_queued`` receipt.
    prompt_id: str = ""
    # A turn picked it up.
    absorbed: bool = False
    # A withdrawal found the backend no longer queues it, and its own stream
    # has yet to say what took it out.
    left_queue: bool = False
    # Its text went back to the composer (or a stop in flight will put it there).
    handed_back: bool = False
    # Its stream died after the receipt; the backend may still hold the message.
    observer_lost: bool = False
    # This terminal asked to stop the turn it was sent into: it must not run
    # later as a turn of its own.
    stop_requested: bool = False
    # It took the thread after that stop. A stop for its turn is out, and its
    # stream has not shown yet whether anything of it ran.
    halting: bool = False
    # A recall's withdrawal for it is out: the recall reports where it went.
    recalling: bool = False
    # Its own stream said a withdrawal took it out of the backend's queue.
    withdrawn: bool = False
    # Set when it took the thread instead of being absorbed.
    turn_events: asyncio.Queue[Any] | None = None

    async def turn_stream(self) -> AsyncIterator[Any]:
        """Events of the turn this message became."""

        assert self.turn_events is not None
        while (event := await self.turn_events.get()) is not _TURN_END:
            yield event


class SteeringQueue:
    """Messages handed to the backend mid-turn that have not landed yet."""

    def __init__(
        self,
        *,
        restore_texts: Callable[[list[str]], Any],
        set_notice: Callable[[str, str], None],
        on_change: Callable[[], None],
    ) -> None:
        self._restore_texts = restore_texts
        self._set_notice = set_notice
        self._on_change = on_change
        self._pending: list[SteeredPrompt] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self._waiters: list[asyncio.Future[None]] = []
        # The running turn is being stopped: this terminal asked, or a message
        # came back restored by another client's stop. Until the next turn
        # starts nothing more is sent into it: a stopping turn still takes a
        # message into its queue but never drains it, so the message would
        # only come back when the turn ends. Held locally, it keeps its place
        # and runs next.
        self._paused = False
        # This terminal's stop is out and not answered yet. Its response
        # names what it took out of the queue, so it reports those messages,
        # not their streams (the "N returned" count is the response's).
        self._stop_in_flight = False
        self._stopped_unreported: list[SteeredPrompt] = []
        # The user asked for everything still waiting back (``recall``).
        # Nothing more is sent until that is settled: a message sent now
        # would queue behind the ones being taken out. While it is out,
        # every message on its way to the composer (the recall's own, and
        # any a turn ending or a stream reports meanwhile) collects here, so
        # they all land together in the order they were queued.
        self._recalling = False
        self._recall_returned: list[SteeredPrompt] = []
        # Prompt ids whose fate reached this terminal ahead of, or apart
        # from, the message they belong to: text a stop or a hand-back
        # already put in the composer, and prompts a rendered turn showed
        # absorbed. Kept while any message still waits for its receipt.
        self._restored_ids: set[str] = set()
        self._shown_ids: set[str] = set()
        # The REPL is exiting: nothing more is sent.
        self._closed = False
        # Why a message the turn never read is coming back (``_take_back``).
        self._stranded_reason = _TURN_ENDED

    @property
    def pending(self) -> tuple[SteeredPrompt, ...]:
        """What the queued panel shows, oldest first."""

        return tuple(self._pending)

    @property
    def unanswered(self) -> bool:
        """A message sent here has not been told yet what the backend made of it.

        While one is out the next waits locally: two requests in flight at once
        can both reach a turn's closing phase (its queue already shut, the
        thread still held, e.g. by post-turn compaction), where each polls for
        the thread on its own and whichever polls first runs first.
        """

        return any(not prompt.answered for prompt in self._pending)

    @property
    def paused(self) -> bool:
        """The running turn is being stopped: nothing more is sent into it."""

        return self._paused

    def took_thread(self, thread_id: str) -> bool:
        """A message sent into a turn on ``thread_id`` became a turn of its own.

        Not rendered yet: it is still among the pending.
        """

        return any(
            prompt.turn_events is not None and prompt.thread_id == thread_id
            for prompt in self._pending
        )

    def send(self, client: Any, message: str, *, thread_id: str, user_id: str) -> bool:
        """Hand ``message`` to the backend; False when it cannot go this way."""

        stream: Callable[..., AsyncIterator[Any]] | None = getattr(
            client, "stream_queued_prompt", None
        )
        if self._paused or self._closed or stream is None:
            return False
        prompt = SteeredPrompt(
            message=message, client=client, thread_id=thread_id, user_id=user_id
        )
        self._spawn(
            self._watch(prompt, stream(message, thread_id, user_id)),
            name="NymeriaCLISteeredPrompt",
        )
        self._pending.append(prompt)
        self._on_change()
        return True

    def turn_started(self) -> None:
        """A turn starts rendering: what belonged to the previous one is over."""

        self._paused = False
        self._stranded_reason = _TURN_ENDED
        if all(prompt.answered for prompt in self._pending):
            # Every message sent so far knows its id: nothing left to match.
            # ``_restored_ids`` is kept: a late turn's stop can still be out,
            # and its answer is matched against what is already back in the
            # composer (prompt ids are backend uuids, so it never misfires).
            self._shown_ids.clear()

    def lost_sight_of_turn(self) -> None:
        """The turn on screen may still be running, but can no longer be followed.

        What is taken back out of its queue then says so, not that it ended.
        """

        self._stranded_reason = _LOST_SIGHT

    def note_injected(self, prompt_ids: Iterable[str]) -> None:
        """A rendered turn absorbed these prompts: the transcript shows them."""

        shown = {prompt_id for prompt_id in prompt_ids if prompt_id}
        self._shown_ids |= shown
        for prompt in [p for p in self._pending if p.prompt_id in shown]:
            prompt.absorbed = True
            self._drop(prompt)

    async def next_turn(self) -> SteeredPrompt | None:
        """The rendered turn is over: settle what it left, then the next turn.

        Returns the oldest message that took the thread and became a turn of
        its own, for the caller to render, or None when there is none. As
        soon as one has, it is returned: a message the backend has not
        answered yet is absorbed by that turn or runs after it, so waiting
        for it would only hold the running turn off the screen. With none,
        this waits for every message still in flight, so a turn that is
        about to exist is never missed.

        A message still in the backend's queue at that point, older than the
        turn returned (any such message, when none is), has no turn left to
        absorb it in order: the turn it was queued behind ended without
        draining it (it was stopped), and a later turn would pick it up after
        that turn's own, newer message. ``_take_back`` returns it instead. A
        queued message NEWER than the turn returned is left alone: that turn
        absorbs it and its stream, rendered next, shows it.

        Before returning None this also waits out any message the backend no
        longer queues while its own stream has not said why, and reports the
        ones a turn absorbed without a rendered stream showing them.
        """

        while True:
            turn = next(
                (
                    p
                    for p in self._pending
                    if p.turn_events is not None and not p.halting
                ),
                None,
            )
            if turn is None and any(
                not p.answered or p.halting for p in self._pending
            ):
                await self._next_change()
                continue
            older = (
                self._pending
                if turn is None
                else self._pending[: self._pending.index(turn)]
            )
            stranded = [
                p for p in older if p.prompt_id and not (p.absorbed or p.left_queue)
            ]
            if stranded:
                if self._closed:
                    return None  # exiting: the backend keeps what it queued
                # Everything may have moved while the requests were out.
                await self._take_back(stranded)
                continue
            if turn is not None:
                self._drop(turn)
                return turn
            if any(p.left_queue and not p.absorbed for p in self._pending):
                await self._next_change()
                continue
            self._report_absorbed_elsewhere()
            return None

    def begin_stop(self) -> None:
        """This terminal asked to stop the turn: nothing sent into it may run."""

        self._paused = True
        self._stop_in_flight = True
        for prompt in self._pending:
            prompt.stop_requested = True

    def finish_stop(self, restored_prompts: Iterable[Mapping[str, Any]]) -> list[str]:
        """Texts the stop hands back to the composer, each exactly once.

        ``restored_prompts`` is what the backend's stop response took out of
        its queue (nothing when the stop could not be delivered): steered
        messages from here, and prompts other clients queued. A steered
        message's own stream reports the same restore on another connection,
        before or after the response; whichever comes second is ignored.
        """

        self._stop_in_flight = False
        texts = self._returned_by_stop(restored_prompts)
        for prompt in self._stopped_unreported:
            if not prompt.handed_back:
                self._mark_handed_back(prompt)
                texts.append(prompt.message)
        self._stopped_unreported.clear()
        return texts

    def _returned_by_stop(
        self, restored_prompts: Iterable[Mapping[str, Any]]
    ) -> list[str]:
        """Texts of a stop response that are not back in the composer yet.

        Prompts are matched by id only. One the response names that no
        message here carries yet is another client's, or one of ours whose
        receipt is still on the wire: ``_queued`` settles it when that
        arrives. Its text is already among the ones returned here.
        """

        texts: list[str] = []
        for restored in restored_prompts:
            prompt_id = str(restored.get("prompt_id") or "")
            if prompt_id:
                if prompt_id in self._restored_ids:
                    continue  # an earlier report already put it back
                self._restored_ids.add(prompt_id)
                prompt = next(
                    (
                        p
                        for p in (*self._pending, *self._stopped_unreported)
                        if p.prompt_id == prompt_id
                    ),
                    None,
                )
                if prompt is not None:
                    self._mark_handed_back(prompt)
            texts.append(str(restored.get("text") or ""))
        return texts

    async def recall(self) -> tuple[list[str], int]:
        """Take every message still waiting back out of the backend's queue.

        The user asked for what is queued back in the composer. Returns the
        texts to put there, oldest first, and how many messages could not be
        asked about (the request failed, so they stay queued and listed).

        The backend withdraws atomically against absorption, so each message
        either comes back unread or a turn already has it. One a turn has
        stays with that turn, as does one that became a turn of its own. A
        message whose receipt is still on the wire is waited for: it has no
        id to withdraw until then.

        Nothing happens while this terminal's stop is out (its response
        returns the whole queue) or while an earlier recall is.
        """

        if self._recalling or self._stop_in_flight or self._closed:
            return [], 0
        self._recalling = True
        self._recall_returned = []
        queued = list(self._pending)
        unreachable = 0
        try:
            for prompt in queued:
                while not prompt.answered:
                    await self._next_change()
                if not self._still_queued(prompt):
                    continue
                prompt.recalling = True
                try:
                    withdrawn: bool | None = (
                        await prompt.client.withdraw_queued_prompt(
                            prompt.thread_id, prompt.prompt_id, prompt.user_id
                        )
                    )
                except Exception:  # noqa: BLE001 - no answer: it may still be queued.
                    logger.debug("Could not withdraw a queued message", exc_info=True)
                    withdrawn = None
                finally:
                    prompt.recalling = False
                if prompt.handed_back or prompt.absorbed:
                    continue  # a stop or a turn settled it while the request was out
                if withdrawn or prompt.withdrawn:
                    self._mark_handed_back(prompt)
                    self._recall_returned.append(prompt)
                elif withdrawn is None:
                    unreachable += 1
                elif not prompt.observer_lost:
                    # A turn or a stop took it; its own stream says which.
                    # (With that stream lost, ``next_turn`` settles it.)
                    prompt.left_queue = True
        finally:
            self._recalling = False
            returned, self._recall_returned = self._recall_returned, []
            self._on_change()
        order = {id(prompt): index for index, prompt in enumerate(queued)}
        returned.sort(key=lambda prompt: order.get(id(prompt), len(order)))
        return [prompt.message for prompt in returned], unreachable

    def _still_queued(self, prompt: SteeredPrompt) -> bool:
        """Whether the backend may still hold ``prompt`` unread in its queue."""

        return bool(
            prompt in self._pending
            and prompt.prompt_id
            and prompt.turn_events is None
            and not (prompt.absorbed or prompt.left_queue or prompt.handed_back)
        )

    async def aclose(self) -> None:
        """Stop watching. The backend keeps what it queued; only the view ends."""

        self._closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, work: Coroutine[Any, Any, None], *, name: str) -> None:
        task = asyncio.create_task(work, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _watch(self, prompt: SteeredPrompt, events: AsyncIterator[Any]) -> None:
        try:
            async for event in events:
                if prompt.turn_events is not None:
                    prompt.turn_events.put_nowait(event)
                    if prompt.halting:
                        self._halting(prompt, event)
                elif isinstance(event, ErrorEvent):
                    self._failed(prompt, event)
                elif isinstance(event, PromptQueueEvent):
                    if event.kind == PROMPT_QUEUE_PROMOTED:
                        self._took_the_thread(prompt, event)
                    elif event.kind == "prompt_queued":
                        self._queued(prompt, event.prompt_id)
                    else:
                        # prompt_injected / prompt_absorbed: a turn has it.
                        # It stays listed until a rendered stream shows it.
                        prompt.absorbed = True
                self._answer(prompt)
        finally:
            # Ended with no stop reaching it: whatever it did is shown.
            prompt.halting = False
            if prompt.turn_events is not None:
                prompt.turn_events.put_nowait(_TURN_END)
            self._answer(prompt)

    def _answer(self, prompt: SteeredPrompt) -> None:
        first = not prompt.answered
        prompt.answered = True
        self._notify()
        if first:
            # The next message waiting locally may be sent now (see unanswered).
            self._on_change()

    def _queued(self, prompt: SteeredPrompt, prompt_id: str) -> None:
        prompt.prompt_id = prompt_id
        if prompt_id in self._restored_ids:
            # A stop's response named it first: its text is in the composer.
            prompt.handed_back = True
            self._drop(prompt)
        elif prompt_id in self._shown_ids:
            # The rendered turn's stream was ahead: the transcript shows it.
            prompt.absorbed = True
            self._drop(prompt)

    def _took_the_thread(self, prompt: SteeredPrompt, marker: Any) -> None:
        """Too late to be absorbed, the message became a turn of its own."""

        prompt.turn_events = asyncio.Queue()
        # Whoever renders that turn reads the same proof that it holds the
        # thread as a turn sent with ``stream_chat`` gives.
        prompt.turn_events.put_nowait(marker)
        if prompt.stop_requested:
            # The stop overtook it on the wire and found nothing to take
            # back; then the stopped turn let go of the thread. Stop this
            # turn as well. Its stream says whether that came in time.
            prompt.halting = True
            self._spawn(self._stop_late_turn(prompt), name="NymeriaCLILateStop")

    def _halting(self, prompt: SteeredPrompt, event: Any) -> None:
        """The stream of a turn that started after the stop meant to catch it."""

        if isinstance(event, ResponseEvent | ToolCallEvent | ToolResultEvent):
            # Some of it ran before the stop got there. That is shown as the
            # stopped turn it is, not handed back as if nothing happened.
            prompt.halting = False
        elif isinstance(event, ErrorEvent) and event.code == CANCELLED:
            prompt.halting = False
            prompt.turn_events = None
            self._hand_back(prompt, _STOPPED)

    async def _stop_late_turn(self, prompt: SteeredPrompt) -> None:
        """Stop the turn ``prompt`` became after this terminal asked to stop.

        A stop is the thread's, as the first one was, so its response also
        names what the backend had queued behind that turn.
        """

        try:
            result = await prompt.client.stop(prompt.thread_id, prompt.user_id)
        except Exception:  # noqa: BLE001 - not stopped: the turn runs, so show it.
            logger.debug("Could not stop a turn that began after a stop", exc_info=True)
            prompt.halting = False
            self._notify()
            return
        texts = self._returned_by_stop(result.get("restored_prompts") or ())
        if texts:
            self._restore_texts(texts)
            self._set_notice(f"Message returned to the composer: {_STOPPED}", "warning")

    def _failed(self, prompt: SteeredPrompt, event: ErrorEvent) -> None:
        if prompt.handed_back or prompt.absorbed:
            return
        if event.code == WITHDRAWN_CODE and prompt.recalling:
            # The recall whose request is out reports it, in order with the
            # rest, whether or not that request's own answer gets through.
            prompt.withdrawn = True
            return
        if (
            event.code == QUEUE_OBSERVER_LOST
            and prompt.prompt_id
            and not prompt.left_queue
        ):
            # Only the view is gone; the backend may still hold the message.
            # The rendered turn's stream reports its injection and a stop its
            # restore; next_turn takes it back when the turn ends with neither.
            prompt.observer_lost = True
            return
        if event.code == RESTORED_CODE:
            # Whoever stopped the turn, it is winding down now.
            self._paused = True
            if self._stop_in_flight:
                self._drop(prompt)
                self._stopped_unreported.append(prompt)
                return
            reason = _STOPPED
        elif event.code != QUEUE_OBSERVER_LOST:
            reason = event.content or event.code
        elif prompt.prompt_id:
            reason = _UNCONFIRMED
        else:
            reason = (
                "the connection dropped before the backend confirmed it. "
                "Check the thread before resending."
            )
        self._hand_back(prompt, reason)

    async def _take_back(self, stranded: list[SteeredPrompt]) -> None:
        """Take messages back out of the backend's queue and return them.

        The backend withdraws atomically against absorption, so each message
        either comes back here unread, or a turn or a stop already took it
        and its own stream says which.
        """

        for prompt in stranded:
            if self._closed:
                return  # the REPL is exiting: the backend keeps what it queued
            try:
                withdrawn = await prompt.client.withdraw_queued_prompt(
                    prompt.thread_id, prompt.prompt_id, prompt.user_id
                )
            except Exception:  # noqa: BLE001 - no answer: it may still be queued.
                logger.debug("Could not withdraw a queued message", exc_info=True)
                withdrawn = None
            if withdrawn:
                self._hand_back(prompt, self._stranded_reason)
            elif prompt.absorbed or prompt not in self._pending:
                continue  # its own stream settled it while the request was out
            elif withdrawn is None or prompt.observer_lost:
                self._hand_back(prompt, _UNCONFIRMED)
            else:
                prompt.left_queue = True

    def _hand_back(self, prompt: SteeredPrompt, reason: str) -> None:
        # The text goes back once. A withdrawal and the stream of the message
        # it withdrew both end up here, in either order.
        if not prompt.handed_back:
            self._mark_handed_back(prompt)
            if self._recalling:
                # The recall in flight returns it with the rest, in order.
                self._recall_returned.append(prompt)
                return
            self._restore_texts([prompt.message])
        # Not "Queued message ...": the runtime treats that prefix as its
        # count notice and clears it when the queue empties.
        self._set_notice(f"Message returned to the composer: {reason}", "warning")

    def _mark_handed_back(self, prompt: SteeredPrompt) -> None:
        """Its text is on its way to the composer: no later report repeats it."""

        prompt.handed_back = True
        if prompt.prompt_id:
            self._restored_ids.add(prompt.prompt_id)
        self._drop(prompt)

    def _report_absorbed_elsewhere(self) -> None:
        """Nothing is left to render: name what a turn absorbed out of sight.

        Such a message was delivered, so it must not return to the composer,
        and no stream this terminal rendered showed it (the turn on screen
        was not the one that held the thread).
        """

        elsewhere = [p for p in self._pending if p.absorbed]
        for prompt in elsewhere:
            self._drop(prompt)
        if elsewhere:
            subject = (
                "A queued message was"
                if len(elsewhere) == 1
                else f"{len(elsewhere)} queued messages were"
            )
            self._set_notice(
                f"{subject} picked up by a turn this terminal is not showing. "
                "The reply is in the thread.",
                "warning",
            )

    def _drop(self, prompt: SteeredPrompt) -> None:
        if prompt in self._pending:
            self._pending.remove(prompt)
            self._on_change()
            self._notify()

    def _notify(self) -> None:
        waiters, self._waiters = self._waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def _next_change(self) -> None:
        """Wait until a tracked message learns something.

        Callers decide to wait and register here without suspending in
        between, so no change can slip past them.
        """

        waiter = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        await waiter


__all__ = ["RESTORED_CODE", "SteeredPrompt", "SteeringQueue"]
