"""CLI transport turn recovery (re-attachable turns, slice 4).

Pins APIAgentClient.stream_chat's re-attach behavior: a dropped POST /chat
connection resumes from the last seen seq via GET /threads/{id}/turn/stream
(suffix-only replay, no duplicated output), survives repeated drops, and
degrades to an honest ``turn_lost`` error event when the turn is gone.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from cli_fixtures import run
from nymeria.triggers.api_client import NymeriaAPIClient
from nymeria.triggers.cli.events import (
    PROMPT_QUEUE_PROMOTED,
    DoneEvent,
    ErrorEvent,
    PromptQueueEvent,
    QueuedEvent,
    ResponseEvent,
)
from nymeria.triggers.cli.transport import api as transport_api
from nymeria.triggers.cli.transport.api import APIAgentClient
from nymeria.triggers.cli.transport.base import QUEUE_OBSERVER_LOST


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://api/threads/t/turn/stream")
    return httpx.HTTPStatusError(
        f"HTTP {status}",
        request=request,
        response=httpx.Response(status, request=request),
    )


class RecoveryFakeAPI:
    """Scripted NymeriaAPIClient stand-in for the recovery paths."""

    def __init__(self) -> None:
        self.base_url = "http://api"
        self.api_key = "secret"
        # Items are event dicts, or an Exception to raise at that point.
        self.chat_script: list[Any] = []
        # One dict per get_thread_status call; the last repeats.
        self.status_script: list[dict[str, Any]] = []
        # One script per reattach call, same item convention as chat_script.
        self.reattach_scripts: list[list[Any]] = []
        self.reattach_calls: list[dict[str, Any]] = []
        self.status_calls = 0

    async def chat_stream(self, **_kwargs: Any):
        for item in self.chat_script:
            if isinstance(item, Exception):
                raise item
            yield item

    async def get_thread_status(
        self, thread_id: str, user_id: str | None = None
    ) -> dict[str, Any]:
        self.status_calls += 1
        if len(self.status_script) > 1:
            return self.status_script.pop(0)
        return self.status_script[0]

    async def reattach_turn_stream(
        self,
        thread_id: str,
        user_id: str | None = None,
        *,
        turn_id: str | None = None,
        from_seq: int = 0,
    ):
        self.reattach_calls.append({"turn_id": turn_id, "from_seq": from_seq})
        script = self.reattach_scripts.pop(0)
        for item in script:
            if isinstance(item, Exception):
                raise item
            yield item


@pytest.fixture(autouse=True)
def _fast_backoff(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(transport_api, "RECOVERY_BASE_DELAY_SECONDS", 0.001)
    monkeypatch.setattr(transport_api, "RECOVERY_MAX_DELAY_SECONDS", 0.002)


def _collect(client: APIAgentClient) -> list[Any]:
    async def _run() -> list[Any]:
        return [
            event
            async for event in client.stream_chat("hi", "t-1", user_id="default")
        ]

    return run(_run())


def _live_status(turn_id: str = "turn-1") -> dict[str, Any]:
    return {
        "thread_id": "t-1",
        "processing": True,
        "turn": {"turn_id": turn_id, "state": "live", "last_seq": 2, "truncated": False},
    }


def test_drop_reattaches_from_last_seq_and_finishes() -> None:
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        {"type": "response", "content": "Hello ", "seq": 2, "thread_id": "t-1"},
        httpx.ReadError("connection dropped"),
    ]
    fake.status_script = [_live_status()]
    fake.reattach_scripts = [
        [
            {"type": "turn_attach", "turn_id": "turn-1", "state": "live", "last_seq": 3},
            {"type": "response", "content": "world", "seq": 3, "thread_id": "t-1"},
            {"type": "done", "seq": 4, "thread_id": "t-1"},
        ]
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert [type(e) for e in events] == [ResponseEvent, ResponseEvent, DoneEvent]
    assert [e.content for e in events[:2]] == ["Hello ", "world"]
    assert fake.reattach_calls == [{"turn_id": "turn-1", "from_seq": 2}]


def test_second_drop_resumes_with_advanced_cursor() -> None:
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        {"type": "response", "content": "a", "seq": 2, "thread_id": "t-1"},
        httpx.ReadError("drop one"),
    ]
    fake.status_script = [_live_status()]
    fake.reattach_scripts = [
        [
            {"type": "turn_attach", "turn_id": "turn-1", "state": "live", "last_seq": 3},
            {"type": "response", "content": "b", "seq": 3, "thread_id": "t-1"},
            httpx.ReadError("drop two"),
        ],
        [
            {"type": "turn_attach", "turn_id": "turn-1", "state": "live", "last_seq": 4},
            {"type": "response", "content": "c", "seq": 4, "thread_id": "t-1"},
            {"type": "done", "seq": 5, "thread_id": "t-1"},
        ],
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    contents = [e.content for e in events if isinstance(e, ResponseEvent)]
    assert contents == ["a", "b", "c"]
    assert isinstance(events[-1], DoneEvent)
    assert [c["from_seq"] for c in fake.reattach_calls] == [2, 3]


def test_turn_gone_yields_honest_turn_lost_error() -> None:
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        {"type": "response", "content": "partial", "seq": 2, "thread_id": "t-1"},
        httpx.ConnectError("backend restarted"),
    ]
    # After the restart the thread is idle with no attachable turn.
    fake.status_script = [{"thread_id": "t-1", "processing": False, "turn": None}]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert isinstance(events[-1], ErrorEvent)
    assert events[-1].code == "turn_lost"
    assert fake.reattach_calls == []


def test_mid_stream_replay_gap_yields_turn_lost() -> None:
    """A turn_replay_gap frame mid-replay ends recovery honestly, unrendered."""
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        {"type": "response", "content": "partial", "seq": 2, "thread_id": "t-1"},
        httpx.ReadError("dropped"),
    ]
    fake.status_script = [_live_status()]
    fake.reattach_scripts = [
        [
            {"type": "turn_attach", "turn_id": "turn-1", "state": "live", "last_seq": 9},
            {"type": "turn_replay_gap", "thread_id": "t-1", "turn_id": "turn-1"},
        ]
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert [type(e) for e in events] == [ResponseEvent, ErrorEvent]
    assert events[-1].code == "turn_lost"


def test_reattach_404_yields_turn_lost_error() -> None:
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        httpx.ReadError("dropped"),
    ]
    fake.status_script = [_live_status()]
    fake.reattach_scripts = [[_http_error(404)]]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert isinstance(events[-1], ErrorEvent)
    assert events[-1].code == "turn_lost"


def test_turn_started_marker_is_not_rendered() -> None:
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        {"type": "response", "content": "hi", "seq": 2, "thread_id": "t-1"},
        {"type": "done", "seq": 3, "thread_id": "t-1"},
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert [type(e) for e in events] == [ResponseEvent, DoneEvent]


def test_clean_end_without_terminal_drains_buffered_done() -> None:
    """A stream that ends cleanly with no done/error re-attaches for the tail.

    The server's turn-end disconnect probe can misfire and withhold the wire
    ``done`` while still buffering it; without this recovery the reducer never
    finalizes and the status-bar spinner sticks on "Streaming...".
    """
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        {"type": "response", "content": "Hello", "seq": 2, "thread_id": "t-1"},
    ]
    fake.status_script = [_live_status()]
    fake.reattach_scripts = [
        [
            {"type": "turn_attach", "turn_id": "turn-1", "state": "live", "last_seq": 3},
            {"type": "done", "seq": 3, "thread_id": "t-1"},
        ]
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert [type(e) for e in events] == [ResponseEvent, DoneEvent]
    assert fake.reattach_calls == [{"turn_id": "turn-1", "from_seq": 2}]


def test_clean_end_after_prompt_queued_does_not_recover() -> None:
    """A genuinely queued prompt's stream ends after its queued ack.

    The holder turn delivers the output on its own stream, so recovering here
    would wrongly re-attach to the holder turn and duplicate its output into
    the queueing composer. Real loser streams never carry a turn_started (the
    holder's is route-synthesized on the holder stream only); prompt_queued is
    the marker that proves the queued outcome.
    """
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "prompt_queued", "thread_id": "t-1", "content": "later"},
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert len(events) == 1
    assert fake.status_calls == 0
    assert fake.reattach_calls == []


def test_legacy_queued_then_holder_turn_still_recovers() -> None:
    """A bare ``queued`` also fires on paths that still become the holder.

    Lock handoff / queue-closing races emit ``queued`` and THEN run a full
    holder turn (turn_started + output) on the same stream, so the legacy
    marker must not suppress recovery when the holder's terminal is withheld;
    treating it as a queue proof re-created the stuck spinner for exactly the
    follow-up-during-lock-release case (review finding, 2026-07-24).
    """
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "queued", "thread_id": "t-1", "content": "Waiting for turn..."},
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        {"type": "response", "content": "Hello", "seq": 2, "thread_id": "t-1"},
    ]
    fake.status_script = [_live_status()]
    fake.reattach_scripts = [
        [
            {"type": "turn_attach", "turn_id": "turn-1", "state": "live", "last_seq": 3},
            {"type": "done", "seq": 3, "thread_id": "t-1"},
        ]
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert [type(e) for e in events] == [QueuedEvent, ResponseEvent, DoneEvent]
    assert fake.reattach_calls == [{"turn_id": "turn-1", "from_seq": 2}]


def test_dispatched_clean_end_finalizes_locally_without_recovery() -> None:
    """A dispatched turn (/quick, mention) buffers under the TARGET thread.

    Re-attach recovery here would poll the origin thread, find nothing, and
    emit a spurious turn_lost after output already rendered. A withheld
    terminal instead finalizes locally with a dispatched done (which the
    reducer ignores for context/usage accounting).
    """
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        {
            "type": "dispatched",
            "thread_id": "t-1",
            "dispatched_to": {"thread_id": "t-target", "title": "Quick"},
        },
        {"type": "response", "content": "Hello", "seq": 2, "thread_id": "t-1"},
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert isinstance(events[-1], DoneEvent)
    assert events[-1].dispatched_to == {"thread_id": "t-target", "title": "Quick"}
    assert fake.status_calls == 0
    assert fake.reattach_calls == []


def test_clean_end_without_turn_identity_does_not_recover() -> None:
    """Ack-shaped streams with no turn_started (route intercepts) end quietly."""
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "response", "content": "ack", "thread_id": "t-1"},
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert [type(e) for e in events] == [ResponseEvent]
    assert fake.status_calls == 0
    assert fake.reattach_calls == []


def test_connection_drop_after_terminal_does_not_recover() -> None:
    """A drop during the server's stream close has nothing left to recover."""
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        {"type": "response", "content": "hi", "seq": 2, "thread_id": "t-1"},
        {"type": "done", "seq": 3, "thread_id": "t-1"},
        httpx.ReadError("dropped during close"),
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert [type(e) for e in events] == [ResponseEvent, DoneEvent]
    assert fake.status_calls == 0
    assert fake.reattach_calls == []


def test_http_status_errors_keep_plain_error_path() -> None:
    fake = RecoveryFakeAPI()
    fake.chat_script = [_http_error(500)]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _collect(client)

    assert len(events) == 1
    assert isinstance(events[0], ErrorEvent)
    assert events[0].code == "api_transport_error"
    assert fake.status_calls == 0


@pytest.mark.parametrize("has_start", [False, True])
def test_primary_replay_gap_is_an_honest_terminal_error(has_start):
    fake = RecoveryFakeAPI()
    fake.chat_script = (
        [{"type": "turn_started", "turn_id": "turn-1", "seq": 1}] if has_start else []
    ) + [{"type": "turn_replay_gap", "turn_id": "turn-1", "thread_id": "t-1"}]
    events = _collect(APIAgentClient(fake))
    assert len(events) == 1 and isinstance(events[0], ErrorEvent)
    assert events[0].code == "turn_replay_gap"
    assert "history" in events[0].content
    assert not any(isinstance(event, DoneEvent) for event in events)


# ---------------------------------------------------------------------------
# Queue observer: a message sent while a turn is already running on the thread
# ---------------------------------------------------------------------------


def _observe(client: APIAgentClient) -> list[Any]:
    async def _run() -> list[Any]:
        return [
            event
            async for event in client.stream_queued_prompt(
                "steer", "t-1", user_id="default"
            )
        ]

    return run(_run())


_RECEIPT = [
    {"type": "queued", "thread_id": "t-1", "content": "Waiting for current turn to halt..."},
    {"type": "prompt_queued", "thread_id": "t-1", "prompt_id": "p1", "position": 1},
]
_INJECTED = {
    "type": "prompt_injected",
    "thread_id": "t-1",
    "prompt_ids": ["p1"],
    "prompts": [{"prompt_id": "p1", "source": "user", "text": "steer"}],
}


def test_queue_observer_yields_only_what_happened_to_the_queued_prompt() -> None:
    """The running turn's own stream renders its output; this one must not.

    A queued request's stream mirrors the holder turn from the injection on.
    Yielding that would print the continuation twice.
    """
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        *_RECEIPT,
        _INJECTED,
        {"type": "response", "content": "mirrored", "thread_id": "t-1"},
        {"type": "tool_call", "id": "c1", "name": "bash", "thread_id": "t-1"},
        {"type": "prompt_absorbed", "thread_id": "t-1"},
        {"type": "done", "thread_id": "t-1"},
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _observe(client)

    assert [(type(e), e.kind) for e in events] == [
        (PromptQueueEvent, "prompt_queued"),
        (PromptQueueEvent, "prompt_injected"),
    ]
    assert events[0].prompt_id == "p1"
    assert events[1].prompt_ids == ("p1",)
    assert fake.status_calls == 0


def test_queue_observer_says_nothing_about_a_prompt_once_a_turn_has_it() -> None:
    """The backend mirrors a turn's errors into the stream of what it absorbed.

    A stop or a failure after the injection is about the turn. Passed on as
    the prompt's own error it reads as "nothing of it ran", and the sender
    would hand the user a message the thread already holds.
    """
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        *_RECEIPT,
        _INJECTED,
        {"type": "response", "content": "mirrored", "thread_id": "t-1"},
        {
            "type": "error",
            "thread_id": "t-1",
            "code": "cancelled",
            "content": "Operation was cancelled.",
        },
        {"type": "done", "thread_id": "t-1"},
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _observe(client)

    assert [(type(e), e.kind) for e in events] == [
        (PromptQueueEvent, "prompt_queued"),
        (PromptQueueEvent, "prompt_injected"),
    ]


def test_queue_observer_reports_an_absorption_whose_injection_event_was_dropped() -> None:
    """The backend drops fan-out events for a reader that falls behind."""
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        *_RECEIPT,
        {"type": "fanout_dropped", "thread_id": "t-1", "dropped_count": 3},
        {"type": "response", "content": "mirrored", "thread_id": "t-1"},
        {"type": "prompt_absorbed", "thread_id": "t-1"},
        {"type": "done", "thread_id": "t-1"},
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _observe(client)

    assert [(type(e), e.kind) for e in events] == [
        (PromptQueueEvent, "prompt_queued"),
        (PromptQueueEvent, "prompt_absorbed"),
    ]


def test_queue_observer_marks_where_the_request_becomes_its_own_turn() -> None:
    """Past the holder's last drain the request waits for the lock and runs.

    From the marker on the stream is a normal turn and passes through whole.
    """
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "queued", "thread_id": "t-1", "content": "Waiting for current turn to finish..."},
        {"type": "turn_started", "turn_id": "turn-9", "seq": 1, "thread_id": "t-1"},
        {"type": "response", "content": "own turn", "seq": 2, "thread_id": "t-1"},
        {"type": "done", "seq": 3, "thread_id": "t-1"},
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _observe(client)

    assert [type(e) for e in events] == [PromptQueueEvent, ResponseEvent, DoneEvent]
    assert events[0].kind == PROMPT_QUEUE_PROMOTED
    assert events[1].content == "own turn"


def _marked(client: APIAgentClient) -> list[Any]:
    async def _run() -> list[Any]:
        return [
            event
            async for event in client.stream_chat(
                "hi", "t-1", user_id="default", mark_thread_taken=True
            )
        ]

    return run(_run())


def test_a_chat_stream_asked_to_says_where_its_request_took_the_thread() -> None:
    """The proof a caller needs before it sends more messages into that turn."""
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "queued", "thread_id": "t-1", "content": "Waiting for current turn to finish..."},
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        {"type": "response", "content": "hi", "seq": 2, "thread_id": "t-1"},
        {"type": "done", "seq": 3, "thread_id": "t-1"},
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _marked(client)

    assert [type(e) for e in events] == [
        QueuedEvent,
        PromptQueueEvent,
        ResponseEvent,
        DoneEvent,
    ]
    assert events[1].kind == PROMPT_QUEUE_PROMOTED


@pytest.mark.parametrize(
    "script",
    [
        [
            {"type": "compacting", "thread_id": "t-1", "message": "Compacting..."},
            {"type": "compacted", "thread_id": "t-1", "messages_removed": 4},
            {"type": "done", "thread_id": "t-1"},
        ],
        [
            {"type": "queued", "thread_id": "t-1", "content": "Waiting for current turn to halt..."},
            {"type": "prompt_queued", "prompt_id": "p1", "thread_id": "t-1"},
            {"type": "prompt_injected", "prompt_ids": ["p1"], "prompts": [], "thread_id": "t-1"},
            {"type": "response", "content": "the other turn", "thread_id": "t-1"},
            {"type": "done", "thread_id": "t-1"},
        ],
    ],
    ids=["answered without a turn", "queued behind another turn"],
)
def test_a_request_that_never_took_the_thread_carries_no_such_mark(
    script: list[dict[str, Any]],
) -> None:
    fake = RecoveryFakeAPI()
    fake.chat_script = list(script)
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _marked(client)

    assert events
    assert not [
        event
        for event in events
        if isinstance(event, PromptQueueEvent) and event.kind == PROMPT_QUEUE_PROMOTED
    ]


def test_queue_observer_reports_a_refusal() -> None:
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        *_RECEIPT,
        {
            "type": "error",
            "thread_id": "t-1",
            "code": "cross_user_queue_unsupported",
            "content": "This thread is busy with another user's turn.",
        },
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _observe(client)

    assert [type(e) for e in events] == [PromptQueueEvent, ErrorEvent]
    assert events[1].code == "cross_user_queue_unsupported"


def test_queue_observer_drop_never_replays_the_running_turn() -> None:
    """A dropped observer has no turn of its own to re-attach to.

    Re-attach recovery matches ANY live turn when it has no turn id, so it
    would replay the holder turn from seq 0 into this stream.
    """
    fake = RecoveryFakeAPI()
    fake.chat_script = [*_RECEIPT, httpx.ReadError("connection dropped")]
    fake.status_script = [_live_status()]
    fake.reattach_scripts = [
        [{"type": "response", "content": "holder output", "seq": 1, "thread_id": "t-1"}]
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _observe(client)

    assert [type(e) for e in events] == [PromptQueueEvent, ErrorEvent]
    assert events[1].code == QUEUE_OBSERVER_LOST
    assert fake.status_calls == 0
    assert fake.reattach_calls == []


def test_queue_observer_recovers_a_turn_of_its_own_like_any_other() -> None:
    fake = RecoveryFakeAPI()
    fake.chat_script = [
        {"type": "turn_started", "turn_id": "turn-1", "seq": 1, "thread_id": "t-1"},
        {"type": "response", "content": "Hello ", "seq": 2, "thread_id": "t-1"},
        httpx.ReadError("connection dropped"),
    ]
    fake.status_script = [_live_status()]
    fake.reattach_scripts = [
        [
            {"type": "turn_attach", "turn_id": "turn-1", "state": "live", "last_seq": 3},
            {"type": "response", "content": "world", "seq": 3, "thread_id": "t-1"},
            {"type": "done", "seq": 4, "thread_id": "t-1"},
        ]
    ]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _observe(client)

    assert [type(e) for e in events] == [
        PromptQueueEvent,
        ResponseEvent,
        ResponseEvent,
        DoneEvent,
    ]
    assert fake.reattach_calls == [{"turn_id": "turn-1", "from_seq": 2}]


def test_queue_observer_http_refusal_is_reported_as_itself() -> None:
    fake = RecoveryFakeAPI()
    fake.chat_script = [_http_error(429)]
    client = APIAgentClient(fake)  # type: ignore[arg-type]

    events = _observe(client)

    assert len(events) == 1
    assert isinstance(events[0], ErrorEvent)
    assert events[0].code == "api_transport_error"


# ---------------------------------------------------------------------------
# Taking a queued prompt back out of the backend's queue
# ---------------------------------------------------------------------------


class WithdrawFakeAPI(RecoveryFakeAPI):
    """Answers the withdrawal route with a scripted HTTP status and body."""

    def __init__(self, status: int = 200, body: Any = None) -> None:
        super().__init__()
        self.status = status
        self.body = {"withdrawn": True} if body is None else body
        self.deleted: list[tuple[str, str | None]] = []

    # The real route mapping, so the test pins the path it sends.
    withdraw_queued_prompt = NymeriaAPIClient.withdraw_queued_prompt

    async def _delete(
        self, path: str, params: dict | None = None, act_as: str | None = None
    ) -> Any:
        self.deleted.append((path, act_as))
        if self.status >= 400:
            request = httpx.Request("DELETE", f"{self.base_url}{path}")
            raise httpx.HTTPStatusError(
                f"HTTP {self.status}",
                request=request,
                response=httpx.Response(self.status, json=self.body, request=request),
            )
        return self.body


def _withdraw(fake: WithdrawFakeAPI) -> bool:
    client = APIAgentClient(fake, default_user_id="alice")  # type: ignore[arg-type]
    return run(client.withdraw_queued_prompt("t-1", "p1", "alice"))


def test_withdrawing_a_queued_prompt_asks_the_backend_to_drop_that_prompt() -> None:
    fake = WithdrawFakeAPI()

    assert _withdraw(fake) is True
    assert fake.deleted == [("/threads/t-1/queue/p1", "alice")]


def test_withdrawing_a_prompt_the_backend_no_longer_queues_says_so() -> None:
    fake = WithdrawFakeAPI(
        404,
        {"detail": {"code": "prompt_not_queued", "message": "This prompt is no longer queued."}},
    )

    assert _withdraw(fake) is False


@pytest.mark.parametrize(
    ("status", "body"),
    [
        # A backend without the route, or an act-as user it does not know:
        # 404, but no word on the prompt.
        (404, {"detail": "Not Found"}),
        (403, {"detail": "Forbidden"}),
        (500, {"detail": "Internal Server Error"}),
    ],
)
def test_a_withdrawal_the_backend_did_not_answer_is_not_read_as_an_answer(
    status: int, body: dict[str, Any]
) -> None:
    """Only the route's own answer may tell the sender a turn took the prompt."""
    fake = WithdrawFakeAPI(status, body)

    with pytest.raises(httpx.HTTPStatusError) as raised:
        _withdraw(fake)

    assert raised.value.response.status_code == status
