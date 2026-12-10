"""An autonomous run's failure line keeps the error's actionable hints (#643).

The ticker, the thread agent executor and ``spawn_thread`` cut the failure
text at 200 characters. The text is the provider's own words, then a blank
line, then the hints the error classifier appends; the provider's words alone
usually pass 200, so the hints never reached the "Task failed" line.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from nymeria.core.agent_results import classify_stream_exception
from nymeria.core.failure_text import (
    FAILURE_BODY_MAX_CHARS,
    FAILURE_HINTS_MAX_CHARS,
    summarize_failure,
)

# The shape seen live (2026-12-07): a proxy error whose raw text passes 200
# characters before the hint starts.
RAW = (
    "Error code: 500 - {'error': {'message': 'auth_unavailable: no auth "
    "available (providers=claude, model=claude-haiku-4-5-20251001; last "
    "upstream error: 401 Unauthorized, token expired at 2026-12-07T02:11:09Z, "
    "refresh failed: invalid_grant)', 'type': 'server_error'}}"
)
HINT = "Re-login with /provider cliproxy claude, then retry."
assert len(RAW) > FAILURE_BODY_MAX_CHARS


def test_the_hint_survives_a_provider_text_longer_than_the_cut():
    line = summarize_failure(RuntimeError(f"An error occurred: {RAW}\n\n{HINT}"))

    body, hint = line.split("\n\n")
    assert hint == HINT
    assert len(body) == FAILURE_BODY_MAX_CHARS
    assert body.startswith("An error occurred: Error code: 500")
    assert body.endswith("...")


def test_every_hint_the_classifier_appends_is_kept():
    # Two hints: a route hint, then the add-a-fallback copy.
    second = "No fallback model is configured: add one with /fallback add."
    line = summarize_failure(f"An error occurred: {RAW}\n\n{HINT}\n\n{second}")

    assert line.endswith(f"{HINT}\n\n{second}")


def test_the_real_classifier_output_keeps_its_cliproxy_hint():
    # End to end through the classifier, so a change to how it joins the hint
    # (the blank line this helper splits on) fails here.
    error = RuntimeError(
        "Error code: 401 - {'error': {'message': 'Invalid API key " + "x" * 300 + "'}}"
    )
    chunk = classify_stream_exception(error, base_url="http://localhost:8317")
    assert chunk["code"] == "cliproxy_model_error"
    assert len(chunk["content"]) > FAILURE_BODY_MAX_CHARS

    line = summarize_failure(chunk["content"])

    assert "/provider cliproxy" in line
    assert "x" * 300 not in line


def test_a_short_failure_is_unchanged():
    assert summarize_failure(RuntimeError("kaboom")) == "kaboom"
    assert summarize_failure("An error occurred: nope\n\ndo this") == (
        "An error occurred: nope\n\ndo this"
    )


def test_a_long_failure_with_no_hint_is_cut_with_a_visible_marker():
    line = summarize_failure("e" * 500)

    assert len(line) == FAILURE_BODY_MAX_CHARS
    assert line == "e" * (FAILURE_BODY_MAX_CHARS - 3) + "..."


def test_a_provider_body_with_its_own_blank_line_is_still_bounded():
    # Everything after the first blank line reads as hints. A provider body
    # that holds one must not ride through whole.
    line = summarize_failure("head\n\n" + "b" * 50_000)

    assert len(line) <= FAILURE_BODY_MAX_CHARS + 2 + FAILURE_HINTS_MAX_CHARS
    assert line.endswith("...")


# --- a store with a hard limit (the 200-character notification row) ---------

_PROXY = "http://localhost:8317"
# The room the ticker's row leaves after "Task failed: ".
ROW = 187
# Verbatim proxy refusal for a login whose refresh token was rejected
# (2026-10-19, the shape that sat unnoticed for 37 hours).
_LAPSED_503 = (
    "Error code: 503 - {'type': 'error', 'error': {'type': 'api_error', "
    "'message': 'auth_unavailable: no auth available (providers=claude, "
    "model=claude-opus-4-8; last upstream error: token: [REDACTED] "
    "\"error_description\": \"Refresh token: [REDACTED]); check Claude "
    "auth/key session and cooldown state via /v0/management/auth-files'}}"
)


class _Status401(RuntimeError):
    status_code = 401


def _classified(error: Exception) -> str:
    chunk = classify_stream_exception(error, base_url=_PROXY)
    assert chunk["code"] == "cliproxy_model_error"
    return chunk["content"]


def _with_fallback_hint(gap: str) -> str:
    from nymeria.core.agent_results import _FALLBACK_HINTS

    return f"An error occurred: {RAW}\n\n{_FALLBACK_HINTS[gap]}"


@pytest.mark.parametrize(
    ("content", "what_failed", "command"),
    [
        (
            lambda: _classified(_Status401("Error code: 401 - Invalid API key " + "x" * 300)),
            "Error code: 401",
            "/provider cliproxy <target>",
        ),
        (
            lambda: _classified(RuntimeError(_LAPSED_503)),
            "Error code: 503",
            "/provider cliproxy claude",
        ),
        (
            lambda: _with_fallback_hint("no_fallbacks"),
            "Error code: 500",
            "/fallback add <provider:model>",
        ),
        (
            lambda: _with_fallback_hint("same_route"),
            "Error code: 500",
            "/fallback add <provider:model>",
        ),
    ],
    ids=["rejected-login", "lapsed-refresh-token", "no-fallback", "same-route-fallback"],
)
def test_a_row_says_what_failed_and_keeps_the_command_of_every_real_hint(
    content, what_failed, command
):
    # Real hints run 250 to 400 characters, longer than the row. A row that
    # gave the quote a third of itself cut the hint before its command; a
    # row that led with the hint dropped what had failed. It has to hold
    # both, for every hint the classifier can append.
    text = content()
    assert len(text.partition("\n\n")[2]) > ROW

    row = summarize_failure(text, total_chars=ROW, joiner=" ")

    assert len(row) <= ROW
    assert "\n" not in row
    assert row.startswith(what_failed)
    assert command in row


@pytest.mark.parametrize("total", [187, 120])
def test_within_a_row_limit_a_short_hint_leaves_the_quote_the_room(total):
    row = summarize_failure(
        f"An error occurred: {RAW}\n\n{HINT}", total_chars=total, joiner=" "
    )

    assert len(row) == total
    assert "\n" not in row
    assert row.startswith("Error code: 500 - {'error': {'message': 'auth_unavailable")
    assert row.endswith(f"... {HINT}")


def test_within_a_row_limit_a_long_hint_leaves_the_quote_a_short_head():
    from nymeria.core.failure_text import ROW_QUOTE_CHARS

    long_hint = "Do this. " * 60
    row = summarize_failure(
        f"An error occurred: {RAW}\n\n{long_hint}", total_chars=180, joiner=" "
    )

    assert len(row) == 180
    quote, _, hint = row.partition("... ")
    assert len(quote) + 3 == ROW_QUOTE_CHARS
    assert quote.startswith("Error code: 500 - ")
    assert hint.startswith("Do this. Do this.") and hint.endswith("...")


def test_a_stored_failure_with_no_hint_keeps_the_whole_field():
    # The ticker's 300-character last_failure: the 200-character quote cut
    # is for a line that also carries hints, not for this field.
    assert summarize_failure("e" * 500, body_chars=300, total_chars=300, joiner=" ") == (
        "e" * 297 + "..."
    )


def test_within_a_row_limit_a_hintless_failure_uses_the_whole_row():
    assert summarize_failure("e" * 500, total_chars=187, joiner=" ") == (
        "e" * 184 + "..."
    )


def test_the_helper_does_not_load_the_agent_harness():
    # The Docker worker runs the scheduler without the harness; a string
    # helper must not be what drags it in.
    code = (
        "import sys; import nymeria.core.failure_text; "
        "print('nymeria.vendor.react_agent.nodes' in sys.modules, "
        "'nymeria.core.agent_results' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.split() == ["False", "False"]
