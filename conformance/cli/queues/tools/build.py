"""Write the queue scripts (``conformance/cli/queues/<id>.json``).

Each script is written here, once, as the sequence of inputs that exercises
one race or rule and what both terminal clients must show after each step.
The wire payloads come from the helpers below, so every script spells a
receipt, a pickup or a stop's error the same way. Their shapes are the
recorded ones (``streams/queued-absorbed``, ``queued-absorbed-queuer`` and
``stop-mid-turn``); the error texts are the backend's own
(``core/pending_prompt_queue.py``), which ``Nymeria/tests/
test_cli_queue_scripts.py`` checks.

The expectations are the spec, not a recording: they say what is right.
Both readers hold the clients to them (``queues`` section of
``conformance/cli/README.md``). From the repository root::

    python3 conformance/cli/queues/tools/build.py           # write
    python3 conformance/cli/queues/tools/build.py --check   # exit 1 when a file differs
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

QUEUES = Path(__file__).resolve().parents[1]
THREAD = "thread-1"

# Wire payloads.

RESTORED_CONTENT = "Turn stopped; this queued message was returned to you unprocessed."
WITHDRAWN_CONTENT = "Queued prompt withdrawn."


def took(turn: str = "turn-1") -> dict[str, Any]:
    """The request took the thread: its turn starts."""

    return {"type": "turn_started", "turn_id": turn, "thread_id": THREAD, "seq": 1}


def waiting() -> dict[str, Any]:
    return {
        "type": "queued",
        "content": "Waiting for current turn to halt...",
        "holder": "user",
        "held_seconds": 1.6,
        "thread_id": THREAD,
    }


def receipt(prompt_id: str, queue_thread: str = THREAD) -> list[dict[str, Any]]:
    """The backend queued the request behind the running turn."""

    return [
        waiting(),
        {
            "type": "prompt_queued",
            "prompt_id": prompt_id,
            "queue_thread_id": queue_thread,
            "position": 1,
            "holder": "user",
            "held_seconds": 1.6,
            "source": "user",
            "thread_id": THREAD,
        },
    ]


def halted(count: int) -> dict[str, Any]:
    return {"type": "turn_halted", "reason": "pending_prompts", "count": count, "thread_id": THREAD}


def injected(*prompts: tuple[str, str]) -> dict[str, Any]:
    """A turn absorbed these ``(prompt_id, text)`` user messages."""

    return {
        "type": "prompt_injected",
        "batch_id": "batch-1",
        "count": len(prompts),
        "prompt_ids": [prompt_id for prompt_id, _ in prompts],
        "sources": ["user" for _ in prompts],
        "prompts": [
            {
                "position": index + 1,
                "total": len(prompts),
                "prompt_id": prompt_id,
                "source": "user",
                "source_label": "default",
                "user_id": "user-1",
                "text": text,
            }
            for index, (prompt_id, text) in enumerate(prompts)
        ],
        "thread_id": THREAD,
    }


def absorbed() -> dict[str, Any]:
    return {"type": "prompt_absorbed", "thread_id": THREAD}


def response(text: str) -> dict[str, Any]:
    return {"type": "response", "content": text, "thread_id": THREAD}


def done() -> dict[str, Any]:
    return {"type": "done", "thread_id": THREAD}


def error(code: str, content: str) -> dict[str, Any]:
    return {"type": "error", "code": code, "content": content, "thread_id": THREAD}


def restored() -> dict[str, Any]:
    return error("restored", RESTORED_CONTENT)


def cancelled() -> dict[str, Any]:
    return error("cancelled", "Operation was cancelled.")


def withdrawn() -> dict[str, Any]:
    return error("withdrawn", WITHDRAWN_CONTENT)


# Steps.


def submit(text: str, expect: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    return _step({"do": "submit", "text": text, **extra}, expect)


def stream(of: str, *events: dict[str, Any], end: bool = False, expect: dict[str, Any] | None = None) -> dict[str, Any]:
    step: dict[str, Any] = {"do": "stream", "of": of, "events": list(events)}
    if end:
        step["end"] = True
    return _step(step, expect)


def stop(expect: dict[str, Any] | None = None) -> dict[str, Any]:
    return _step({"do": "stop"}, expect)


def stop_answer(
    restored_prompts: list[tuple[str, str]] | None = None,
    *,
    idle: bool = False,
    fails: bool = False,
    expect: dict[str, Any] | None = None,
) -> dict[str, Any]:
    step: dict[str, Any] = {"do": "stop_answer"}
    if fails:
        step["fails"] = True
    else:
        step["status"] = "idle" if idle else "stopping"
        step["restored"] = [
            {"prompt_id": prompt_id, "text": text} for prompt_id, text in restored_prompts or []
        ]
    return _step(step, expect)


def withdraw_answer(prompt_id: str, answer: str, expect: dict[str, Any] | None = None) -> dict[str, Any]:
    assert answer in {"withdrawn", "not_queued", "fails"}
    return _step({"do": "withdraw_answer", "prompt_id": prompt_id, "answer": answer}, expect)


def recall(expect: dict[str, Any] | None = None) -> dict[str, Any]:
    return _step({"do": "recall"}, expect)


def switch(thread: str, expect: dict[str, Any] | None = None) -> dict[str, Any]:
    return _step({"do": "switch", "thread": thread}, expect)


def _step(step: dict[str, Any], expect: dict[str, Any] | None) -> dict[str, Any]:
    if expect:
        step["expect"] = expect
    return step


# Expectation pieces.


def turn(text: str) -> dict[str, Any]:
    return {"turn": text}


def steer(text: str) -> dict[str, Any]:
    return {"steer": text}


def withdraw(prompt_id: str, thread: str = THREAD) -> dict[str, Any]:
    return {"withdraw": {"prompt_id": prompt_id, "thread": thread}}


def stop_request(thread: str = THREAD) -> dict[str, Any]:
    return {"stop": thread}


def info(text: str) -> list[str]:
    return ["info", text]


def warning(text: str) -> list[str]:
    return ["warning", text]


def returned_because(reason: str) -> list[str]:
    return warning(f"Message returned to the composer: {reason}")


STOPPED = "the turn was stopped."
TURN_ENDED = "the turn ended before it could pick it up."
UNCONFIRMED = "the turn ended without confirming it was delivered. Check the thread before resending."
DROPPED = "the connection dropped before the backend confirmed it. Check the thread before resending."
ELSEWHERE = (
    "A queued message was picked up by a turn this terminal is not showing. The reply is in the thread."
)


# Where the Python client breaks a rule these scripts hold, its value is a
# ``python`` override and ``defect`` says what is wrong (both clients' readers
# check the override still differs, so a fix shows up as a failing check).
LOST_REASON = (
    "A message that comes back while Down is gathering the queue loses its reason, "
    "so a warning to check the thread before resending is never shown."
)
RETURNED_TWICE = (
    "A stop's answer and a stream that dropped before its receipt both return the "
    "same message: it reaches the composer twice."
)
SENT_INTO_A_STOPPING_TURN = (
    "A late turn shown while the stop sent for it is out takes new messages into "
    "the turn being stopped."
)


def stop_requested(count: int) -> list[str]:
    if not count:
        return info("Stop requested.")
    noun = "message" if count == 1 else "messages"
    return info(f"Stop requested; {count} queued {noun} returned to the composer.")


def opening(*, steered: str = "second") -> list[dict[str, Any]]:
    """The turn for "first" runs and holds the thread; ``steered`` is sent into it."""

    return [
        submit("first", {"requests": [turn("first")], "busy": True}),
        stream("first", took(), response("Working on it. ")),
        submit(steered, {"requests": [steer(steered)], "panel": [steered]}),
    ]


ATTACHED = {"attachments": True}


def scripts() -> list[dict[str, Any]]:
    return [
        {
            "id": "absorbed-at-a-boundary",
            "description": "A message sent mid-turn is picked up at the next tool boundary.",
            "behaviors": ["Q1", "Q2"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1"), expect={"panel": ["second"]}),
                # Its own stream says a turn has it: still listed until the
                # turn on screen shows it.
                stream("second", injected(("p1", "second")), expect={"panel": ["second"]}),
                stream("first", halted(1), injected(("p1", "second")), expect={"panel": []}),
                stream("second", response("Second handled."), absorbed(), done(), end=True),
                stream("first", response("Second handled."), done(), end=True, expect={"panel": [], "busy": False}),
            ],
        },
        {
            "id": "picked-up-before-the-receipt",
            "description": "The turn on screen shows a message picked up before that message's own receipt arrives: the receipt settles it, with no notice.",
            "behaviors": ["Q2"],
            "steps": [
                *opening(),
                stream("first", halted(1), injected(("p1", "second")), expect={"panel": ["second"]}),
                stream("second", *receipt("p1"), expect={"panel": []}),
                stream("second", injected(("p1", "second")), absorbed(), done(), end=True),
                stream("first", response("Second handled."), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "two-quick-messages",
            "description": "The second of two quick messages waits here until the first is answered.",
            "behaviors": ["Q3"],
            "steps": [
                *opening(),
                submit("third", {"panel": ["second", "third"]}),
                stream("second", *receipt("p1"), expect={"requests": [steer("third")], "panel": ["second", "third"]}),
                stream("third", *receipt("p2")),
                stream(
                    "first",
                    halted(2),
                    injected(("p1", "second"), ("p2", "third")),
                    expect={"panel": []},
                ),
                stream("second", injected(("p1", "second"), ("p2", "third")), absorbed(), done(), end=True),
                stream("third", injected(("p1", "second"), ("p2", "third")), absorbed(), done(), end=True),
                stream("first", response("Both handled."), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "typed-before-the-turn-holds-the-thread",
            "description": "A message typed before the turn on screen showed it holds the thread runs as the next turn.",
            "behaviors": ["Q1"],
            "steps": [
                submit("first", {"requests": [turn("first")]}),
                submit("second", {"panel": ["second"]}),
                # The proof arriving later does not send it into the turn.
                stream("first", took(), expect={"panel": ["second"]}),
                stream("first", response("First done."), done(), end=True, expect={"requests": [turn("second")], "panel": []}),
                stream("second", took("turn-2"), response("Second done."), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "message-becomes-its-own-turn",
            "description": "A message that arrives past the last drain takes the thread and renders after the turn on screen.",
            "behaviors": ["Q5"],
            "steps": [
                *opening(),
                stream("first", response("First done."), done(), end=True, expect={"busy": True, "panel": ["second"]}),
                stream("second", waiting(), took("turn-2"), expect={"rendered": ["second"], "panel": [], "busy": True}),
                stream("second", response("Second reply."), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "stranded-withdrawn",
            "description": "The turn ends with an older message still queued: it is withdrawn and returned once.",
            "behaviors": ["Q6"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1")),
                stream(
                    "first",
                    response("First done."),
                    done(),
                    end=True,
                    expect={"requests": [withdraw("p1")], "busy": True, "panel": ["second"]},
                ),
                withdraw_answer(
                    "p1",
                    "withdrawn",
                    {"returned": [["second"]], "notices": [returned_because(TURN_ENDED)], "panel": [], "busy": False},
                ),
                stream("second", withdrawn(), done(), end=True),
            ],
        },
        {
            "id": "stranded-withdrawn-stream-first",
            "description": "The stranded message's own stream reports the withdrawal before its answer: the text comes back once.",
            "behaviors": ["Q6"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1")),
                stream(
                    "first",
                    response("First done."),
                    done(),
                    end=True,
                    expect={"requests": [withdraw("p1")], "busy": True, "panel": ["second"]},
                ),
                stream(
                    "second",
                    withdrawn(),
                    done(),
                    end=True,
                    expect={"returned": [["second"]], "notices": [returned_because(WITHDRAWN_CONTENT)], "panel": []},
                ),
                withdraw_answer("p1", "withdrawn", {"notices": [returned_because(TURN_ENDED)], "busy": False}),
            ],
        },
        {
            "id": "stranded-not-queued",
            "description": "A withdrawal answered not queued returns nothing; the message's own stream says it took the thread.",
            "behaviors": ["Q6", "S6"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1")),
                stream("first", done(), end=True, expect={"requests": [withdraw("p1")]}),
                withdraw_answer("p1", "not_queued", {"busy": True, "panel": ["second"]}),
                stream("second", took("turn-2"), expect={"rendered": ["second"], "panel": []}),
                stream("second", response("Second reply."), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "stranded-unreachable",
            "description": "A withdrawal that cannot be confirmed returns the text with a warning to check the thread.",
            "behaviors": ["Q6"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1")),
                stream("first", done(), end=True, expect={"requests": [withdraw("p1")]}),
                withdraw_answer(
                    "p1",
                    "fails",
                    {"returned": [["second"]], "notices": [returned_because(UNCONFIRMED)], "busy": False},
                ),
                stream("second", end=True),
            ],
        },
        {
            "id": "stop-answer-first",
            "description": "A stop returns a sent and a local message once each when its answer comes before the restore on the message's stream; repeats are swallowed.",
            "behaviors": ["S1"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1")),
                submit("third", {"panel": ["second", "third"]}, typed="third @notes.txt", **ATTACHED),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stop(),
                stop_answer(
                    [("p1", "second")],
                    expect={"returned": [["second", "third @notes.txt"]], "notices": [stop_requested(2)], "panel": []},
                ),
                stream("second", restored(), done(), end=True),
                stream("first", cancelled(), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "stop-restore-first",
            "description": "The message's own stream reports the restore before the stop's answer: the answer returns it, once.",
            "behaviors": ["S1"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1")),
                submit("third", {"panel": ["second", "third"]}, typed="third @notes.txt", **ATTACHED),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stream("second", restored(), done(), end=True, expect={"panel": ["third"]}),
                stop_answer(
                    [("p1", "second")],
                    expect={"returned": [["second", "third @notes.txt"]], "notices": [stop_requested(2)], "panel": []},
                ),
                stream("first", cancelled(), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "stop-before-the-receipt",
            "description": "The stop's answer names a message whose receipt is still on the wire; the receipt settles it later.",
            "behaviors": ["S1"],
            "steps": [
                *opening(),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stop_answer(
                    [("p9", "second")],
                    expect={"returned": [["second"]], "notices": [stop_requested(1)], "panel": ["second"]},
                ),
                stream("second", *receipt("p9"), expect={"panel": []}),
                stream("second", restored(), done(), end=True),
                stream("first", cancelled(), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "stop-without-a-receipt",
            "description": "The stop finds nothing queued and the message's stream closes with no receipt: it comes back with a warning.",
            "behaviors": ["S1", "Q7"],
            "steps": [
                *opening(),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stop_answer([], expect={"notices": [stop_requested(0)], "panel": ["second"]}),
                stream("first", cancelled(), done(), end=True, expect={"busy": True}),
                stream(
                    "second",
                    end=True,
                    expect={"returned": [["second"]], "notices": [returned_because(DROPPED)], "busy": False, "panel": []},
                ),
            ],
        },
        {
            "id": "stop-answer-before-a-lost-receipt",
            "description": "A stop's answer returns a message whose stream then drops before its receipt: it comes back once.",
            "behaviors": ["S1", "Q7"],
            "steps": [
                *opening(),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stop_answer(
                    [("p1", "second")],
                    expect={"returned": [["second"]], "notices": [stop_requested(1)], "panel": ["second"]},
                ),
                stream(
                    "second",
                    end=True,
                    expect={
                        "panel": [],
                        "python": {"returned": [["second"]], "notices": [returned_because(DROPPED)]},
                        "defect": RETURNED_TWICE,
                    },
                ),
                stream("first", cancelled(), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "lost-receipt-before-the-stop-answer",
            "description": "A message's stream drops before its receipt, then the stop's answer names it: it comes back once.",
            "behaviors": ["S1", "Q7"],
            "steps": [
                *opening(),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stream(
                    "second",
                    end=True,
                    expect={"returned": [["second"]], "notices": [returned_because(DROPPED)], "panel": []},
                ),
                stop_answer(
                    [("p1", "second")],
                    expect={
                        "notices": [stop_requested(0)],
                        "python": {"returned": [["second"]], "notices": [stop_requested(1)]},
                        "defect": RETURNED_TWICE,
                    },
                ),
                stream("first", cancelled(), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "late-turn-after-stop",
            "description": "A message that reaches the free thread after the stop is stopped too, never shown, and returned.",
            "behaviors": ["S2"],
            "steps": [
                *opening(),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stop_answer([], expect={"notices": [stop_requested(0)]}),
                stream("first", cancelled(), done(), end=True, expect={"busy": True}),
                stream("second", waiting(), took("turn-2"), expect={"requests": [stop_request()], "busy": True, "rendered": []}),
                stream("second", cancelled(), expect={"returned": [["second"]], "notices": [returned_because(STOPPED)]}),
                stream("second", done(), end=True, expect={"busy": False, "panel": []}),
                stop_answer([]),
            ],
        },
        {
            "id": "late-turn-that-ran",
            "description": "A late turn that produced output before its stop arrived is shown, not returned.",
            "behaviors": ["S2"],
            "steps": [
                *opening(),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stop_answer([], expect={"notices": [stop_requested(0)]}),
                stream("first", cancelled(), done(), end=True),
                stream("second", waiting(), took("turn-2"), expect={"requests": [stop_request()]}),
                stream("second", response("Ran anyway. "), expect={"rendered": ["second"], "panel": []}),
                stream("second", cancelled(), done(), end=True, expect={"busy": False}),
                stop_answer([]),
            ],
        },
        {
            "id": "typed-while-a-late-turn-shows",
            "description": "A message typed while a late turn is shown and its stop is out waits; it is not sent into that turn.",
            "behaviors": ["S2"],
            "steps": [
                *opening(),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stop_answer([], expect={"notices": [stop_requested(0)]}),
                stream("first", cancelled(), done(), end=True),
                stream("second", waiting(), took("turn-2"), expect={"requests": [stop_request()]}),
                stream("second", response("Ran anyway. "), expect={"rendered": ["second"], "panel": []}),
                submit(
                    "third",
                    {
                        "panel": ["third"],
                        "python": {"requests": [steer("third")]},
                        "defect": SENT_INTO_A_STOPPING_TURN,
                    },
                ),
            ],
        },
        {
            "id": "recall-partial-failure",
            "description": "Down withdraws what the backend holds, oldest first; one it cannot reach stays queued and is said.",
            "behaviors": ["S3"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1")),
                submit("third", {"requests": [steer("third")]}),
                stream("third", *receipt("p2")),
                submit("@notes fourth", {"panel": ["second", "third", "@notes fourth"]}),
                recall({"requests": [withdraw("p1")], "notices": [info("Taking queued messages back...")]}),
                withdraw_answer("p1", "withdrawn", {"requests": [withdraw("p2")]}),
                withdraw_answer(
                    "p2",
                    "fails",
                    {
                        "returned": [["second", "@notes fourth"]],
                        "notices": [
                            warning(
                                "2 queued messages returned to the composer. Could not reach the backend "
                                "to take a queued message back; it is still queued."
                            )
                        ],
                        "panel": ["third"],
                    },
                ),
                stream("second", withdrawn(), done(), end=True),
                stream("first", halted(1), injected(("p2", "third")), expect={"panel": []}),
                stream("third", injected(("p2", "third")), absorbed(), done(), end=True),
                stream("first", response("Third handled."), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "recall-racing-a-stop",
            "description": "A stop pressed while a recall's withdrawal is out returns the whole queue, in order, once.",
            "behaviors": ["S1", "S3"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1")),
                submit("@notes third", {"panel": ["second", "@notes third"]}),
                recall({"requests": [withdraw("p1")], "notices": [info("Taking queued messages back...")]}),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stream("second", restored(), done(), end=True, expect={"panel": ["@notes third"]}),
                withdraw_answer(
                    "p1",
                    "not_queued",
                    {"notices": [info("The running turn has already taken what was queued.")]},
                ),
                stop_answer(
                    [("p1", "second")],
                    expect={"returned": [["second", "@notes third"]], "notices": [stop_requested(2)], "panel": []},
                ),
                stream("first", cancelled(), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "observer-lost-during-a-recall",
            "description": "A message whose stream drops while Down waits for its receipt comes back with the recall, and with its warning.",
            "behaviors": ["S3", "Q7"],
            "steps": [
                *opening(),
                recall({"notices": [info("Taking queued messages back...")]}),
                stream(
                    "second",
                    end=True,
                    expect={
                        "returned": [["second"]],
                        "notices": [info("1 queued message returned to the composer."), returned_because(DROPPED)],
                        "panel": [],
                        "python": {"notices": [info("1 queued message returned to the composer.")]},
                        "defect": LOST_REASON,
                    },
                ),
                stream("first", done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "recall-across-a-rendered-turn",
            "description": "A message refused while Down is out comes back with the recall, though a turn rendered meanwhile.",
            "behaviors": ["S3", "Q5"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1")),
                submit("third", {"requests": [steer("third")]}),
                recall({"requests": [withdraw("p1")], "notices": [info("Taking queued messages back...")]}),
                stream("third", error("rejected", "Refused."), done(), end=True, expect={"panel": ["second"]}),
                stream("second", took("turn-2")),
                stream("first", response("First done."), done(), end=True, expect={"rendered": ["second"]}),
                withdraw_answer(
                    "p1",
                    "not_queued",
                    {
                        "returned": [["third"]],
                        "notices": [
                            info("1 queued message returned to the composer."),
                            returned_because("Refused."),
                        ],
                        "python": {"notices": [info("1 queued message returned to the composer.")]},
                        "defect": LOST_REASON,
                    },
                ),
                stream("second", response("Second reply."), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "observer-lost-after-receipt",
            "description": "A message whose stream drops after its receipt stays listed: the turn on screen still shows it picked up.",
            "behaviors": ["Q7"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1"), end=True, expect={"panel": ["second"]}),
                stream("first", halted(1), injected(("p1", "second")), expect={"panel": []}),
                stream("first", response("Second handled."), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "observer-lost-then-turn-ends",
            "description": "A message whose stream dropped after its receipt is taken back when the turn ends without it; not queued any more, it comes back unconfirmed.",
            "behaviors": ["Q6", "Q7"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1"), end=True, expect={"panel": ["second"]}),
                stream("first", done(), end=True, expect={"requests": [withdraw("p1")]}),
                withdraw_answer(
                    "p1",
                    "not_queued",
                    {"returned": [["second"]], "notices": [returned_because(UNCONFIRMED)], "busy": False},
                ),
            ],
        },
        {
            "id": "observer-lost-without-receipt",
            "description": "A message whose stream drops before any receipt comes back with a warning.",
            "behaviors": ["Q7"],
            "steps": [
                *opening(),
                stream(
                    "second",
                    end=True,
                    expect={"returned": [["second"]], "notices": [returned_because(DROPPED)], "panel": []},
                ),
                stream("first", done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "picked-up-out-of-sight",
            "description": "A message picked up by a turn this terminal is not showing leaves the panel with a notice, not back to the composer.",
            "behaviors": ["Q8"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1")),
                stream(
                    "second",
                    injected(("p1", "second")),
                    response("Mirrored."),
                    absorbed(),
                    done(),
                    end=True,
                    expect={"panel": ["second"]},
                ),
                stream("first", done(), end=True, expect={"notices": [warning(ELSEWHERE)], "panel": [], "busy": False}),
            ],
        },
        {
            "id": "attachment-holds-the-line",
            "description": "A message with a file waits here, holds what is typed behind it, and runs as its own turn.",
            "behaviors": ["Q4"],
            "steps": [
                submit("first", {"requests": [turn("first")]}),
                stream("first", took()),
                submit("look at this", {"panel": ["look at this"]}, typed="look at this @notes.txt", **ATTACHED),
                submit("and compare them", {"panel": ["look at this", "and compare them"]}),
                stream(
                    "first",
                    response("First done."),
                    done(),
                    end=True,
                    expect={"requests": [turn("look at this")], "panel": ["and compare them"]},
                ),
                stream(
                    "look at this",
                    took("turn-2"),
                    response("Looked."),
                    done(),
                    end=True,
                    expect={"requests": [turn("and compare them")], "panel": []},
                ),
                stream("and compare them", took("turn-3"), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "mention-waits",
            "description": "A message with a leading @ (it may go to another thread) waits here and runs as its own turn.",
            "behaviors": ["Q4"],
            "steps": [
                submit("first", {"requests": [turn("first")]}),
                stream("first", took()),
                submit("@helper summarize the logs", {"panel": ["@helper summarize the logs"]}),
                stream("first", done(), end=True, expect={"requests": [turn("@helper summarize the logs")], "panel": []}),
            ],
        },
        {
            "id": "other-clients-prompts-in-the-stop",
            "description": "A stop's answer hands back the prompts other clients had queued too.",
            "behaviors": ["S1"],
            "steps": [
                submit("first", {"requests": [turn("first")]}),
                stream("first", took()),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stop_answer(
                    [("desktop-1", "from the phone")],
                    expect={"returned": [["from the phone"]], "notices": [stop_requested(1)]},
                ),
                stream("first", cancelled(), done(), end=True, expect={"busy": False}),
            ],
        },
        {
            "id": "thread-switch-with-messages-outstanding",
            "description": "A thread switch with a sent message queued and a local one waiting.",
            "behaviors": ["Q1"],
            "steps": [
                *opening(),
                stream("second", *receipt("p1")),
                submit("@notes third", {"panel": ["second", "@notes third"]}),
                switch(
                    "thread-2",
                    {
                        "panel": ["second", "@notes third"],
                        "rust": {
                            "returned": [["@notes third"]],
                            "notices": [
                                info("1 queued message returned to the composer."),
                                info(
                                    "1 queued message stays with the turn on the thread left; its reply will "
                                    "be in that thread."
                                ),
                            ],
                            "panel": [],
                            "busy": False,
                        },
                        "deviation": "D106",
                    },
                ),
            ],
        },
        {
            "id": "failed-turn-with-messages-waiting",
            "description": "A turn that fails with a message waiting here.",
            "behaviors": ["Q4"],
            "steps": [
                submit("first", {"requests": [turn("first")]}),
                stream("first", took()),
                submit("@notes later", {"panel": ["@notes later"]}),
                stream(
                    "first",
                    error("provider_error", "Model unavailable."),
                    done(),
                    end=True,
                    expect={
                        "requests": [turn("@notes later")],
                        "rust": {
                            "requests": [],
                            "returned": [["@notes later"]],
                            "notices": [info("1 queued message returned to the composer.")],
                            "busy": False,
                        },
                        "deviation": "D72",
                    },
                ),
            ],
        },
        {
            "id": "typed-after-the-stop-answered",
            "description": "A message typed after the stop answered, while the stopped turn winds down.",
            "behaviors": ["S1"],
            "steps": [
                submit("first", {"requests": [turn("first")]}),
                stream("first", took()),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stop_answer([], expect={"notices": [stop_requested(0)]}),
                submit("new plan", {"panel": ["new plan"]}),
                stream(
                    "first",
                    cancelled(),
                    done(),
                    end=True,
                    expect={
                        "requests": [turn("new plan")],
                        "rust": {
                            "requests": [],
                            "returned": [["new plan"]],
                            "notices": [info("1 queued message returned to the composer.")],
                            "busy": False,
                        },
                        "deviation": "D72",
                    },
                ),
            ],
        },
        {
            "id": "stop-before-the-turn-took-the-thread",
            "description": "A stop that found nothing running because the request had not taken the thread yet.",
            "behaviors": ["S1"],
            "steps": [
                submit("first", {"requests": [turn("first")], "busy": True}),
                stop({"requests": [stop_request()], "notices": [info("Stopping...")]}),
                stop_answer(
                    idle=True,
                    expect={
                        "notices": [info("Nothing is running on this thread.")],
                        "rust": {"notices": [stop_requested(0)]},
                        "deviation": "D74",
                    },
                ),
                # Queued behind another turn: stopping now would stop that one.
                stream("first", *receipt("p1")),
                stream(
                    "first",
                    took(),
                    expect={
                        "rust": {"requests": [stop_request()], "notices": [info("Stopping...")]},
                        "deviation": "D74",
                    },
                ),
            ],
        },
        {
            "id": "queued-only-request-withdrawn",
            "description": "Ctrl+C while this client's request is only queued behind another client's turn withdraws it from its queue thread; that turn keeps running.",
            "behaviors": ["S5"],
            "client": "rust",
            "deviation": "D107",
            "steps": [
                submit("@helper summarize the logs", {"requests": [turn("@helper summarize the logs")]}),
                stream(
                    "@helper summarize the logs",
                    {
                        "type": "dispatched",
                        "target_thread_id": "thread-2",
                        "title": "helper",
                        "original_thread_id": THREAD,
                        "matched_ref": "helper",
                        "thread_id": THREAD,
                    },
                    *receipt("p7", "thread-2"),
                    expect={"busy": True},
                ),
                submit("then this", {"panel": ["then this"]}),
                stop(
                    {
                        "requests": [withdraw("p7", "thread-2")],
                        "notices": [info("Taking the message back out of the queue...")],
                    }
                ),
                stop(),
                withdraw_answer(
                    "p7",
                    "withdrawn",
                    {
                        "returned": [["@helper summarize the logs", "then this"]],
                        "notices": [
                            info(
                                "Taken back out of the queue; 2 messages returned to the composer. The turn "
                                "ahead of it keeps running."
                            )
                        ],
                        "panel": [],
                    },
                ),
                stream("@helper summarize the logs", withdrawn(), done(), end=True, expect={"busy": False}),
            ],
        },
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare instead of writing")
    args = parser.parse_args()
    built = {script["id"]: script for script in scripts()}
    assert len(built) == len(scripts()), "duplicate script ids"
    differ = []
    for script_id, script in built.items():
        path = QUEUES / f"{script_id}.json"
        text = json.dumps(script, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                differ.append(path.name)
        else:
            path.write_text(text, encoding="utf-8")
    stale = sorted(path.name for path in QUEUES.glob("*.json") if path.stem not in built)
    if args.check:
        for name in differ + stale:
            print(f"differs: {name}", file=sys.stderr)
        return 1 if differ or stale else 0
    for name in stale:
        print(f"no longer built (remove it): {name}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
