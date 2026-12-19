"""Synthetic conformance fixtures, captured from the backend code that emits them.

Some stream shapes cannot be produced on demand against a live stack: a
provider failure mid-turn, an exception escaping the agent, a replay gap, a
sub-turn compaction. Each is captured here by driving the REAL chat route
(``create_chat_router``, the turn runner, the turn stream buffer) with the
holder-turn fake of ``test_turn_stream_buffer.py``. Nothing in a fixture is
written by hand: the fake agent replays the agent-level events of a RECORDED
fixture, and the rest comes from backend code (the route's framing, the
runner's ``turn_started``/``done``/``error`` frames, ``classify_stream_exception``
for a provider error, ``run_subturn_compact_loop`` for compaction). The only
invented inputs are the ones a fake model supplies: the provider exception's
text and the compaction summary.

Each test re-captures its fixture and requires the committed ``stream.jsonl``
to equal the capture, so a backend change to these frames fails here until
the fixture is regenerated: run this file with ``NYMERIA_CONFORMANCE_WRITE=1``,
which rewrites the fixture and its ``expected.json``, then review the diff.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "conformance" / "cli" / "tools"))

import exporter  # noqa: E402
from scrub import Scrubber  # noqa: E402

from nymeria import __version__  # noqa: E402
from nymeria.api.schemas.chat import ChatRequest  # noqa: E402
from nymeria.core import turn_stream_buffer  # noqa: E402
from nymeria.core.agent_results import classify_stream_exception  # noqa: E402
from nymeria.core.agent_turn_loops import run_subturn_compact_loop  # noqa: E402
from tests.test_agent_turn_loops import _compact_agent, _FakeStreamProcessor  # noqa: E402
from tests.test_turn_stream_buffer import (  # noqa: E402
    _AuthUser,
    _build_router,
    _chat_endpoint,
    _drain,
    _FakeAgent,
    _FakeRequest,
    _PublishRecorder,
)

WRITE = os.environ.get("NYMERIA_CONFORMANCE_WRITE") == "1"
THREAD_ID = "thread-1"
# What the route adds to every agent event; stripped to recover what the
# agent yielded, and added back by the route on replay.
ROUTE_FIELDS = ("thread_id", "seq")
RUNNER_FRAMES = ("turn_started", "done")


@pytest.fixture(autouse=True)
def _fresh_registry():
    turn_stream_buffer.reset_turn_stream_registry()
    yield
    turn_stream_buffer.reset_turn_stream_registry()


class _ReplayAgent(_FakeAgent):
    """Replays recorded agent chunks; optionally lets an exception escape."""

    def __init__(
        self, chunks: list[dict[str, Any]], *, done: dict[str, Any], crash: Exception | None = None
    ):
        super().__init__(chunks=chunks)
        self._stats: dict[str, Any] = done["context_stats"]
        self.settings.llm_model = done.get("model")
        self._crash = crash

    async def astream(self, message: str, **kwargs: Any):
        async for chunk in super().astream(message, **kwargs):
            yield chunk
        if self._crash is not None:
            raise self._crash

    def get_context_stats(self, _thread_id: str) -> dict[str, Any]:
        return self._stats


class _ProviderError(Exception):
    """Shaped like the Anthropic SDK's status errors (a status_code attribute)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _recorded(fixture_id: str) -> tuple[exporter.Fixture, list[dict[str, Any]], dict[str, Any]]:
    """A recorded fixture, its agent-level chunks, and its done frame."""

    fixture = exporter.load_fixture(exporter.STREAMS_DIR / fixture_id)
    chunks, done = [], {}
    for line in fixture.lines:
        payload = line.payload
        if payload["type"] == "done":
            done = payload
        if payload["type"] in RUNNER_FRAMES:
            continue
        chunks.append({key: value for key, value in payload.items() if key not in ROUTE_FIELDS})
    return fixture, chunks, done


def _upto(
    chunks: list[dict[str, Any]], event_type: str, occurrence: int = 1
) -> list[dict[str, Any]]:
    """The chunks up to and including the Nth chunk of ``event_type``."""

    seen = 0
    for index, chunk in enumerate(chunks):
        seen += chunk["type"] == event_type
        if seen == occurrence:
            return chunks[: index + 1]
    raise AssertionError(f"no {event_type} #{occurrence}")


def _capture(agent: _FakeAgent, message: str) -> list[str]:
    """The payload lines the real chat route streams for this agent."""

    async def run() -> list[str]:
        endpoint = _chat_endpoint(_build_router(agent, _PublishRecorder()))
        response = await endpoint(
            http_request=_FakeRequest(),
            request=ChatRequest(message=message, thread_id=THREAD_ID),
            user=_AuthUser(),
        )
        frames = await _drain(response)
        return [
            line.removeprefix("data: ")
            for frame in frames
            for line in frame.splitlines()
            if line.startswith("data: ")
        ]

    scrubber = Scrubber(thread_ids=[THREAD_ID])
    return [scrubber.scrub(line) for line in asyncio.run(run())]


def _settle(
    fixture_id: str, lines: list[str], *, description: str, code_path: str, source: exporter.Fixture
) -> None:
    """Write the fixture (write mode) or require the committed one to match."""

    path = exporter.STREAMS_DIR / fixture_id
    if WRITE:
        path.mkdir(parents=True, exist_ok=True)
        last = json.loads(lines[-1]).get("type")
        exporter.write_json(
            path / exporter.META_FILE,
            {
                "id": fixture_id,
                "description": description,
                "source": "synthetic",
                "code_path": code_path,
                "derived_from": source.id,
                "backend": {"version": __version__},
                "request": {
                    "method": "POST",
                    "path": "/chat",
                    "body": {
                        "message": source.meta["request"]["body"]["message"],
                        "thread_id": THREAD_ID,
                    },
                },
                "truncated": last not in exporter.TERMINAL_TYPES,
            },
        )
        exporter.write_stream(
            path / exporter.STREAM_FILE, [exporter.StreamLine(raw=line) for line in lines]
        )
        exporter.write_json(
            path / exporter.EXPECTED_FILE, exporter.export(exporter.load_fixture(path)).expected()
        )
    committed = [line.raw for line in exporter.load_fixture(path).lines]
    assert committed == lines, (
        f"{fixture_id}: the backend now emits a different stream; regenerate with "
        "NYMERIA_CONFORMANCE_WRITE=1 and review the diff"
    )


def _assert_replay_is_byte_faithful(
    lines: list[str], recorded: exporter.Fixture, count: int
) -> None:
    # The route re-frames the recorded agent chunks exactly as the live server
    # did (same keys, order, spacing, escapes); only seq can differ.
    def unseq(text: str) -> dict[str, Any]:
        payload = json.loads(text)
        payload.pop("seq", None)
        return payload

    live = [line.raw for line in recorded.lines if line.payload["type"] != "turn_started"][:count]
    replayed = [line for line in lines if json.loads(line)["type"] != "turn_started"][:count]
    assert [unseq(text) for text in replayed] == [unseq(text) for text in live]
    assert [text.split(', "seq": ')[0] for text in replayed] == [
        text.split(', "seq": ')[0] for text in live
    ]


def test_provider_error_mid_turn_then_done() -> None:
    # The tool ran, the second model call failed after the provider's retry
    # and fallback gave up; the agent reports it, the runner still sends done.
    recorded, chunks, done = _recorded("tool-call")
    prefix = _upto(chunks, "llm_call_started", 2)
    error = classify_stream_exception(
        _ProviderError(
            529,
            "Error code: 529 - {'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'Overloaded'}}",
        )
    )
    lines = _capture(
        _ReplayAgent([*prefix, error], done=done), recorded.meta["request"]["body"]["message"]
    )

    assert [json.loads(line)["type"] for line in lines][-2:] == ["error", "done"]
    assert json.loads(lines[-2])["code"] == "agent_runtime_error"
    _assert_replay_is_byte_faithful(lines, recorded, len(prefix))
    _settle(
        "error-mid-turn",
        lines,
        description="A provider failure after a tool step: error (agent_runtime_error, HTTP 529) then done.",
        code_path=(
            "api/routers/chat.py chat_streaming via core/turn_runner.run_turn; error frame from "
            "core/agent_results.classify_stream_exception; agent chunks replayed from tool-call"
        ),
        source=recorded,
    )


def test_exception_escaping_the_agent_ends_on_error_without_done() -> None:
    recorded, chunks, done = _recorded("plain-reply")
    prefix = _upto(chunks, "response", 1)
    crash = RuntimeError("Connection to the model provider was reset")
    lines = _capture(
        _ReplayAgent(prefix, done=done, crash=crash), recorded.meta["request"]["body"]["message"]
    )

    assert [json.loads(line)["type"] for line in lines][-1] == "error"
    assert "done" not in [json.loads(line)["type"] for line in lines]
    _assert_replay_is_byte_faithful(lines, recorded, len(prefix))
    _settle(
        "turn-crash",
        lines,
        description="An exception escapes the agent after the first reply chunk: the runner's error frame ends the stream, no done.",
        code_path="api/routers/chat.py chat_streaming via core/turn_runner.run_turn (except branch); agent chunks replayed from plain-reply",
        source=recorded,
    )


def test_replay_gap_on_the_holder_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    # The holder's buffer evicts events the POST stream had not read yet.
    monkeypatch.setattr(turn_stream_buffer, "MAX_EVENTS_PER_TURN", 2)
    recorded, chunks, done = _recorded("plain-reply")
    lines = _capture(_ReplayAgent(chunks, done=done), recorded.meta["request"]["body"]["message"])

    assert [json.loads(line)["type"] for line in lines] == ["turn_replay_gap"]
    _settle(
        "replay-gap",
        lines,
        description="The POST stream fell behind its turn buffer's bound: one turn_replay_gap frame and the stream ends.",
        code_path=(
            "api/routers/chat.py event_generator except TurnReplayGapError, with "
            "core/turn_stream_buffer.MAX_EVENTS_PER_TURN lowered to 2; agent chunks replayed from plain-reply"
        ),
        source=recorded,
    )


def test_subturn_compaction_then_auto_resume() -> None:
    # After the tool step the context crossed the compaction trigger: the
    # real sub-turn loop compacts, then re-drives the model, whose output is
    # the recorded second model call.
    recorded, chunks, done = _recorded("tool-call")
    prefix = _upto(chunks, "tool_result", 1)
    resumed = chunks[len(prefix) :]
    processor: Any = _FakeStreamProcessor(events=resumed)
    stub = _compact_agent(
        results=[
            {
                "success": True,
                "messages_removed": 6,
                "summary": "The user asked to run echo conformance; it printed conformance.",
            }
        ]
    )

    async def compaction_events() -> list[dict[str, Any]]:
        return [
            event
            async for event in run_subturn_compact_loop(
                stub,
                stream_processor=processor,
                thread_id="t1",
                user_id="u1",
                abort_event=threading.Event(),
                graph_sink=[],
            )
        ]

    loop_events = asyncio.run(compaction_events())
    lines = _capture(
        _ReplayAgent([*prefix, *loop_events], done=done),
        recorded.meta["request"]["body"]["message"],
    )

    types = [json.loads(line)["type"] for line in lines]
    assert types[types.index("tool_result") + 1 : types.index("tool_result") + 3] == [
        "compacting",
        "compacted",
    ]
    assert types[-1] == "done"
    _settle(
        "compaction-auto-resume",
        lines,
        description="A sub-turn compaction after a tool step (compacting, compacted with auto_resumed), then the resumed reply and done.",
        code_path=(
            "core/agent_turn_loops.run_subturn_compact_loop framed by api/routers/chat.py via core/turn_runner.run_turn; "
            "agent chunks and the resumed model call replayed from tool-call"
        ),
        source=recorded,
    )
