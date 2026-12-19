"""Random event streams through the Python client, for `tests/differential.rs`.

Writes `cases.json` beside this file: seeded random streams (well-formed and
not, events out of order, wrong value types), each replayed through the Python
client's live path by the conformance exporter (`export_async`: the real
transport behind an in-memory HTTP server, then the reducer) with the
projection digest after the start, after every payload and at the end. No
network is involved. The Rust test replays the same payloads and compares.

The streams leave out what a registered deviation already makes differ:
characters that cleaning changes (D54), payloads that are not objects, lists
or objects where text is expected, and figures beyond 64 bits (D55). Events
that reach a settled entry (D56) are generated; the Rust test stops
comparing a stream there.

Regenerate from the repository root after a reducer change on either side:

    python3 nymeria-cli/crates/nym-core/tests/differential/generate.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[4]
sys.path.insert(0, str(REPO_ROOT / "conformance" / "cli" / "tools"))

from exporter import Fixture, StreamLine, export_async  # noqa: E402

OUT = HERE / "cases.json"
SEED = 20261219
CASES = 160
THREAD = "thread-1"

WORDS = [
    "alpha",
    "beta",
    "the",
    "reply",
    "tool",
    "ok",
    "done",
    "x",
    "##",
    "- item",
    "`code`",
    "\n",
    " ",
    "日本",
    "é",
]


class Gen:
    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.seq = 0
        self.tools: list[tuple[str, str]] = []

    def text(self, n: int = 4) -> str:
        return "".join(self.rng.choice(WORDS) for _ in range(self.rng.randint(0, n)))

    def wrong(self, value):
        """Usually the value, sometimes a scalar of the wrong type."""
        if self.rng.random() < 0.06:
            return self.rng.choice([None, 0, 1, 2.5, True, False, "", "7"])
        return value

    def tool_id(self) -> str:
        return self.rng.choice(["t1", "t2", "t3", "", "t1"])

    def name(self) -> str:
        return self.rng.choice(["bash_execute", "file_read", "bash_execute", "web", ""])

    def event(self) -> dict:
        r, t, w = self.rng, self.text, self.wrong
        kinds = {
            "llm_call_started": 3,
            "thinking": 4,
            "thinking_update": 2,
            "response": 8,
            "tool_call_delta": 2,
            "tool_call": 5,
            "tool_result": 5,
            "workspace_artifact": 2,
            "context_usage": 2,
            "compacting": 1,
            "compacted": 1,
            "context_attached": 1,
            "iteration_limit": 1,
            "turn_rewound": 1,
            "task_started": 1,
            "task_completed": 1,
            "tool_reload": 1,
            "dispatched": 1,
            "queued": 1,
            "provider_fallback": 1,
            "fallback_hold_reclaimed": 1,
            "provider_retry": 1,
            "error": 2,
            "done": 2,
            "prompt_queued": 1,
            "prompt_injected": 2,
            "prompt_absorbed": 1,
            "turn_halted": 1,
            "notice": 2,
            "unknown": 1,
            "turn_started": 1,
            "hook_approval": 1,
            "cli_config": 1,
            "turn_attach": 1,
            "turn_resumed": 1,
        }
        kind = r.choices(list(kinds), weights=list(kinds.values()))[0]
        if kind == "llm_call_started":
            return {"type": kind, "model": w("m1"), "reasoning": w(r.random() < 0.5)}
        if kind == "thinking":
            return {"type": kind, "content": w(t())}
        if kind == "thinking_update":
            return {"type": "thinking", "content": w(t()), "update": w(True)}
        if kind == "response":
            return {"type": kind, "content": w(t())}
        if kind == "tool_call_delta":
            return {"type": kind}
        if kind == "tool_call":
            tid, nm = self.tool_id(), self.name()
            self.tools.append((tid, nm))
            return {
                "type": kind,
                "id": w(tid),
                "name": w(nm),
                "args": {"command": t(2), "n": r.randint(0, 3)},
            }
        if kind == "tool_result":
            known = self.tools and r.random() < 0.8
            tid, nm = r.choice(self.tools) if known else (self.tool_id(), self.name())
            d = {
                "type": kind,
                "name": w(nm),
                "result": w(t()),
                "status": w(
                    r.choice(["success", "error", "failed", "weird", "cancelled", "running"])
                ),
                "duration_ms": w(r.randint(0, 99)),
            }
            if r.random() < 0.8:
                d["id"] = w(tid)
            return d
        if kind == "workspace_artifact":
            tid, nm = r.choice(self.tools) if self.tools else ("t1", "bash_execute")
            d = {
                "type": kind,
                "path": w(r.choice(["/w/a.txt", "/w/b/", "", "rel/c.png"])),
                "artifact": {
                    "name": r.choice(["", "n.txt"]),
                    "mime_type": "text/plain",
                    "size_bytes": w(12),
                },
            }
            if r.random() < 0.5:
                d["tool_call_id"] = w(tid)
            else:
                d["tool_name"] = w(nm)
            return d
        if kind == "context_usage":
            d = {
                "type": kind,
                "total_tokens": w(r.randint(-5, 900)),
                "context_limit": 1000,
                "usage_percentage": w(4.8),
                "model": w("m1"),
            }
            if r.random() < 0.2:
                d["dispatched_to"] = {"thread_id": "thread-2"}
            return d
        if kind == "compacting":
            return {"type": kind, "message": w(t())}
        if kind == "compacted":
            if r.random() < 0.3:
                return {
                    "type": "compact_result",
                    "result": {
                        "summary": t(),
                        "messages_removed": w(3),
                        "auto_resumed": w(r.random() < 0.5),
                    },
                }
            return {
                "type": kind,
                "summary": w(t()),
                "messages_removed": w(r.randint(0, 9)),
                "auto_resumed": w(r.random() < 0.5),
            }
        if kind == "context_attached":
            return {"type": kind, "summary": w(t())}
        if kind == "iteration_limit":
            return {"type": kind, "content": w(t()), "scope": "turn", "max_iterations": w(5)}
        if kind == "turn_rewound":
            return {
                "type": kind,
                "content": w(t()),
                "removed": w(2),
                "autonomous": w(r.random() < 0.4),
                "reason": "refusal",
            }
        if kind == "task_started":
            return {
                "type": kind,
                "task_id": "k1",
                "prompt": w(r.choice(["Work on TODO 7: tidy", "check  inbox", ""])),
                "todo_id": w(r.choice(["", "7"])),
            }
        if kind == "task_completed":
            return {
                "type": kind,
                "task_id": "k1",
                "content": w(t()),
                "error": w(r.random() < 0.3),
                "error_message": w(r.choice(["", "boom"])),
            }
        if kind == "tool_reload":
            return {
                "type": kind,
                "tools": ["a", "b"],
                "ttl": "turn",
                "ttl_seconds": w(60),
                "source": "skill",
                "skill_name": w(r.choice([None, "s"])),
                "reason": "r",
            }
        if kind == "dispatched":
            d = {
                "type": kind,
                "dispatched_to": {"thread_id": "thread-2", "title": r.choice(["Other", ""])},
            }
            if r.random() < 0.5:
                d["target_thread_id"] = w("thread-2-long-id")
            return d
        if kind == "queued":
            return {"type": kind, "content": w(t()), "holder": w("user"), "held_seconds": w(1.5)}
        if kind == "provider_fallback":
            return {
                "type": kind,
                "from_model": w("a"),
                "to_model": w("b"),
                "hold_seconds": w(r.choice([0, 30, 600, 7200])),
                "permanent": w(r.random() < 0.2),
                "reason": w(r.choice(["refusal", "", "overloaded"])),
                "http_status": w(r.choice([None, 529])),
                "rewound": w(r.random() < 0.3),
            }
        if kind == "fallback_hold_reclaimed":
            return {
                "type": kind,
                "outcome": w(r.choice(["ended", "offered"])),
                "from_model": "f",
                "to_model": "p",
                "expires_at": w(
                    r.choice(
                        [
                            "2026-12-19T10:05:00+10:00",
                            "2026-12-19T23:30Z",
                            "garbage",
                            "2026-12-19T10:05:00",
                        ]
                    )
                ),
                "permanent": w(False),
            }
        if kind == "provider_retry":
            return {
                "type": kind,
                "model": w("m"),
                "attempt": w(r.choice([0, 1, 2])),
                "max_retries": w(5),
                "reason": w(t(1)),
            }
        if kind == "error":
            return {
                "type": kind,
                "content": w(t()),
                "code": w(r.choice(["cancelled", "agent_runtime_error", ""])),
            }
        if kind == "done":
            d = {
                "type": kind,
                "model": w(r.choice(["m1", "m2", ""])),
                "status": w(r.choice(["complete", "cancelled", ""])),
                "context_stats": {
                    "input_tokens": w(r.randint(0, 50)),
                    "output_tokens": w(r.randint(0, 50)),
                    "turn_recorded": w(r.choice([True, False, None])),
                },
                "tool_call_count": w(r.randint(0, 3)),
            }
            if r.random() < 0.15:
                d["dispatched_to"] = {"thread_id": "thread-2"}
            return d
        if kind == "prompt_queued":
            return {"type": kind, "prompt_id": w(r.choice(["p1", "p2"]))}
        if kind == "prompt_injected":
            prompts = [
                {
                    "source": r.choice(["user", "job", "thread_reply", ""]),
                    "text": w(r.choice([t(), "[Job 4 finished]\nmore", ""])),
                    "prompt_id": r.choice(["p1", "p2", "p3"]),
                    "source_label": r.choice(["", "Job"]),
                }
                for _ in range(r.randint(0, 3))
            ]
            return {"type": kind, "prompts": prompts}
        if kind in (
            "prompt_absorbed",
            "tool_call_delta",
            "cli_config",
            "turn_attach",
            "turn_resumed",
        ):
            return {"type": kind}
        if kind == "turn_halted":
            return {"type": kind, "reason": "pending_prompts"}
        if kind == "notice":
            sub = r.choice(
                [
                    "output_truncated",
                    "hook_activity",
                    "auth_prompt",
                    "auth_prompt_resolved",
                    "auth_prompt_cancelled",
                    "ui_prompt",
                    "workflow_approval",
                    "workflow_approval_resolved",
                    "workflow_run_finished",
                    "image_input_unsupported",
                    "thinking_display_unsupported",
                    "response_refused",
                    "empty_turn",
                ]
            )
            return {
                "type": sub,
                "model": w("m"),
                "output_tokens": w(800),
                "produced_output": w(r.random() < 0.5),
                "name": w("h"),
                "status": w(r.choice(["ok", "failed", ""])),
                "detail": w(t(1)),
                "provider": w("gh"),
                "request_code": w("C1"),
                "prompt_id": w(r.choice(["p", ""])),
                "event_id": "e",
                "reason": w(r.choice(["cancelled", "link_expired", "x"])),
                "workflow_id": "wf",
                "run_id": w("r1"),
                "approved": w(True),
                "prompt": w(t(1)),
            }
        if kind == "unknown":
            return {"type": r.choice(["brand_new", "subagent_start", ""]), "content": t()}
        if kind == "turn_started":
            return {"type": kind, "turn_id": w("00000000000000000000000000000009")}
        if kind == "hook_approval":
            return {"type": kind, "prompt": t()}
        raise AssertionError(kind)

    def payload(self) -> str:
        r = self.rng
        if r.random() < 0.01:
            return r.choice(["not json", "null"])
        d = self.event()
        d["thread_id"] = THREAD if r.random() < 0.97 else "thread-9"
        if r.random() < 0.95:
            self.seq += 1
            d["seq"] = self.seq
        if r.random() < 0.02:
            inner = {k: v for k, v in d.items() if k not in ("type", "thread_id", "seq")}
            d = {"type": d["type"], "thread_id": d["thread_id"], "data": inner}
        return json.dumps(d, ensure_ascii=False)

    def case(self, index: int) -> dict:
        self.seq = 0
        self.tools = []
        payloads = []
        if self.rng.random() < 0.85:
            self.seq += 1
            payloads.append(
                json.dumps(
                    {
                        "type": "turn_started",
                        "turn_id": "00000000000000000000000000000001",
                        "thread_id": THREAD,
                        "seq": self.seq,
                    }
                )
            )
        payloads.extend(self.payload() for _ in range(self.rng.randint(0, 25)))
        return {"id": f"c{index:03}", "message": self.text(2) or "hi", "payloads": payloads}


async def replay(case: dict) -> dict:
    fixture = Fixture(
        path=HERE,
        meta={
            "id": case["id"],
            "request": {
                "body": {"message": case["message"], "thread_id": THREAD, "user_id": "default"}
            },
        },
        lines=tuple(StreamLine(raw=payload, delay_ms=0) for payload in case["payloads"]),
    )
    result = await export_async(fixture)
    from projection import digest

    return {
        **case,
        "start": result.start_digest,
        "lines": result.line_digests,
        "final": digest(result.final),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cases", type=int, default=CASES)
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args()
    gen = Gen(random.Random(args.seed))
    cases = [asyncio.run(replay(gen.case(index))) for index in range(args.cases)]
    # One case per line, so a regeneration diffs case by case.
    rows = ",\n".join(json.dumps(case, ensure_ascii=False, separators=(",", ":")) for case in cases)
    OUT.write_text(f'{{"seed":{args.seed},"cases":[\n{rows}\n]}}\n', encoding="utf-8")
    lines = sum(len(case["payloads"]) for case in cases)
    print(f"{OUT}: {len(cases)} cases, {lines} payloads")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
