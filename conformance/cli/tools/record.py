"""Record a live ``POST /chat`` stream as a conformance fixture.

The request is sent by the Python CLI's own client (``APIAgentClient``, the
object the REPL streams through), so the method, path, headers and body are
exactly what the terminal client sends. A tee on its HTTP transport keeps the
raw SSE lines and their arrival times; nothing is re-serialized.

The token is read from an environment variable (``--token-env``, default
``NYMERIA_CONFORMANCE_TOKEN``) and is never printed, written, or accepted as
an argument. Each run creates its own fresh thread named
``<prefix>-<scenario>-<random>``; it never touches an existing thread.

Examples, from the repository root::

    NYMERIA_CONFORMANCE_TOKEN=... python3 conformance/cli/tools/record.py \\
        --scenario plain-reply --description "A one-sentence reply." \\
        --prompt "Reply with one short sentence saying hello. Do not use tools."

    # Stop the turn once the 20th response chunk has arrived.
    ... --scenario stop-mid-turn --stop-on response:20 --prompt "Count to 300."

    # Also keep the thread's history as the server returns it once the turn
    # is over, so a client's resume path can be checked against the same turn.
    ... --scenario resume-plain-reply --with-history --prompt "Say hello."

    # Send a second message into the running turn once its tool call starts;
    # the second request's own stream is written as a companion fixture.
    ... --scenario queued-absorbed --queue-on tool_call --queue-fixture \\
        queued-absorbed-queuer --queue-prompt "Also say the word second."
"""

from __future__ import annotations

import argparse
import asyncio
import codecs
import json
import os
import secrets
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import exporter  # noqa: E402  (also puts the backend package on sys.path)
import httpx  # noqa: E402
from scrub import Scrubber  # noqa: E402

DEFAULT_TOKEN_ENV = "NYMERIA_CONFORMANCE_TOKEN"
DEFAULT_THREAD_PREFIX = "bugtest-conformance"


@dataclass
class Capture:
    """Raw ``data:`` payload lines of one POST /chat response, with arrival times."""

    body: bytes
    sent_at: float
    lines: list[tuple[float, str]] = field(default_factory=list)
    keepalives: int = 0
    ignored: int = 0
    _pending: str = ""
    _decoder: Any = field(default_factory=lambda: codecs.getincrementaldecoder("utf-8")())

    def feed(self, chunk: bytes, at: float) -> None:
        from nymeria.triggers.sse_consumer import parse_sse_data_line

        self._pending += self._decoder.decode(chunk)
        *complete, self._pending = self._pending.split("\n")
        for line in complete:
            line = line.removesuffix("\r")
            if parse_sse_data_line(line) is not None:
                # Exactly what the client parsed: the text after "data: ".
                self.lines.append((at, line[len("data: ") :]))
            elif line.startswith(":"):
                self.keepalives += 1
            elif line:
                self.ignored += 1

    def types(self) -> Counter[str]:
        return Counter(str(json.loads(text).get("type", "")) for _, text in self.lines)


class _TeeStream(httpx.AsyncByteStream):
    def __init__(self, inner: httpx.AsyncByteStream, capture: Capture) -> None:
        self._inner = inner
        self._capture = capture

    async def __aiter__(self):
        async for chunk in self._inner:
            self._capture.feed(chunk, time.monotonic())
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


class _TeeTransport(httpx.AsyncBaseTransport):
    """Passes every request through; keeps the body of each POST /chat."""

    def __init__(self) -> None:
        self._inner = httpx.AsyncHTTPTransport()
        self.captures: dict[str, Capture] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        sent_at = time.monotonic()
        response = await self._inner.handle_async_request(request)
        if request.method != "POST" or request.url.path != "/chat":
            return response
        body = request.content
        capture = Capture(body=body, sent_at=sent_at)
        self.captures[json.loads(body)["message"]] = capture
        return httpx.Response(
            status_code=response.status_code,
            headers=response.headers,
            stream=_TeeStream(response.stream, capture),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


@dataclass(frozen=True)
class Trigger:
    event_type: str
    count: int

    @classmethod
    def parse(cls, text: str | None) -> Trigger | None:
        if not text:
            return None
        event_type, _, count = text.partition(":")
        return cls(event_type, int(count or 1))

    def fired(self, capture: Capture) -> bool:
        return capture.types()[self.event_type] >= self.count


async def record(args: argparse.Namespace) -> int:
    token = os.environ.get(args.token_env, "").strip()
    if not token:
        print(f"error: the environment variable {args.token_env} is not set", file=sys.stderr)
        return 2
    out_dirs = [exporter.STREAMS_DIR / args.scenario]
    if args.queue_prompt:
        out_dirs.append(exporter.STREAMS_DIR / args.queue_fixture)
    clash = [str(path) for path in out_dirs if path.exists()]
    if clash and not args.force:
        print(f"error: fixture exists (use --force): {', '.join(clash)}", file=sys.stderr)
        return 2

    from nymeria.triggers.api_client import NymeriaAPIClient
    from nymeria.triggers.cli.transport.api import APIAgentClient

    tee = _TeeTransport()
    http = httpx.AsyncClient(transport=tee)

    class RecordingAPIClient(NymeriaAPIClient):
        def _client_for_loop(self) -> httpx.AsyncClient:
            return http

    api_url = args.api_url.rstrip("/")
    client = APIAgentClient(
        RecordingAPIClient(base_url=api_url, api_key=token),
        base_url=api_url,
        default_user_id=args.user_id,
    )
    thread_id = f"{args.thread_prefix}-{args.scenario}-{secrets.token_hex(3)}"
    thread_ids = [thread_id]
    prompt = args.prompt
    if args.dispatch_target:
        # A second fresh thread the prompt addresses with ``@{target}``.
        thread_ids.append(f"{args.thread_prefix}-{args.scenario}-target-{secrets.token_hex(3)}")
        prompt = prompt.replace("{target}", thread_ids[1])
    actions: list[dict[str, Any]] = []
    background: list[asyncio.Task[Any]] = []
    fired: set[str] = set()
    stop_on = Trigger.parse(args.stop_on)
    queue_on = Trigger.parse(args.queue_on)

    async def drain(stream: Any) -> list[str]:
        return [event.type async for event in stream]

    try:
        health = (await http.get(f"{api_url}/health")).json()
        for created in thread_ids:
            await client.create_thread(args.user_id, thread_id=created, title=created)
            print(f"thread {created}")

        async def holder() -> list[str]:
            seen = []
            async for event in client.stream_chat(prompt, thread_id, args.user_id):
                seen.append(event.type)
                capture = tee.captures.get(prompt)
                if capture is None:
                    continue
                if stop_on and "stop" not in fired and stop_on.fired(capture):
                    fired.add("stop")
                    actions.append(
                        {
                            "after_line": len(capture.lines),
                            "method": "POST",
                            "path": f"/threads/{thread_id}/stop",
                        }
                    )
                    background.append(asyncio.create_task(client.stop(thread_id, args.user_id)))
                if queue_on and "queue" not in fired and queue_on.fired(capture):
                    fired.add("queue")
                    actions.append(
                        {
                            "after_line": len(capture.lines),
                            "method": "POST",
                            "path": "/chat",
                            "fixture": args.queue_fixture,
                        }
                    )
                    background.append(
                        asyncio.create_task(
                            drain(client.stream_chat(args.queue_prompt, thread_id, args.user_id))
                        )
                    )
            return seen

        seen = await asyncio.wait_for(holder(), timeout=args.max_seconds)
        for task in background:
            await asyncio.wait_for(task, timeout=args.max_seconds)
        history = None
        if args.with_history:
            history = await _settled_history(client, thread_id, args.user_id)
    except asyncio.TimeoutError:
        print(
            f"error: the turn ran past {args.max_seconds}s; stopping it, nothing written",
            file=sys.stderr,
        )
        await client.stop(thread_id, args.user_id)
        return 1
    finally:
        await http.aclose()

    holder_capture = tee.captures.get(prompt)
    if holder_capture is None or not holder_capture.lines:
        print("error: the request produced no stream", file=sys.stderr)
        return 1
    scrubber = Scrubber(thread_ids=thread_ids, literals=args.scrub_literal)
    common = {
        "recorded": date.today().isoformat(),
        "backend": {"version": health.get("version", ""), "checkout_commit": _checkout_commit()},
        "source": "recorded",
    }
    written = []
    holder_meta = {
        **common,
        "id": args.scenario,
        "description": args.description,
        "actions": [_scrubbed(scrubber, action) for action in actions],
    }
    written.append(
        _write_fixture(out_dirs[0], holder_meta, holder_capture, scrubber, args.truncated)
    )
    if args.queue_prompt:
        queue_capture = tee.captures.get(args.queue_prompt)
        if queue_capture is None or not queue_capture.lines:
            print("error: the queued request produced no stream", file=sys.stderr)
            return 1
        queue_meta = {
            **common,
            "id": args.queue_fixture,
            "description": args.queue_description or f"The second request of {args.scenario}.",
            "companion_of": args.scenario,
        }
        written.append(_write_fixture(out_dirs[1], queue_meta, queue_capture, scrubber, False))

    if history is not None:
        # After the stream on purpose: placeholders are numbered in first-seen
        # order, and the stream is what every other fixture numbers from.
        exporter.write_json(
            out_dirs[0] / exporter.HISTORY_FILE,
            json.loads(scrubber.scrub(json.dumps(history, ensure_ascii=False))),
        )

    print(f"client events on the holder stream: {dict(Counter(seen))}")
    print(f"scrubbed: {dict(sorted(scrubber.counts.items()))}")
    for path, capture in written:
        fixture = exporter.load_fixture(path)
        result = await exporter.export_async(fixture)
        exporter.write_json(path / exporter.EXPECTED_FILE, result.expected())
        print(
            f"wrote {path.relative_to(exporter.REPO_ROOT)}: {len(fixture.lines)} lines "
            f"{dict(capture.types())}, keepalives {capture.keepalives}, ignored {capture.ignored}, "
            f"turn {result.final['turn']['status']}/{result.final['turn']['outcome']}"
        )
    return 0


async def _settled_history(client: Any, thread_id: str, user_id: str) -> Any:
    """The thread's history once the server has finished writing the turn.

    The request is the one the client makes on resume. The turn's last write
    can land a moment after its stream ends (a stopped turn above all), so
    the history is read until two reads a second apart agree.
    """

    previous = await client.get_history(thread_id, user_id)
    for _ in range(10):
        await asyncio.sleep(1.0)
        current = await client.get_history(thread_id, user_id)
        if current == previous:
            return current
        previous = current
    raise RuntimeError("the thread history kept changing for 10 seconds after the turn")


def _write_fixture(
    path: Path,
    meta: dict[str, Any],
    capture: Capture,
    scrubber: Scrubber,
    truncated: bool,
) -> tuple[Path, Capture]:
    body = json.loads(scrubber.scrub(capture.body.decode("utf-8")))
    lines = []
    previous = capture.sent_at
    for at, text in capture.lines:
        lines.append(
            exporter.StreamLine(raw=scrubber.scrub(text), delay_ms=round((at - previous) * 1000))
        )
        previous = at
    last_type = lines[-1].payload.get("type") if isinstance(lines[-1].payload, dict) else None
    meta = {
        **meta,
        "request": {"method": "POST", "path": "/chat", "body": body},
        "truncated": truncated or last_type not in exporter.TERMINAL_TYPES,
    }
    path.mkdir(parents=True, exist_ok=True)
    exporter.write_json(path / exporter.META_FILE, meta)
    exporter.write_stream(path / exporter.STREAM_FILE, lines)
    return path, capture


def _scrubbed(scrubber: Scrubber, value: dict[str, Any]) -> dict[str, Any]:
    return json.loads(scrubber.scrub(json.dumps(value)))


def _checkout_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(exporter.REPO_ROOT), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--scenario", required=True, help="fixture id, also its directory name")
    parser.add_argument("--description", required=True)
    parser.add_argument("--prompt", required=True, help="the message to send")
    parser.add_argument("--api-url", default="http://localhost:8000")
    parser.add_argument("--token-env", default=DEFAULT_TOKEN_ENV, help="variable holding the token")
    parser.add_argument("--user-id", default="default")
    parser.add_argument("--thread-prefix", default=DEFAULT_THREAD_PREFIX)
    parser.add_argument("--stop-on", help="TYPE[:N]: stop the turn once N payloads of TYPE arrived")
    parser.add_argument(
        "--queue-on", help="TYPE[:N]: send --queue-prompt once N payloads of TYPE arrived"
    )
    parser.add_argument("--queue-prompt", help="second message sent into the running turn")
    parser.add_argument("--queue-fixture", help="fixture id for the second request's stream")
    parser.add_argument("--queue-description")
    parser.add_argument(
        "--dispatch-target",
        action="store_true",
        help="create a second fresh thread and put its id where the prompt says {target}",
    )
    parser.add_argument(
        "--scrub-literal", action="append", default=[], help="text to scrub (a host or person name)"
    )
    parser.add_argument("--truncated", action="store_true", help="mark the stream as cut short")
    parser.add_argument(
        "--with-history",
        action="store_true",
        help="also write history.json: the thread history once the turn is over",
    )
    parser.add_argument("--max-seconds", type=float, default=240.0)
    parser.add_argument("--force", action="store_true", help="overwrite an existing fixture")
    args = parser.parse_args(argv)
    if bool(args.queue_on) != bool(args.queue_prompt) or (
        args.queue_prompt and not args.queue_fixture
    ):
        parser.error("--queue-on, --queue-prompt and --queue-fixture go together")
    return asyncio.run(record(args))


if __name__ == "__main__":
    raise SystemExit(main())
