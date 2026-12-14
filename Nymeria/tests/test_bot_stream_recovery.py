"""Tests for the bots' dropped-turn chat recovery (backlog #88).

``consume_chat_stream_with_recovery`` is the bot-side port of the CLI
transport's re-attach loop: a connection drop after ``turn_started`` resumes
the turn from the last seen ``seq`` instead of raising into the bots' legacy
sync fallback (which re-POSTs the prompt and runs the turn a second time).
A failure before ANY event re-raises so that fallback, and its platform
branches (429 shed), keep working for the one case where a re-POST is not a
duplicate. Once an event has arrived the server holds the prompt (#663), and
only two identity-less shapes still re-raise mid-turn for their callers to
guard: self-invoke turns and the in-process adapters.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import httpx
import pytest

from nymeria.triggers import sse_consumer as sse_consumer_mod
from nymeria.triggers.sse_consumer import (
    TURN_LOST_MESSAGE,
    consume_chat_stream_with_recovery,
)


class _Handler:
    """Recording SSEEventHandler."""

    def __init__(self) -> None:
        self.chunks: List[str] = []
        self.errors: List[str] = []
        self.done: List[int] = []
        self.stream_ends: List[int] = []
        self.flushes = 0

    async def flush_text(self, final: bool = False) -> None:
        self.flushes += 1

    async def on_thinking(self) -> None: ...
    async def on_response_chunk(self, content: str) -> None:
        self.chunks.append(content)

    async def on_compacting(self, message: str) -> None: ...
    async def on_compacted(self, summary, messages_removed, title) -> None: ...
    async def on_tool_call(self, name, args, call_id, count) -> None: ...
    async def on_tool_result(self, call_id, result, attachments) -> None: ...
    async def on_tool_reload(self, tools, ttl) -> None: ...
    async def on_workspace_artifact(self, path: str) -> None: ...
    async def on_error(self, content: str) -> None:
        self.errors.append(content)

    async def on_iteration_limit(self, content: str) -> None: ...
    async def on_turn_rewound(self, content: str) -> None: ...
    async def on_done(self, tool_call_count: int) -> None:
        self.done.append(tool_call_count)

    async def on_stream_end(self, tool_call_count: int) -> None:
        self.stream_ends.append(tool_call_count)


class _PoisonHandler(_Handler):
    """Raises once while rendering a marked chunk (a bot-side render bug)."""

    async def on_response_chunk(self, content: str) -> None:
        if "POISON" in content and "POISON" not in "".join(self.chunks):
            self.chunks.append(content)
            raise RuntimeError("render exploded")
        await super().on_response_chunk(content)


class _RecoveryAPI:
    """Fake chat API: a primary stream plus reattach queues and statuses.

    ``reattach_queues`` mirrors the server's exclusive ``from_seq`` replay
    (events at or below the cursor are skipped); each call consumes one
    queue. A queue entry of ``{"_raise": exc}`` raises mid-stream.
    """

    def __init__(
        self,
        primary: List[Any],
        *,
        statuses: Optional[List[Optional[Dict[str, Any]]]] = None,
        reattach_queues: Optional[List[List[Any]]] = None,
    ) -> None:
        self._primary = list(primary)
        self._statuses = list(statuses or [])
        self._queues = [list(q) for q in (reattach_queues or [])]
        self.reattach_calls: List[tuple] = []
        self.status_calls = 0
        self.chat_calls = 0
        self.chat_stream_kwargs: List[Dict[str, Any]] = []

    async def chat_stream(self, message: str, thread_id: str, user_id: str, **kwargs):
        self.chat_calls += 1
        self.chat_stream_kwargs.append(kwargs)
        for item in self._primary:
            if isinstance(item, dict) and "_raise" in item:
                raise item["_raise"]
            yield item

    async def get_thread_status(self, thread_id: str, user_id: Optional[str] = None):
        self.status_calls += 1
        if not self._statuses:
            return {"processing": False, "turn": None}
        if len(self._statuses) == 1:
            return self._statuses[0]
        return self._statuses.pop(0)

    async def reattach_turn_stream(
        self,
        thread_id: str,
        user_id: Optional[str] = None,
        *,
        turn_id: Optional[str] = None,
        from_seq: int = 0,
    ):
        self.reattach_calls.append((turn_id, from_seq))
        events = self._queues.pop(0) if self._queues else []
        for item in events:
            if isinstance(item, dict) and "_raise" in item:
                raise item["_raise"]
            seq = item.get("seq")
            if isinstance(seq, int) and seq <= from_seq:
                continue
            yield item


_STATUS_T1 = {"processing": True, "turn": {"turn_id": "t1"}}


def _run(api: Any, handler: Any) -> str:
    return asyncio.run(
        consume_chat_stream_with_recovery(
            api, handler, message="hi", thread_id="th", user_id="u1",
        )
    )


@pytest.fixture(autouse=True)
def _fast_backoff(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sse_consumer_mod, "CHAT_RECOVERY_BASE_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(sse_consumer_mod, "CHAT_RECOVERY_MAX_DELAY_SECONDS", 0.0)


def test_drop_after_turn_started_reattaches_and_delivers_tail_once():
    """#88 behavior 13: the tail arrives exactly once, no re-POST."""
    api = _RecoveryAPI(
        [
            {"type": "turn_started", "turn_id": "t1", "seq": 1},
            {"type": "response", "content": "Hello ", "seq": 2},
            {"_raise": httpx.ReadError("dropped")},
        ],
        statuses=[_STATUS_T1],
        reattach_queues=[
            [
                {"type": "turn_attach", "turn_id": "t1"},
                {"type": "response", "content": "Hello ", "seq": 2},
                {"type": "response", "content": "world", "seq": 3},
                {"type": "done", "seq": 4},
            ]
        ],
    )
    handler = _Handler()
    assert _run(api, handler) == "recovered"
    assert handler.chunks == ["Hello ", "world"]  # seq 2 not replayed twice
    assert handler.done == [0]
    assert handler.stream_ends == [0]
    assert handler.errors == []
    assert api.reattach_calls == [("t1", 2)]


def test_second_drop_advances_cursor_and_recovers_again():
    api = _RecoveryAPI(
        [
            {"type": "turn_started", "turn_id": "t1", "seq": 1},
            {"_raise": httpx.ReadError("dropped")},
        ],
        statuses=[_STATUS_T1],
        reattach_queues=[
            [
                {"type": "response", "content": "part one ", "seq": 2},
                {"_raise": httpx.ReadError("dropped again")},
            ],
            [
                {"type": "response", "content": "part two", "seq": 3},
                {"type": "done", "seq": 4},
            ],
        ],
    )
    handler = _Handler()
    assert _run(api, handler) == "recovered"
    assert handler.chunks == ["part one ", "part two"]
    assert api.reattach_calls == [("t1", 1), ("t1", 2)]


def test_turn_gone_yields_honest_lost_message_not_silence():
    """#88 behavior 14: unrecoverable turn ends with the honest notice."""
    api = _RecoveryAPI(
        [
            {"type": "turn_started", "turn_id": "t1", "seq": 1},
            {"type": "response", "content": "partial", "seq": 2},
            {"_raise": httpx.ReadError("dropped")},
        ],
        statuses=[{"processing": False, "turn": None}],
    )
    handler = _Handler()
    assert _run(api, handler) == "lost"
    assert handler.errors == [TURN_LOST_MESSAGE]
    assert handler.stream_ends == [0]
    assert api.reattach_calls == []


def test_failure_before_turn_started_reraises_for_legacy_fallback():
    """#88 behavior 15: a pre-turn failure re-raises so the bots' sync
    fallback (and its 429-shed branch) keeps working; the handler is left
    unfinished for the fallback to own."""
    api = _RecoveryAPI([{"_raise": httpx.ConnectError("refused")}])
    handler = _Handler()
    with pytest.raises(httpx.ConnectError):
        _run(api, handler)
    assert handler.stream_ends == []
    assert api.status_calls == 0


def test_prompt_queued_stream_never_recovers():
    """#88 behavior 16: a queued ack shape never held a turn."""
    api = _RecoveryAPI(
        [
            {"type": "prompt_queued", "seq": 1},
        ],
    )
    handler = _Handler()
    assert _run(api, handler) == "queued"
    assert api.status_calls == 0
    assert handler.stream_ends == [0]


# -- #663: the server holds the prompt once an event has arrived -------------

# What a busy thread answers: the legacy notice, then the queue receipt. The
# stream then stays open, fanning in the running turn, until the prompt is
# absorbed; a long turn is minutes of exposure to a dropped connection.
_QUEUED = [
    {"type": "queued", "content": "Waiting for current turn to halt..."},
    {"type": "prompt_queued", "prompt_id": "p1", "position": 1},
]


class _InProcessAPI:
    """The Teams/WhatsApp adapter shape: no re-attach, never a turn_started."""

    def __init__(self, events: List[Any]) -> None:
        self._events = events

    async def chat_stream(self, message, thread_id, user_id, **kwargs):
        for item in self._events:
            if isinstance(item, dict) and "_raise" in item:
                raise item["_raise"]
            yield item


@pytest.mark.parametrize("make_api", [_RecoveryAPI, _InProcessAPI], ids=["http", "in-process"])
def test_a_drop_after_the_prompt_was_queued_is_not_handed_back_for_a_resend(make_api):
    """The 2026-10-07 duplicate pulse: the thread was busy, the prompt was
    queued, the stream dropped during the wait, and the bot's sync fallback
    sent the same prompt again. The queue keeps a prompt whatever happens
    to its transport, so the second copy ran too."""
    api = make_api([*_QUEUED, {"_raise": httpx.ReadError("dropped")}])
    handler = _Handler()

    assert _run(api, handler) == "queued"

    assert handler.errors == []  # nothing was lost: the running turn answers
    assert handler.stream_ends == [0]
    assert getattr(api, "status_calls", 0) == 0
    assert getattr(api, "reattach_calls", []) == []


def test_a_render_failure_while_queued_is_not_handed_back_either():
    api = _RecoveryAPI(
        [*_QUEUED, {"type": "response", "content": "POISON from the running turn"}]
    )
    handler = _PoisonHandler()

    assert _run(api, handler) == "queued"
    assert handler.stream_ends == [0]


@pytest.mark.parametrize("make_api", [_RecoveryAPI, _InProcessAPI], ids=["http", "in-process"])
@pytest.mark.parametrize(
    "terminal",
    [
        {"type": "done"},
        {"type": "error", "code": "queue_wait_timeout", "content": "Thread is busy."},
    ],
    ids=["done", "error"],
)
def test_a_drop_after_an_identity_less_turn_ended_does_not_run_it_again(make_api, terminal):
    # No turn_started ever arrived (queued shape, in-process adapter), the
    # stream said the turn was over, then the connection broke on close.
    api = make_api(
        [{"type": "response", "content": "answer"}, terminal, {"_raise": httpx.ReadError("dropped")}]
    )
    handler = _Handler()

    assert _run(api, handler) == "completed"

    assert handler.chunks == ["answer"]
    assert handler.stream_ends == [0]


def test_a_raising_stream_end_after_a_queued_prompt_is_contained():
    # A raise would send the caller into its fallback, which re-POSTs a
    # prompt the server already has.
    assert _run(_RecoveryAPI(list(_QUEUED)), _StreamEndRaises()) == "queued"


def test_over_http_a_drop_mid_turn_without_identity_reports_loss_and_never_rejoins():
    """A lock-wait (bare ``queued``) or a self-invoke turn: the server runs
    it to the end without this client. There is no id to rejoin by, and a
    status poll would match whatever turn holds the thread, so nothing is
    re-attached and nothing is re-sent."""
    api = _RecoveryAPI(
        [
            {"type": "queued", "content": "Waiting for current turn to finish..."},
            {"_raise": httpx.ReadError("dropped")},
        ],
        statuses=[{"processing": True, "turn": {"turn_id": "someone-elses"}}],
        reattach_queues=[[{"type": "response", "content": "not ours", "seq": 1}]],
    )
    handler = _Handler()

    assert _run(api, handler) == "lost"

    assert handler.errors == [TURN_LOST_MESSAGE]
    assert handler.chunks == []
    assert api.reattach_calls == [] and api.status_calls == 0
    assert handler.stream_ends == [0]


def test_a_raising_stream_end_after_a_dropped_queue_wait_is_contained():
    # Telegram flushes buffered text in on_stream_end; a raise from there
    # must not turn a queued prompt into a re-POST.
    api = _RecoveryAPI([*_QUEUED, {"_raise": httpx.ReadError("dropped")}])

    assert _run(api, _StreamEndRaises()) == "queued"


def test_a_raising_stream_end_after_an_in_process_turn_finished_is_contained():
    # Teams/WhatsApp: the turn ran to its terminal event and the final
    # flush failed. Handing that to the fallback re-ran the whole turn.
    api = _InProcessAPI([{"type": "response", "content": "answer"}, {"type": "done"}])

    assert _run(api, _StreamEndRaises()) == "completed"


def test_over_http_a_raising_stream_end_never_reaches_the_resend():
    # Events arrived, so the server has the prompt, whatever shape the
    # stream ended in.
    api = _RecoveryAPI([{"type": "queued", "content": "Waiting for current turn to finish..."}])

    assert _run(api, _StreamEndRaises()) == "completed"


class _FirstChunkRaises(_Handler):
    async def on_response_chunk(self, content: str) -> None:
        raise RuntimeError("render exploded on the first event")


def test_over_http_a_render_failure_on_the_very_first_event_is_not_a_resend():
    # The first event is already the server's receipt, even when rendering
    # it is what failed.
    api = _RecoveryAPI([{"type": "response", "content": "first"}, {"type": "done"}])
    handler = _FirstChunkRaises()

    assert _run(api, handler) == "lost"
    assert handler.errors == [TURN_LOST_MESSAGE]


def test_a_self_invoke_turn_that_fails_mid_turn_still_raises_for_its_callers_guard():
    """Reaction turns carry no wire turn_started. Discord and Telegram guard
    the re-send themselves and stay silent; a turn-lost notice for a turn
    nobody asked for would be noise in the chat."""
    api = _RecoveryAPI(
        [{"type": "response", "content": "partial"}, {"_raise": httpx.ReadError("dropped")}]
    )
    handler = _Handler()

    with pytest.raises(httpx.ReadError):
        asyncio.run(
            consume_chat_stream_with_recovery(
                api, handler, message="hi", thread_id="th", user_id="u1",
                chat_kwargs={"is_self_invoke": True},
            )
        )
    assert handler.errors == [] and handler.stream_ends == []


@pytest.mark.parametrize(
    ("events", "outcome"),
    [
        ([*_QUEUED, {"type": "response", "content": "POISON"}, {"type": "done"}], "queued"),
        ([{"type": "queued"}, {"type": "response", "content": "POISON"}, {"type": "done"}], "lost"),
    ],
    ids=["queued", "lost"],
)
def test_a_stream_abandoned_mid_way_is_closed(events, outcome):
    # The handler raised with the response still open: leaving it would hold
    # the HTTP connection (and the server's observer slot) until GC.
    closed: List[bool] = []

    class _API(_RecoveryAPI):
        async def chat_stream(self, message, thread_id, user_id, **kwargs):
            try:
                for item in events:
                    yield item
            finally:
                closed.append(True)

    async def go() -> tuple[str, List[bool]]:
        result = await consume_chat_stream_with_recovery(
            _API([]), _PoisonHandler(), message="hi", thread_id="th", user_id="u1",
        )
        # Read BEFORE the loop shuts down: asyncio closes stray generators
        # itself at that point, which would hide a missing close.
        return result, list(closed)

    assert asyncio.run(go()) == (outcome, [True])


def test_dispatched_stream_finalizes_locally_without_recovery():
    """#88 behavior 17: a dispatched turn buffers under the TARGET thread;
    polling this thread would end in a spurious turn_lost."""
    api = _RecoveryAPI(
        [
            {"type": "turn_started", "turn_id": "t1", "seq": 1},
            {"type": "dispatched", "dispatched_to": {"title": "Other"}, "seq": 2},
        ],
    )
    handler = _Handler()
    assert _run(api, handler) == "dispatched"
    assert api.status_calls == 0
    assert handler.stream_ends == [0]


class _DispatchAPI:
    """A chat stream that counts how far it was read and whether it was
    closed: after ``dispatched`` a router bot must leave the TARGET turn's
    events on the wire, not merely hide them. An ``{"_raise": exc}`` item
    drops the connection there."""

    def __init__(self, events: List[Dict[str, Any]]) -> None:
        self._events = events
        self.pulled = 0
        self.closed = False

    async def chat_stream(self, message: str, thread_id: str, user_id: str, **kwargs):
        try:
            for event in self._events:
                if "_raise" in event:
                    raise event["_raise"]
                self.pulled += 1
                yield event
        finally:
            self.closed = True


class _RouterHandler(_Handler):
    """A router chat's handler (Telegram, Discord): posts its own ack."""

    def __init__(self) -> None:
        super().__init__()
        self.acks: List[Dict[str, Any]] = []
        self.auth_prompts: List[Dict[str, Any]] = []

    async def on_dispatched(self, event: Dict[str, Any]) -> None:
        self.acks.append(event)

    async def on_auth_prompt(self, event: Dict[str, Any]) -> None:
        self.auth_prompts.append(event)


_DISPATCHED = {"type": "dispatched", "title": "Other", "target_thread_id": "thr-2"}
_TARGET_TURN = [
    {"type": "turn_started", "turn_id": "t-target", "seq": 1},
    {"type": "tool_call", "id": "c1", "name": "web_search", "args": {}, "seq": 2},
    {"type": "response", "content": "Done.", "seq": 3},
    {"type": "done", "seq": 4},
]


def _run_with_tail(api: Any, handler: Any) -> tuple[str, List[Any]]:
    """Run the consumer with a task spawner that only COLLECTS the tail
    drain, so the state at the moment the consumer returned is observable;
    the collected coroutines are then awaited in the same loop."""
    spawned: List[Any] = []
    snapshot: Dict[str, Any] = {}

    async def go() -> str:
        outcome = await consume_chat_stream_with_recovery(
            api, handler, message="hi", thread_id="th", user_id="u1",
            spawn_task=spawned.append,
        )
        snapshot.update(pulled=api.pulled, closed=api.closed, chunks=list(handler.chunks))
        for coro in spawned:
            await coro
        return outcome

    outcome = asyncio.run(go())
    return outcome, [snapshot]


def test_without_a_router_hook_a_dispatched_turn_streams_in_full():
    """Slack, Teams, WhatsApp, Twitch and the security bot render a
    dispatched turn as before this pass: the heading, then the target's
    turn; only the #88 recovery is skipped for it."""
    api = _DispatchAPI([_DISPATCHED, *_TARGET_TURN])
    handler = _Handler()

    assert _run(api, handler) == "dispatched"
    assert handler.chunks == ["[Response from Other]\n\n", "Done."]
    assert handler.done == [1]
    assert handler.stream_ends == [1]
    assert api.pulled == 5


def test_a_router_handler_gets_the_ack_and_nothing_of_the_target_turn():
    api = _DispatchAPI([_DISPATCHED, *_TARGET_TURN])
    handler = _RouterHandler()

    assert _run(api, handler) == "dispatched"
    assert handler.acks == [_DISPATCHED]
    assert handler.chunks == []
    assert handler.done == []
    assert handler.stream_ends == [0]
    # No task spawner: the stream is closed at the ack.
    assert api.pulled == 1
    assert api.closed is True


def test_a_router_handler_dispatched_into_a_busy_target_also_stops_at_the_ack():
    api = _DispatchAPI(
        [
            {"type": "dispatched", "title": "Other"},
            {"type": "queued", "content": "Waiting for current turn to halt..."},
            {"type": "prompt_queued", "prompt_id": "p1"},
            {"type": "response", "content": "the holder's output", "fanout": True},
        ]
    )
    handler = _RouterHandler()

    assert _run(api, handler) == "dispatched"
    assert handler.acks == [{"type": "dispatched", "title": "Other"}]
    assert handler.chunks == []
    assert api.pulled == 1


def test_a_render_failure_on_the_ack_never_reraises_into_the_sync_fallback():
    """The target turn is already running when ``dispatched`` arrives, so a
    re-POST via the caller's fallback would run it twice."""

    class _AckExplodes(_RouterHandler):
        async def on_dispatched(self, event: Dict[str, Any]) -> None:
            raise RuntimeError("render exploded")

    api = _DispatchAPI([_DISPATCHED, *_TARGET_TURN])
    handler = _AckExplodes()

    assert _run(api, handler) == "dispatched"
    assert handler.stream_ends == [0]
    assert api.closed is True


def test_the_dispatched_tail_forwards_only_the_target_turns_prompts():
    """The consumer returns at the ack (the chat lock frees) and leaves the
    stream to a background drain that renders the target turn's prompts and
    drops everything else, stopping at the terminal."""
    auth_prompt = {"type": "auth_prompt", "prompt_id": "p1", "mode": "oauth",
                   "url": "https://example.test/login", "seq": 2}
    hook_approval = {"type": "hook_approval", "record_id": "r1",
                     "tool_name": "web_search", "seq": 3}
    api = _DispatchAPI(
        [
            _DISPATCHED,
            {"type": "turn_started", "turn_id": "t-target", "seq": 1},
            auth_prompt,
            hook_approval,
            {"type": "response", "content": "Done.", "seq": 4},
            {"type": "done", "seq": 5},
            {"type": "response", "content": "never read", "seq": 6},
        ]
    )
    handler = _RouterHandler()

    outcome, [at_return] = _run_with_tail(api, handler)

    assert outcome == "dispatched"
    assert at_return == {"pulled": 1, "closed": False, "chunks": []}
    assert handler.auth_prompts == [auth_prompt]
    assert [c for c in handler.chunks if "web_search" in c and "/hooks approve r1" in c]
    assert "Done." not in handler.chunks
    assert handler.done == []
    assert handler.stream_ends == [0]
    assert api.pulled == 6
    assert api.closed is True


def test_the_dispatched_tail_ends_quietly_on_a_dropped_connection():
    """Best effort, no #88 re-attach: the prompts stay answerable through
    their commands, and nothing is rendered as an error."""
    api = _DispatchAPI(
        [
            _DISPATCHED,
            {"type": "turn_started", "turn_id": "t-target", "seq": 1},
            {"type": "auth_prompt", "prompt_id": "p1", "seq": 2},
            {"_raise": httpx.ReadError("dropped")},
        ]
    )
    handler = _RouterHandler()

    outcome, _ = _run_with_tail(api, handler)

    assert outcome == "dispatched"
    assert [e["prompt_id"] for e in handler.auth_prompts] == ["p1"]
    assert handler.errors == []
    assert api.closed is True


def test_api_with_identity_but_no_reattach_degrades_to_honest_message():
    """#88 behavior 18, for a client that HAS turn identity but no
    re-attach capability: honest message, never silent truncation, never a
    re-raise into a duplicate-running fallback. NOTE: today's real
    re-attach-less clients (the Teams/WhatsApp in-process adapter) also
    never emit turn_started, so they take the re-raise path below instead;
    this fake models the guard for any future client that gains identity
    before it gains re-attach."""

    class _IdentityNoReattachAPI:
        async def chat_stream(self, message, thread_id, user_id, **kwargs):
            yield {"type": "turn_started", "turn_id": "t1", "seq": 1}
            raise httpx.ReadError("dropped")

    handler = _Handler()
    assert _run(_IdentityNoReattachAPI(), handler) == "lost"
    assert handler.errors == [TURN_LOST_MESSAGE]
    assert handler.stream_ends == [0]


def test_inprocess_adapter_shape_reraises_unchanged():
    """The real Teams/WhatsApp adapter shape: raw agent chunks, NO
    turn_started ever. A mid-stream failure must re-raise so those bots'
    legacy sync fallback (and 429-shed branch) behaves exactly as before
    the pass; recovery is deliberately inert for identity-less streams."""

    class _InProcessShapeAPI:
        async def chat_stream(self, message, thread_id, user_id, **kwargs):
            yield {"type": "response", "content": "partial"}
            raise RuntimeError("agent exploded mid-stream")

    handler = _Handler()
    with pytest.raises(RuntimeError):
        _run(_InProcessShapeAPI(), handler)
    assert handler.chunks == ["partial"]
    assert handler.stream_ends == []  # the fallback owns the ending


def test_chat_kwargs_reach_chat_stream():
    """Silently dropping a call site's kwargs (platform_origin,
    attachments, ...) must not stay green."""
    api = _RecoveryAPI([{ "type": "done", "seq": 1}])
    handler = _Handler()
    kwargs = {
        "platform_origin": {"platform": "slack"},
        "attachments": [{"name": "a.txt"}],
        "publish_autonomous_events": False,
    }
    outcome = asyncio.run(
        consume_chat_stream_with_recovery(
            api,
            handler,
            message="hi",
            thread_id="th",
            user_id="u1",
            chat_kwargs=kwargs,
        )
    )
    assert outcome == "completed"
    assert api.chat_stream_kwargs == [kwargs]


def test_recovery_attempt_budget_is_bounded():
    """Persistent reattach failure with zero progress exhausts the budget
    and ends honestly instead of looping forever."""
    api = _RecoveryAPI(
        [
            {"type": "turn_started", "turn_id": "t1", "seq": 1},
            {"_raise": httpx.ReadError("dropped")},
        ],
        statuses=[_STATUS_T1],
        reattach_queues=[[{"_raise": httpx.ReadError("still down")}]] * 30,
    )
    handler = _Handler()
    assert _run(api, handler) == "lost"
    assert len(api.reattach_calls) == sse_consumer_mod.CHAT_RECOVERY_MAX_ATTEMPTS
    assert handler.errors == [TURN_LOST_MESSAGE]


class _StreamEndRaises(_Handler):
    async def on_stream_end(self, tool_call_count: int) -> None:
        await super().on_stream_end(tool_call_count)
        raise RuntimeError("finalize exploded")


def test_on_stream_end_raising_is_contained_after_recovery():
    """A raising on_stream_end after the turn's identity is known must not
    escape: the caller's except would re-POST a turn whose reply already
    landed."""
    api = _RecoveryAPI(
        [
            {"type": "turn_started", "turn_id": "t1", "seq": 1},
            {"_raise": httpx.ReadError("dropped")},
        ],
        statuses=[_STATUS_T1],
        reattach_queues=[[{"type": "done", "seq": 2}]],
    )
    handler = _StreamEndRaises()
    assert _run(api, handler) == "recovered"
    assert handler.stream_ends == [0]


def test_on_stream_end_raising_is_contained_after_terminal_then_drop():
    api = _RecoveryAPI(
        [
            {"type": "turn_started", "turn_id": "t1", "seq": 1},
            {"type": "done", "seq": 2},
            {"_raise": httpx.ReadError("dropped during close")},
        ],
    )
    handler = _StreamEndRaises()
    assert _run(api, handler) == "completed"
    assert api.chat_calls == 1  # and nothing escaped to re-POST


def test_clean_end_without_terminal_drains_buffered_tail():
    """A clean stream end with no terminal (turn-end disconnect probe
    withheld it) drains the buffered done via the same recovery."""
    api = _RecoveryAPI(
        [
            {"type": "turn_started", "turn_id": "t1", "seq": 1},
            {"type": "response", "content": "answer", "seq": 2},
        ],
        statuses=[_STATUS_T1],
        reattach_queues=[[{"type": "done", "seq": 3}]],
    )
    handler = _Handler()
    assert _run(api, handler) == "recovered"
    assert handler.chunks == ["answer"]
    assert handler.done == [0]


def test_terminal_seen_then_drop_completes_without_recovery():
    api = _RecoveryAPI(
        [
            {"type": "turn_started", "turn_id": "t1", "seq": 1},
            {"type": "response", "content": "answer", "seq": 2},
            {"type": "done", "seq": 3},
            {"_raise": httpx.ReadError("dropped during close")},
        ],
    )
    handler = _Handler()
    assert _run(api, handler) == "completed"
    assert api.status_calls == 0
    assert handler.stream_ends == [0]


def test_handler_exception_mid_turn_recovers_past_the_poison_event():
    """A bot-side render bug after turn_started must not re-raise (the
    caller would re-POST); the cursor already advanced past the poison
    event, so recovery resumes after it."""
    api = _RecoveryAPI(
        [
            {"type": "turn_started", "turn_id": "t1", "seq": 1},
            {"type": "response", "content": "A", "seq": 2},
            {"type": "response", "content": "POISON", "seq": 3},
            {"type": "response", "content": "never reached", "seq": 4},
        ],
        statuses=[_STATUS_T1],
        reattach_queues=[
            [
                {"type": "response", "content": "B", "seq": 4},
                {"type": "done", "seq": 5},
            ]
        ],
    )
    handler = _PoisonHandler()
    assert _run(api, handler) == "recovered"
    assert handler.chunks == ["A", "POISON", "B"]
    assert api.reattach_calls == [("t1", 3)]
    assert api.chat_calls == 1  # never re-POSTed


@pytest.mark.parametrize("has_start", [False, True])
def test_primary_replay_gap_reports_loss_without_reposting(has_start):
    primary = ([{"type": "turn_started", "turn_id": "t1"}] if has_start else []) + [
        {"type": "turn_replay_gap", "turn_id": "t1", "thread_id": "th"},
    ]
    api = _RecoveryAPI(primary)
    handler = _Handler()
    assert _run(api, handler) == "lost"
    assert handler.errors and "history" in handler.errors[0]
    assert handler.done == []
    assert handler.stream_ends == [0]
    assert api.chat_calls == 1
