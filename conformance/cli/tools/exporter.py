"""Replay conformance stream fixtures through the Python CLI and project its state.

The fixture's payload lines are served, byte for byte, as the SSE body of a
``POST /chat`` response by an in-memory HTTP transport. From there everything
is the live client path: ``NymeriaAPIClient.chat_stream`` reads the lines and
applies the SSE grammar, ``APIAgentClient.stream_chat`` applies the turn
protocol (``turn_started`` handling, terminal tracking, the dispatched local
``done``, re-attach recovery for a stream that ends without a terminal event)
and normalizes each payload, and the reducer folds the result into state, as
the REPL does after ``start_turn`` echoes the user's message.

Usage, from the repository root::

    python3 conformance/cli/tools/exporter.py            # check every fixture
    python3 conformance/cli/tools/exporter.py --write    # regenerate expected.json
    python3 conformance/cli/tools/exporter.py --write tool-call stop-mid-turn
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
CORPUS_DIR = TOOLS_DIR.parent
STREAMS_DIR = CORPUS_DIR / "streams"
REPO_ROOT = CORPUS_DIR.parent.parent

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
try:
    import nymeria  # noqa: F401
except ImportError:  # run as a script from the repository root
    sys.path.insert(0, str(REPO_ROOT / "Nymeria"))

import httpx  # noqa: E402
from projection import PROJECTION_VERSION, digest, project  # noqa: E402

FIXTURE_BASE_URL = "http://conformance.invalid"
META_FILE = "meta.json"
STREAM_FILE = "stream.jsonl"
EXPECTED_FILE = "expected.json"
_DATA_KEY = '"data":'

# Wire types that end a turn's stream. A fixture whose last payload is not one
# of these must say so with ``"truncated": true`` in its metadata.
TERMINAL_TYPES = frozenset({"done", "error", "turn_replay_gap"})


@dataclass(frozen=True)
class StreamLine:
    """One fixture line: the payload bytes as sent, and the gap before it."""

    raw: str
    delay_ms: int | None = None

    @property
    def payload(self) -> Any:
        return json.loads(self.raw)


@dataclass(frozen=True)
class Fixture:
    path: Path
    meta: dict[str, Any]
    lines: tuple[StreamLine, ...]

    @property
    def id(self) -> str:
        return str(self.meta["id"])


@dataclass
class Export:
    final: dict[str, Any]
    start_digest: str
    line_digests: list[str] = field(default_factory=list)

    def expected(self) -> dict[str, Any]:
        return {
            "projection": PROJECTION_VERSION,
            "start_digest": self.start_digest,
            "line_digests": self.line_digests,
            "final_digest": digest(self.final),
            "final": self.final,
        }


def parse_stream_line(text: str) -> StreamLine:
    """Split ``{"delay_ms":N,"data":<payload>}`` keeping the payload bytes."""

    wrapper = json.loads(text)
    if (
        not isinstance(wrapper, dict)
        or set(wrapper) - {"delay_ms", "data"}
        or "data" not in wrapper
    ):
        raise ValueError(f"not a stream line: {text[:80]!r}")
    start = text.index(_DATA_KEY) + len(_DATA_KEY)
    if not text.endswith("}"):
        raise ValueError(f"stream line must end with its payload: {text[-40:]!r}")
    raw = text[start:-1]
    if json.loads(raw) != wrapper["data"]:
        raise ValueError(f"data must be the line's last key: {text[:80]!r}")
    delay = wrapper.get("delay_ms")
    if delay is not None and (isinstance(delay, bool) or not isinstance(delay, int) or delay < 0):
        raise ValueError(f"delay_ms must be a non-negative integer: {delay!r}")
    return StreamLine(raw=raw, delay_ms=delay)


def format_stream_line(line: StreamLine) -> str:
    if line.delay_ms is None:
        return f"{{{_DATA_KEY}{line.raw}}}"
    return f'{{"delay_ms":{line.delay_ms},{_DATA_KEY}{line.raw}}}'


def load_fixture(path: Path) -> Fixture:
    meta = json.loads((path / META_FILE).read_text(encoding="utf-8"))
    text = (path / STREAM_FILE).read_text(encoding="utf-8")
    lines = tuple(parse_stream_line(line) for line in text.split("\n") if line)
    return Fixture(path=path, meta=meta, lines=lines)


def fixture_dirs(names: list[str] | None = None) -> list[Path]:
    if names:
        return [STREAMS_DIR / name for name in names]
    return sorted(path for path in STREAMS_DIR.iterdir() if (path / META_FILE).is_file())


def write_json(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def write_stream(path: Path, lines: list[StreamLine]) -> None:
    path.write_text("".join(format_stream_line(line) + "\n" for line in lines), encoding="utf-8")


def export(fixture: Fixture) -> Export:
    """Drive the fixture through the live client path and project the state."""

    return asyncio.run(export_async(fixture))


async def export_async(fixture: Fixture) -> Export:
    """``export`` for a caller already inside an event loop."""

    from nymeria.triggers.api_client import NymeriaAPIClient
    from nymeria.triggers.cli.state import create_initial_state, reduce_stream_event, start_turn
    from nymeria.triggers.cli.transport.api import APIAgentClient

    if not callable(getattr(NymeriaAPIClient, "_client_for_loop", None)):
        raise RuntimeError(
            "NymeriaAPIClient._client_for_loop is gone: the exporter's transport seam needs updating"
        )

    body = fixture.meta["request"]["body"]
    message = str(body["message"])
    thread_id = str(body["thread_id"])
    user_id = str(body.get("user_id") or "default")
    cursor = _Cursor()
    http = httpx.AsyncClient(transport=httpx.MockTransport(_FixtureServer(fixture, cursor).handle))

    class FixtureAPIClient(NymeriaAPIClient):
        # The one seam: the client builds its own pooled httpx client per
        # event loop; this hands it one whose transport serves the fixture.
        def _client_for_loop(self) -> httpx.AsyncClient:
            return http

    api = FixtureAPIClient(base_url=FIXTURE_BASE_URL, api_key="conformance")
    client = APIAgentClient(api, base_url=FIXTURE_BASE_URL, default_user_id=user_id)

    clock = _line_clock(fixture.lines)
    state = create_initial_state(thread_id=thread_id, user_id=user_id, now=0.0)
    state = start_turn(
        state,
        message,
        now=0.0,
        user_message_id="user-0",
        assistant_message_id="assistant-0",
    )
    result = Export(final={}, start_digest=digest(project(state)))
    settled = 0
    try:
        async for event in client.stream_chat(message, thread_id, user_id):
            # The event came from the line the server stream is parked on:
            # every line before it has been fully reduced.
            while settled < min(cursor.index, len(fixture.lines)):
                result.line_digests.append(digest(project(state)))
                settled += 1
            state = reduce_stream_event(state, event, now=clock[min(cursor.index, len(clock) - 1)])
    finally:
        await http.aclose()
    while settled < len(fixture.lines):
        result.line_digests.append(digest(project(state)))
        settled += 1
    result.final = project(state)
    return result


class _Cursor:
    """Index of the fixture line the served SSE body last handed out."""

    def __init__(self) -> None:
        self.index = 0


class _FixtureServer:
    def __init__(self, fixture: Fixture, cursor: _Cursor) -> None:
        self.fixture = fixture
        self.cursor = cursor

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/chat":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream; charset=utf-8"},
                content=self._frames(),
            )
        if request.method == "GET" and path.endswith("/status"):
            # Re-attach recovery after a truncated stream asks whether the
            # turn is still live: a fixture is a closed recording, so no.
            return httpx.Response(200, json={"revision": 0, "processing": False, "turn": None})
        return httpx.Response(404, json={"detail": f"no fixture route for {request.method} {path}"})

    async def _frames(self):
        for index, line in enumerate(self.fixture.lines):
            self.cursor.index = index
            yield f"data: {line.raw}\n\n".encode()
        self.cursor.index = len(self.fixture.lines)


def _line_clock(lines: tuple[StreamLine, ...]) -> list[float]:
    """Seconds since the request for each line, from the recorded delays."""

    elapsed = 0
    clock = []
    for line in lines:
        elapsed += line.delay_ms or 0
        clock.append(elapsed / 1000)
    return clock or [0.0]


def check(fixture: Fixture) -> list[str]:
    """Return human-readable differences between export and expected.json."""

    expected = json.loads((fixture.path / EXPECTED_FILE).read_text(encoding="utf-8"))
    actual = export(fixture).expected()
    problems = []
    if actual["final"] != expected.get("final"):
        problems.append("final projection differs")
    for key in ("projection", "start_digest", "final_digest"):
        if actual[key] != expected.get(key):
            problems.append(f"{key}: expected {expected.get(key)!r}, got {actual[key]!r}")
    want, got = expected.get("line_digests", []), actual["line_digests"]
    if want != got:
        first = next(
            (i for i, (a, b) in enumerate(zip(want, got)) if a != b),
            min(len(want), len(got)),
        )
        problems.append(f"line digests first differ at line {first + 1}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("fixtures", nargs="*", help="fixture ids (default: all)")
    parser.add_argument("--write", action="store_true", help="regenerate expected.json")
    args = parser.parse_args(argv)
    failed = 0
    for path in fixture_dirs(args.fixtures):
        fixture = load_fixture(path)
        if args.write:
            write_json(path / EXPECTED_FILE, export(fixture).expected())
            print(f"wrote {fixture.id}")
            continue
        problems = check(fixture)
        failed += bool(problems)
        print(
            f"{'FAIL' if problems else 'ok  '} {fixture.id}"
            + "".join(f"\n     {p}" for p in problems)
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
