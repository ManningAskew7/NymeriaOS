"""The shared watch fixtures, reduced through the Python CLI's reducer.

Every scenario under the repository's ``conformance/cli/watch/`` is a turn a
second client recorded while another client's message or a scheduled task
ran on the thread: the thread's status, its history with hidden anchors,
the account feed and the turn's attach stream. ``expected.json`` is what a
client shows when it opens the thread mid-turn: the history up to the
turn's anchor (a hidden stub not drawn), the autonomous marker for a task's
turn, then the attach stream's events reduced. The Python client does not
attach, but after ``turn_attach`` and ``turn_started`` the attach stream is
a chat stream, so these tests hold the Python reducer to the projection the
Rust client reaches too (``nymeria-cli/crates/nym-core/tests/
watch_fixtures.rs``). ``conformance/cli/README.md`` (Watch) is the contract;
``conformance/cli/watch/tools/build.py`` writes the expectations.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from test_cli_conformance import leaks

REPO_ROOT = Path(__file__).resolve().parents[2]
WATCH = REPO_ROOT / "conformance" / "cli" / "watch"
FILES = ("meta.json", "status.json", "history.json", "feed.jsonl", "attach.jsonl", "expected.json")


def _load_builder() -> ModuleType:
    """The fixtures' own tool, loaded by path (it is not a package)."""

    spec = importlib.util.spec_from_file_location("watch_build", WATCH / "tools" / "build.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BUILD = _load_builder()
SCENARIOS = BUILD.scenarios()
IDS = [path.name for path in SCENARIOS]


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def test_both_recorded_kinds_are_there() -> None:
    assert set(IDS) >= {"other-device-turn", "scheduled-task"}


@pytest.mark.parametrize("scenario", SCENARIOS, ids=IDS)
def test_the_python_reducer_reaches_the_expected_projection(scenario: Path) -> None:
    stored = _json(scenario / "expected.json")
    built = BUILD.expected(scenario)
    assert built["start"] == stored["start"]
    for index, (want, got) in enumerate(zip(stored["line_digests"], built["line_digests"])):
        assert got == want, f"after attach line {index + 1}"
    assert built["final"] == stored["final"]
    assert built == stored


@pytest.mark.parametrize("scenario", SCENARIOS, ids=IDS)
def test_the_turn_ends_once_and_its_reply_is_drawn_once(scenario: Path) -> None:
    final = _json(scenario / "expected.json")["final"]
    assert final["turn"]["outcome"] == "complete"
    history = _json(scenario / "history.json")
    reply = history["messages"][-1]
    assert reply["role"] == "assistant"
    shown = [
        step["text"]
        for entry in final["transcript"]
        if entry["kind"] == "assistant"
        for step in entry["steps"]
        if step["kind"] == "response"
    ]
    # The trim keeps the turn's stored reply out; the stream draws it once.
    assert shown.count(reply["content"]) == 1


@pytest.mark.parametrize("scenario", SCENARIOS, ids=IDS)
def test_a_fixture_is_well_formed(scenario: Path) -> None:
    meta = _json(scenario / "meta.json")
    assert meta["id"] == scenario.name
    turn = _json(scenario / "status.json")["turn"]
    assert turn["state"] == "live" and not turn["truncated"]
    attach = [json.loads(raw) for raw in BUILD.payloads(scenario / "attach.jsonl")]
    assert attach[0]["type"] == "turn_attach" and attach[0]["turn_id"] == turn["turn_id"]
    assert attach[1]["type"] == "turn_started" and attach[1]["seq"] == 1
    assert attach[-1]["type"] == "done"
    assert [event["seq"] for event in attach[1:]] == list(range(1, len(attach)))
    history = _json(scenario / "history.json")
    anchored = [entry for entry in history["messages"] if entry.get("message_id") == turn["user_message_id"]]
    assert len(anchored) == 1
    autonomous = turn["holder_kind"] == "autonomous"
    assert bool(anchored[0].get("hidden")) == autonomous, "a task's anchor is a hidden wakeup"
    assert BUILD.payloads(scenario / "feed.jsonl"), "the feed showed the turn begin"
    for name in FILES:
        text = (scenario / name).read_text(encoding="utf-8")
        assert text.endswith("\n") and "\r" not in text, name


@pytest.mark.parametrize("scenario", SCENARIOS, ids=IDS)
def test_a_fixture_carries_no_real_identifiers(scenario: Path) -> None:
    for name in FILES:
        assert leaks((scenario / name).read_text(encoding="utf-8")) == [], name


def test_the_trim_keeps_the_anchor_and_finds_it_in_a_queued_batch() -> None:
    history = {
        "messages": [
            {"role": "user", "content": "a", "message_id": "m-1"},
            {"role": "assistant", "content": "x"},
            {"role": "system", "queued_batch": {"inputs": [{"message_id": "q-1"}]}},
            {"role": "assistant", "content": "y"},
        ]
    }
    assert BUILD.trim_after(history, "m-1") == history["messages"][:1]
    assert BUILD.trim_after(history, "q-1") == history["messages"][:3]
    with pytest.raises(ValueError):
        BUILD.trim_after(history, "nowhere")
