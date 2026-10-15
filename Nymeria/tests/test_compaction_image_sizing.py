"""The compaction token estimate must size images by token cost, not base64 length."""

from __future__ import annotations

import pytest
from langchain_core.messages import HumanMessage

from nymeria.config.model_capabilities import _DEFAULT_IMAGE_TOKENS
from nymeria.core.agent_compaction import _estimate_content_tokens


def _huge_data_url() -> str:
    # ~5 MB of base64 -> ~1.25M characters; str(content)//4 would be ~300k+ tokens.
    return "data:image/png;base64," + ("A" * 5_000_000)


def test_image_block_counted_by_token_cost_not_base64_length():
    content = [
        {"type": "text", "text": "what is in this picture?"},
        {"type": "image_url", "image_url": {"url": _huge_data_url()}},
    ]
    tokens = _estimate_content_tokens(content, model="claude-opus-4-8")
    # The image contributes the flat per-image estimate (dims unknown here), not
    # the length of its multi-megabyte base64 string.
    text_tokens = len("what is in this picture?") // 4
    assert tokens == text_tokens + _DEFAULT_IMAGE_TOKENS
    # Sanity: nowhere near the 1M+ tokens a base64-length count would produce.
    assert tokens < 5000


def test_plain_text_content_unchanged():
    msg = HumanMessage(content="just some text")
    assert _estimate_content_tokens(msg.content) == len("just some text") // 4


# --- thinking blocks (CLIProxy v8 upgrade, 2026-10-15) ----------------------
#
# Measured count_tokens deltas for a replayed thinking block (signature chars
# -> billed input tokens; text length is the stored summarized thinking). The
# estimate must land within 25% of each: the old str(block)/4 estimate missed
# three of these by 60-85%, and counting only the text would undercount every
# one by 3-6x. Rows: opus-5-5 x3, fable-5, opus-4-8.
_MEASURED_THINKING = [
    (1404, 180, 225),
    (1380, 391, 246),
    (6176, 1671, 2695),
    (1292, 515, 287),
    (2364, 634, 938),
]


@pytest.mark.parametrize("sig_len,text_len,measured", _MEASURED_THINKING)
def test_thinking_block_estimate_tracks_measured_replay_cost(sig_len, text_len, measured):
    block = {"type": "thinking", "thinking": "t" * text_len, "signature": "S" * sig_len}
    estimate = _estimate_content_tokens([block])
    assert abs(estimate - measured) <= 0.25 * measured, (estimate, measured)


def test_redacted_thinking_counts_its_sealed_data():
    block = {"type": "redacted_thinking", "data": "D" * 6176}
    assert _estimate_content_tokens([block]) == 6176 // 2 - 430


def test_thinking_without_signature_falls_back_to_text():
    block = {"type": "thinking", "thinking": "x" * 4000}
    assert _estimate_content_tokens([block]) == 1000
