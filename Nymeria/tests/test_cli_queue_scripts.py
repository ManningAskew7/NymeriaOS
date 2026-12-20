"""The shared queue scripts, run through the Python CLI's steering.

Every script under the repository's ``conformance/cli/queues/`` is a list of
inputs that exercises one race or rule of mid-turn messages (a message
submitted, events on the turn's stream or on a queued message's own stream,
a stop and its answer, a withdrawal's answer, Down, a thread switch) and
what a terminal client must show after each: the requests it made, the
texts it handed back to the composer, its notices, the queued messages it
rendered as turns of their own, the queued panel and whether the prompt is
busy. ``conformance/cli/README.md`` (Queue scripts) is the contract.

These tests drive the real REPL (``app``, ``repl_runtime`` and the
``SteeringQueue`` in ``steering.py``) against a client whose streams and
answers the script advances by hand, as ``test_cli_steering.py`` does, and
hold it to each step's shared expectation, or to its ``python`` value where
the script records a known Python defect. The Rust client reads the same
files (``nymeria-cli/crates/nym-core/tests/queue_scripts.rs``) and is held
to its ``rust`` values. Scripts are written by
``conformance/cli/queues/tools/build.py``.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from cli_fixtures import FakeAgentClient, run
from test_cli_lifecycle import make_shell_harness

from nymeria.core.pending_prompt_queue import RESTORED_ERROR_CODE, RESTORED_ERROR_CONTENT
from nymeria.triggers.cli import steering
from nymeria.triggers.cli.app import CLIApp
from nymeria.triggers.cli.events import (
    PROMPT_QUEUE_PROMOTED,
    PromptQueueEvent,
    normalize_stream_event,
)
from nymeria.triggers.cli.input import ComposerSubmission
from nymeria.triggers.cli.repl_runtime import _RichReplRuntime
from nymeria.triggers.cli.transport.base import QUEUE_OBSERVER_LOST, queue_observer_events

REPO_ROOT = Path(__file__).resolve().parents[2]
QUEUES = REPO_ROOT / "conformance" / "cli" / "queues"
DEVIATIONS = REPO_ROOT / "nymeria-cli" / "parity" / "deviations"
THREAD = "thread-1"
LIST_KEYS = ("requests", "returned", "notices", "rendered")
KEYS = (*LIST_KEYS, "panel", "busy")


def _load_builder() -> ModuleType:
    """The scripts' own tool, loaded by path (it is not a package)."""

    spec = importlib.util.spec_from_file_location("queues_build", QUEUES / "tools" / "build.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build = _load_builder()
PATHS = sorted(QUEUES.glob("*.json"))
IDS = [path.stem for path in PATHS]


def _script(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


SHARED = [path for path in PATHS if _script(path).get("client") != "rust"]


class Feed:
    """One request's stream: wire payloads the script sends by hand."""

    def __init__(self) -> None:
        self._items: asyncio.Queue[Mapping[str, Any] | None] = asyncio.Queue()

    def push(self, payload: Mapping[str, Any]) -> None:
        self._items.put_nowait(payload)

    def end(self) -> None:
        self._items.put_nowait(None)

    async def stream(self) -> AsyncIterator[Mapping[str, Any]]:
        while (item := await self._items.get()) is not None:
            yield item


class ScriptClient(FakeAgentClient):
    """Every request recorded in order; every answer held for the script.

    Streams go through what the HTTP transport does to them: ``turn_started``
    becomes the marker that the request took the thread (every REPL stream
    asks for it), and a queued message's stream is narrowed by the real
    ``queue_observer_events``.
    """

    def __init__(self) -> None:
        super().__init__()
        self.feeds: dict[str, Feed] = {}
        self.log: list[dict[str, Any]] = []
        self.stop_answers: list[asyncio.Future[Any]] = []
        self.withdraw_answers: list[tuple[str, asyncio.Future[str]]] = []

    def feed(self, message: str) -> Feed:
        return self.feeds.setdefault(message, Feed())

    async def _events(self, message: str, thread_id: str) -> AsyncIterator[Any]:
        async for payload in self.feed(message).stream():
            if payload.get("type") == "turn_started":
                yield PromptQueueEvent(thread_id=thread_id, kind=PROMPT_QUEUE_PROMOTED)
                continue
            yield normalize_stream_event(dict(payload), default_thread_id=thread_id)

    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Mapping[str, Any]] | None = None,
        **options: Any,
    ) -> AsyncIterator[Any]:
        assert options.get("mark_thread_taken") is True
        self.log.append({"turn": message})
        async for event in self._events(message, thread_id):
            yield event

    async def stream_queued_prompt(
        self, message: str, thread_id: str, user_id: str = "default"
    ) -> AsyncIterator[Any]:
        self.log.append({"steer": message})
        async for event in queue_observer_events(
            self._events(message, thread_id), thread_id=thread_id
        ):
            yield event

    async def withdraw_queued_prompt(
        self, thread_id: str, prompt_id: str, user_id: str | None = None
    ) -> bool:
        self.log.append({"withdraw": {"prompt_id": prompt_id, "thread": thread_id}})
        answer: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.withdraw_answers.append((prompt_id, answer))
        if await answer == "fails":
            raise ConnectionError("backend unreachable")
        return answer.result() == "withdrawn"

    async def stop(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        self.log.append({"stop": thread_id})
        answer: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.stop_answers.append(answer)
        result = await answer
        if result is None:
            raise ConnectionError("backend unreachable")
        return result


class Seen:
    """What the REPL showed during one step."""

    def __init__(self) -> None:
        self.returned: list[list[str]] = []
        self.notices: list[list[str]] = []
        self.rendered: list[str] = []

    def take(self) -> dict[str, Any]:
        taken = {"returned": self.returned, "notices": self.notices, "rendered": self.rendered}
        self.returned, self.notices, self.rendered = [], [], []
        return taken


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> Seen:
    """Records every hand-back, notice and rendered queued turn.

    Patched on the classes before a runtime exists: ``SteeringQueue`` keeps
    the bound method it was built with.
    """

    record = Seen()
    restore = _RichReplRuntime.restore_texts_to_composer
    set_notice = _RichReplRuntime.set_status_notice
    render_turn = CLIApp._render_turn_async

    def restore_texts(self: _RichReplRuntime, texts: list[str]) -> int:
        cleaned = [text.strip() for text in texts if text and text.strip()]
        if cleaned:
            record.returned.append(cleaned)
        return restore(self, texts)

    def status_notice(self: _RichReplRuntime, message: str, **kwargs: Any) -> None:
        # The count notice ("Queued message (N)") restates the panel.
        if not message.startswith("Queued message"):
            record.notices.append([kwargs.get("level", "info"), message])
        set_notice(self, message, **kwargs)

    async def rendered_turn(self: CLIApp, message: str, *args: Any, **kwargs: Any) -> bool:
        if kwargs.get("events") is not None:
            record.rendered.append(message)
        return await render_turn(self, message, *args, **kwargs)

    monkeypatch.setattr(_RichReplRuntime, "restore_texts_to_composer", restore_texts)
    monkeypatch.setattr(_RichReplRuntime, "set_status_notice", status_notice)
    monkeypatch.setattr(CLIApp, "_render_turn_async", rendered_turn)
    return record


async def settle() -> None:
    """Let every task that can run without new input run."""

    for _ in range(200):
        await asyncio.sleep(0)


def held(expect: Mapping[str, Any], key: str) -> Any:
    """The value the Python client is held to: its ``python`` override,
    else the shared value, else (for the lists every step checks) none."""

    if key in expect.get("python", {}):
        return expect["python"][key]
    if key in expect:
        return expect[key]
    return [] if key in LIST_KEYS else None


def _injected_texts(payload: Mapping[str, Any]) -> list[str]:
    if payload.get("type") != "prompt_injected":
        return []
    return [str(prompt.get("text") or "") for prompt in payload.get("prompts") or []]


async def play(
    script: Mapping[str, Any], tmp_path: Path, record: Seen
) -> tuple[list[str], list[str]]:
    """Runs ``script`` through the REPL.

    Returns every difference from a step's expectation, then every breach of
    the rules that hold across the script, one line each.
    """

    client = ScriptClient()
    app, runtime, shell, _buffer = make_shell_harness(client, tmp_path)
    failures: list[str] = []
    returned: list[str] = []
    picked_up: list[str] = []
    on_screen: set[str] = set()
    for number, step in enumerate(script["steps"], start=1):
        logged = len(client.log)
        kind = step["do"]
        if kind == "submit":
            attachments = ({"file_name": "notes.txt"},) if step.get("attachments") else ()
            submission = ComposerSubmission(
                message=step["text"], attachments=attachments, raw_text=step.get("typed", "")
            )
            await app._submit_rich_submission_async(submission, shell.renderer, runtime=runtime)
        elif kind == "stream":
            feed = client.feed(step["of"])
            for payload in step["events"]:
                if step["of"] in on_screen:
                    picked_up.extend(_injected_texts(payload))
                feed.push(payload)
            if step.get("end"):
                feed.end()
        elif kind == "stop":
            shell._request_stop()
        elif kind == "stop_answer":
            answer = next(future for future in client.stop_answers if not future.done())
            answer.set_result(
                None
                if step.get("fails")
                else {"status": step["status"], "thread_id": THREAD, "restored_prompts": step["restored"]}
            )
        elif kind == "withdraw_answer":
            answer = next(
                future
                for prompt_id, future in client.withdraw_answers
                if prompt_id == step["prompt_id"] and not future.done()
            )
            answer.set_result(step["answer"])
        elif kind == "recall":
            shell._request_recall()
        elif kind == "switch":
            await app._dispatch_repl_action({"type": "switch_thread", "thread_id": step["thread"]})
        else:
            raise AssertionError(f"unknown step {kind}")
        await settle()
        requests = client.log[logged:]
        taken = record.take()
        shown: dict[str, Any] = {
            "requests": requests,
            **taken,
            "panel": [str(getattr(entry, "message", "")) for entry in runtime._queued_entries()],
            "busy": runtime.busy,
        }
        on_screen.update(entry["turn"] for entry in requests if "turn" in entry)
        on_screen.update(taken["rendered"])
        returned.extend(text for texts in taken["returned"] for text in texts)
        expect = step.get("expect", {})
        for key in KEYS:
            wanted = held(expect, key)
            if wanted is not None and wanted != shown[key]:
                failures.append(f"step {number} ({kind}): {key} expected {wanted!r}, got {shown[key]!r}")
    breaches = []
    for text in sorted(set(returned)):
        if returned.count(text) > 1:
            breaches.append(f"{text!r} came back to the composer twice")
        if text in picked_up:
            breaches.append(f"{text!r} came back although the turn on screen picked it up")
    return failures, breaches


def _python_defect(script: Mapping[str, Any]) -> bool:
    """The script records a Python defect: its own steps pin what Python
    does, and that may break a rule the script holds."""

    return any("python" in expect for expect in _expectations(script))


@pytest.mark.parametrize("path", SHARED, ids=[path.stem for path in SHARED])
def test_script_is_what_the_python_client_does(path: Path, tmp_path: Path, seen: Seen) -> None:
    script = _script(path)
    failures, breaches = run(play(script, tmp_path, seen))
    assert failures == [], "\n".join(failures)
    if not _python_defect(script):
        assert breaches == [], "\n".join(breaches)


def test_the_scripts_cover_the_races_the_plan_names() -> None:
    assert set(IDS) >= {
        "absorbed-at-a-boundary",
        "two-quick-messages",
        "message-becomes-its-own-turn",
        "stranded-withdrawn",
        "stranded-not-queued",
        "stranded-unreachable",
        "stop-answer-first",
        "stop-restore-first",
        "stop-before-the-receipt",
        "stop-without-a-receipt",
        "late-turn-after-stop",
        "recall-partial-failure",
        "recall-racing-a-stop",
        "observer-lost-after-receipt",
        "observer-lost-without-receipt",
        "picked-up-out-of-sight",
        "attachment-holds-the-line",
        "mention-waits",
        "other-clients-prompts-in-the-stop",
        "thread-switch-with-messages-outstanding",
        "queued-only-request-withdrawn",
    }
    assert all(_script(path)["id"] == path.stem for path in PATHS)


def _expectations(script: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [step["expect"] for step in script["steps"] if "expect" in step]


def test_every_difference_names_its_deviation_or_defect_and_still_differs() -> None:
    deviations = {path.name.split("-", 1)[0] for path in DEVIATIONS.glob("D*.md")}
    overrides = 0
    for path in PATHS:
        script = _script(path)
        if script.get("client") == "rust":
            assert script.get("deviation") in deviations, path.stem
        for expect in _expectations(script):
            if "rust" in expect:
                overrides += 1
                assert expect.get("deviation") in deviations, (path.stem, expect.get("deviation"))
                for key, value in expect["rust"].items():
                    # Equal to the shared value: the deviation no longer shows.
                    assert value != held({k: v for k, v in expect.items() if k != "rust"}, key), (path.stem, key)
            if "python" in expect:
                overrides += 1
                assert str(expect.get("defect", "")).strip(), path.stem
                for key, value in expect["python"].items():
                    # Equal to the shared value: the defect is fixed.
                    assert value != expect.get(key, [] if key in LIST_KEYS else None), (path.stem, key)
    assert overrides >= 3


def test_the_scripts_are_what_the_builder_writes() -> None:
    built = {script["id"]: script for script in build.scripts()}
    assert set(built) == set(IDS)
    for path in PATHS:
        assert path.read_text(encoding="utf-8") == (
            json.dumps(built[path.stem], indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        ), path.stem


def test_the_scripts_speak_the_backends_words() -> None:
    assert build.RESTORED_CONTENT == RESTORED_ERROR_CONTENT
    assert build.restored()["code"] == RESTORED_ERROR_CODE == steering.RESTORED_CODE
    assert build.withdrawn()["code"] == steering.WITHDRAWN_CODE
    assert build.cancelled()["code"] == steering.CANCELLED
    source = (REPO_ROOT / "Nymeria" / "nymeria" / "core" / "pending_prompt_queue.py").read_text(
        encoding="utf-8"
    )
    assert f'error_content="{build.WITHDRAWN_CONTENT}"' in source
    assert QUEUE_OBSERVER_LOST == "queue_observer_lost"


def test_a_broken_expectation_is_caught(tmp_path: Path, seen: Seen) -> None:
    # The harness must see a client change, not only echo itself.
    script = copy.deepcopy(_script(QUEUES / "stop-answer-first.json"))
    answer = next(step for step in script["steps"] if step["do"] == "stop_answer")
    answer["expect"]["returned"] = [["second"]]

    failures, _ = run(play(script, tmp_path, seen))

    assert any("returned expected" in line for line in failures), failures


def test_a_text_returned_twice_breaks_the_rule(tmp_path: Path, seen: Seen) -> None:
    # The Python defect a script records is still seen by the rule's check.
    script = _script(QUEUES / "stop-answer-before-a-lost-receipt.json")

    _, breaches = run(play(script, tmp_path, seen))

    assert breaches == ["'second' came back to the composer twice"]
