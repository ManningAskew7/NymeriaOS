"""The shared terminal-client conformance corpus, replayed through the Python CLI.

Every fixture under the repository's ``conformance/cli/streams/`` is a server
event stream (recorded from a live backend, or captured from backend code by
``test_cli_conformance_synthetic.py``) plus the reducer state the Python
client reaches on it. The exporter in ``conformance/cli/tools/`` serves the
stream as a ``POST /chat`` body and runs the live client path on it; these
tests hold the committed expectations to that path, keep every fixture clean
of real identifiers, and prove the harness itself can see a broken reducer.

The Rust client reads the same fixtures; ``conformance/cli/README.md`` is the
contract. Regenerate expectations after an intended reducer change with
``python3 conformance/cli/tools/exporter.py --write`` from the repo root.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CORPUS = REPO_ROOT / "conformance" / "cli"
sys.path.insert(0, str(CORPUS / "tools"))

import exporter  # noqa: E402
from projection import canonical_bytes, digest  # noqa: E402
from scrub import Scrubber  # noqa: E402

FIXTURES = exporter.fixture_dirs()
FIXTURE_IDS = [path.name for path in FIXTURES]


def _expected(path: Path) -> dict:
    return json.loads((path / exporter.EXPECTED_FILE).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Replay: each fixture reaches its committed projection, line by line
# ---------------------------------------------------------------------------


def test_corpus_holds_the_promised_scenarios() -> None:
    # A floor, so an emptied or half-deleted corpus cannot pass as green.
    assert len(FIXTURES) >= 10
    sources = {exporter.load_fixture(path).meta["source"] for path in FIXTURES}
    assert sources == {"recorded", "synthetic"}


@pytest.mark.parametrize("path", FIXTURES, ids=FIXTURE_IDS)
def test_fixture_replays_to_its_expected_projection(path: Path) -> None:
    fixture = exporter.load_fixture(path)
    expected = _expected(path)

    actual = exporter.export(fixture).expected()

    assert actual["final"] == expected["final"]
    assert actual["start_digest"] == expected["start_digest"]
    assert actual["line_digests"] == expected["line_digests"]
    assert len(actual["line_digests"]) == len(fixture.lines)
    # The file agrees with itself: a hand edit to ``final`` that skips the
    # digest (or the reverse) is caught here, not by the Rust side.
    assert expected["final_digest"] == digest(expected["final"]) == actual["final_digest"]
    assert expected["projection"] == actual["projection"]
    # A fixture with a history file pins what loading that history gives;
    # one without carries neither key.
    has_history = (path / exporter.HISTORY_FILE).is_file()
    assert ("history_final" in expected) is has_history is ("history_digest" in expected)
    assert actual.get("history_final") == expected.get("history_final")
    if has_history:
        assert expected["history_digest"] == digest(expected["history_final"])
        assert actual["history_digest"] == expected["history_digest"]


@pytest.mark.parametrize("path", FIXTURES, ids=FIXTURE_IDS)
def test_each_line_digest_belongs_to_its_own_line(path: Path) -> None:
    # ``turn_started`` is consumed by the transport, so the state after it is
    # the state before it; a reply chunk always changes the transcript. Events
    # attributed to the wrong line (the thing the per-line digests exist to
    # locate) break one or the other.
    fixture = exporter.load_fixture(path)
    export = exporter.export(fixture)
    previous = export.start_digest
    for number, (line, line_digest) in enumerate(
        zip(fixture.lines, export.line_digests, strict=True), start=1
    ):
        kind = line.payload.get("type")
        if kind == "turn_started":
            assert line_digest == previous, f"line {number}"
        if kind == "response" and line.payload.get("content"):
            assert line_digest != previous, f"line {number}"
        previous = line_digest
    # After a terminal event the transport adds nothing, so the last line's
    # state is the final state; a stream cut short may end in turn_lost.
    if fixture.lines[-1].payload["type"] in exporter.TERMINAL_TYPES:
        assert export.line_digests[-1] == digest(export.final)


@pytest.mark.parametrize("path", FIXTURES, ids=FIXTURE_IDS)
def test_fixture_prints_its_committed_one_shot_output(path: Path) -> None:
    printed = (path / exporter.ONESHOT_JSON_FILE).read_text(encoding="utf-8")
    plain = json.loads((path / exporter.ONESHOT_PLAIN_FILE).read_text(encoding="utf-8"))
    # The two committed formats tell one story: the plain stdout is the reply
    # text the JSON lines carry (plus the line feed that ends the run), and
    # every error object is an ``Error:`` line on stderr.
    objects = [json.loads(text) for text in printed.splitlines()]
    reply = "".join(obj["content"] for obj in objects if obj["type"] == "response")
    assert plain["stdout"] in (reply, reply + "\n")
    assert sum(obj["type"] == "error" for obj in objects) == plain["stderr"].count("Error: ")

    actual = exporter.export(exporter.load_fixture(path))

    assert printed == actual.oneshot_json
    assert plain == actual.oneshot_plain


def test_a_stop_reduces_to_a_cancelled_turn_with_its_partial_reply() -> None:
    # The behaviors the stop fixture exists for, stated outright so a
    # regenerated expectation cannot quietly drop them.
    final = _expected(CORPUS / "streams" / "stop-mid-turn")["final"]

    assert final["turn"]["outcome"] == "cancelled"
    assert final["errors"] == []
    kinds = [(entry["kind"], entry.get("notice")) for entry in final["transcript"]]
    assert kinds == [("user", None), ("assistant", None), ("system", "turn_stopped")]
    reply = final["transcript"][1]
    assert reply["status"] == "complete"
    assert reply["steps"][-1]["text"].startswith("one\ntwo\nthree")
    assert final["session_usage"]["turns"] == 0  # done said turn_recorded=false


def test_an_absorbed_message_splits_the_reply_and_echoes_once() -> None:
    holder = _expected(CORPUS / "streams" / "queued-absorbed")["final"]
    queuer = _expected(CORPUS / "streams" / "queued-absorbed-queuer")["final"]
    second = "Also end your reply with the single word second."

    # The holder never sent the message, so prompt_injected echoes it, and
    # the reply after it is a new assistant entry.
    assert [entry["kind"] for entry in holder["transcript"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert holder["transcript"][2]["text"] == second
    # The queuer already echoed it at start_turn: no second copy.
    assert [entry["kind"] for entry in queuer["transcript"]] == ["user", "assistant"]
    assert queuer["transcript"][0]["text"] == second
    assert queuer["turn"]["queued_request_ids"] != []


def test_a_dispatched_done_leaves_context_model_and_usage_alone() -> None:
    final = _expected(CORPUS / "streams" / "dispatched")["final"]
    fixture = exporter.load_fixture(CORPUS / "streams" / "dispatched")
    done = fixture.lines[-1].payload

    assert done["type"] == "done" and done["context_stats"]["turn_recorded"] is True
    assert final["context_stats"] == {}
    assert final["model"] == ""
    assert final["session_usage"]["turns"] == 0
    assert final["transcript"][1]["dispatch"]["thread_id"] == "thread-2"


# ---------------------------------------------------------------------------
# Resume: what loading a thread's history gives, against the live turn
# ---------------------------------------------------------------------------


def _resume_pair(name: str) -> tuple[list[dict], list[dict]]:
    expected = _expected(CORPUS / "streams" / name)
    return expected["final"]["transcript"], expected["history_final"]["transcript"]


def test_the_corpus_holds_resume_fixtures() -> None:
    with_history = [path.name for path in FIXTURES if (path / exporter.HISTORY_FILE).is_file()]
    assert len(with_history) >= 3, with_history


def test_a_resumed_reply_shows_what_the_live_turn_showed() -> None:
    live, resumed = _resume_pair("resume-plain-reply")

    assert resumed == live
    assert [entry["kind"] for entry in resumed] == ["user", "assistant"]
    assert resumed[1]["steps"] == [
        {"kind": "response", "text": "Hello from the resume fixture.", "update": False}
    ]


def test_a_resumed_tool_turn_keeps_its_steps_in_order() -> None:
    live, resumed = _resume_pair("resume-thinking-tool")

    assert [step["kind"] for step in resumed[1]["steps"]] == ["thinking", "tool", "response"]
    tool = resumed[1]["steps"][1]
    assert (tool["name"], tool["status"], tool["result"]) == (
        "bash_execute",
        "success",
        "conformance",
    )
    assert tool["args"] == {"command": "echo conformance"}

    # The one difference: the server stores the tool's duration from its own
    # start and end stamps, a few milliseconds off the one it streamed.
    def without_duration(transcript: list[dict]) -> list[dict]:
        return [
            {
                **entry,
                "steps": [
                    {key: value for key, value in step.items() if key != "duration_ms"}
                    for step in entry.get("steps", [])
                ],
            }
            for entry in transcript
        ]

    assert without_duration(resumed) == without_duration(live)
    live_ms, stored_ms = live[1]["steps"][1]["duration_ms"], tool["duration_ms"]
    assert isinstance(stored_ms, int) and abs(stored_ms - live_ms) < 50


def test_a_stopped_turn_leaves_only_the_question_in_history() -> None:
    # The server does not store a stopped turn's partial reply, so a resume
    # shows the user's message and nothing after it. The live session showed
    # the partial reply and a stopped notice.
    live, resumed = _resume_pair("resume-stopped")

    assert [(entry["kind"], entry.get("notice")) for entry in live] == [
        ("user", None),
        ("assistant", None),
        ("system", "turn_stopped"),
    ]
    assert resumed == live[:1]


# ---------------------------------------------------------------------------
# The harness has teeth: a broken reducer or transport changes the export
# ---------------------------------------------------------------------------


def test_the_corpus_sees_a_history_loader_that_drops_thinking(monkeypatch) -> None:
    from nymeria.triggers.cli import history

    real = history._step_from_history

    def no_thinking(step, *, timestamp, index):
        return (
            None if step.get("type") == "thinking" else real(step, timestamp=timestamp, index=index)
        )

    monkeypatch.setattr(history, "_step_from_history", no_thinking)
    problems = exporter.check(exporter.load_fixture(CORPUS / "streams" / "resume-thinking-tool"))

    assert "history projection differs" in problems
    assert any(problem.startswith("history_digest") for problem in problems)
    assert "final projection differs" not in problems


def test_the_corpus_sees_a_reducer_that_treats_a_stop_as_an_error(monkeypatch) -> None:
    from nymeria.triggers.cli.state import reducer

    def stop_is_an_error(state, timestamp):
        return state

    monkeypatch.setattr(reducer, "_reduce_turn_stopped", stop_is_an_error)
    problems = exporter.check(exporter.load_fixture(CORPUS / "streams" / "stop-mid-turn"))

    assert "final projection differs" in problems
    assert any(problem.startswith("line digests first differ at line 53") for problem in problems)


def test_the_corpus_sees_tool_results_matched_by_position(monkeypatch) -> None:
    # Parallel results arrive out of order (beta before alpha); a reducer that
    # pairs a result with the newest call instead of its id must fail.
    from nymeria.triggers.cli.state import reducer

    real = reducer._reduce_tool_result

    def newest_call(state, event, timestamp):
        from dataclasses import replace

        newest = list(state.active_tool_calls)[-1] if state.active_tool_calls else ""
        return real(state, replace(event, id=newest), timestamp)

    monkeypatch.setattr(reducer, "_reduce_tool_result", newest_call)

    assert exporter.check(exporter.load_fixture(CORPUS / "streams" / "parallel-tools"))


def test_the_corpus_sees_a_one_shot_json_renderer_that_drops_tool_results(monkeypatch) -> None:
    from nymeria.triggers.cli.events import ToolResultEvent
    from nymeria.triggers.cli.rendering.oneshot import OneshotRenderer

    real = OneshotRenderer._event_to_json

    def no_results(self, event):
        return None if isinstance(event, ToolResultEvent) else real(self, event)

    monkeypatch.setattr(OneshotRenderer, "_event_to_json", no_results)
    problems = exporter.check(exporter.load_fixture(CORPUS / "streams" / "tool-call"))

    assert problems == [f"{exporter.ONESHOT_JSON_FILE} differs"]


def test_the_corpus_sees_a_plain_one_shot_renderer_that_hides_reasoning(monkeypatch) -> None:
    from nymeria.triggers.cli.events import ThinkingEvent
    from nymeria.triggers.cli.rendering.oneshot import OneshotRenderer

    real = OneshotRenderer._handle_plain

    def no_thinking(self, event):
        if not (isinstance(event, ThinkingEvent) and not event.update):
            real(self, event)

    monkeypatch.setattr(OneshotRenderer, "_handle_plain", no_thinking)
    problems = exporter.check(exporter.load_fixture(CORPUS / "streams" / "thinking-reply"))

    assert problems == [f"{exporter.ONESHOT_PLAIN_FILE} differs"]


def test_the_corpus_sees_a_missing_one_shot_file(tmp_path: Path) -> None:
    copy = tmp_path / "plain-reply"
    shutil.copytree(CORPUS / "streams" / "plain-reply", copy)
    (copy / exporter.ONESHOT_PLAIN_FILE).rename(tmp_path / "moved-away.json")

    assert exporter.check(exporter.load_fixture(copy)) == [f"{exporter.ONESHOT_PLAIN_FILE} missing"]


def test_a_stream_cut_before_its_terminal_event_ends_in_turn_lost(tmp_path: Path) -> None:
    # A holder stream that ends without done/error goes through the live
    # client's re-attach recovery; the fixture server says the turn is gone.
    source = CORPUS / "streams" / "tool-call"
    target = tmp_path / "tool-call-cut"
    target.mkdir()
    meta = json.loads((source / exporter.META_FILE).read_text(encoding="utf-8"))
    exporter.write_json(target / exporter.META_FILE, {**meta, "id": target.name, "truncated": True})
    lines = (source / exporter.STREAM_FILE).read_text(encoding="utf-8").splitlines(keepends=True)
    (target / exporter.STREAM_FILE).write_text("".join(lines[:-1]), encoding="utf-8")

    final = exporter.export(exporter.load_fixture(target)).final

    assert [error["code"] for error in final["errors"]] == ["turn_lost"]
    assert final["turn"]["status"] == "error"
    assert final["transcript"][-1]["steps"][-1]["text"].endswith(final["errors"][0]["text"])


# ---------------------------------------------------------------------------
# Fixture hygiene: format, terminal event, and no real identifiers
# ---------------------------------------------------------------------------

_ISO_TIME = re.compile(r"\b(\d{4})-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}")
_EPOCH_AT = re.compile(r'"[A-Za-z_]*_at"\s*:\s*(\d{9,10}(?:\.\d+)?)')
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_UUID = re.compile(
    r"(?i)(?<![0-9a-f-])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-f-])"
)
_HEX32 = re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")
_FORBIDDEN = {
    "bearer header": re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    "nymeria token": re.compile(r"\bnym_[A-Za-z0-9_-]{16,}"),
    "api key": re.compile(
        r"\b(?:sk|cpx|pk|rk)-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{20,}"
        r"|\bxox[abprs]-[A-Za-z0-9-]{10,}|\bAKIA[0-9A-Z]{16}\b"
    ),
    "host path": re.compile(r"(?<![A-Za-z0-9_.-])/(?:home|opt|root|Users)/"),
    "time zone": re.compile(
        r"\b(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Europe|Indian|Pacific)/[A-Za-z_]+"
    ),
    "test thread id": re.compile(r"\bbugtest-"),
    "provider call id": re.compile(r"\b(?:toolu|call|srvtoolu)_[A-Za-z0-9]{12,}"),
}
_EPOCH_2000 = 946_684_800


def leaks(text: str) -> list[str]:
    """What in ``text`` is not covered by the placeholder scheme.

    Deliberately independent of ``scrub.py``: it states what a clean fixture
    looks like, so a scrubber bug cannot mark its own homework.
    """

    found = [name for name, pattern in _FORBIDDEN.items() if pattern.search(text)]
    found += [f"email {m}" for m in _EMAIL.findall(text) if not m.endswith("@example.invalid")]
    found += [
        f"uuid {m}" for m in _UUID.findall(text) if not m.startswith("00000000-0000-0000-0000-")
    ]
    found += [f"hex id {m}" for m in _HEX32.findall(text) if not m.startswith("0" * 24)]
    found += [f"timestamp year {y}" for y in _ISO_TIME.findall(text) if y not in ("1999", "2000")]
    found += [
        f"epoch {m}" for m in _EPOCH_AT.findall(text) if abs(float(m) - _EPOCH_2000) > 366 * 86400
    ]
    return found


@pytest.mark.parametrize("path", FIXTURES, ids=FIXTURE_IDS)
def test_fixture_carries_no_real_identifiers(path: Path) -> None:
    names = [
        exporter.META_FILE,
        exporter.STREAM_FILE,
        exporter.EXPECTED_FILE,
        exporter.ONESHOT_JSON_FILE,
        exporter.ONESHOT_PLAIN_FILE,
    ]
    if (path / exporter.HISTORY_FILE).is_file():
        names.append(exporter.HISTORY_FILE)
    for name in names:
        assert leaks((path / name).read_text(encoding="utf-8")) == [], name


@pytest.mark.parametrize(
    ("injected", "caught"),
    [
        ('"id": "3f2a91c0-77d1-4e1b-9a0c-5b6d7e8f9a01"', "uuid"),
        ('"turn_id": "9c4e6f0a1b2c3d4e5f60718293a4b5c6"', "hex id"),
        ('"content": "mail me at someone@example.com"', "email"),
        ('"result": "/home/someone/notes.txt"', "host path"),
        ('"content": "Authorization: Bearer abcdefgh12345678"', "bearer header"),
        ('"content": "nym_AbCdEfGhIjKlMnOpQrStUv"', "nymeria token"),
        ('"started_at": "2026-12-19T03:10:36+00:00"', "timestamp year 2026"),
        ('"enqueued_at": 1797650456.70', "epoch"),
        ('"model_content": "[Time: now (Australia/Sydney)]"', "time zone"),
        ('"thread_id": "bugtest-conformance-plain-1a2b3c"', "test thread id"),
        ('"id": "toolu_013ABJkcsZkiHzX2Mo2yhH1X"', "provider call id"),
    ],
)
def test_the_hygiene_scan_catches_an_unscrubbed_value(
    tmp_path: Path, injected: str, caught: str
) -> None:
    # Inject one real-looking value into a copy of a clean fixture.
    copy = tmp_path / "tool-call"
    shutil.copytree(CORPUS / "streams" / "tool-call", copy)
    stream = copy / exporter.STREAM_FILE
    text = stream.read_text(encoding="utf-8")
    stream.write_text(
        text.replace('"name": "bash_execute"', f'{injected}, "name": "bash_execute"', 1),
        encoding="utf-8",
    )

    assert any(found.startswith(caught) for found in leaks(stream.read_text(encoding="utf-8")))


@pytest.mark.parametrize("path", FIXTURES, ids=FIXTURE_IDS)
def test_fixture_follows_the_corpus_format(path: Path) -> None:
    fixture = exporter.load_fixture(path)
    meta = fixture.meta
    text = (path / exporter.STREAM_FILE).read_text(encoding="utf-8")

    assert meta["id"] == path.name
    assert meta["description"].strip()
    assert meta["source"] in ("recorded", "synthetic")
    assert meta["request"]["method"] == "POST" and meta["request"]["path"] == "/chat"
    assert isinstance(meta["request"]["body"]["message"], str)
    assert isinstance(meta["request"]["body"]["thread_id"], str)
    if meta["source"] == "synthetic":
        assert meta["code_path"].strip()
        assert all(line.delay_ms is None for line in fixture.lines)
    else:
        assert meta["backend"]["version"]
        assert all(line.delay_ms is not None for line in fixture.lines)
    # UTF-8, LF only, one wrapper per line, payload bytes recoverable as-is.
    assert "\r" not in text and text.endswith("\n") and fixture.lines
    for raw_line, line in zip(text.splitlines(), fixture.lines, strict=True):
        assert exporter.format_stream_line(line) == raw_line
        assert json.loads(raw_line)["data"] == line.payload
        assert isinstance(line.payload, dict) and isinstance(line.payload.get("type"), str)
    # A stream ends on a terminal event, or says it was cut short.
    ends_on_terminal = fixture.lines[-1].payload["type"] in exporter.TERMINAL_TYPES
    assert meta["truncated"] is (not ends_on_terminal)
    # One-shot JSON output: one object per line, as printed.
    printed = (path / exporter.ONESHOT_JSON_FILE).read_text(encoding="utf-8")
    assert (printed == "" or printed.endswith("\n")) and "\r" not in printed
    assert all(isinstance(json.loads(text), dict) for text in printed.splitlines())
    # Generated files keep a stable key order, so regeneration diffs cleanly.
    generated = [exporter.META_FILE, exporter.EXPECTED_FILE, exporter.ONESHOT_PLAIN_FILE]
    if (path / exporter.HISTORY_FILE).is_file():
        generated.append(exporter.HISTORY_FILE)
        assert isinstance(fixture.history.get("messages"), list)
    for name in generated:
        written = (path / name).read_text(encoding="utf-8")
        assert (
            written
            == json.dumps(json.loads(written), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        )


def test_stream_line_wrapper_rejects_what_a_reader_could_misread() -> None:
    line = exporter.parse_stream_line('{"delay_ms":12,"data":{"type": "done", "x": "a\\u00e9"}}')
    assert line.raw == '{"type": "done", "x": "a\\u00e9"}'
    assert line.delay_ms == 12
    assert (
        exporter.format_stream_line(exporter.parse_stream_line('{"data":{"type": "done"}}'))
        == '{"data":{"type": "done"}}'
    )
    for bad in (
        '{"delay_ms":1,"data":{"type": "done"},"extra":1}',
        '{"delay_ms":-1,"data":{"type": "done"}}',
        '{"delay_ms":true,"data":{"type": "done"}}',
        '{"delay_ms":1}',
        # The payload is sliced from ``"data":`` to the closing brace, so a
        # key after it would be swallowed into the payload bytes.
        '{"data":{"type": "done"},"delay_ms":1}',
    ):
        with pytest.raises(ValueError):
            exporter.parse_stream_line(bad)


def test_canonical_bytes_are_sorted_compact_utf8() -> None:
    value = {"b": [1, 2.5, None], "a": "\u00e9\n", "c": {"z": True, "y": False}}
    assert (
        canonical_bytes(value)
        == '{"a":"\u00e9\\n","b":[1,2.5,null],"c":{"y":false,"z":true}}'.encode()
    )
    with pytest.raises(ValueError):
        canonical_bytes({"x": float("nan")})


# ---------------------------------------------------------------------------
# Scrubber: deterministic, consistent, byte-faithful outside what it replaces
# ---------------------------------------------------------------------------


def test_scrubber_maps_each_real_id_to_one_stable_placeholder() -> None:
    scrubber = Scrubber(thread_ids=["bugtest-conformance-x-1a2b3c"])
    call = '{"type": "tool_call", "id": "01A28C47-A99E-75F0-8C17-F338EF2C77F6", "thread_id": "bugtest-conformance-x-1a2b3c"}'
    result = '{"type": "tool_result", "id": "01a28c47-a99e-75f0-8c17-f338ef2c77f6", "thread_id": "bugtest-conformance-x-1a2b3c"}'
    other = '{"type": "tool_call", "id": "11111111-2222-3333-4444-555555555555", "turn_id": "17da27b86bbc46d9a1f21c873e50dfe7"}'

    lines = [scrubber.scrub(text) for text in (call, result, other)]

    assert (
        lines[0]
        == '{"type": "tool_call", "id": "00000000-0000-0000-0000-000000000001", "thread_id": "thread-1"}'
    )
    assert (
        lines[1]
        == '{"type": "tool_result", "id": "00000000-0000-0000-0000-000000000001", "thread_id": "thread-1"}'
    )
    assert lines[2] == (
        '{"type": "tool_call", "id": "00000000-0000-0000-0000-000000000002", '
        '"turn_id": "00000000000000000000000000000001"}'
    )
    # Scrubbing scrubbed text changes nothing, and a second run is identical.
    assert [scrubber.scrub(line) for line in lines] == lines
    again = Scrubber(thread_ids=["bugtest-conformance-x-1a2b3c"])
    assert [again.scrub(text) for text in (call, result, other)] == lines


def test_scrubber_replaces_every_category_and_keeps_the_rest_byte_for_byte() -> None:
    scrubber = Scrubber(thread_ids=["bugtest-conformance-main-aaaaaa"], literals=["Wilhelmina"])
    text = (
        '{"type": "dispatched", "target_thread_id": "other-thread-0001", "title": "other-thread-0001", '
        '"user_id": "alice", "owner": "alice", "content": "Hi Wilhelmina \\u00e9 from wil@corp.example.org '
        'in /home/wil/x.txt and bugtest-conformance-main-aaaaaa", "key": "Bearer abcdefghijklmnop", '
        '"tok": "nym_abcdefghijklmnopqrstuv", "a_at": "2026-12-19T03:10:36.447480+00:00", '
        '"b_at": "2026-12-19T03:10:37.447480+00:00", "c_at": 1797649838.447480, '
        '"zone": "Australia/Sydney", "duration_ms": 95, "input_tokens": 47535, "t": 1.041}'
    )

    out = scrubber.scrub(text)

    assert json.loads(out) == {
        "type": "dispatched",
        "target_thread_id": "thread-2",
        "title": "thread-2",
        "user_id": "user-1",
        "owner": "user-1",
        "content": "Hi scrubbed-1 \u00e9 from user-1@example.invalid in /scrubbed/path-1 and thread-1",
        "key": "redacted-1",
        "tok": "redacted-2",
        "a_at": "2000-01-01T00:00:00.000000+00:00",
        "b_at": "2000-01-01T00:00:01.000000+00:00",
        "c_at": 946684802.0,
        "zone": "Etc/UTC",
        "duration_ms": 95,
        "input_tokens": 47535,
        "t": 1.041,
    }
    # Untouched bytes stay exactly as sent: the escape, the spacing, the numbers.
    assert "\\u00e9" in out and '"duration_ms": 95, "input_tokens": 47535, "t": 1.041}' in out
    assert leaks(out) == []
