"""Unit tests for the shared secondary-LLM extraction step.

`run_extraction` and `build_extraction_llm_config` back both
`fetch_url_nymeria(extraction_prompt=...)` and `file_read(extraction_prompt=...)`.
"""

from __future__ import annotations

from nymeria.tools import llm_extract


def test_run_extraction_invokes_secondary_model(monkeypatch):
    from nymeria.vendor.react_agent import providers

    class FakeMessage:
        content = "EXTRACTED SUMMARY"

    seen = {}

    class FakeLLM:
        def invoke(self, messages, config=None):
            seen["config"] = config
            return FakeMessage()

    class FakeConfig:
        model = "fake-model"

    monkeypatch.setattr(llm_extract, "build_extraction_llm_config", lambda settings: FakeConfig())
    monkeypatch.setattr(providers, "create_llm", lambda config: FakeLLM())

    text, model, _truncated = llm_extract.run_extraction("page body content", "extract the pricing")
    assert text == "EXTRACTED SUMMARY"
    assert model == "fake-model"
    # The nested call MUST sever callbacks so its tokens never leak into the
    # parent agent's astream_events transcript.
    assert seen["config"] == {"callbacks": []}


def test_run_extraction_handles_list_content(monkeypatch):
    from nymeria.vendor.react_agent import providers

    class FakeMessage:
        content = [
            {"type": "text", "text": "PART ONE"},
            {"type": "text", "text": None},   # must not crash the join
            {"type": "tool_use"},             # no text key
        ]

    class FakeLLM:
        def invoke(self, messages, config=None):
            return FakeMessage()

    class FakeConfig:
        model = "fake"

    monkeypatch.setattr(llm_extract, "build_extraction_llm_config", lambda settings: FakeConfig())
    monkeypatch.setattr(providers, "create_llm", lambda config: FakeLLM())

    text, model, _truncated = llm_extract.run_extraction("page body", "prompt")
    assert text == "PART ONE"
    assert model == "fake"


def _fake_llm_with_metadata(monkeypatch, *, metadata, content="EXTRACTED"):
    from nymeria.vendor.react_agent import providers

    class FakeMessage:
        pass

    FakeMessage.content = content
    FakeMessage.response_metadata = metadata

    class FakeLLM:
        def invoke(self, messages, config=None):
            return FakeMessage()

    class FakeConfig:
        model = "fake-model"

    monkeypatch.setattr(llm_extract, "build_extraction_llm_config", lambda settings: FakeConfig())
    monkeypatch.setattr(providers, "create_llm", lambda config: FakeLLM())


def test_run_extraction_flags_an_output_ceiling_cut_provider_blind(monkeypatch):
    """#198: the truncated flag comes from the response's own stop reason,
    across every provider spelling `is_truncated_metadata` knows (OpenAI
    `length`, Anthropic `max_tokens`, Gemini's UPPERCASE enum, the
    Responses-API `status: incomplete`), and stays False on a clean stop."""
    cases = [
        ({"finish_reason": "length"}, True),
        ({"stop_reason": "max_tokens"}, True),
        ({"finish_reason": "MAX_TOKENS"}, True),
        ({"status": "incomplete"}, True),
        ({"finish_reason": "stop"}, False),
        ({"stop_reason": "end_turn"}, False),
        ({}, False),
    ]
    for metadata, expected in cases:
        _fake_llm_with_metadata(monkeypatch, metadata=metadata)
        result = llm_extract.run_extraction("body", "prompt")
        assert result.truncated is expected, metadata
        assert result.text == "EXTRACTED"
        assert result.model == "fake-model"


def test_extraction_attribution_is_the_one_spelling():
    """Every consumer renders through this helper, so the completeness claim
    and its retraction cannot drift apart per tool."""
    assert llm_extract.extraction_attribution("m", False) == "[Extracted by m]"
    cut = llm_extract.extraction_attribution("m", True)
    assert cut.startswith("[Extracted by m;")
    assert "hit its output limit" in cut
    assert "the tail may be missing" in cut


def test_run_extraction_without_a_background_model_errors_and_makes_no_call(monkeypatch):
    """Unset background is an error naming the way forward, never a quiet
    fallback to the main model (which would spend the user's money)."""
    from types import SimpleNamespace

    from nymeria.vendor.react_agent import providers

    created = []
    monkeypatch.setattr(providers, "create_llm", lambda config: created.append(config))
    monkeypatch.setattr(
        "nymeria.config.get_settings",
        lambda: SimpleNamespace(
            llm_provider="anthropic",
            llm_model="claude-opus-4-8",
            llm_background_model=None,
            llm_background_base_url=None,
        ),
    )

    text, model, truncated = llm_extract.run_extraction("body", "prompt")
    assert text.startswith("[Error]: extraction_prompt needs a background model")
    assert "without extraction_prompt" in text
    assert "/background set" in text
    assert (model, truncated) == ("", False)
    assert created == []


def test_run_extraction_swallows_exceptions(monkeypatch):
    from nymeria.vendor.react_agent import providers

    class FakeConfig:
        model = "m"

    def boom(config):
        raise RuntimeError("provider blew up with secret-url://x")

    monkeypatch.setattr(llm_extract, "build_extraction_llm_config", lambda settings: FakeConfig())
    monkeypatch.setattr(providers, "create_llm", boom)

    text, model, _truncated = llm_extract.run_extraction("body", "prompt")
    # Error is generic (type name only); the exception text never leaks.
    assert text.startswith("[Error]: Extraction step failed: RuntimeError")
    assert "secret-url" not in text
    assert model == ""


def test_run_extraction_cliproxy_429_surfaces_quota_hint_without_retry(monkeypatch):
    # #161: a 429 on a CLIProxy route is a documented quota-window condition,
    # but the error surface flattened it to a bare class name, which read as a
    # mystery provider bug for three sessions. The shared cliproxy_failure_hint
    # copy must ride the tool error, the base URL must not, and a 429 must NOT
    # be retried (the window clears in hours, not seconds).
    from nymeria.vendor.react_agent import providers

    class FakeRateLimitError(Exception):
        status_code = 429

    calls = {"n": 0}

    class FakeLLM:
        def invoke(self, messages, config=None):
            calls["n"] += 1
            raise FakeRateLimitError("Error code: 429 rate_limit_error")

    class FakeConfig:
        model = "claude-opus-4-8"
        base_url = "http://cli-proxy-api:8317"

    monkeypatch.setattr(llm_extract, "build_extraction_llm_config", lambda settings: FakeConfig())
    monkeypatch.setattr(providers, "create_llm", lambda config: FakeLLM())

    text, model, _truncated = llm_extract.run_extraction("body", "prompt")

    assert text.startswith("[Error]: Extraction step failed: FakeRateLimitError")
    assert "usage window" in text
    assert "cli-proxy-api" not in text
    assert calls["n"] == 1
    assert model == ""


def test_run_extraction_does_not_retry_429_with_bland_text(monkeypatch):
    # The real CLIProxy wire shape is `429 {'type':'rate_limit_error',
    # 'message':'Error'}`: the status attribute alone must block the retry
    # even when the text carries no rate-limit words (kills the mutant that
    # drops the status guard and leans on the text guard).
    from nymeria.vendor.react_agent import providers

    class FakeStatusOnlyError(Exception):
        status_code = 429

    calls = {"n": 0}

    class FakeLLM:
        def invoke(self, messages, config=None):
            calls["n"] += 1
            raise FakeStatusOnlyError("Error")

    class FakeConfig:
        model = "m"
        base_url = None

    monkeypatch.setattr(llm_extract, "build_extraction_llm_config", lambda settings: FakeConfig())
    monkeypatch.setattr(providers, "create_llm", lambda config: FakeLLM())

    text, _model, _truncated = llm_extract.run_extraction("body", "prompt")

    assert text.startswith("[Error]: Extraction step failed: FakeStatusOnlyError")
    assert calls["n"] == 1


def test_run_extraction_does_not_retry_rate_limit_text_on_retryable_status(monkeypatch):
    # A retryable status (503) whose text names a rate limit must NOT retry:
    # the text guard is the deliberate belt over the status check (kills the
    # mutant that drops the text guard, which the 429-status tests cannot).
    from nymeria.vendor.react_agent import providers

    class FakeOverloadedError(Exception):
        status_code = 503

    calls = {"n": 0}

    class FakeLLM:
        def invoke(self, messages, config=None):
            calls["n"] += 1
            raise FakeOverloadedError("503 rate_limit: please slow down")

    class FakeConfig:
        model = "m"
        base_url = None

    monkeypatch.setattr(llm_extract, "build_extraction_llm_config", lambda settings: FakeConfig())
    monkeypatch.setattr(providers, "create_llm", lambda config: FakeLLM())

    text, _model, _truncated = llm_extract.run_extraction("body", "prompt")

    assert text.startswith("[Error]: Extraction step failed: FakeOverloadedError")
    assert calls["n"] == 1


def test_run_extraction_retries_transient_fault_once(monkeypatch):
    # One short retry on transient faults (5xx/timeout/connection) only: a
    # blip must not kill an individual tool result, but the second failure is
    # final (no retry storm inside a user-facing tool call).
    import time as time_module

    from nymeria.vendor.react_agent import providers

    class FakeServerError(Exception):
        status_code = 500

    class FakeMessage:
        content = "RECOVERED"

    calls = {"n": 0}

    class FakeLLM:
        def invoke(self, messages, config=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise FakeServerError("Error code: 500 upstream hiccup")
            return FakeMessage()

    class FakeConfig:
        model = "m"
        base_url = None

    monkeypatch.setattr(time_module, "sleep", lambda seconds: None)
    monkeypatch.setattr(llm_extract, "build_extraction_llm_config", lambda settings: FakeConfig())
    monkeypatch.setattr(providers, "create_llm", lambda config: FakeLLM())

    text, model, _truncated = llm_extract.run_extraction("body", "prompt")

    assert text == "RECOVERED"
    assert model == "m"
    assert calls["n"] == 2


def test_run_extraction_transient_fault_fails_after_single_retry(monkeypatch):
    import time as time_module

    from nymeria.vendor.react_agent import providers

    class FakeServerError(Exception):
        status_code = 500

    calls = {"n": 0}

    class FakeLLM:
        def invoke(self, messages, config=None):
            calls["n"] += 1
            raise FakeServerError("Error code: 500 upstream down")

    class FakeConfig:
        model = "m"
        base_url = None

    monkeypatch.setattr(time_module, "sleep", lambda seconds: None)
    monkeypatch.setattr(llm_extract, "build_extraction_llm_config", lambda settings: FakeConfig())
    monkeypatch.setattr(providers, "create_llm", lambda config: FakeLLM())

    text, model, _truncated = llm_extract.run_extraction("body", "prompt")

    assert text.startswith("[Error]: Extraction step failed: FakeServerError")
    # No base_url => no CLIProxy hint appended; the generic pointer stands.
    assert text.endswith("(see server logs)")
    assert calls["n"] == 2
    assert model == ""


def test_the_worst_case_figure_covers_every_window_a_hung_endpoint_spends(monkeypatch):
    """Callers size a tool-kill timeout from ``EXTRACTION_MAX_SECONDS``
    (fetch_url_nymeria runs one extraction per URL). A timeout is a transient
    fault, so it is retried: the figure has to cover each attempt's window
    and the pause between them, or the kill fires on work still in flight."""
    import time as time_module

    import httpx

    from nymeria.core import background_llm
    from nymeria.vendor.react_agent import providers

    windows: list[float] = []
    pauses: list[float] = []
    built: dict = {}

    def fake_background_config(settings, **kwargs):
        built.update(kwargs)

        class FakeConfig:
            model = "m"
            base_url = None
            request_timeout = kwargs["request_timeout"]

        return FakeConfig()

    class HungLLM:
        def __init__(self, config):
            self.window = config.request_timeout

        def invoke(self, messages, config=None):
            windows.append(self.window)  # the endpoint holds the request for all of it
            raise httpx.ReadTimeout("The read operation timed out")

    monkeypatch.setattr(background_llm, "build_background_llm_config", fake_background_config)
    monkeypatch.setattr(providers, "create_llm", HungLLM)
    monkeypatch.setattr(time_module, "sleep", pauses.append)

    text, _model, _truncated = llm_extract.run_extraction("body", "prompt")

    assert text.startswith("[Error]: Extraction step failed")
    assert built["request_timeout"] == llm_extract.EXTRACTION_REQUEST_TIMEOUT
    assert len(windows) == 2  # one retry
    assert sum(windows) + sum(pauses) <= llm_extract.EXTRACTION_MAX_SECONDS
