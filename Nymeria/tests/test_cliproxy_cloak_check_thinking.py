"""CLIProxy smoke test: thinking forward, tamper, binding and recall checks.

`FakeProxy` simulates the two proxies that matter: one that forwards thinking
blocks to an Anthropic that validates signatures and the conversation binding
(the fixed proxy), and one that silently drops Claude 5-family blocks (v7.1.61).
Response shapes follow the Messages API structure; no real traffic is replayed.
"""

import copy
import email.message
import importlib.util
import io
import json
import urllib.error
from pathlib import Path

import pytest

from nymeria.vendor.react_agent.cliproxy import (
    CLIPROXY_ANTHROPIC_BETA_HEADER,
    CLIPROXY_BILLING_SYSTEM_BLOCK,
    CLIPROXY_CLAUDE_USER_AGENT,
)

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "tools" / "check_cliproxy_cloak.py"
SPEC = importlib.util.spec_from_file_location("check_cliproxy_cloak_thinking", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
cloak = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cloak)

ApiResult = cloak.ApiResult
SIGNATURE = "CAQS" + "x" * 30 + "QUJD" + "y" * 30
SIGNATURE_ERROR = "messages.1.content.0: Invalid `signature` in `thinking` block"
BINDING_ERROR = (
    "messages.1.content.0: Invalid `signature` in `thinking` block. The block is bound "
    "to a different conversation. Remove the block, or set `thinking.block_binding."
    'prefix_mismatch_behavior` to "drop_block".'
)


def r1_content(thinking_text: str = "THINK-SECRET") -> list[dict]:
    return [
        {"type": "thinking", "thinking": thinking_text, "signature": SIGNATURE},
        {"type": "tool_use", "id": "toolu_1", "name": "ready", "input": {}},
    ]


def error(status: int, message: str) -> ApiResult:
    return ApiResult(
        status, {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    )


class FakeProxy:
    """Proxy plus upstream, as far as the replay checks can observe them."""

    def __init__(
        self,
        *,
        forwards_thinking: bool,
        r1_responses: list[list[dict]] | None = None,
        input_transformations: list | None = None,
        r2_answer: str = "OK",
    ) -> None:
        self.forwards_thinking = forwards_thinking
        self.r1_responses = r1_responses or [r1_content()]
        self.input_transformations = input_transformations or []
        self.r2_answer = r2_answer
        self.calls: list[tuple[str, dict, tuple]] = []
        self.r1_system = None

    def messages(self, body, *, extra_betas=()):
        return self._handle("messages", body, tuple(extra_betas))

    def count_tokens(self, body, *, extra_betas=()):
        return self._handle("count_tokens", body, tuple(extra_betas))

    def _handle(self, endpoint, body, betas):
        self.calls.append((endpoint, copy.deepcopy(body), betas))
        messages = body["messages"]
        if len(messages) == 1:
            self.r1_system = copy.deepcopy(body["system"])
            index = (
                min(
                    sum(1 for c in self.calls if len(c[1]["messages"]) == 1), len(self.r1_responses)
                )
                - 1
            )
            return ApiResult(
                200, {"content": copy.deepcopy(self.r1_responses[index]), "stop_reason": "tool_use"}
            )
        replayed = [b for b in messages[1]["content"] if b.get("type") == "thinking"]
        if self.forwards_thinking and replayed:
            if replayed[0]["signature"] != SIGNATURE:
                return error(400, SIGNATURE_ERROR)
            binding = body.get("thinking", {}).get("block_binding", {})
            if (
                body["system"] != self.r1_system
                and binding.get("prefix_mismatch_behavior") == "error"
            ):
                return error(400, BINDING_ERROR)
        if endpoint == "count_tokens":
            return ApiResult(200, {"input_tokens": 42})
        result = {
            "content": [{"type": "text", "text": self.r2_answer}],
            "stop_reason": "end_turn",
        }
        if cloak.THINKING_BINDING_BETA in betas:
            result["input_transformations"] = copy.deepcopy(self.input_transformations)
        return ApiResult(200, result, streamed=bool(body.get("stream")))

    def endpoints(self) -> list[str]:
        return [endpoint for endpoint, _, _ in self.calls]


def quiet(_line: str) -> None:
    pass


# ---------------------------------------------------------------------------
# Tampering
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("signature", [SIGNATURE, "ABCDE", "AAAA", "Eq0K"])
def test_flip_changes_exactly_one_base64_character(signature):
    flipped = cloak.flip_signature_char(signature)

    assert len(flipped) == len(signature)
    diffs = [i for i, (a, b) in enumerate(zip(signature, flipped)) if a != b]
    assert diffs == [len(signature) // 2]
    assert flipped[diffs[0]] in "AB"


def test_tamper_touches_only_the_first_signed_block_and_copies():
    content = [
        {"type": "thinking", "thinking": "", "signature": ""},
        {"type": "thinking", "thinking": "a", "signature": SIGNATURE},
        {"type": "thinking", "thinking": "b", "signature": SIGNATURE},
        {"type": "tool_use", "id": "t", "name": "ready", "input": {}},
    ]
    original = copy.deepcopy(content)

    tampered, index = cloak.tamper_first_signature(content)

    assert index == 1
    assert content == original  # the session's R1 content stays replayable
    assert tampered[1]["signature"] != SIGNATURE
    assert tampered[2]["signature"] == SIGNATURE
    assert cloak.tamper_first_signature([{"type": "text", "text": "x"}])[1] is None


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (ApiResult(200, {"content": []}), cloak.TAMPER_ACCEPTED),
        (error(400, SIGNATURE_ERROR), cloak.TAMPER_REJECTED),
        (error(400, "max_tokens: Extra inputs are not permitted"), cloak.TAMPER_OTHER),
        (error(429, "rate limited"), cloak.TAMPER_OTHER),
        (
            ApiResult(200, {"error": {"type": "overloaded_error", "message": "x"}}),
            cloak.TAMPER_OTHER,
        ),
    ],
)
def test_classify_tamper_response(result, expected):
    assert cloak.classify_tamper_response(result) == expected


@pytest.mark.parametrize(
    ("r2a", "r2b_class", "expected"),
    [
        (ApiResult(200, {}), cloak.TAMPER_REJECTED, cloak.PASS),
        (ApiResult(200, {}), cloak.TAMPER_ACCEPTED, cloak.FAIL),
        # A dropped block is a FAIL even when the faithful replay also broke.
        (error(400, "x"), cloak.TAMPER_ACCEPTED, cloak.FAIL),
        (error(400, "x"), cloak.TAMPER_REJECTED, cloak.INCONCLUSIVE),
        (None, cloak.TAMPER_REJECTED, cloak.INCONCLUSIVE),
        (ApiResult(200, {}), cloak.TAMPER_OTHER, cloak.INCONCLUSIVE),
    ],
)
def test_forward_verdict_mapping(r2a, r2b_class, expected):
    assert cloak.forward_verdict(r2a, r2b_class, error(400, "y"))[0] == expected


# ---------------------------------------------------------------------------
# The forward check end to end against simulated proxies
# ---------------------------------------------------------------------------


def _session(proxy, model="claude-opus-5-5"):
    return cloak.start_replay_session(proxy, model, effort="medium", log=quiet)


def test_forward_check_passes_when_the_proxy_forwards_blocks():
    proxy = FakeProxy(forwards_thinking=True)
    session = _session(proxy)

    status, summary = cloak.run_thinking_forward_check(proxy, session, log=quiet)

    assert status == cloak.PASS, summary
    # The free count_tokens 400 settles it: no paid tampered request.
    assert proxy.endpoints() == ["messages", "messages", "count_tokens"]
    _, r2a, _ = proxy.calls[1]
    assert r2a["stream"] is True
    assert r2a["messages"][1]["content"] == r1_content()  # faithful, byte for byte
    _, r2b, _ = proxy.calls[2]
    sent = r2b["messages"][1]["content"][0]["signature"]
    assert sum(a != b for a, b in zip(sent, SIGNATURE)) == 1
    assert "max_tokens" not in r2b and "stream" not in r2b  # count_tokens body subset


def test_forward_check_fails_red_on_a_dropping_proxy():
    proxy = FakeProxy(forwards_thinking=False)
    session = _session(proxy)

    status, summary = cloak.run_thinking_forward_check(proxy, session, log=quiet)

    assert status == cloak.FAIL
    assert "proxy dropped it" in summary
    # count_tokens 200 proves nothing, so the paid tampered replay is sent.
    assert proxy.endpoints() == ["messages", "messages", "count_tokens", "messages"]


def test_r1_without_thinking_retries_once_at_high_effort():
    no_thinking = [{"type": "tool_use", "id": "toolu_1", "name": "ready", "input": {}}]
    proxy = FakeProxy(forwards_thinking=True, r1_responses=[no_thinking, r1_content()])

    session = _session(proxy, model="claude-opus-4-8")

    assert session.usable
    efforts = [body["output_config"]["effort"] for _, body, _ in proxy.calls]
    assert efforts == ["medium", "high"]


def test_unusable_r1_is_inconclusive_not_a_verdict():
    no_thinking = [{"type": "tool_use", "id": "toolu_1", "name": "ready", "input": {}}]
    proxy = FakeProxy(forwards_thinking=True, r1_responses=[no_thinking])
    session = _session(proxy)

    status, _ = cloak.run_thinking_forward_check(proxy, session, log=quiet)

    assert status == cloak.INCONCLUSIVE
    assert proxy.endpoints() == ["messages", "messages"]  # two R1 tries, no replay


def test_probe_bodies_carry_the_production_treatment():
    proxy = FakeProxy(forwards_thinking=True)
    session = _session(proxy)

    assert session.r1_body["system"][0] == CLIPROXY_BILLING_SYSTEM_BLOCK
    assert session.r1_body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert session.r1_body["output_config"] == {"effort": "medium"}
    assert "temperature" not in session.r1_body
    assert session.nonce in session.r1_body["system"][1]["text"]


# ---------------------------------------------------------------------------
# Binding
# ---------------------------------------------------------------------------


def test_binding_check_passes_on_a_forwarding_proxy():
    proxy = FakeProxy(forwards_thinking=True)

    status, summary = cloak.run_binding_check(proxy, _session(proxy), log=quiet)

    assert status == cloak.PASS, summary
    _, faithful, betas = proxy.calls[1]
    assert betas == (cloak.THINKING_BINDING_BETA,)
    assert "block_binding" not in faithful["thinking"]  # production sends none (D1)
    _, edited, _ = proxy.calls[2]
    assert edited["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "error"}
    words_before = proxy.calls[0][1]["system"][1]["text"].split()
    words_after = edited["system"][1]["text"].split()
    assert sum(a != b for a, b in zip(words_before, words_after)) == 1
    assert edited["system"][0] == CLIPROXY_BILLING_SYSTEM_BLOCK


def test_binding_check_fails_on_a_dropping_proxy():
    proxy = FakeProxy(forwards_thinking=False)

    status, summary = cloak.run_binding_check(proxy, _session(proxy), log=quiet)

    assert status == cloak.FAIL
    assert "proves nothing" in summary


def test_binding_check_flags_a_prefix_rewrite_as_critical():
    entry = {
        "type": "thinking_mismatch_allowed",
        "path": "messages.1.content.0",
        "reason": "prefix_binding_mismatch",
    }
    proxy = FakeProxy(forwards_thinking=True, input_transformations=[entry])

    status, summary = cloak.run_binding_check(proxy, _session(proxy), log=quiet)

    assert status == cloak.FAIL
    assert summary.startswith("CRITICAL")
    assert "thinking_mismatch_allowed/prefix_binding_mismatch@messages.1.content.0" in summary


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ({"input_transformations": []}, cloak.PASS),
        ({}, cloak.INCONCLUSIVE),
        ({"input_transformations": None}, cloak.INCONCLUSIVE),
        (
            {"input_transformations": [{"type": "thinking_dropped", "reason": "x", "path": "p"}]},
            cloak.FAIL,
        ),
    ],
)
def test_classify_input_transformations(message, expected):
    assert cloak.classify_input_transformations(message)[0] == expected


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (error(400, BINDING_ERROR), cloak.PASS),
        (ApiResult(200, {"content": []}), cloak.FAIL),
        (error(400, SIGNATURE_ERROR), cloak.INCONCLUSIVE),  # tamper-style, not binding
    ],
)
def test_classify_binding_edit_probe(result, expected):
    assert cloak.classify_binding_edit_probe(result)[0] == expected


# ---------------------------------------------------------------------------
# Streaming and the HTTP client
# ---------------------------------------------------------------------------


def _sse(*events: dict) -> list[bytes]:
    lines = []
    for event in events:
        lines += [
            f"event: {event['type']}\n".encode(),
            f"data: {json.dumps(event)}\n".encode(),
            b"\n",
        ]
    return lines


STREAM = [
    {
        "type": "message_start",
        "message": {"id": "m", "input_transformations": [], "usage": {"input_tokens": 3}},
    },
    {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "thinking", "thinking": "", "signature": ""},
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "thinking_delta", "thinking": "ab"},
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "signature_delta", "signature": "CAQS"},
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "signature_delta", "signature": "tail"},
    },
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "OK"}},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
    {"type": "message_stop"},
]


def test_assemble_stream_keeps_input_transformations_and_blocks():
    message = cloak.assemble_stream(cloak.iter_sse_data(_sse(*STREAM)))

    assert message["input_transformations"] == []
    assert message["content"] == [
        {"type": "thinking", "thinking": "ab", "signature": "CAQStail"},
        {"type": "text", "text": "OK"},
    ]
    assert message["stop_reason"] == "end_turn"
    assert message["usage"] == {"input_tokens": 3, "output_tokens": 5}


def test_assemble_stream_without_the_field_stays_absent():
    start = {"type": "message_start", "message": {"id": "m"}}
    message = cloak.assemble_stream(cloak.iter_sse_data(_sse(start)))

    assert "input_transformations" not in message
    assert cloak.classify_input_transformations(message)[0] == cloak.INCONCLUSIVE


class _StreamResponse:
    def __init__(self, lines, content_type="text/event-stream"):
        self._lines = lines
        self.status = 200
        self.headers = email.message.Message()
        self.headers["Content-Type"] = content_type

    def __iter__(self):
        return iter(self._lines)

    def read(self):
        return b"".join(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_client_sends_nymerias_treatment_and_assembles_streams():
    seen = {}

    def opener(request, timeout):
        seen["url"] = request.full_url
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        return _StreamResponse(_sse(*STREAM))

    client = cloak.ProxyClient("http://proxy:8318/", "client-key", opener=opener)
    result = client.messages(
        {"stream": True, "messages": []}, extra_betas=(cloak.THINKING_BINDING_BETA,)
    )

    assert seen["url"] == "http://proxy:8318/v1/messages"
    assert seen["headers"]["user-agent"] == CLIPROXY_CLAUDE_USER_AGENT
    assert seen["headers"]["anthropic-beta"] == (
        f"{CLIPROXY_ANTHROPIC_BETA_HEADER},{cloak.THINKING_BINDING_BETA}"
    )
    assert seen["headers"]["x-api-key"] == "client-key"
    assert result.ok and result.streamed
    assert result.body["input_transformations"] == []


def test_client_returns_http_errors_and_raises_on_transport_failure():
    def rejecting(request, timeout):
        headers = email.message.Message()
        headers["Anthropic-Thinking-Prefix-Mismatch"] = "pattern=x"
        raise urllib.error.HTTPError(
            request.full_url,
            400,
            "Bad Request",
            headers,
            io.BytesIO(json.dumps(error(400, BINDING_ERROR).body).encode()),
        )

    result = cloak.ProxyClient("http://p", "k", opener=rejecting).count_tokens({"messages": []})

    assert result.status == 400
    assert cloak.BOUND_ELSEWHERE_MARKER in result.error_message
    assert result.headers["anthropic-thinking-prefix-mismatch"] == "pattern=x"

    def unreachable(request, timeout):
        raise urllib.error.URLError("refused")

    with pytest.raises(cloak.ProxyTransportError):
        cloak.ProxyClient("http://p", "k", opener=unreachable).messages({"messages": []})


# ---------------------------------------------------------------------------
# Recall
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I'll go with 48213975.", ["48213975"]),
        ("48,213,975 then 4821-3975", ["48213975", "48213975"]),
        ("123456789 and 1234567", []),
        ("", []),
    ],
)
def test_digits8(text, expected):
    assert cloak.digits8(text) == expected


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"truth": ["48213975"], "answer": "48213975"}, "hit"),
        ({"truth": ["48213975"], "answer": "48213976"}, "miss"),
        ({"truth": ["48213975"], "answer": "UNKNOWN"}, "unknown"),
        ({"truth": [], "answer": "48213975"}, "unverifiable"),
        ({"truth": ["48213975"], "answer": "", "r2_stop_reason": "refusal"}, "refusal"),
        ({"truth": ["48213975"], "answer": "48213975", "leaked": ["48213975"]}, "leaked"),
        ({"truth": ["48213975"], "answer": "48213975", "r2_ok": False}, "error"),
    ],
)
def test_score_recall_trial(kwargs, expected):
    args = {"leaked": [], "r2_ok": True, "r2_stop_reason": "end_turn", **kwargs}
    assert cloak.score_recall_trial(**args) == expected


def test_summarize_recall_counts_only_verified_trials():
    summary = cloak.summarize_recall(["hit", "unknown", "unverifiable", "refusal"])

    assert summary.startswith("recall 1/2 verified")
    assert "unverifiable 1" in summary and "refusal 1" in summary


def test_recall_trial_takes_truth_from_thinking_and_flags_leaks():
    seen_truth = FakeProxy(
        forwards_thinking=True,
        r1_responses=[r1_content("Settled on 48213975, digit sum even.")],
        r2_answer="48213975",
    )
    outcome, detail = cloak.run_recall_trial(seen_truth, "claude-opus-4-8", effort="medium")
    assert outcome == "hit"
    assert "48213975" not in detail  # structure only

    leaked_content = r1_content("Settled on 48213975.")
    leaked_content.insert(1, {"type": "text", "text": "psst 48213975"})
    leaky = FakeProxy(forwards_thinking=True, r1_responses=[leaked_content], r2_answer="48213975")
    assert cloak.run_recall_trial(leaky, "claude-opus-4-8", effort="medium")[0] == "leaked"


def test_recall_prompts_avoid_the_reasoning_extraction_trigger():
    for text in (cloak.RECALL_SYSTEM, cloak.RECALL_USER, cloak.RECALL_RESULT):
        assert "reasoning" not in text.lower()
        assert "thinking" not in text.lower()


# ---------------------------------------------------------------------------
# Verdict plumbing and main()
# ---------------------------------------------------------------------------


def _inspection(version, override):
    inspection = cloak.CloakInspection(binary_version=version)
    inspection.effective_modes = {"claude.json": "never" if override else "auto"}
    return inspection


@pytest.mark.parametrize(
    ("cloaked", "inspection", "expected"),
    [
        (False, _inspection((8, 0, 29), True), cloak.INFO),
        (True, _inspection((8, 0, 29), True), cloak.FAIL),
        (True, _inspection((7, 1, 61), False), cloak.INFO),
        (False, _inspection((7, 1, 61), False), cloak.WARN),
        (False, None, cloak.WARN),
    ],
)
def test_control_verdict(cloaked, inspection, expected):
    assert cloak.control_verdict(cloaked, inspection)[0] == expected


@pytest.mark.parametrize(
    ("statuses", "code"),
    [
        ([cloak.PASS, cloak.INFO, cloak.WARN], 0),
        ([cloak.PASS, cloak.INCONCLUSIVE], 2),
        ([cloak.INCONCLUSIVE, cloak.FAIL], 1),
    ],
)
def test_overall_exit_code(statuses, code):
    results = [cloak.CheckResult(str(i), s, "") for i, s in enumerate(statuses)]
    assert cloak.overall_exit_code(results) == code


@pytest.mark.parametrize(("forwards", "code"), [(True, 0), (False, 1)])
def test_main_runs_forward_and_binding_checks(monkeypatch, capsys, forwards, code):
    proxy = FakeProxy(forwards_thinking=forwards)
    identity = {
        "content": [{"type": "text", "text": "I am NYMERIA-CLOAK-PROBE-AGENT."}],
        "usage": {"input_tokens": 9, "service_tier": "standard"},
        "stop_reason": "end_turn",
    }
    monkeypatch.setattr(cloak, "probe", lambda *a, **k: identity)
    monkeypatch.setattr(cloak, "ProxyClient", lambda *a, **k: proxy)

    exit_code = cloak.main(
        [
            "--api-key",
            "test-key",
            "--skip-auth-file-check",
            "--skip-cloak-state-report",
            "--skip-control-probe",
            "--check-thinking-forward",
            "--control-model",
            "none",
            "--check-binding",
        ]
    )

    out = capsys.readouterr().out
    assert exit_code == code
    assert "THINK-SECRET" not in out  # conversation text never printed
    assert out.count("thinking forward (claude-opus-5-5, target)") == 1
    # The binding check reuses the forward check's R1 instead of a fresh one.
    assert sum(1 for _, body, _ in proxy.calls if len(body["messages"]) == 1) == 1
