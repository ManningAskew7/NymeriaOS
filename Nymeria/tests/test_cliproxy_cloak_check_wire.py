"""CLIProxy smoke test: the request-log wire proof.

Logs are synthesised from the request-log STRUCTURE (`=== SECTION ===` headers,
a `REQUEST BODY` JSON line, `API REQUEST N` with headers then `Body:`), with
placeholder text; no real log content is used.
"""

import copy
import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "tools" / "check_cliproxy_cloak.py"
SPEC = importlib.util.spec_from_file_location("check_cliproxy_cloak_wire", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
cloak = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cloak)


def billing(cch: str = "54031") -> dict:
    return {
        "type": "text",
        "text": f"x-anthropic-billing-header: cc_version=2.1.290.8f3; cc_entrypoint=cli; cch={cch};",
    }


def client_body() -> dict:
    return {
        "model": "claude-opus-5-5",
        "max_tokens": 1500,
        "system": [billing(), {"type": "text", "text": "SYSTEM-PROMPT"}],
        "tools": [{"name": "ready", "input_schema": {"type": "object", "properties": {}}}],
        "messages": [
            {"role": "user", "content": "FIRST-USER"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "THINK-1", "signature": "CAQSaaaa"},
                    {"type": "tool_use", "id": "toolu_1", "name": "ready", "input": {}},
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "R"}],
            },
        ],
        "thinking": {"type": "adaptive", "display": "summarized"},
    }


def faithful_upstream(client: dict) -> dict:
    """What an uncloaked, forwarding proxy sends: the v7.1.61 rewrites only."""
    up = copy.deepcopy(client)
    up["system"][0] = billing("a45d4")  # cch re-signed per request
    up["system"][-1]["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
    up["tools"][-1]["cache_control"] = {"type": "ephemeral"}
    first = up["messages"][0]
    first["content"] = [
        {"type": "text", "text": first["content"], "cache_control": {"type": "ephemeral"}}
    ]
    up["metadata"] = {"user_id": "{}"}
    return up


def make_log(client: dict, upstream: dict, *, version: str = "v8.0.29", attempts: int = 1) -> str:
    lines = [
        "=== REQUEST INFO ===",
        f"Version: {version}",
        "URL: /v1/messages",
        "",
        "=== HEADERS ===",
        "Content-Type: application/json",
        "",
        "=== REQUEST BODY ===",
        json.dumps(client),
        "",
    ]
    for attempt in range(1, attempts + 1):
        lines += [
            f"=== API REQUEST {attempt} ===",
            "Timestamp: 2026-10-15T00:00:00",
            "Upstream URL: https://api.anthropic.com/",
            "",
            "Headers:",
            "Authorization: <placeholder>",
            "",
            "Body:",
            json.dumps(upstream),
            "",
            f"=== API RESPONSE {attempt} ===",
            "Status: 200",
            "",
        ]
    lines += ["=== RESPONSE ===", "{}"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_request_log_sections_bodies_and_version_parse():
    client = client_body()
    upstream = faithful_upstream(client)
    sections = cloak.split_request_log(make_log(client, upstream, version="v7.1.61"))

    assert list(sections)[:4] == ["REQUEST INFO", "HEADERS", "REQUEST BODY", "API REQUEST 1"]
    assert cloak.request_log_version(sections) == "v7.1.61"
    assert cloak.section_json(sections["REQUEST BODY"]) == client
    # The upstream section starts with headers; only the JSON after Body: counts.
    assert cloak.section_json(sections["API REQUEST 1"]) == upstream


def test_a_log_ending_at_the_upstream_request_still_parses():
    # No response section yet (or an upstream failure logged without one): the
    # final section must not be lost.
    client = client_body()
    upstream = faithful_upstream(client)
    text = make_log(client, upstream).split("=== API RESPONSE 1 ===")[0]

    sections = cloak.split_request_log(text)

    assert list(sections)[-1] == "API REQUEST 1"
    assert cloak.section_json(sections["API REQUEST 1"]) == upstream


def test_section_json_returns_none_for_a_body_less_section():
    assert cloak.section_json("Timestamp: x\nHeaders:\nX: y\n") is None


# ---------------------------------------------------------------------------
# Diffing: the faithful baseline is clean, each cloak or drop rewrite is named
# ---------------------------------------------------------------------------


def test_faithful_forward_has_no_failures_despite_cch_and_cache_rewrites():
    client = client_body()
    diff = cloak.diff_wire_bodies(client, faithful_upstream(client))

    assert cloak.wire_failures(diff) == []
    assert diff.cch_resigned is True
    assert diff.system_identical is True
    assert diff.first_user_identical is True
    assert (diff.thinking_in, diff.thinking_out) == (1, 1)
    assert diff.cache_control_upstream == 3
    assert diff.upstream_extra_keys == ["metadata"]


def _drop_thinking(up: dict) -> None:
    up["messages"][1]["content"] = [
        b for b in up["messages"][1]["content"] if b["type"] != "thinking"
    ]


def _normalise_signature(up: dict) -> None:
    block = up["messages"][1]["content"][0]
    block["signature"] = block["signature"][:-1] + "b"


def _edit_thinking_text(up: dict) -> None:
    up["messages"][1]["content"][0]["thinking"] = "THINK-EDITED"


def _cloak_system(up: dict) -> None:
    up["system"] = [
        billing("00000"),
        {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
    ]


def _relocate_prompt(up: dict) -> None:
    up["messages"].insert(1, {"role": "system", "content": "SYSTEM-PROMPT"})


def _date_reminder(up: dict) -> None:
    up["messages"][0]["content"].insert(0, {"type": "text", "text": "<system-reminder>"})


def _rename_tools(up: dict) -> None:
    up["tools"][0]["name"] = "mcp__a1b2__c3d4_ready"


def _inject_context_management(up: dict) -> None:
    up["context_management"] = {"edits": [{"type": "clear_thinking_20251015"}]}


def _swap_model(up: dict) -> None:
    up["model"] = "claude-opus-4-8"


def _edit_system_text(up: dict) -> None:
    up["system"][1]["text"] = "SYSTEM-PROMPT-EDITED"


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (_drop_thinking, "thinking blocks: client 1, upstream 0"),
        (_normalise_signature, "signatures changed"),
        (_edit_thinking_text, "thinking text changed"),
        (_cloak_system, "Claude Code identity block present"),
        (_edit_system_text, "upstream system differs"),
        (_relocate_prompt, "role=system message(s) inserted"),
        (_date_reminder, "first user message rewritten"),
        (_rename_tools, "tool names changed"),
        (_inject_context_management, "proxy injected context_management"),
        (_swap_model, "upstream model"),
    ],
)
def test_each_rewrite_is_reported(mutate, expected):
    client = client_body()
    upstream = faithful_upstream(client)
    mutate(upstream)

    failures = cloak.wire_failures(cloak.diff_wire_bodies(client, upstream))

    assert len(failures) == 1, failures
    assert expected in failures[0]


def test_wire_failures_never_echo_message_text():
    client = client_body()
    upstream = faithful_upstream(client)
    _drop_thinking(upstream)
    _edit_system_text(upstream)
    _date_reminder(upstream)

    report = " ".join(cloak.wire_failures(cloak.diff_wire_bodies(client, upstream)))

    for text in ("SYSTEM-PROMPT", "FIRST-USER", "THINK-1", "CAQS"):
        assert text not in report


# ---------------------------------------------------------------------------
# Locating the probe's log
# ---------------------------------------------------------------------------


def _write(path: Path, text: str, mtime: float) -> Path:
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def test_find_request_log_picks_the_new_complete_messages_log(tmp_path: Path):
    now = time.time()
    tagged = make_log({"tag": "NEEDLE"}, {"x": 1})
    wanted = _write(tmp_path / "v1-messages-2026-10-15T100503-wanted00.log", tagged, now)
    # Each decoy sorts AHEAD of the wanted file (newer, or a later name at the
    # same mtime), so a locator missing any one filter returns the decoy.
    _write(tmp_path / "v1-messages-count_tokens-2026-10-15T100500-ct000000.log", tagged, now)
    _write(
        tmp_path / "v1-messages-2026-10-15T100501-partial0.log",
        "=== REQUEST BODY ===\nNEEDLE\n",
        now + 1,
    )
    _write(tmp_path / "v1-messages-2026-10-15T100502-other000.log", make_log({}, {}), now + 2)

    found = cloak.find_request_log(tmp_path, "NEEDLE", since=now - 1, timeout=0)

    assert found == wanted


def test_find_request_log_ignores_logs_from_before_the_probe(tmp_path: Path):
    now = time.time()
    tagged = make_log({"tag": "NEEDLE"}, {"x": 1})
    _write(tmp_path / "v1-messages-2026-10-15T100000-old00000.log", tagged, now - 600)

    assert cloak.find_request_log(tmp_path, "NEEDLE", since=now, timeout=0) is None


def test_find_request_log_times_out_to_none(tmp_path: Path):
    sleeps = []

    found = cloak.find_request_log(
        tmp_path, "NEEDLE", since=time.time(), timeout=0, sleep=sleeps.append
    )

    assert found is None
    assert sleeps == []  # a zero timeout never waits


def test_latest_request_log_version_reads_the_newest_header(tmp_path: Path):
    now = time.time()
    _write(
        tmp_path / "v1-messages-2026-10-15T100000-a0000000.log",
        make_log({}, {}, version="v7.1.61"),
        now - 60,
    )
    _write(
        tmp_path / "v1-messages-2026-10-15T100100-b0000000.log",
        make_log({}, {}, version="v8.0.29"),
        now,
    )

    assert cloak.latest_request_log_version(tmp_path) == "v8.0.29"


# ---------------------------------------------------------------------------
# End to end over a log directory
# ---------------------------------------------------------------------------


def _session(tag: str, sent_at: float):
    session = cloak.ReplaySession("claude-opus-5-5", "nonce", "SYSTEM", r1_body={})
    session.r2a_tag = tag
    session.r2a_sent_at = sent_at
    return session


def test_run_wire_proof_fails_on_a_dropping_proxy(tmp_path: Path):
    client = client_body()
    client["messages"][2]["content"][0]["content"] = "ref TAG123"
    upstream = faithful_upstream(client)
    _drop_thinking(upstream)
    now = time.time()
    _write(tmp_path / "v1-messages-2026-10-15T100000-c0000000.log", make_log(client, upstream), now)
    lines = []

    status, summary = cloak.run_wire_proof(
        tmp_path, _session("TAG123", now), log=lines.append, timeout=0
    )

    assert status == cloak.FAIL
    assert "client 1, upstream 0" in summary
    assert any("thinking blocks: 1 -> 0" in line for line in lines)


def test_run_wire_proof_passes_on_a_faithful_proxy(tmp_path: Path):
    client = client_body()
    client["messages"][2]["content"][0]["content"] = "ref TAG456"
    now = time.time()
    _write(
        tmp_path / "v1-messages-2026-10-15T100000-d0000000.log",
        make_log(client, faithful_upstream(client), attempts=2),
        now,
    )
    lines = []

    status, _ = cloak.run_wire_proof(tmp_path, _session("TAG456", now), log=lines.append, timeout=0)

    assert status == cloak.PASS
    assert any("2 upstream attempts" in line for line in lines)


def test_run_wire_proof_without_the_log_is_inconclusive(tmp_path: Path):
    status, summary = cloak.run_wire_proof(
        tmp_path, _session("MISSING", time.time()), log=lambda _: None, timeout=0
    )

    assert status == cloak.INCONCLUSIVE
    assert "request-log off" in summary
