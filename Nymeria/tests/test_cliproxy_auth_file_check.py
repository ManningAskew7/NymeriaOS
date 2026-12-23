"""Regression tests for CLIProxy auth-file smoke checks."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path

import pytest


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "tools" / "check_cliproxy_cloak.py"
SPEC = importlib.util.spec_from_file_location("check_cliproxy_cloak", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
check_cliproxy_cloak = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_cliproxy_cloak)


def write_auth(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_active_claude_auth_requires_tool_prefix_disabled(tmp_path: Path):
    auth_dir = tmp_path / "auths"
    auth_dir.mkdir()
    bad = auth_dir / "claude-bad.json"
    write_auth(
        bad,
        {
            "type": "claude",
            "email": "bad@example.com",
            "access_token": "redacted",
        },
    )

    checked, bad_files = check_cliproxy_cloak.check_tool_prefix_disabled([auth_dir])

    assert checked == [bad]
    assert bad_files == [bad]


def test_truthy_tool_prefix_values_match_cliproxy_parser(tmp_path: Path):
    auth_dir = tmp_path / "auths"
    auth_dir.mkdir()
    good_bool = auth_dir / "claude-bool.json"
    good_string = auth_dir / "claude-string.json"
    good_alias = auth_dir / "claude-alias.json"
    write_auth(good_bool, {"type": "claude", "tool_prefix_disabled": True})
    write_auth(good_string, {"type": "claude", "tool_prefix_disabled": "true"})
    write_auth(good_alias, {"type": "claude", "tool-prefix-disabled": 1})

    checked, bad_files = check_cliproxy_cloak.check_tool_prefix_disabled([auth_dir])

    assert checked == [good_alias, good_bool, good_string]
    assert bad_files == []


def test_safe_beta_header_does_not_redact_visible_thinking():
    assert (
        check_cliproxy_cloak.REDACT_THINKING_BETA
        not in check_cliproxy_cloak.SAFE_CLAUDE_OAUTH_BETA_HEADER
    )
    assert "interleaved-thinking-2025-05-14" in (check_cliproxy_cloak.SAFE_CLAUDE_OAUTH_BETA_HEADER)


def test_disabled_and_non_claude_auth_files_are_ignored(tmp_path: Path):
    auth_dir = tmp_path / "auths"
    auth_dir.mkdir()
    disabled = auth_dir / "claude-disabled.json"
    codex = auth_dir / "codex.json"
    write_auth(disabled, {"type": "claude", "disabled": True})
    write_auth(codex, {"type": "codex"})

    checked, bad_files = check_cliproxy_cloak.check_tool_prefix_disabled([auth_dir])

    assert checked == []
    assert bad_files == []


def test_print_check_fails_loudly_for_bad_active_auth(
    tmp_path: Path,
    capsys,
):
    auth_dir = tmp_path / "auths"
    auth_dir.mkdir()
    write_auth(auth_dir / "claude-bad.json", {"type": "claude"})

    code = check_cliproxy_cloak.print_tool_prefix_check([auth_dir])

    captured = capsys.readouterr()
    assert code == 1
    assert "FAIL" in captured.out
    assert "tool_prefix_disabled=true" in captured.out
    assert "claude-bad.json" in captured.out


def test_cloak_state_report_flags_forced_config_cloak(tmp_path: Path, capsys):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
claude-api-key:
  - api-key: sk-ant-test
    cloak:
      mode: always
""",
        encoding="utf-8",
    )

    code = check_cliproxy_cloak.print_cloak_state_report([], [config_path])

    captured = capsys.readouterr()
    assert code == 1
    assert "cloak.mode=always" in captured.out
    assert "override Nymeria identity" in captured.out


def test_cloak_state_report_warns_for_unhonored_auth_file_attributes(
    tmp_path: Path,
    capsys,
):
    auth_dir = tmp_path / "auths"
    auth_dir.mkdir()
    write_auth(
        auth_dir / "claude.json",
        {
            "type": "claude",
            "tool_prefix_disabled": True,
            "attributes": {"cloak_mode": "never"},
        },
    )

    code = check_cliproxy_cloak.print_cloak_state_report([auth_dir], [])

    captured = capsys.readouterr()
    assert code == 0
    assert "attributes.'cloak_mode'" in captured.out
    assert "does not lift nested auth-file attributes" in captured.out


def test_cloak_state_report_fails_auth_file_forced_cloak(tmp_path: Path):
    # v7.2+ reads a file credential's top-level cloak_mode from its metadata,
    # so "always" is a live Nymeria-breaking setting, whatever the global key.
    auth_dir = tmp_path / "auths"
    auth_dir.mkdir()
    auth_path = auth_dir / "claude.json"
    write_auth(
        auth_path,
        {
            "type": "claude",
            "tool_prefix_disabled": True,
            "cloak_mode": "always",
        },
    )

    info, warnings, failures = check_cliproxy_cloak.collect_cloak_state_findings(
        [auth_dir],
        [],
    )

    assert any("tool_prefix_disabled=true" in line for line in info)
    assert failures == [
        f"{auth_path} declares cloak_mode=always: v7.2+ forces Claude Code cloaking "
        "on every Nymeria request through this credential"
    ]


def test_cloak_state_report_passes_auth_file_never_without_a_global_key(tmp_path: Path):
    auth_dir = tmp_path / "auths"
    auth_dir.mkdir()
    write_auth(
        auth_dir / "claude.json",
        {"type": "claude", "tool_prefix_disabled": True, "cloak_mode": " Never "},
    )

    inspection = check_cliproxy_cloak.inspect_cloak_state([auth_dir], [], (8, 0, 29))

    assert inspection.failures == []
    assert inspection.override_in_force
    # A re-login rewrites the file, so the per-credential override is fragile.
    assert any("re-login" in line for line in inspection.warnings)


# ---------------------------------------------------------------------------
# Probe shapes for models whose thinking cannot be disabled (claude-opus-5-5)
# ---------------------------------------------------------------------------


def test_response_text_skips_leading_thinking_blocks():
    response = {
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": "I am NYMERIA-CLOAK-PROBE-AGENT."},
        ]
    }

    assert check_cliproxy_cloak._response_text(response) == "I am NYMERIA-CLOAK-PROBE-AGENT."
    # A refusal arrives as HTTP 200 with an EMPTY content list; indexing [0]
    # used to crash the whole smoke test.
    assert check_cliproxy_cloak._response_text({"content": []}) == ""


def test_thinking_probe_body_matches_the_production_wire_on_opus_5_5():
    body = check_cliproxy_cloak._thinking_probe_body("claude-opus-5-5")

    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert "temperature" not in body
    # Asking for "visible thinking" is refused as reasoning_extraction.
    assert "thinking" not in body["messages"][0]["content"].lower()


@pytest.mark.parametrize("model", ["claude-opus-4-6", "claude-haiku-4-5-20251001"])
def test_thinking_probe_names_a_display_on_older_models_like_production(model):
    body = check_cliproxy_cloak._thinking_probe_body(model)

    assert body["thinking"]["display"] == "summarized"


@pytest.mark.parametrize(
    ("texts", "visible"),
    [(["", "", ""], 0), (["", "", "I am multiplying."], 1), (["17 x 23", " = 391"], 2)],
)
def test_visible_thinking_ignores_empty_keepalive_deltas(monkeypatch, texts, visible):
    # A redacted block still streams thinking_delta events, with no text in
    # them: counting those passed a route that showed the user nothing.
    events = [
        {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": t}}
        for t in texts
    ]
    events.append({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "263"}})
    stream = io.BytesIO(b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events))
    monkeypatch.setattr(check_cliproxy_cloak.urllib.request, "urlopen", lambda *a, **k: stream)

    chunks, _signatures, text_chunks, preview = check_cliproxy_cloak.probe_visible_thinking(
        "http://proxy", "key", "claude-opus-4-6"
    )

    assert chunks == visible
    assert preview == "".join(texts)
    assert text_chunks == 1


@pytest.mark.parametrize(
    ("counts", "exit_code", "verdict"),
    [
        ((3, 1, 1, "Counting."), 0, "PASS"),
        # A signed block with no text is the redaction this check exists for.
        ((0, 1, 1, ""), 1, "FAIL"),
        # No block at all: the model answered without thinking.
        ((0, 0, 1, ""), 2, "INCONCLUSIVE"),
    ],
)
def test_visible_thinking_verdict_separates_redacted_from_no_thinking(
    monkeypatch, capsys, counts, exit_code, verdict
):
    identity = {
        "content": [{"type": "text", "text": "I am NYMERIA-CLOAK-PROBE-AGENT."}],
        "usage": {"input_tokens": 69, "service_tier": "standard"},
    }
    monkeypatch.setattr(check_cliproxy_cloak, "probe", lambda *a, **k: identity)
    monkeypatch.setattr(check_cliproxy_cloak, "probe_visible_thinking", lambda *a: counts)
    argv = ["x", "--model", "claude-opus-4-6", "--api-key", "k", "--check-thinking"]
    argv += ["--skip-auth-file-check", "--skip-cloak-state-report", "--skip-control-probe"]
    monkeypatch.setattr("sys.argv", argv)

    assert check_cliproxy_cloak.main() == exit_code
    assert f"Result: {verdict}" in capsys.readouterr().out


def test_identity_probe_refusal_is_reported_inconclusive_not_a_cloak_failure(monkeypatch, capsys):
    refusal = {
        "content": [],
        "stop_reason": "refusal",
        "stop_details": {"type": "refusal", "category": "cyber"},
        "usage": {"input_tokens": 69, "service_tier": "standard"},
    }
    monkeypatch.setattr(check_cliproxy_cloak, "probe", lambda *a, **k: refusal)
    monkeypatch.setattr(
        "sys.argv",
        [
            "check_cliproxy_cloak.py",
            "--model",
            "claude-opus-5-5",
            "--api-key",
            "test-key",
            "--skip-auth-file-check",
            "--skip-cloak-state-report",
        ],
    )

    assert check_cliproxy_cloak.main() == 2
    out = capsys.readouterr().out
    assert "INCONCLUSIVE" in out
    assert "cyber" in out
    assert "not echoed" not in out
