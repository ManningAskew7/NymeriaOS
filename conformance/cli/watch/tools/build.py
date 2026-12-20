"""Write the watch fixtures (``conformance/cli/watch/<id>/``) and their expectations.

A watch fixture is a turn this client did not start, recorded on a dev stack
by a second client: the thread's status while the turn ran, its history with
hidden anchors (recorded after the turn), the account feed's events for the
thread, and the turn's attach stream (``GET /threads/{id}/turn/stream``).
``expected.json`` is what a client shows when it opens the thread while that
turn runs: the history up to and including the turn's anchor (hidden stubs
not drawn), the autonomous marker for a turn the server holds for a task,
then the attach stream's events reduced one by one. The ``Watch`` section
of ``conformance/cli/README.md`` is the contract.

The expectation comes from the Python client's reducer: the Python client
does not attach, but the stream after ``turn_attach`` and ``turn_started`` is
a chat stream, so reducing its events is the shared part.

From the repository root::

    python3 conformance/cli/watch/tools/build.py --import <samples dir>  # scrub new recordings in
    python3 conformance/cli/watch/tools/build.py                         # write expected.json
    python3 conformance/cli/watch/tools/build.py --check                 # exit 1 when one differs
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

WATCH = Path(__file__).resolve().parents[1]
CLI = WATCH.parent
REPO_ROOT = CLI.parent.parent
THREAD = "thread-1"
USER = "user-1"
DATA_KEY = '"data":'
# The recording thread's name, which its first message spells out.
CAPTURE_NAME = "bugtest-nym-m5-capture"
# The stream's own frames: the turn's identity, not events.
FRAMES = frozenset({"turn_attach", "turn_started"})

SCENARIOS = {
    "other-device-turn": (
        "Another client sends a message to the thread: the feed shows only its "
        "message_added, the status a live turn held by a user, anchored on that "
        "message, which the default history shows."
    ),
    "scheduled-task": (
        "A TODO fires on the thread: the feed shows task_started, the turn's "
        "mirrored chunks with their seq, and task_completed; the status a live "
        "turn held for a task, anchored on a hidden wakeup that only "
        "include_hidden_anchors=true lists."
    ),
}

for path in (CLI / "tools", REPO_ROOT / "Nymeria"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def stream_line(raw: str, delay_ms: int | None = None) -> str:
    """A corpus line: the payload bytes last, as ``streams/`` keeps them."""

    if delay_ms is None:
        return f"{{{DATA_KEY}{raw}}}"
    return f'{{"delay_ms":{delay_ms},{DATA_KEY}{raw}}}'


def payloads(path: Path) -> list[str]:
    """The payload bytes of a corpus JSONL file, in order."""

    lines = []
    for text in path.read_text(encoding="utf-8").split("\n"):
        if not text:
            continue
        raw = text[text.index(DATA_KEY) + len(DATA_KEY) : -1]
        if json.loads(raw) != json.loads(text)["data"]:
            raise ValueError(f"{path.name}: data must be the line's last key")
        lines.append(raw)
    return lines


def write_json(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def import_samples(samples: Path) -> None:
    """Scrub each scenario of a capture (``capture.py``'s layout) in."""

    from scrub import Scrubber

    for scenario, description in SCENARIOS.items():
        source = samples / scenario
        statuses = [
            json.loads(line)["status"]
            for line in (source / "status.jsonl").read_text(encoding="utf-8").splitlines()
            if line
        ]
        live = next(status for status in statuses if (status.get("turn") or {}).get("state") == "live")
        # One scrubber for the whole scenario, so an id is the same placeholder
        # in every file; status first, so the turn's ids are numbered 1.
        scrubber = Scrubber(thread_ids=[str(live["thread_id"])], literals=[CAPTURE_NAME])
        status = json.loads(scrubber.scrub(json.dumps(live)))
        attach = [
            scrubber.scrub(line[len("data: ") :])
            for line in (source / "attach-1.sse").read_text(encoding="utf-8").split("\n")
            if line.startswith("data: ")
        ]
        feed = []
        previous = None
        for line in (source / "feed.jsonl").read_text(encoding="utf-8").splitlines():
            if not line:
                continue
            record = json.loads(line)
            delay = None if previous is None else round((record["t"] - previous) * 1000)
            previous = record["t"]
            feed.append(stream_line(scrubber.scrub(json.dumps(record["event"])), delay))
        history = json.loads(
            scrubber.scrub((source / "history-anchors.json").read_text(encoding="utf-8"))
        )
        target = WATCH / scenario
        target.mkdir(exist_ok=True)
        write_json(
            target / "meta.json",
            {
                "id": scenario,
                "description": description,
                "thread_id": THREAD,
                "user_id": USER,
                "source": "recorded on the dev stack by a second client, 2026-12-20",
            },
        )
        write_json(target / "status.json", status)
        write_json(target / "history.json", history)
        (target / "feed.jsonl").write_text("".join(line + "\n" for line in feed), encoding="utf-8")
        (target / "attach.jsonl").write_text(
            "".join(stream_line(raw) + "\n" for raw in attach), encoding="utf-8"
        )


def trim_after(history: dict[str, Any], anchor: str) -> list[dict[str, Any]]:
    """The history's entries up to and including the one holding ``anchor``."""

    messages = history["messages"]
    for index, entry in enumerate(messages):
        inputs = (entry.get("queued_batch") or {}).get("inputs") or []
        held = [entry.get("message_id")] + [item.get("message_id") for item in inputs]
        if anchor in held:
            return messages[: index + 1]
    raise ValueError(f"the anchor {anchor} is not in the history")


def expected(scenario: Path) -> dict[str, Any]:
    """What the Python reducer shows for the scenario's thread opened mid-turn."""

    from projection import PROJECTION_VERSION, digest, project

    from nymeria.triggers.cli.events import normalize_stream_event
    from nymeria.triggers.cli.history import cli_state_from_history
    from nymeria.triggers.cli.state import reduce_stream_event

    turn = read_json(scenario / "status.json")["turn"]
    history = read_json(scenario / "history.json")
    anchor = turn["user_message_id"]
    # A hidden stub is the anchor's place, never drawn.
    shown = [entry for entry in trim_after(history, anchor) if not entry.get("hidden")]
    state = cli_state_from_history(
        {"thread_id": THREAD, "messages": shown}, thread_id=THREAD, user_id=USER
    )
    stand_in = None
    if turn["holder_kind"] == "autonomous":
        stand_in = {"type": "task_started", "thread_id": THREAD, "prompt": turn["source_label"] or ""}
        state = reduce_stream_event(
            state, normalize_stream_event(stand_in, default_thread_id=THREAD), now=0.0
        )
    start = project(state)
    line_digests = []
    for raw in payloads(scenario / "attach.jsonl"):
        payload = json.loads(raw)
        if payload.get("type") not in FRAMES:
            event = normalize_stream_event(payload, default_thread_id=THREAD)
            state = reduce_stream_event(state, event, now=0.0)
        line_digests.append(digest(project(state)))
    final = project(state)
    return {
        "projection_version": PROJECTION_VERSION,
        "trim_at": anchor,
        "stand_in": stand_in,
        "start": start,
        "start_digest": digest(start),
        "line_digests": line_digests,
        "final": final,
        "final_digest": digest(final),
    }


def scenarios() -> list[Path]:
    return sorted(path for path in WATCH.iterdir() if (path / "meta.json").is_file())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare instead of writing")
    parser.add_argument("--import", dest="samples", type=Path, help="scrub a capture in first")
    args = parser.parse_args()
    if args.samples is not None:
        import_samples(args.samples)
    differ = []
    for scenario in scenarios():
        path = scenario / "expected.json"
        text = json.dumps(expected(scenario), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                differ.append(scenario.name)
        else:
            path.write_text(text, encoding="utf-8")
    for name in differ:
        print(f"differs: {name}", file=sys.stderr)
    return 1 if differ else 0


if __name__ == "__main__":
    raise SystemExit(main())
