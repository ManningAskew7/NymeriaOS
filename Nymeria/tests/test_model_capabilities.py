"""Regression tests for model metadata fallback behavior."""

from __future__ import annotations

import json
import time
import threading
from pathlib import Path
from typing import cast

import httpx
import pytest

from nymeria.config import model_capabilities as capabilities
from nymeria.config import pricing_table as _pricing_table
from nymeria.config.model_capabilities import ModelInfo


def _set_model_cache(monkeypatch, models: dict[str, ModelInfo]) -> None:
    monkeypatch.setattr(capabilities, "_model_cache", models)
    monkeypatch.setattr(capabilities, "_cache_timestamp", time.time())
    monkeypatch.setattr(capabilities, "_cache_populated", True)
    monkeypatch.setattr(capabilities, "_cache_failure_timestamp", 0)


def _clear_model_cache(monkeypatch) -> None:
    monkeypatch.setattr(capabilities, "_model_cache", {})
    monkeypatch.setattr(capabilities, "_cache_timestamp", 0)
    monkeypatch.setattr(capabilities, "_cache_populated", False)
    monkeypatch.setattr(capabilities, "_cache_failure_timestamp", 0)


def test_bare_openai_id_uses_openrouter_metadata(monkeypatch):
    _set_model_cache(
        monkeypatch,
        {
            "openai/gpt-future": ModelInfo(
                id="openai/gpt-future",
                context_length=777777,
                max_completion_tokens=12345,
            )
        },
    )

    assert capabilities.get_context_limit("gpt-future") == 777777
    assert capabilities.get_model_info("gpt-future").id == "openai/gpt-future"


def test_bare_openai_snapshot_id_uses_base_model_metadata(monkeypatch):
    _set_model_cache(
        monkeypatch,
        {
            "openai/gpt-future": ModelInfo(
                id="openai/gpt-future",
                context_length=777777,
            )
        },
    )

    assert capabilities.get_context_limit("gpt-future-2026-04-23") == 777777


def test_gpt_55_static_fallback_uses_long_context_when_metadata_missing(monkeypatch):
    _set_model_cache(monkeypatch, {})

    assert capabilities.get_context_limit("gpt-5.5") == 1050000
    assert capabilities.get_context_limit("gpt-5.5-2026-04-23") == 1050000


def test_static_fallback_recognizes_modern_multimodal_models(monkeypatch):
    _set_model_cache(monkeypatch, {})

    vision_models = [
        "gpt-5.5",
        "gpt-5.5-2026-04-23",
        "openai/gpt-5.4-mini",
        "claude-sonnet-4-20250514",
        "claude-opus-4-7",
        "anthropic/claude-sonnet-4.6",
        "google/gemini-2.5-flash",
        "google/gemini-3-pro-preview",
    ]
    document_models = [
        "gpt-5.5",
        "openai/gpt-5.4-mini",
        "claude-sonnet-4-20250514",
        "claude-opus-4-7",
        "anthropic/claude-sonnet-4.6",
        "google/gemini-2.5-flash",
        "google/gemini-3-pro-preview",
    ]

    for model in vision_models:
        assert capabilities.supports_vision(model), model

    for model in document_models:
        assert capabilities.supports_documents(model), model


def test_static_fallback_does_not_match_distinct_hyphenated_models(monkeypatch):
    _set_model_cache(monkeypatch, {})

    assert not capabilities._fallback_check("gpt-4o-mini", {"gpt-4o"})
    assert not capabilities._fallback_check("gpt-5-mini", {"openai/gpt-5"})
    assert capabilities._fallback_check("gpt-5-2025-08-07", {"openai/gpt-5"})
    assert capabilities._fallback_check("claude-sonnet-4-20250514", {"claude-sonnet-4"})


def test_failed_openrouter_fetch_uses_short_negative_ttl(monkeypatch):
    _clear_model_cache(monkeypatch)
    calls = 0

    def fake_fetch():
        nonlocal calls
        calls += 1
        return {}

    monkeypatch.setattr(capabilities, "_fetch_openrouter_models", fake_fetch)

    assert capabilities._ensure_cache() == {}
    assert capabilities._ensure_cache() == {}

    assert calls == 1


def test_expired_openrouter_failure_ttl_allows_retry(monkeypatch):
    _clear_model_cache(monkeypatch)
    calls = 0

    def fake_fetch():
        nonlocal calls
        calls += 1
        return {}

    monkeypatch.setattr(capabilities, "_fetch_openrouter_models", fake_fetch)
    monkeypatch.setattr(
        capabilities,
        "_cache_failure_timestamp",
        time.time() - capabilities._CACHE_FAILURE_TTL_SECONDS - 1,
    )

    capabilities._ensure_cache()

    assert calls == 1


def test_get_attachment_limits_matches_claude_family(monkeypatch):
    _set_model_cache(monkeypatch, {})

    limits = capabilities.get_attachment_limits("claude-opus-4-7")
    assert limits["max_images_per_request"] == 100
    assert limits["max_image_bytes"] == 5 * 1024 * 1024
    assert limits["max_pdf_pages"] == 100
    assert limits["max_total_bytes"] == 32 * 1024 * 1024

    legacy_limits = capabilities.get_attachment_limits("claude-3-opus")
    assert legacy_limits["max_images_per_request"] == 100


def test_every_family_carries_the_pixel_ceiling(monkeypatch):
    # A family row layers over the defaults, so a key no row diverges on (the
    # pixel ceiling) still reaches every model instead of vanishing for the
    # three matched families.
    _set_model_cache(monkeypatch, {})

    for model in ("claude-opus-4-7", "gpt-5.5", "gemini-2.5-pro", "totally-unknown-model-x"):
        limits = capabilities.get_attachment_limits(model)
        assert limits["max_image_dimension"] == capabilities.DEFAULT_MAX_IMAGE_DIMENSION == 2000


def test_family_rows_still_win_over_the_defaults(monkeypatch):
    # The merge must not let a default shadow a row: OpenAI's explicit None
    # page cap and Gemini's larger counts are row values, not defaults.
    _set_model_cache(monkeypatch, {})

    assert capabilities.get_attachment_limits("gpt-5.5")["max_pdf_pages"] is None
    assert capabilities.get_attachment_limits("gemini-2.5-pro")["max_images_per_request"] == 3000
    assert (
        capabilities.get_attachment_limits("totally-unknown-model-x")["max_pdf_pages"] == 100
    )


def test_get_attachment_limits_matches_openai_family(monkeypatch):
    _set_model_cache(monkeypatch, {})

    limits = capabilities.get_attachment_limits("gpt-5.5")
    assert limits["max_images_per_request"] == 1500
    assert limits["max_total_bytes"] == 512 * 1024 * 1024
    # OpenAI does not publish a per-PDF page cap.
    assert limits["max_pdf_pages"] is None


def test_get_attachment_limits_matches_gemini_family(monkeypatch):
    _set_model_cache(monkeypatch, {})

    limits = capabilities.get_attachment_limits("gemini-2.5-pro")
    assert limits["max_images_per_request"] == 3000
    assert limits["max_pdf_pages"] == 1000


def test_get_attachment_limits_falls_back_to_defaults_for_unknown(monkeypatch):
    _set_model_cache(monkeypatch, {})

    limits = capabilities.get_attachment_limits("totally-unknown-model-x")
    assert limits["max_images_per_request"] == 16
    assert limits["max_pdf_pages"] == 100


def test_get_attachment_limits_uses_live_modelinfo_overrides(monkeypatch):
    _set_model_cache(
        monkeypatch,
        {
            "anthropic/claude-mystery": ModelInfo(
                id="anthropic/claude-mystery",
                max_images_per_request=7,
                max_image_bytes=1234,
                max_image_dimension=8000,
                max_pdf_pages=42,
                max_total_attachment_bytes=999,
            )
        },
    )

    limits = capabilities.get_attachment_limits("anthropic/claude-mystery")
    assert limits["max_images_per_request"] == 7
    assert limits["max_image_bytes"] == 1234
    assert limits["max_image_dimension"] == 8000  # a live cap beats the table
    assert limits["max_pdf_pages"] == 42
    assert limits["max_total_bytes"] == 999


def test_evaluate_attachment_compatibility_anthropic_uses_live_modalities(monkeypatch):
    _set_model_cache(
        monkeypatch,
        {
            "claude-opus-4-7": ModelInfo(
                id="claude-opus-4-7",
                input_modalities={"text", "image", "file"},
            )
        },
    )

    report = capabilities.evaluate_attachment_compatibility(
        "claude-opus-4-7",
        "anthropic",
        [
            {"file_type": "image", "mime_type": "image/png", "file_name": "a.png", "data_url": "data:,"},
            {"file_type": "document", "mime_type": "application/pdf", "file_name": "b.pdf", "data_url": "data:,"},
        ],
    )

    assert report["compatible"] is True
    assert report["model_input_modalities"] == ["file", "image", "text"]


def test_evaluate_attachment_compatibility_anthropic_flags_unreported_file(monkeypatch):
    _set_model_cache(
        monkeypatch,
        {
            "claude-image-only": ModelInfo(
                id="claude-image-only",
                input_modalities={"text", "image"},
            )
        },
    )

    report = capabilities.evaluate_attachment_compatibility(
        "claude-image-only",
        "anthropic",
        [
            {"file_type": "document", "mime_type": "application/pdf", "file_name": "b.pdf", "data_url": "data:,"},
        ],
    )

    assert report["compatible"] is False
    assert "file" in report["unsupported_modalities"]


# ---------------------------------------------------------------------------
# F8 characterization suite: full-branch coverage of
# evaluate_attachment_compatibility. These lock the public contract (the
# `compatible` bool, the three sorted modality lists, and the warning strings +
# order) so the decomposition into _classify_attachment / _modality_supported
# stays behavior-preserving. They pass against the pre- and post-refactor code.
# ---------------------------------------------------------------------------

def _att(file_type, mime_type, file_name="f"):
    return {
        "file_type": file_type,
        "mime_type": mime_type,
        "file_name": file_name,
        "data_url": "data:,",
    }


def test_eval_empty_and_none_attachments_are_compatible(monkeypatch):
    _clear_model_cache(monkeypatch)
    for attachments in (None, []):
        report = capabilities.evaluate_attachment_compatibility("m", "openai", attachments)
        assert report == {
            "compatible": True,
            "model_input_modalities": [],
            "required_modalities": [],
            "unsupported_modalities": [],
            "warnings": [],
        }


def test_eval_else_provider_never_consults_live_modalities(monkeypatch):
    # A non-openrouter/anthropic provider must NOT report live modalities, even
    # when the model is cached with them.
    _set_model_cache(
        monkeypatch,
        {"m": ModelInfo(id="m", input_modalities={"text", "image", "file"})},
    )
    report = capabilities.evaluate_attachment_compatibility("m", "openai", [_att("image", "image/png")])
    assert report["model_input_modalities"] == []
    assert report["compatible"] is True


def test_eval_else_provider_image_static_fallback(monkeypatch):
    _clear_model_cache(monkeypatch)
    monkeypatch.setattr(capabilities, "supports_vision", lambda mid: False)
    monkeypatch.setattr(capabilities, "supports_documents", lambda mid: True)
    report = capabilities.evaluate_attachment_compatibility("m", "openai", [_att("image", "image/png")])
    assert report["compatible"] is False
    assert report["required_modalities"] == ["image"]
    assert report["unsupported_modalities"] == ["image"]

    monkeypatch.setattr(capabilities, "supports_vision", lambda mid: True)
    ok = capabilities.evaluate_attachment_compatibility("m", "openai", [_att("image", "image/png")])
    assert ok["compatible"] is True
    assert ok["unsupported_modalities"] == []


def test_eval_pdf_required_modality_is_file(monkeypatch):
    _clear_model_cache(monkeypatch)
    monkeypatch.setattr(capabilities, "supports_vision", lambda mid: True)
    monkeypatch.setattr(capabilities, "supports_documents", lambda mid: True)
    report = capabilities.evaluate_attachment_compatibility(
        "m", "openai", [_att("document", "application/pdf", "b.pdf")]
    )
    assert report["required_modalities"] == ["file"]
    assert report["compatible"] is True


def test_eval_else_provider_pdf_static_fallback(monkeypatch):
    _clear_model_cache(monkeypatch)
    monkeypatch.setattr(capabilities, "supports_vision", lambda mid: True)
    monkeypatch.setattr(capabilities, "supports_documents", lambda mid: False)
    report = capabilities.evaluate_attachment_compatibility(
        "m", "openai", [_att("document", "application/pdf", "b.pdf")]
    )
    assert report["compatible"] is False
    assert report["unsupported_modalities"] == ["file"]


def test_eval_text_document_types_supported(monkeypatch):
    _clear_model_cache(monkeypatch)
    monkeypatch.setattr(capabilities, "supports_vision", lambda mid: True)
    monkeypatch.setattr(capabilities, "supports_documents", lambda mid: True)
    for mime, name in (("text/plain", "a.txt"), ("text/markdown", "a.md"), ("text/csv", "a.csv")):
        report = capabilities.evaluate_attachment_compatibility("m", "openai", [_att("document", mime, name)])
        assert report["required_modalities"] == ["text"], mime
        assert report["compatible"] is True, mime


_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.mark.parametrize(
    "declared_type, mime, name, expected_mime",
    [
        ("document", _XLSX, "book.xlsx", _XLSX),
        ("document", _DOCX, "letter.docx", _DOCX),
        # No usable MIME (a picker on a host with no Office type registered,
        # Telegram): the extension decides.
        ("", "", "book.xlsx", _XLSX),
        ("", "application/octet-stream", "Letter.DOCX", _DOCX),
    ],
)
def test_office_documents_are_documents_needing_only_text(
    monkeypatch, declared_type, mime, name, expected_mime
):
    """#674: the sandbox extracts DOCX and XLSX to text, so they are
    supported documents and no model lacks the modality for them."""
    _clear_model_cache(monkeypatch)
    monkeypatch.setattr(capabilities, "supports_documents", lambda mid: False)
    monkeypatch.setattr(capabilities, "supports_vision", lambda mid: False)

    assert capabilities.infer_mime_type(mime, name) == expected_mime
    assert capabilities.normalize_attachment_file_type(declared_type, mime, name) == "document"
    report = capabilities.evaluate_attachment_compatibility(
        "m", "openai", [_att(declared_type or "document", mime, name)]
    )
    assert report["compatible"] is True
    assert report["required_modalities"] == ["text"]
    assert report["warnings"] == []


@pytest.mark.parametrize(
    "mime, name",
    [
        ("", "old.doc"),
        ("application/msword", "old.doc"),
        ("", "old.xls"),
        ("application/vnd.ms-excel", "old.xls"),
        ("", "deck.pptx"),
        ("application/vnd.openxmlformats-officedocument.presentationml.presentation", "deck.pptx"),
    ],
)
def test_legacy_and_unread_office_formats_stay_unsupported(mime, name):
    """python-docx and openpyxl cannot read .doc/.xls, and nothing extracts
    .pptx: accepting them would sandbox a file the agent gets no text for."""
    assert capabilities.normalize_attachment_file_type("", mime, name) == "unknown"


def test_eval_unsupported_document_mime_warns_exact_string(monkeypatch):
    _clear_model_cache(monkeypatch)
    report = capabilities.evaluate_attachment_compatibility(
        "m", "openai", [_att("document", "application/msword", "a.doc")]
    )
    assert report["compatible"] is False
    assert report["unsupported_modalities"] == ["document"]
    assert report["warnings"] == [
        "Unsupported document type 'application/msword'. "
        "Supported documents are PDF, DOCX, XLSX, TXT, MD, and CSV."
    ]


def test_eval_unsupported_attachment_type_warns_exact_string(monkeypatch):
    _clear_model_cache(monkeypatch)
    report = capabilities.evaluate_attachment_compatibility(
        "m", "openai", [_att("video", "video/mp4", "a.mp4")]
    )
    assert report["compatible"] is False
    assert report["unsupported_modalities"] == ["document"]
    assert report["warnings"] == [
        "Unsupported attachment type. Supported types are image and document."
    ]


def test_eval_openrouter_image_unsupported_when_not_reported(monkeypatch):
    _set_model_cache(monkeypatch, {"m": ModelInfo(id="m", input_modalities={"text"})})
    report = capabilities.evaluate_attachment_compatibility("m", "openrouter", [_att("image", "image/png")])
    assert report["compatible"] is False
    assert report["unsupported_modalities"] == ["image"]
    assert report["model_input_modalities"] == ["text"]


def test_eval_openrouter_pdf_warns_but_stays_compatible(monkeypatch):
    # OpenRouter can pre-parse PDFs: warn when file input is unreported, but never
    # mark the attachment incompatible.
    _set_model_cache(monkeypatch, {"m": ModelInfo(id="m", input_modalities={"text", "image"})})
    report = capabilities.evaluate_attachment_compatibility(
        "m", "openrouter", [_att("document", "application/pdf", "b.pdf")]
    )
    assert report["compatible"] is True
    assert "file" not in report["unsupported_modalities"]
    assert report["warnings"] == [
        "This model does not report native file input. "
        "OpenRouter may parse PDFs before sending text to the model."
    ]


def test_eval_openrouter_pdf_no_warning_when_no_modalities_reported(monkeypatch):
    _clear_model_cache(monkeypatch)
    monkeypatch.setattr(capabilities, "supports_vision", lambda mid: True)
    monkeypatch.setattr(capabilities, "supports_documents", lambda mid: True)
    report = capabilities.evaluate_attachment_compatibility(
        "m", "openrouter", [_att("document", "application/pdf", "b.pdf")]
    )
    assert report["warnings"] == []
    assert report["unsupported_modalities"] == []
    assert report["compatible"] is True


def test_eval_anthropic_pdf_static_fallback_when_no_modalities(monkeypatch):
    _clear_model_cache(monkeypatch)
    monkeypatch.setattr(capabilities, "supports_vision", lambda mid: True)
    monkeypatch.setattr(capabilities, "supports_documents", lambda mid: False)
    report = capabilities.evaluate_attachment_compatibility(
        "m", "anthropic", [_att("document", "application/pdf", "b.pdf")]
    )
    assert report["compatible"] is False
    assert report["unsupported_modalities"] == ["file"]
    assert report["model_input_modalities"] == []


def test_eval_text_unsupported_when_reported_modalities_lack_text(monkeypatch):
    _set_model_cache(monkeypatch, {"m": ModelInfo(id="m", input_modalities={"image"})})
    report = capabilities.evaluate_attachment_compatibility(
        "m", "anthropic", [_att("document", "text/plain", "a.txt")]
    )
    assert report["compatible"] is False
    assert report["unsupported_modalities"] == ["text"]


def test_eval_mixed_attachments_all_supported_anthropic(monkeypatch):
    _set_model_cache(
        monkeypatch,
        {"m": ModelInfo(id="m", input_modalities={"text", "image", "file"})},
    )
    report = capabilities.evaluate_attachment_compatibility(
        "m",
        "anthropic",
        [
            _att("image", "image/png"),
            _att("document", "application/pdf", "b.pdf"),
            _att("document", "text/plain", "a.txt"),
        ],
    )
    assert report["compatible"] is True
    assert report["required_modalities"] == ["file", "image", "text"]
    assert report["model_input_modalities"] == ["file", "image", "text"]
    assert report["warnings"] == []


def test_eval_anthropic_image_unsupported_when_reported_modalities_lack_image(monkeypatch):
    # The image check is now provider-agnostic; assert the anthropic arm too so a
    # future re-divergence from the openrouter path is caught.
    _set_model_cache(monkeypatch, {"m": ModelInfo(id="m", input_modalities={"text", "file"})})
    report = capabilities.evaluate_attachment_compatibility("m", "anthropic", [_att("image", "image/png")])
    assert report["compatible"] is False
    assert report["unsupported_modalities"] == ["image"]


def test_eval_multiple_unsupported_modalities_are_sorted(monkeypatch):
    _set_model_cache(monkeypatch, {"m": ModelInfo(id="m", input_modalities={"text"})})
    report = capabilities.evaluate_attachment_compatibility(
        "m",
        "anthropic",
        [
            _att("image", "image/png"),
            _att("document", "application/pdf", "b.pdf"),
            _att("document", "application/msword", "d.doc"),
        ],
    )
    assert report["compatible"] is False
    assert report["unsupported_modalities"] == ["document", "file", "image"]


def test_eval_provider_normalized_before_match(monkeypatch):
    _set_model_cache(
        monkeypatch,
        {"m": ModelInfo(id="m", input_modalities={"text", "image", "file"})},
    )
    report = capabilities.evaluate_attachment_compatibility("m", "  AnThRoPic  ", [_att("image", "image/png")])
    # Mixed-case/whitespace provider is normalized, so live modalities are consulted.
    assert report["model_input_modalities"] == ["file", "image", "text"]
    assert report["compatible"] is True


def test_eval_falsy_provider_uses_static_fallback(monkeypatch):
    # Both "" and None are normalized via `(provider or "")` and must take the
    # non-live (static-fallback) path. None is off the `str` contract but the
    # function defends against it, so the test does too.
    _clear_model_cache(monkeypatch)
    monkeypatch.setattr(capabilities, "supports_vision", lambda mid: True)
    for provider in ("", cast(str, None)):
        report = capabilities.evaluate_attachment_compatibility("m", provider, [_att("image", "image/png")])
        assert report["model_input_modalities"] == []
        assert report["compatible"] is True


def test_eval_warning_order_loop_warnings_precede_openrouter_pdf_note(monkeypatch):
    # An unsupported attachment (loop warning) plus an OpenRouter PDF (post-loop
    # warning): the loop warning must come first.
    _set_model_cache(monkeypatch, {"m": ModelInfo(id="m", input_modalities={"text", "image"})})
    report = capabilities.evaluate_attachment_compatibility(
        "m",
        "openrouter",
        [
            _att("document", "application/msword", "a.doc"),
            _att("document", "application/pdf", "b.pdf"),
        ],
    )
    assert report["warnings"] == [
        "Unsupported document type 'application/msword'. "
        "Supported documents are PDF, DOCX, XLSX, TXT, MD, and CSV.",
        "This model does not report native file input. "
        "OpenRouter may parse PDFs before sending text to the model.",
    ]


def test_modality_supported_prefers_reported_modalities(monkeypatch):
    # When modalities are reported, the static fallbacks must not be consulted.
    monkeypatch.setattr(capabilities, "supports_vision", lambda mid: False)
    monkeypatch.setattr(capabilities, "supports_documents", lambda mid: False)
    assert capabilities._modality_supported("m", "image", {"image"}) is True
    assert capabilities._modality_supported("m", "file", {"image"}) is False
    assert capabilities._modality_supported("m", "text", {"text"}) is True
    assert capabilities._modality_supported("m", "text", {"image"}) is False


def test_modality_supported_static_fallback_when_unreported(monkeypatch):
    monkeypatch.setattr(capabilities, "supports_vision", lambda mid: True)
    monkeypatch.setattr(capabilities, "supports_documents", lambda mid: False)
    assert capabilities._modality_supported("m", "image", set()) is True
    assert capabilities._modality_supported("m", "file", set()) is False
    # text has no static fallback: unreported text is treated as supported.
    assert capabilities._modality_supported("m", "text", set()) is True


def test_classify_attachment_outcomes():
    assert capabilities._classify_attachment(
        {"file_type": "image", "mime_type": "image/png", "file_name": "a.png"}
    ) == ("image", False, False, None)

    assert capabilities._classify_attachment(
        {"file_type": "document", "mime_type": "application/pdf", "file_name": "b.pdf"}
    ) == ("file", True, False, None)

    assert capabilities._classify_attachment(
        {"file_type": "document", "mime_type": "text/plain", "file_name": "c.txt"}
    ) == ("text", False, False, None)

    other = capabilities._classify_attachment(
        {"file_type": "document", "mime_type": "application/msword", "file_name": "d.doc"}
    )
    assert other.required_modality is None
    assert other.is_pdf is False
    assert other.unsupported is True
    assert other.warning == (
        "Unsupported document type 'application/msword'. "
        "Supported documents are PDF, DOCX, XLSX, TXT, MD, and CSV."
    )

    unknown = capabilities._classify_attachment(
        {"file_type": "video", "mime_type": "video/mp4", "file_name": "e.mp4"}
    )
    assert unknown.required_modality is None
    assert unknown.unsupported is True
    assert unknown.warning == "Unsupported attachment type. Supported types are image and document."


def test_refresh_anthropic_models_parses_capability_block(monkeypatch):
    _set_model_cache(monkeypatch, {})
    monkeypatch.setattr(
        capabilities,
        "_live_model_cache",
        {},
    )

    # NB: the output ceiling is `max_tokens` on Anthropic's model object (the
    # same name as the request parameter it bounds). `max_output_tokens` does
    # not exist in the API; this fixture used to carry that phantom name, which
    # is part of how the real parser went two and a half weeks reading a field
    # that was always absent. See test_refresh_anthropic_models_reads_max_tokens.
    sample_response = {
        "data": [
            {
                "id": "claude-opus-4-7",
                "display_name": "Claude Opus 4.7",
                "max_input_tokens": 200000,
                "max_tokens": 8192,
                "capabilities": {
                    "image_input": {"supported": True},
                    "pdf_input": {"supported": True},
                },
            },
            {
                "id": "claude-haiku-3-5",
                "display_name": "Claude Haiku 3.5",
                "max_input_tokens": 200000,
                "capabilities": {
                    "image_input": {"supported": True},
                    "pdf_input": {"supported": False},
                },
            },
        ]
    }

    class _FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    def fake_get(url, headers=None, timeout=None):
        assert url.endswith("/v1/models")
        assert headers["x-api-key"] == "sk-test"
        return _FakeResponse(sample_response)

    monkeypatch.setattr(capabilities.httpx, "get", fake_get)

    count = capabilities.refresh_anthropic_models(
        base_url="https://api.anthropic.com",
        api_key="sk-test",
    )

    assert count == 2
    opus = capabilities._lookup_model("claude-opus-4-7")
    assert opus is not None
    assert "image" in opus.input_modalities
    assert "file" in opus.input_modalities
    assert opus.context_length == 200000
    assert opus.max_completion_tokens == 8192
    haiku = capabilities._lookup_model("claude-haiku-3-5")
    assert haiku is not None
    assert "image" in haiku.input_modalities
    assert "file" not in haiku.input_modalities
    # Absent on the wire stays None rather than becoming a bogus 0.
    assert haiku.max_completion_tokens is None


def _fake_models_response(monkeypatch, payload):
    class _FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    monkeypatch.setattr(
        capabilities.httpx, "get", lambda url, headers=None, timeout=None: _FakeResponse()
    )


def test_refresh_anthropic_models_reads_max_tokens_not_max_output_tokens(monkeypatch):
    # Anthropic's model object names the output ceiling `max_tokens`. There is
    # no `max_output_tokens` field in the API, so reading that name resolved to
    # None for every model and this tier silently learned nothing (the
    # fallthrough to the catalog tier hid it) until a model absent from the
    # catalog (claude-sonnet-5) fell all the way through to langchain's 4096.
    _set_model_cache(monkeypatch, {})
    monkeypatch.setattr(capabilities, "_live_model_cache", {})
    _fake_models_response(
        monkeypatch,
        {
            "data": [
                {
                    "id": "claude-sonnet-5",
                    "display_name": "Claude Sonnet 5",
                    "max_input_tokens": 1000000,
                    "max_tokens": 128000,
                }
            ]
        },
    )

    assert capabilities.refresh_anthropic_models(
        base_url="https://api.anthropic.com", api_key="sk-test"
    ) == 1
    info = capabilities._lookup_model("claude-sonnet-5")
    assert info is not None
    assert info.max_completion_tokens == 128000


def test_refresh_anthropic_models_accepts_max_output_tokens_alias(monkeypatch):
    # Retained only for Anthropic-compatible gateways that invent the
    # friendlier name; the real API never sends it.
    _set_model_cache(monkeypatch, {})
    monkeypatch.setattr(capabilities, "_live_model_cache", {})
    _fake_models_response(
        monkeypatch,
        {"data": [{"id": "gateway-model", "max_output_tokens": 4242}]},
    )

    capabilities.refresh_anthropic_models(
        base_url="https://gateway.example", api_key="sk-test"
    )
    info = capabilities._lookup_model("gateway-model")
    assert info is not None
    assert info.max_completion_tokens == 4242


def _clear_probe_cache(monkeypatch) -> None:
    monkeypatch.setattr(capabilities, "_probe_cache", {})
    monkeypatch.setattr(capabilities, "_probe_cache_ts", {})
    monkeypatch.setattr(capabilities, "_probe_transient_streak", {})


def _fake_probe_post(monkeypatch, status_code, payload, calls=None):
    class _FakeResponse:
        def __init__(self):
            self.status_code = status_code
            self.text = json.dumps(payload) if isinstance(payload, dict) else str(payload)

        def json(self):
            if not isinstance(payload, dict):
                raise ValueError("not json")
            return payload

    def fake_post(url, headers=None, json=None, timeout=None):
        if calls is not None:
            calls.append(json)
        return _FakeResponse()

    monkeypatch.setattr(capabilities.httpx, "post", fake_post)


def test_probe_max_output_tokens_parses_ceiling_from_rejection(monkeypatch):
    # The provider is the only source that knows a model it has just shipped.
    # An over-limit request is refused BEFORE inference, and the refusal names
    # the real ceiling. This is the only tier that works through a gateway
    # serving no capability metadata at all (CLIProxy).
    _clear_probe_cache(monkeypatch)
    calls: list = []
    _fake_probe_post(
        monkeypatch,
        400,
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": (
                    "max_tokens: 99999999 > 128000, which is the maximum "
                    "allowed number of output tokens for claude-sonnet-5"
                ),
            },
        },
        calls=calls,
    )

    assert capabilities.probe_max_output_tokens(
        "claude-sonnet-5", base_url="http://proxy:8317", api_key="k"
    ) == 128000
    # The probe must deliberately overshoot so the request is ALWAYS refused:
    # it learns the ceiling from the rejection, so a value a real model could
    # accept returns a completion instead of an answer, and the probe silently
    # stops working. Assert the PROPERTY, not equality with the constant:
    # comparing to `_PROBE_REQUEST_MAX_TOKENS` is a tautology that holds for any
    # value the constant might be changed to, including 100 (verified: setting
    # it to 100 broke the probe and this assertion still passed).
    assert calls[0]["max_tokens"] >= 1_000_000, (
        "the probe must overshoot any plausible real ceiling, or it will be "
        f"answered instead of refused (sent {calls[0]['max_tokens']})"
    )


def test_probe_max_output_tokens_caches_and_does_not_refetch(monkeypatch):
    _clear_probe_cache(monkeypatch)
    calls: list = []
    _fake_probe_post(
        monkeypatch,
        400,
        {"error": {"message": "max_tokens: 99999999 > 64000, which is the maximum allowed number of output tokens for m"}},
        calls=calls,
    )

    for _ in range(3):
        assert capabilities.probe_max_output_tokens(
            "m", base_url="http://proxy:8317", api_key="k"
        ) == 64000
    assert len(calls) == 1


@pytest.mark.parametrize(
    "status_code,payload",
    [
        (200, {"content": [{"type": "text", "text": "hi"}]}),   # accepted, no ceiling
        (500, {"error": {"message": "upstream exploded"}}),      # server error
        (401, {"error": {"message": "invalid api key"}}),        # auth failure
        (400, {"error": {"message": "some reworded validation error"}}),
        (400, "not json at all"),
    ],
)
def test_probe_max_output_tokens_fails_soft(monkeypatch, status_code, payload):
    # Only a 4xx carrying the documented message is trusted. Everything else
    # resolves to None so the caller falls through to the next tier, rather
    # than to a confidently wrong number.
    _clear_probe_cache(monkeypatch)
    _fake_probe_post(monkeypatch, status_code, payload)
    assert capabilities.probe_max_output_tokens(
        "m", base_url="http://proxy:8317", api_key="k"
    ) is None


def test_probe_max_output_tokens_survives_network_failure(monkeypatch):
    _clear_probe_cache(monkeypatch)

    def boom(*args, **kwargs):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(capabilities.httpx, "post", boom)
    assert capabilities.probe_max_output_tokens(
        "m", base_url="http://proxy:8317", api_key="k"
    ) is None


def test_probe_max_output_tokens_noop_without_credentials(monkeypatch):
    _clear_probe_cache(monkeypatch)
    calls: list = []
    # Counted, never raised: probe_max_output_tokens wraps the request in
    # `except Exception`, and AssertionError is an Exception, so a raising fake
    # is swallowed and the test would pass even with the gate deleted.
    monkeypatch.setattr(
        capabilities.httpx, "post", lambda *a, **k: calls.append(a) or _unreachable()
    )
    assert capabilities.probe_max_output_tokens("m", base_url="http://p", api_key="") is None
    assert capabilities.probe_max_output_tokens("m", base_url="", api_key="k") is None
    assert capabilities.probe_max_output_tokens("", base_url="http://p", api_key="k") is None
    assert calls == []


def _unreachable():  # pragma: no cover - only runs if a gate regresses
    raise RuntimeError("unreachable")


def test_probe_trusts_only_a_4xx_even_when_the_message_matches(monkeypatch):
    """Isolates the status gate.

    Every other fails-soft case is rejected by the regex, so none of them prove
    the status check does anything. This one carries a perfectly parseable
    ceiling on a 500: a server error is not a validation verdict, and treating
    it as one would cache a number nobody asserted.
    """
    _clear_probe_cache(monkeypatch)
    _fake_probe_post(
        monkeypatch,
        500,
        {
            "error": {
                "message": (
                    "max_tokens: 99999999 > 128000, which is the maximum "
                    "allowed number of output tokens for m"
                )
            }
        },
    )
    assert (
        capabilities.probe_max_output_tokens("m", base_url="http://p", api_key="k")
        is None
    )


def test_probe_caches_negatives_so_a_blind_gateway_is_asked_once(monkeypatch):
    """The negative cache is what bounds live construction-time I/O.

    The probe runs from _create_anthropic_llm, so an endpoint that does not
    speak this dialect would otherwise cost a fresh 8s-timeout round trip on
    EVERY LLM construction, in production and in CI alike.
    """
    _clear_probe_cache(monkeypatch)
    calls: list = []
    _fake_probe_post(monkeypatch, 200, {"content": []}, calls=calls)

    for _ in range(3):
        assert (
            capabilities.probe_max_output_tokens("m", base_url="http://p", api_key="k")
            is None
        )
    assert len(calls) == 1


def test_probe_negative_cache_expires_sooner_than_a_positive_one(monkeypatch):
    """A blind gateway may start answering; a known ceiling will not change.

    Hence the split TTL. Both halves are pinned here because nothing else
    advances the clock, and a TTL that silently became infinite (or zero) would
    look identical to a working cache in every other test.
    """
    _clear_probe_cache(monkeypatch)
    calls: list = []
    _fake_probe_post(monkeypatch, 200, {"content": []}, calls=calls)
    now = [1_000_000.0]
    monkeypatch.setattr(capabilities.time, "time", lambda: now[0])

    assert capabilities.probe_max_output_tokens("m", base_url="http://p", api_key="k") is None
    assert len(calls) == 1

    now[0] += capabilities._PROBE_FAILURE_TTL_SECONDS - 1
    assert capabilities.probe_max_output_tokens("m", base_url="http://p", api_key="k") is None
    assert len(calls) == 1  # still inside the negative TTL

    now[0] += 2
    assert capabilities.probe_max_output_tokens("m", base_url="http://p", api_key="k") is None
    assert len(calls) == 2  # negative TTL expired: re-probed


def test_probe_positive_cache_survives_the_negative_ttl(monkeypatch):
    _clear_probe_cache(monkeypatch)
    calls: list = []
    _fake_probe_post(
        monkeypatch,
        400,
        {"error": {"message": "max_tokens: 99999999 > 64000, which is the maximum allowed number of output tokens for m"}},
        calls=calls,
    )
    now = [1_000_000.0]
    monkeypatch.setattr(capabilities.time, "time", lambda: now[0])

    assert capabilities.probe_max_output_tokens("m", base_url="http://p", api_key="k") == 64000
    now[0] += capabilities._PROBE_FAILURE_TTL_SECONDS + 1
    assert capabilities.probe_max_output_tokens("m", base_url="http://p", api_key="k") == 64000
    assert len(calls) == 1  # a real ceiling is held for the long TTL

    now[0] += capabilities._PROBE_TTL_SECONDS
    assert capabilities.probe_max_output_tokens("m", base_url="http://p", api_key="k") == 64000
    assert len(calls) == 2  # positive TTL expired: re-probed


# -- Transient probe failures retry soon; definitive negatives do not --------
#
# Measured 2026-12-08 (local slim): a scheduled TODO started a turn 9 s before
# the native CLIProxy was listening, the probe failed to connect, and that
# failure was cached for the full 15-minute negative TTL. Every resolution in
# the window (52 across three turns) fell to langchain-anthropic's 4096 while
# the proxy sat ready. "The endpoint could not answer" is not "the endpoint
# does not speak this dialect", and only the second deserves the long TTL.

_CEILING_REJECTION = (
    400,
    {
        "error": {
            "message": (
                "max_tokens: 99999999 > 128000, which is the maximum "
                "allowed number of output tokens for m"
            )
        }
    },
)


class _ProbeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


def _resolve_probe_outcome(outcome):
    """An outcome is an exception instance (raised, as httpx does for a refused
    connection or a timeout) or a ``(status_code, payload)`` pair."""
    if isinstance(outcome, Exception):
        raise outcome
    return _ProbeResponse(*outcome)


def _scripted_probe_post(monkeypatch, outcomes):
    """Answer successive probe requests from ``outcomes``, repeating the last.

    Returns the list of request bodies sent, so a test counts REQUESTS, not
    results.
    """

    calls: list = []

    def fake_post(url, headers=None, json=None, timeout=None):
        outcome = outcomes[min(len(calls), len(outcomes) - 1)]
        calls.append(json)
        return _resolve_probe_outcome(outcome)

    monkeypatch.setattr(capabilities.httpx, "post", fake_post)
    return calls


def _probe_clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(capabilities.time, "time", lambda: now[0])
    return now


def _probe_m():
    return capabilities.probe_max_output_tokens("m", base_url="http://p", api_key="k")


def test_probe_retries_soon_after_a_refused_connection(monkeypatch):
    """The boot race: the endpoint is not up yet, then it is.

    The ceiling must arrive on the first resolution after the short retry
    window, not 15 minutes later, and must then be held like any other.
    """
    _clear_probe_cache(monkeypatch)
    calls = _scripted_probe_post(
        monkeypatch, [httpx.ConnectError("connection refused"), _CEILING_REJECTION]
    )
    now = _probe_clock(monkeypatch)

    assert _probe_m() is None
    assert len(calls) == 1

    now[0] += 29
    assert _probe_m() is None
    assert len(calls) == 1  # inside the retry window: no second request

    now[0] += 2
    assert _probe_m() == 128000
    assert len(calls) == 2

    now[0] += capabilities._PROBE_FAILURE_TTL_SECONDS + 1
    assert _probe_m() == 128000
    assert len(calls) == 2  # a real ceiling outlives every failure TTL


@pytest.mark.parametrize(
    "outcome",
    [
        httpx.ConnectError("connection refused"),
        httpx.ReadTimeout("timed out"),
        (503, {"error": {"message": "auth_unavailable: no auth available"}}),
        (500, {"error": {"message": "upstream exploded"}}),
        (429, {"error": {"message": "rate limited"}}),
        (408, {"error": {"message": "request timeout"}}),
    ],
    ids=["connect-refused", "timeout", "503", "500", "429", "408"],
)
def test_probe_treats_an_endpoint_that_could_not_answer_as_transient(
    monkeypatch, outcome
):
    _clear_probe_cache(monkeypatch)
    calls = _scripted_probe_post(monkeypatch, [outcome, _CEILING_REJECTION])
    now = _probe_clock(monkeypatch)

    assert _probe_m() is None
    now[0] += 29
    assert _probe_m() is None
    assert len(calls) == 1  # the failure IS cached: no probe per resolution
    now[0] += 2
    assert _probe_m() == 128000
    assert len(calls) == 2


@pytest.mark.parametrize(
    "outcome",
    [
        (200, {"content": [{"type": "text", "text": "hi"}]}),
        (401, {"error": {"message": "invalid api key"}}),
        (400, {"error": {"message": "some reworded validation error"}}),
        (400, ["not", "a", "mapping"]),
        (501, {"error": {"message": "not implemented"}}),
        httpx.UnsupportedProtocol("no scheme"),
        RuntimeError("not a transport failure"),
    ],
    ids=[
        "accepted",
        "auth",
        "reworded",
        "unreadable",
        "501",
        "bad-scheme",
        "non-transport-error",
    ],
)
def test_probe_still_asks_a_blind_endpoint_once_per_long_ttl(monkeypatch, outcome):
    """The endpoint answered and the answer was not the rejection (or the
    request can never be sent): asking again in 30 s learns nothing, so the
    short retry must not apply."""
    _clear_probe_cache(monkeypatch)
    calls = _scripted_probe_post(monkeypatch, [outcome])
    now = _probe_clock(monkeypatch)

    assert _probe_m() is None
    now[0] += capabilities._PROBE_FAILURE_TTL_SECONDS - 1
    assert _probe_m() is None
    assert len(calls) == 1

    now[0] += 2
    assert _probe_m() is None
    assert len(calls) == 2


def test_probe_backs_off_while_the_endpoint_stays_down(monkeypatch):
    """Consecutive transient failures double the wait, capped at the long TTL.

    The backoff is the point: the warm path runs this probe before each LLM
    call, so an endpoint that hangs until the timeout must not be asked every
    30 s for the whole outage. After the ramp it settles at one probe per
    15-minute negative TTL, the rate the single TTL always allowed.
    """
    _clear_probe_cache(monkeypatch)
    calls = _scripted_probe_post(monkeypatch, [httpx.ConnectError("refused")])
    now = _probe_clock(monkeypatch)

    assert _probe_m() is None
    waits = []
    for _ in range(8):
        sent = len(calls)
        start = now[0]
        # Step in 10 s ticks until the probe goes out again.
        while len(calls) == sent:
            now[0] += 10
            assert _probe_m() is None
            assert now[0] - start <= capabilities._PROBE_FAILURE_TTL_SECONDS + 10
        waits.append(now[0] - start)

    assert waits[0] == 40  # first tick past the 30 s window
    assert waits[:5] == sorted(waits[:5]) and waits[4] > 4 * waits[0]
    # Converged on the long TTL.
    assert waits[-1] == waits[-2] == capabilities._PROBE_FAILURE_TTL_SECONDS + 10


def test_probe_backoff_resets_once_the_endpoint_answers(monkeypatch):
    """A success (or a definitive negative) ends the outage: the next
    transient failure starts again from the short window."""
    _clear_probe_cache(monkeypatch)
    refused = httpx.ConnectError("refused")
    calls = _scripted_probe_post(
        monkeypatch,
        [refused, refused, refused, _CEILING_REJECTION, refused, _CEILING_REJECTION],
    )
    now = _probe_clock(monkeypatch)

    assert _probe_m() is None  # failure 1: retry in 30 s
    now[0] += 31
    assert _probe_m() is None  # failure 2: retry in 60 s
    now[0] += 61
    assert _probe_m() is None  # failure 3: retry in 120 s
    now[0] += 121
    assert _probe_m() == 128000
    assert len(calls) == 4

    # The ceiling expires a day later and the endpoint is down again (the
    # known ceiling keeps being served; the retry schedule is what is pinned).
    now[0] += capabilities._PROBE_TTL_SECONDS + 1
    assert _probe_m() == 128000
    assert len(calls) == 5
    now[0] += 29
    assert _probe_m() == 128000
    assert len(calls) == 5
    now[0] += 31  # a fresh outage waits 30 s, not the old 240 s
    assert _probe_m() == 128000
    assert len(calls) == 6


def _overlapping_probe_post(monkeypatch, now, outer, inner):
    """Make a second probe for the same key run while the first is on the wire.

    Two turns warming at boot both miss the cache and both send the request.
    The first request, before it resolves to ``outer``, triggers a nested probe
    that resolves to ``inner`` and reaches the cache first. Every request takes
    a second of the fake clock, so the nested write lands strictly after the
    outer probe started (the realistic case, not just an equal timestamp).
    """

    calls: list = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json)
        position = len(calls)
        now[0] += 1
        if position == 1:
            _probe_m()
            now[0] += 1
            return _resolve_probe_outcome(outer)
        if position == 2:
            return _resolve_probe_outcome(inner)
        return _resolve_probe_outcome(_CEILING_REJECTION)

    monkeypatch.setattr(capabilities.httpx, "post", fake_post)
    return calls


def test_two_probes_seeing_one_outage_count_it_once(monkeypatch):
    """Otherwise two turns at boot would double the wait before the retry."""
    _clear_probe_cache(monkeypatch)
    refused = httpx.ConnectError("refused")
    now = _probe_clock(monkeypatch)
    calls = _overlapping_probe_post(monkeypatch, now, outer=refused, inner=refused)

    assert _probe_m() is None
    assert len(calls) == 2

    now[0] += 31
    assert _probe_m() == 128000  # still the 30 s window, not 60 s
    assert len(calls) == 3


def test_a_failed_probe_never_overwrites_a_ceiling_learned_meanwhile(monkeypatch):
    _clear_probe_cache(monkeypatch)
    now = _probe_clock(monkeypatch)
    calls = _overlapping_probe_post(
        monkeypatch, now, outer=httpx.ReadTimeout("timed out"), inner=_CEILING_REJECTION
    )

    assert _probe_m() == 128000  # the slower, failed probe reports the winner
    now[0] += capabilities._PROBE_FAILURE_TTL_SECONDS + 1
    assert _probe_m() == 128000
    assert len(calls) == 2  # held as a real ceiling, not as a failure


def test_a_transient_probe_does_not_displace_a_verdict_learned_meanwhile(monkeypatch):
    """The other probe got a real (negative) answer: this one learned nothing,
    so the verdict's 15-minute window stands and no 30 s retry is scheduled."""
    _clear_probe_cache(monkeypatch)
    now = _probe_clock(monkeypatch)
    calls = _overlapping_probe_post(
        monkeypatch,
        now,
        outer=httpx.ConnectError("refused"),
        inner=(200, {"content": []}),
    )

    assert _probe_m() is None
    now[0] += 60
    assert _probe_m() is None
    assert len(calls) == 2


def test_a_definitive_answer_ends_the_transient_streak(monkeypatch):
    """After refused, refused, the endpoint ANSWERS without the rejection: that
    verdict gets the full long TTL, not the streak's backed-off retry."""
    _clear_probe_cache(monkeypatch)
    refused = httpx.ConnectError("refused")
    calls = _scripted_probe_post(
        monkeypatch, [refused, refused, (200, {"content": []})]
    )
    now = _probe_clock(monkeypatch)

    assert _probe_m() is None
    now[0] += 31
    assert _probe_m() is None
    now[0] += 61
    assert _probe_m() is None  # the 200
    assert len(calls) == 3

    now[0] += capabilities._PROBE_FAILURE_TTL_SECONDS - 1
    assert _probe_m() is None
    assert len(calls) == 3
    now[0] += 2
    assert _probe_m() is None
    assert len(calls) == 4


def test_a_known_ceiling_survives_a_failed_recheck(monkeypatch):
    """The daily re-check of a known ceiling hits a blip.

    The ceiling did not stop being true, so it keeps being served (dropping it
    put the model back on 4096 until the retry), but only until the short
    retry: it is re-verified in 30 s, not trusted for another day.
    """
    _clear_probe_cache(monkeypatch)
    blip = (503, {"error": {"message": "auth_unavailable: no auth available"}})
    calls = _scripted_probe_post(
        monkeypatch, [_CEILING_REJECTION, blip, blip, (200, {"content": []})]
    )
    now = _probe_clock(monkeypatch)

    assert _probe_m() == 128000
    now[0] += capabilities._PROBE_TTL_SECONDS + 1
    assert _probe_m() == 128000  # re-check failed: last known ceiling stands
    assert len(calls) == 2

    now[0] += 29
    assert _probe_m() == 128000
    assert len(calls) == 2
    now[0] += 2
    assert _probe_m() == 128000  # second blip: still standing, retried again
    assert len(calls) == 3

    # The endpoint finally answers, and not with the rejection: a real verdict
    # replaces the kept ceiling.
    now[0] += 61
    assert _probe_m() is None
    assert len(calls) == 4


def test_probe_streak_describes_one_outage_not_the_process_lifetime(monkeypatch):
    """An evening outage, a quiet night, then a restart race in the morning:
    the morning failure is a NEW outage and retries after the short window,
    which is the exact case this split exists for."""
    _clear_probe_cache(monkeypatch)
    refused = httpx.ConnectError("refused")
    calls = _scripted_probe_post(
        monkeypatch, [refused, refused, refused, refused, _CEILING_REJECTION]
    )
    now = _probe_clock(monkeypatch)

    assert _probe_m() is None
    now[0] += 31
    assert _probe_m() is None
    now[0] += 61
    assert _probe_m() is None  # third failure: the next wait is 120 s
    assert len(calls) == 3

    now[0] += 8 * 60 * 60  # nobody asks overnight
    assert _probe_m() is None  # the morning race
    assert len(calls) == 4
    now[0] += 31
    assert _probe_m() == 128000  # 30 s later, not 240 s
    assert len(calls) == 5


def test_refresh_anthropic_models_falls_back_when_capabilities_absent(monkeypatch):
    # CLIProxy (and some Anthropic-compatible gateways) return /v1/models with
    # no capabilities block. Without a fallback this marks every Claude model
    # text-only in the authoritative live cache, silently disabling all image
    # input. Known vision models must still resolve as image/file capable, and
    # an unknown model resolves OPTIMISTICALLY (vision + document) so a brand-new
    # multimodal slug is not marked vision-blind. A non-visual model TYPE stays
    # text-only.
    _set_model_cache(monkeypatch, {})
    monkeypatch.setattr(capabilities, "_live_model_cache", {})

    sample_response = {
        "data": [
            {
                "id": "claude-opus-4-6",
                "display_name": "Claude Opus 4.6",
                "max_input_tokens": 200000,
            },
            {
                "id": "some-unknown-model-xyz",
                "display_name": "Unknown",
                "max_input_tokens": 8000,
            },
            {
                "id": "text-embedding-3-large",
                "display_name": "Embed",
                "max_input_tokens": 8000,
            },
        ]
    }

    class _FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return sample_response

    monkeypatch.setattr(capabilities.httpx, "get", lambda *a, **k: _FakeResponse())

    count = capabilities.refresh_anthropic_models(
        base_url="http://cli-proxy-api:8317",
        api_key="sk-test",
    )

    assert count == 3
    opus = capabilities._lookup_model("claude-opus-4-6")
    assert opus is not None
    assert "image" in opus.input_modalities  # static fallback applied
    assert "file" in opus.input_modalities
    assert capabilities.supports_vision("claude-opus-4-6") is True
    # Unknown slug -> optimistic vision + document in the authoritative cache.
    unknown = capabilities._lookup_model("some-unknown-model-xyz")
    assert unknown is not None
    assert unknown.input_modalities == {"text", "image", "file"}
    # Non-visual model TYPE stays text-only despite the optimistic default.
    embed = capabilities._lookup_model("text-embedding-3-large")
    assert embed is not None
    assert embed.input_modalities == {"text"}


def test_refresh_anthropic_models_noop_without_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    called = {"count": 0}

    def fake_get(*args, **kwargs):
        called["count"] += 1
        raise AssertionError("HTTP should not be called without an API key")

    monkeypatch.setattr(capabilities.httpx, "get", fake_get)
    assert capabilities.refresh_anthropic_models() == 0
    assert called["count"] == 0


def test_concurrent_cache_misses_share_one_openrouter_fetch(monkeypatch):
    _clear_model_cache(monkeypatch)
    entered_fetch = threading.Event()
    release_fetch = threading.Event()
    calls = 0

    def fake_fetch():
        nonlocal calls
        calls += 1
        entered_fetch.set()
        assert release_fetch.wait(timeout=2)
        return {
            "provider/test-model": ModelInfo(
                id="provider/test-model",
                context_length=64000,
            )
        }

    monkeypatch.setattr(capabilities, "_fetch_openrouter_models", fake_fetch)

    results = []

    def worker():
        results.append(capabilities._ensure_cache())

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    assert entered_fetch.wait(timeout=2)
    second.start()
    release_fetch.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert calls == 1
    assert len(results) == 2
    assert all("provider/test-model" in result for result in results)


# ---------------------------------------------------------------------------
# register_model_metadata merge semantics (F3: dataclasses.replace refactor)
# ---------------------------------------------------------------------------


def _fresh_caches(monkeypatch) -> None:
    monkeypatch.setattr(capabilities, "_model_cache", {})
    monkeypatch.setattr(capabilities, "_live_model_cache", {})


def test_register_new_model_records_id_name_and_limits(monkeypatch):
    _fresh_caches(monkeypatch)

    capabilities.register_model_metadata(
        model_id="acme/widget-1",
        name="Widget One",
        context_length=64000,
        max_completion_tokens=4096,
    )

    info = capabilities._model_cache["acme/widget-1"]
    assert info.id == "acme/widget-1"
    assert info.name == "Widget One"
    assert info.context_length == 64000
    assert info.max_completion_tokens == 4096
    # The same object is mirrored into the live cache.
    assert capabilities._live_model_cache["acme/widget-1"] is info


def test_register_empty_name_falls_back_to_model_id(monkeypatch):
    _fresh_caches(monkeypatch)

    capabilities.register_model_metadata(model_id="acme/widget-2", context_length=8000)

    assert capabilities._model_cache["acme/widget-2"].name == "acme/widget-2"


def test_register_preserves_existing_fields_when_not_provided(monkeypatch):
    # The silent-data-loss guard: a partial update must not wipe prior metadata.
    _fresh_caches(monkeypatch)
    monkeypatch.setattr(
        capabilities,
        "_model_cache",
        {
            "acme/widget-3": ModelInfo(
                id="acme/widget-3",
                name="Widget Three",
                context_length=200000,
                input_modalities={"text", "image"},
                tokenizer="GPT",
            )
        },
    )

    capabilities.register_model_metadata(
        model_id="acme/widget-3",
        max_completion_tokens=8192,
    )

    info = capabilities._model_cache["acme/widget-3"]
    assert info.max_completion_tokens == 8192          # newly merged
    assert info.context_length == 200000               # preserved
    assert info.name == "Widget Three"                 # preserved
    assert info.input_modalities == {"text", "image"}  # preserved
    assert info.tokenizer == "GPT"                      # preserved


def test_register_zero_numeric_is_treated_as_absent(monkeypatch):
    _fresh_caches(monkeypatch)
    monkeypatch.setattr(
        capabilities,
        "_model_cache",
        {"acme/widget-4": ModelInfo(id="acme/widget-4", context_length=128000)},
    )

    capabilities.register_model_metadata(model_id="acme/widget-4", context_length=0)

    # 0 means "no provider number reported"; the prior value must survive.
    assert capabilities._model_cache["acme/widget-4"].context_length == 128000


def test_register_does_not_alias_caller_or_prior_set(monkeypatch):
    _fresh_caches(monkeypatch)

    caller_set = {"text"}
    capabilities.register_model_metadata(
        model_id="acme/widget-5",
        input_modalities=caller_set,
    )
    first = capabilities._model_cache["acme/widget-5"]
    # Mutating the caller's set after the call must not leak into the cache.
    caller_set.add("image")
    assert first.input_modalities == {"text"}

    # A follow-up partial update keeps the modalities, as an independent copy.
    capabilities.register_model_metadata(model_id="acme/widget-5", tokenizer="GPT")
    second = capabilities._model_cache["acme/widget-5"]
    assert second.input_modalities == {"text"}
    assert second.input_modalities is not first.input_modalities


def test_register_ignores_blank_model_id(monkeypatch):
    _fresh_caches(monkeypatch)
    capabilities.register_model_metadata(model_id="")
    assert capabilities._model_cache == {}


def test_get_context_limit_prefers_longest_static_match(monkeypatch):
    # F5: the precomputed length-desc list must keep longest-match-first so the
    # more specific "claude-opus-4-8" (1M) wins over "claude-opus-4" (200k).
    _clear_model_cache(monkeypatch)
    assert capabilities.get_context_limit("my-claude-opus-4-8-preview") == 1000000
    assert capabilities.get_context_limit("my-claude-opus-4-preview") == 200000


# ============================================================================
# F7: vision/document capability-set equivalence + invariants
# ============================================================================
#
# The six per-provider sets plus the two unions are derived from one canonical
# per-provider capability table (vision/document flags) via a separator-aware
# id-form expander. These tests lock that derivation to the exact membership it
# replaced and guard the structural invariants the expander relies on.

# Golden snapshot captured from the pre-F7 literal sets (sorted lists). If a new
# model is added to the capability table, this snapshot must be updated in the
# same change: that deliberate step is the anti-drift guard the F7 finding wants.
_F7_GOLDEN = json.loads(
    (Path(__file__).parent / "_capability_models_f7_golden.json").read_text()
)

_CAPABILITY_SET_NAMES = (
    "ANTHROPIC_VISION_CAPABLE_MODELS",
    "ANTHROPIC_DOCUMENT_CAPABLE_MODELS",
    "OPENAI_VISION_CAPABLE_MODELS",
    "OPENAI_DOCUMENT_CAPABLE_MODELS",
    "GEMINI_VISION_CAPABLE_MODELS",
    "GEMINI_DOCUMENT_CAPABLE_MODELS",
    "VISION_CAPABLE_MODELS",
    "DOCUMENT_CAPABLE_MODELS",
)


def test_f7_golden_snapshot_covers_every_capability_set():
    # Tripwire: the snapshot file enumerates exactly the eight derived sets, so a
    # renamed/added/removed set cannot silently skip the equivalence check below.
    assert set(_F7_GOLDEN) == set(_CAPABILITY_SET_NAMES)


@pytest.mark.parametrize("name", _CAPABILITY_SET_NAMES)
def test_f7_capability_set_matches_golden(name):
    # The derived set must equal the exact pre-refactor membership, byte-for-byte.
    assert sorted(getattr(capabilities, name)) == _F7_GOLDEN[name]


@pytest.mark.parametrize(
    "vision, document",
    [
        ("ANTHROPIC_VISION_CAPABLE_MODELS", "ANTHROPIC_DOCUMENT_CAPABLE_MODELS"),
        ("OPENAI_VISION_CAPABLE_MODELS", "OPENAI_DOCUMENT_CAPABLE_MODELS"),
        ("GEMINI_VISION_CAPABLE_MODELS", "GEMINI_DOCUMENT_CAPABLE_MODELS"),
        ("VISION_CAPABLE_MODELS", "DOCUMENT_CAPABLE_MODELS"),
    ],
)
def test_f7_document_is_subset_of_vision(vision, document):
    # The expander assumes document-capable implies vision-capable for every
    # provider; a future model that breaks this must be added consciously.
    assert getattr(capabilities, document) <= getattr(capabilities, vision)


def test_f7_anthropic_models_carry_both_id_forms():
    # The fallback matcher is dot/hyphen separator-sensitive, so every Anthropic
    # model (except the provider-form-only legacy entry) must appear as BOTH the
    # "anthropic/<dotted>" form and the hyphenated bare form. Stated as one exact
    # set equality: the bare forms are precisely the hyphenated derivations of the
    # provider forms minus the provider-form-only entry. This catches a missing
    # bare, an orphan bare, and a stray bare for the fast entry, all at once.
    for model_set in (
        capabilities.ANTHROPIC_VISION_CAPABLE_MODELS,
        capabilities.ANTHROPIC_DOCUMENT_CAPABLE_MODELS,
    ):
        provider_forms = {e for e in model_set if e.startswith("anthropic/")}
        bare_forms = {e for e in model_set if not e.startswith("anthropic/")}
        expected_bare = {
            pf.split("/", 1)[1].replace(".", "-")
            for pf in provider_forms
            if pf != "anthropic/claude-opus-4.6-fast"
        }
        assert bare_forms == expected_bare


def test_f7_fast_irregularity_is_preserved():
    # claude-opus-4.6-fast is vision-only and provider-form-only today (a likely
    # drift flagged in 24-config F7). Lock both asymmetries so a future "fix" is a
    # deliberate edit, not an accident of the refactor.
    assert "anthropic/claude-opus-4.6-fast" in capabilities.ANTHROPIC_VISION_CAPABLE_MODELS
    assert "anthropic/claude-opus-4.6-fast" not in capabilities.ANTHROPIC_DOCUMENT_CAPABLE_MODELS
    assert "claude-opus-4-6-fast" not in capabilities.ANTHROPIC_VISION_CAPABLE_MODELS
    assert "claude-opus-4-6-fast" not in capabilities.ANTHROPIC_DOCUMENT_CAPABLE_MODELS


@pytest.mark.parametrize(
    "set_name, prefix",
    [
        ("OPENAI_VISION_CAPABLE_MODELS", "openai/"),
        ("OPENAI_DOCUMENT_CAPABLE_MODELS", "openai/"),
        ("GEMINI_VISION_CAPABLE_MODELS", "google/"),
        ("GEMINI_DOCUMENT_CAPABLE_MODELS", "google/"),
    ],
)
def test_f7_openai_and_gemini_are_provider_form_only(set_name, prefix):
    # OpenAI/Gemini ids carry only the "provider/<dotted>" form; the matcher
    # re-derives the bare/auto-prefixed variants, so no bare form is stored.
    for entry in getattr(capabilities, set_name):
        assert entry.startswith(prefix), entry


@pytest.mark.parametrize(
    "vision_count, document_count, set_pair",
    [
        (33, 32, ("ANTHROPIC_VISION_CAPABLE_MODELS", "ANTHROPIC_DOCUMENT_CAPABLE_MODELS")),
        (31, 24, ("OPENAI_VISION_CAPABLE_MODELS", "OPENAI_DOCUMENT_CAPABLE_MODELS")),
        # 19/16 and 85/72 since gemini-3.5-flash joined the curated table (the
        # registry default for the google provider, beta-readiness 03).
        (19, 16, ("GEMINI_VISION_CAPABLE_MODELS", "GEMINI_DOCUMENT_CAPABLE_MODELS")),
        (85, 72, ("VISION_CAPABLE_MODELS", "DOCUMENT_CAPABLE_MODELS")),
    ],
)
def test_f7_capability_set_counts(vision_count, document_count, set_pair):
    # Count tripwires on the expanded sets: an accidental add/drop fails loudly.
    vision_name, document_name = set_pair
    assert len(getattr(capabilities, vision_name)) == vision_count
    assert len(getattr(capabilities, document_name)) == document_count


def test_f7_behavioral_spot_checks(monkeypatch):
    # End-to-end through supports_vision/supports_documents with the static
    # fallback (empty live cache), one model per capability category.
    _clear_model_cache(monkeypatch)

    # vision+document model, all three id-forms.
    for model in ("claude-opus-4-8", "claude-opus-4.8", "anthropic/claude-opus-4.8"):
        assert capabilities.supports_vision(model), model
        assert capabilities.supports_documents(model), model

    # OpenAI vision-only (codex): vision yes, document no.
    assert capabilities.supports_vision("gpt-5.2-codex")
    assert not capabilities.supports_documents("gpt-5.2-codex")

    # Gemini vision-only image model: vision yes, document no.
    assert capabilities.supports_vision("google/gemini-2.5-flash-image")
    assert not capabilities.supports_documents("google/gemini-2.5-flash-image")

    # meta-llama vision extra: vision yes, document no.
    assert capabilities.supports_vision("meta-llama/llama-3.2-90b-vision-instruct")
    assert not capabilities.supports_documents("meta-llama/llama-3.2-90b-vision-instruct")

    # Unlisted normal model: now OPTIMISTICALLY vision + document (a
    # capability-blind gateway reports no modalities, so the default must not be
    # blind). A non-visual model TYPE still resolves to neither.
    assert capabilities.supports_vision("acme/not-a-real-model")
    assert capabilities.supports_documents("acme/not-a-real-model")
    assert not capabilities.supports_vision("acme/fake-embed-9")
    assert not capabilities.supports_documents("acme/fake-embed-9")


# ============================================================================
# Bundled-catalog tier (backlog #61): live caches > catalog > static tables
# for context limits; curated tables > catalog for vision/document flags.
# ============================================================================


def _set_catalog(monkeypatch, entries: dict) -> None:
    """Point the LiteLLM catalog cache at synthetic entries for one test."""
    monkeypatch.setattr(_pricing_table, "_litellm_cache", entries)
    monkeypatch.setattr(_pricing_table, "_loaded_from_bundle", True)


def _offline(monkeypatch) -> None:
    """Empty-but-populated live caches: no OpenRouter fetch, no live data."""
    _set_model_cache(monkeypatch, {})
    monkeypatch.setattr(capabilities, "_live_model_cache", {})
    monkeypatch.setattr(capabilities, "_input_unsupported_marks", {})


def test_context_limit_resolves_from_catalog_when_live_metadata_missing(monkeypatch):
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {"future-model-q": {"max_input_tokens": 424242}})

    assert capabilities.get_context_limit("future-model-q") == 424242
    # CLIProxy-style effort suffixes are stripped before the catalog lookup.
    assert capabilities.get_context_limit("future-model-q(xhigh)") == 424242


def test_context_limit_exact_static_match_beats_catalog(monkeypatch):
    # The curated table stores TOTAL context windows; the catalog's
    # max_input_tokens is an input-only budget for some providers. An exact
    # curated match must win over a divergent catalog value.
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {"gpt-5.5": {"max_input_tokens": 999000}})

    assert capabilities.get_context_limit("gpt-5.5") == 1050000


def test_context_limit_catalog_beats_substring_fallback(monkeypatch):
    # "custom-gpt-5.5-variant" has no exact curated entry; the substring
    # fallback would fuzzily map it onto gpt-5.5 (1050000). Exact catalog
    # data for the actual id must win over that guess.
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {"custom-gpt-5.5-variant": {"max_input_tokens": 55555}})

    assert capabilities.get_context_limit("custom-gpt-5.5-variant") == 55555


def test_context_limit_live_metadata_beats_catalog(monkeypatch):
    _set_model_cache(
        monkeypatch,
        {"openai/gpt-future": ModelInfo(id="openai/gpt-future", context_length=777777)},
    )
    monkeypatch.setattr(capabilities, "_live_model_cache", {})
    _set_catalog(monkeypatch, {"gpt-future": {"max_input_tokens": 111111}})

    assert capabilities.get_context_limit("gpt-future") == 777777


def test_context_limit_static_table_still_covers_catalog_misses(monkeypatch):
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {})

    assert capabilities.get_context_limit("claude-opus-4-8") == 1000000
    assert (
        capabilities.get_context_limit("totally-unknown-model")
        == capabilities.DEFAULT_CONTEXT_LIMITS["_default"]
    )


def test_context_limit_real_bundle_resolves_uncurated_model_offline(monkeypatch):
    # claude-haiku-4-5 is absent from DEFAULT_CONTEXT_LIMITS; before the
    # catalog tier it degraded to the 128k default whenever both live caches
    # were cold. The real bundled snapshot must resolve it offline. The
    # expected value comes from the catalog itself so a future bundle refresh
    # cannot rot this test.
    _offline(monkeypatch)

    assert "claude-haiku-4-5" not in capabilities.DEFAULT_CONTEXT_LIMITS
    hints = _pricing_table.get_catalog_capabilities("", "claude-haiku-4-5")
    assert hints is not None and hints.max_input_tokens
    assert capabilities.get_context_limit("claude-haiku-4-5") == hints.max_input_tokens
    assert (
        capabilities.get_context_limit("claude-haiku-4-5")
        != capabilities.DEFAULT_CONTEXT_LIMITS["_default"]
    )


def test_context_limit_curated_covers_claude_5_generation(monkeypatch):
    # claude-fable-5 / claude-mythos-5 / claude-sonnet-5 postdate the bundled
    # catalog snapshot, so the curated table is the only offline tier that can
    # resolve them. Before these entries existed they degraded to the 128k
    # "_default", which clamped a 400k compaction threshold down to 128k in
    # compact_trigger_tokens (slim-dogfood backlog #101 entry 18).
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {})

    for model in ("claude-fable-5", "claude-mythos-5", "claude-sonnet-5"):
        assert capabilities.get_context_limit(model) == 1000000
        assert capabilities.get_context_limit(f"anthropic/{model}") == 1000000
        # Reasoning-suffix form resolves through the same candidates.
        assert capabilities.get_context_limit(f"{model}(xhigh)") == 1000000


# Context windows Anthropic publishes for its own hosted models, transcribed
# from the models-overview comparison tables at
# https://platform.claude.com/docs/en/docs/about-claude/models/overview
# (re-verified against the live page 2026-07-28; the legacy table is behind the
# "Legacy models" accordion). 1M is the standard default for these generations,
# not a beta tier; everything else, including all Haiku, is 200k.
#
# Worth knowing when this next disagrees with something: the CLIProxy gateway's
# own management catalog reports claude-sonnet-4-6 as 200k/64k, which is simply
# wrong. Anthropic publishes 1M/128k, and a live output-ceiling probe against
# the gateway answered 128k, contradicting the gateway's own table. Third-party
# catalogs are peers to be outranked here, not tie-breakers.
#
# FIRST-PARTY IDS ONLY. Gateway-hosted Claude (bedrock/, github_copilot/,
# snowflake/, azure_ai/, ...) serves truncated windows that have nothing to do
# with these numbers, and the family rule deliberately abstains on them. See
# test_family_rule_abstains_on_gateway_and_legacy_ids.
_CLAUDE_CONTEXT_GROUND_TRUTH = {
    "claude-opus-5": 1000000,
    "claude-opus-5-fast": 1000000,
    "claude-sonnet-5": 1000000,
    "claude-fable-5": 1000000,
    "claude-mythos-5": 1000000,
    "claude-opus-4-8": 1000000,
    "claude-opus-4-7": 1000000,
    "claude-opus-4-6": 1000000,
    "claude-sonnet-4-6": 1000000,
    "claude-opus-4-5-20251101": 200000,
    "claude-sonnet-4-5-20250929": 200000,
    "claude-opus-4-1-20250805": 200000,
    "claude-opus-4-20250514": 200000,
    "claude-sonnet-4-20250514": 200000,
    "claude-haiku-4-5-20251001": 200000,
    # Haiku crossed to 1M at 5.5, later than Opus/Sonnet (4.6). The rule used
    # to say "every Haiku is 200k", which clamped a configured 250k compaction
    # threshold on claude-haiku-5-5 to about 100k (2026-11-23).
    "claude-haiku-5-5": 1000000,
    "claude-haiku-4-5": 200000,
    # Unreleased siblings of curated families. These are the shape that matters:
    # the substring pass matches the bare "claude-opus-4" / "claude-sonnet-4"
    # rows by prefix and answers 200k for them, so if the family rule is ordered
    # below that pass it is never consulted and the clamp bug reproduces on the
    # next point release. Not speculative padding: claude-opus-5 only escaped
    # because no curated row happens to be a prefix of it.
    "claude-opus-4-9": 1000000,
    "claude-sonnet-4-7": 1000000,
}


def test_context_limit_family_rule_covers_every_claude_generation(monkeypatch):
    # With no live metadata and no catalog, family knowledge is the only tier
    # left. It must be ordinal, not a name list: the curated 5-generation rows
    # added for fable/mythos/sonnet-5 did NOT cover claude-opus-5, which then
    # clamped a configured 400k compaction threshold to the 128k "_default"
    # (slim-dogfood backlog #101, reported again 2026-07-28 after a model
    # switch).
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {})

    for model, expected in _CLAUDE_CONTEXT_GROUND_TRUTH.items():
        assert capabilities.get_context_limit(model) == expected, model
        assert capabilities.get_context_limit(f"anthropic/{model}") == expected, model
        # Reasoning-suffix form resolves through the same normalization.
        assert capabilities.get_context_limit(f"{model}(xhigh)") == expected, model


def test_empty_modality_set_is_unknown_not_a_denial(monkeypatch):
    # A bare gateway listing (CLIProxy's /v1/models is {id, object, created,
    # owned_by}) carries no modality data, so registering a listed model wrote
    # an EMPTY input_modalities set into _live_model_cache, the tier that
    # outranks the curated tables and the optimistic fallback. _check_modality
    # then read "not in the empty set" as a definite False, so merely opening
    # the model picker (GET /models/available registers every listed model)
    # disabled image and file input for every CLIProxy model for the life of
    # the process.
    _offline(monkeypatch)
    monkeypatch.setattr(capabilities, "_model_cache", {})

    assert capabilities.supports_vision("claude-opus-5") is True
    assert capabilities.supports_documents("claude-opus-5") is True

    capabilities.register_model_metadata(
        model_id="claude-opus-5",
        name="claude-opus-5",
        input_modalities=set(),
        supported_parameters=set(),
    )

    assert capabilities.supports_vision("claude-opus-5") is True
    assert capabilities.supports_documents("claude-opus-5") is True


def test_real_modality_set_stays_authoritative_in_both_directions(monkeypatch):
    # The fix must not turn the live cache into a one-way optimism: a provider
    # that actually reports its modalities is still believed when it says no.
    _offline(monkeypatch)
    monkeypatch.setattr(capabilities, "_model_cache", {})

    capabilities.register_model_metadata(
        model_id="text-only-model-x", name="x", input_modalities={"text"}
    )
    assert capabilities.supports_vision("text-only-model-x") is False

    capabilities.register_model_metadata(
        model_id="visual-model-x", name="x", input_modalities={"text", "image"}
    )
    assert capabilities.supports_vision("visual-model-x") is True


def test_learned_rejection_survives_a_hollow_re_registration(monkeypatch):
    # Reading "empty means unknown" made the learned mark erasable: the mark
    # lives in _live_model_cache, and register_model_metadata used to rebuild
    # from _model_cache, so re-opening the model picker (which re-registers
    # every listed model with no modality data) reset a model the provider had
    # already refused, and the next turn re-sent the attachment.
    _offline(monkeypatch)
    monkeypatch.setattr(capabilities, "_model_cache", {})

    capabilities.register_model_metadata(model_id="gateway-model-y", context_length=200000)
    capabilities.mark_model_input_unsupported("gateway-model-y", "image", "file")
    assert capabilities.supports_vision("gateway-model-y") is False

    capabilities.register_model_metadata(model_id="gateway-model-y", context_length=200000)

    assert capabilities.supports_vision("gateway-model-y") is False
    assert "gateway-model-y" in capabilities._input_unsupported_marks


def test_explicit_modalities_supersede_the_mark_and_retire_it(monkeypatch):
    # The other direction: a provider that DOES report modalities outranks the
    # learned mark, and the mark must be retired with it. Left behind, its TTL
    # would later fire and evict this freshly registered live entry.
    _offline(monkeypatch)
    monkeypatch.setattr(capabilities, "_model_cache", {})

    capabilities.register_model_metadata(model_id="gateway-model-z", context_length=200000)
    capabilities.mark_model_input_unsupported("gateway-model-z", "image", "file")
    assert capabilities.supports_vision("gateway-model-z") is False

    capabilities.register_model_metadata(
        model_id="gateway-model-z", input_modalities={"text", "image"}
    )

    assert capabilities.supports_vision("gateway-model-z") is True
    assert "gateway-model-z" not in capabilities._input_unsupported_marks


def test_marking_one_modality_on_a_hollow_entry_leaves_the_other(monkeypatch):
    # A cached entry with no modality data is "unknown", not "supports
    # nothing", so subtracting the named modality from an empty set would deny
    # the unnamed one too. The absent-model branch already seeds optimistically
    # for exactly this reason; a hollow cached entry must behave the same.
    _offline(monkeypatch)
    monkeypatch.setattr(capabilities, "_model_cache", {})

    capabilities.register_model_metadata(model_id="gateway-model-w", context_length=272000)
    capabilities.mark_model_input_unsupported("gateway-model-w", "file")

    assert capabilities.supports_vision("gateway-model-w") is True
    assert capabilities.supports_documents("gateway-model-w") is False


def test_registration_and_mark_share_one_cache_key(monkeypatch):
    # A reasoning-suffixed id reaches the mark path (providers.py passes
    # config.model verbatim) while listings register the clean id. Both key on
    # the canonical form, so one model cannot end up with two entries.
    _offline(monkeypatch)
    monkeypatch.setattr(capabilities, "_model_cache", {})

    capabilities.register_model_metadata(model_id="gateway-model-v", context_length=200000)
    capabilities.mark_model_input_unsupported("gateway-model-v(xhigh)", "image", "file")

    assert capabilities.supports_vision("gateway-model-v") is False
    assert list(capabilities._live_model_cache) == ["gateway-model-v"]


@pytest.mark.parametrize(
    "model_id,minimum,expected",
    [
        ("claude-opus-5", (4, 7), True),
        ("claude-sonnet-5", (4, 7), True),
        ("claude-opus-4-8", (4, 7), True),
        ("claude-opus-4-7", (4, 7), True),
        ("claude-opus-4-6", (4, 7), False),
        ("claude-opus-4-6", (4, 6), True),
        ("claude-sonnet-4-6", (4, 6), True),
        # Research models postdate the ordinal scheme and share the newest
        # surface, so they qualify at any minimum.
        ("claude-fable-5", (4, 7), True),
        ("claude-mythos-5", (4, 6), True),
        # Dated bare-major ids must not read as a newer generation.
        ("claude-opus-4-20250514", (4, 6), False),
        ("claude-opus-4-20250514(xhigh)", (4, 7), False),
        # Legacy version-first ids keep the older behavior.
        ("claude-3-5-sonnet", (4, 6), False),
        ("", (4, 6), False),
    ],
)
def test_anthropic_generation_at_least(model_id, minimum, expected):
    # One predicate behind the 4.7+ wire shape in providers.py, the hi-res
    # image geometry, and the "adaptive" labels in the CLI header and thread
    # overview. Each used to keep its own name list and all had gone stale on
    # claude-opus-5.
    assert capabilities.anthropic_generation_at_least(model_id, minimum) is expected


@pytest.mark.parametrize(
    "model_id, expected",
    [
        # The list in Anthropic's thinking guide, "Progress updates between
        # tool calls".
        ("claude-fable-5", True),
        ("claude-fable-5-1", True),
        ("claude-fable-5-2", True),
        ("claude-mythos-5-1", True),
        ("claude-mythos-5-2", True),
        ("claude-opus-5-5", True),
        ("claude-sonnet-5-5", True),
        # Thinking models that are NOT on that list.
        ("claude-mythos-5", False),
        ("claude-mythos-preview", False),
        ("claude-opus-5", False),
        ("claude-sonnet-5", False),
        ("claude-haiku-5-5", False),
        ("claude-opus-4-8", False),
        # The id shapes that reach the predicate raw.
        ("anthropic/claude-fable-5.2", True),
        ("us.anthropic.claude-opus-5-5-v1:0", True),
        ("claude-sonnet-5-5-20261001", True),
        ("claude-fable-5-20260901", True),
        # A snapshot date is not a minor version: this is plain Opus 5.
        ("claude-opus-5-20260901", False),
        ("claude-mythos-5-20260901", False),
        # The next bump in a listed family lands on the newer behavior.
        ("claude-sonnet-6", True),
        ("claude-mythos-6", True),
        # Legacy version-first ids put the snapshot date straight after the
        # family. It is not a generation number (the first is the Bedrock
        # provider's default model).
        ("anthropic.claude-3-5-sonnet-20241022-v2:0", False),
        ("claude-3-7-sonnet-20250219", False),
        ("claude-3-opus-20240229", False),
        ("claude-4-opus-20250514", False),
        ("claude-sonnet-4-20250514", False),
        # Trailing decoration reaches the predicate raw.
        ("claude-opus-5-5(xhigh)", True),
        ("anthropic/claude-sonnet-5.5:beta", True),
        ("claude-fable-5-2[1m]", True),
        ("claude-opus-5-5@20261001", True),
        ("global.anthropic.claude-sonnet-5-5-20261001-v1:0", True),
        ("claude-opus-4-8(xhigh)", False),
        # No ``claude-`` prefix on some catalogs.
        ("fable-5-2", True),
        ("gpt-5.5", False),
        ("gemini-3-pro", False),
        ("", False),
    ],
)
def test_anthropic_writes_progress_updates(model_id, expected):
    assert capabilities.anthropic_writes_progress_updates(model_id) is expected


def test_family_rule_abstains_on_gateway_and_legacy_ids():
    # The rule models what ANTHROPIC serves. A gateway prefix means some other
    # operator chose the window, and an audit of the bundled catalog's 242
    # Claude-family rows found 50 of them truncated well below both first-party
    # sizes (100k legacy Bedrock, 128k copilot-fast, 80k copilot Opus 4.1, 18k
    # snowflake). An earlier cut stripped the prefix and applied first-party
    # knowledge anyway, over-claiming 12.5x on the worst row. Abstaining hands
    # those ids back to the catalog, which does know them.
    for model_id in (
        "github_copilot/claude-opus-41",
        "github_copilot/claude-opus-4.6-fast",
        "snowflake/claude-3-5-sonnet",
        "azure_ai/claude-opus-4-6",
        "bedrock/us-west-2/anthropic.claude-opus-4-20250514-v1:0",
        "openrouter/anthropic/claude-opus-4.7",
        "anthropic.claude-instant-v1",
        "us.anthropic.claude-opus-4-7",
    ):
        assert capabilities._anthropic_family_context_limit(model_id) is None, model_id

    # Legacy version-first ids straddle a 2x split (claude-3.5 at 200k,
    # claude-2 and claude-instant at 100k), so the rule says nothing rather
    # than guessing across it.
    for model_id in ("claude-2", "claude-2.1", "claude-instant-1.2"):
        assert capabilities._anthropic_family_context_limit(model_id) is None, model_id

    # The vendor namespace is not a gateway: it names Anthropic's own model.
    assert capabilities._anthropic_family_context_limit("anthropic/claude-opus-5") == 1000000


def test_context_limit_family_rule_outranks_the_substring_pass(monkeypatch):
    # The substring pass is not a metadata tier: it is the curated name list
    # matched by prefix, so for an unlisted sibling it answers with the nearest
    # listed relative. Pinned separately from the table above because this is
    # the ordering that was wrong on the first cut.
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {})

    # Both bare rows exist and are 200k, and both are prefixes of the ids below.
    assert capabilities.DEFAULT_CONTEXT_LIMITS["claude-opus-4"] == 200000
    assert capabilities.DEFAULT_CONTEXT_LIMITS["claude-sonnet-4"] == 200000

    assert capabilities.get_context_limit("claude-opus-4-9") == 1000000
    assert capabilities.get_context_limit("claude-sonnet-4-7") == 1000000
    # A non-Claude id still reaches the substring pass, which the family rule
    # must not have displaced.
    assert capabilities.get_context_limit("gpt-5.5-custom") == 1050000


def test_context_limit_ground_truth_holds_against_the_real_bundle(monkeypatch):
    # The table test above mocks the catalog away to isolate the family rule.
    # This one runs the shipped tier stack (real bundled LiteLLM catalog, no
    # live metadata) so the numbers are pinned as users actually get them.
    #
    # Every row, no exceptions. claude-sonnet-4-20250514 used to need an escape
    # hatch here because the catalog carries Sonnet 4's 1M beta tier as if it
    # were the default; placing the family rule above the catalog corrected it,
    # which is the concrete payoff of that ordering.
    _offline(monkeypatch)

    for model, expected in _CLAUDE_CONTEXT_GROUND_TRUTH.items():
        assert capabilities.get_context_limit(model) == expected, model


def test_curated_claude_rows_agree_with_the_family_rule():
    # The curated tier outranks the family rule, and 20 of the 23 Claude rows
    # are also derivable from it, so those rows are a silent override: revise
    # the rule's generation boundary and they keep answering the old number
    # with no signal. They are kept deliberately (they answer vendor-prefixed
    # spellings the rule abstains on, through their bare candidate), so this
    # test is the thing that makes the duplication safe: change one, change
    # both, or this fails and names the row.
    for model_id, curated in capabilities.DEFAULT_CONTEXT_LIMITS.items():
        if "claude" not in model_id:
            continue
        family = capabilities._anthropic_family_context_limit(model_id)
        if family is None:
            continue
        assert family == curated, model_id


def test_family_rule_never_over_claims_against_the_real_bundle():
    # The property the audit in the code comments asserts, pinned as a test so
    # a bundle refresh cannot quietly invalidate it. It matters more than a
    # spot-check because the rule sits ABOVE the catalog for first-party ids:
    # once the rule answers, no catalog update can ever correct that number, so
    # an over-claim here is permanent until someone edits this file.
    #
    # Direction is deliberate. Over-claiming (rule > served window) lets a
    # thread grow past the real limit and fail at the provider; under-claiming
    # only compacts earlier than necessary. Only the first is an error.
    catalog = _pricing_table._load_bundled_snapshot()
    checked = 0
    for model_id, row in catalog.items():
        if "claude" not in model_id.lower() or not isinstance(row, dict):
            continue
        served = row.get("max_input_tokens")
        if not isinstance(served, int) or served <= 0:
            continue
        family = capabilities._anthropic_family_context_limit(model_id)
        if family is None:
            continue
        checked += 1
        assert family <= served, f"{model_id}: rule {family} > catalog {served}"

    # Guard against the loop silently checking nothing after a refactor.
    assert checked >= 15


def test_substring_pass_never_promotes_a_shorter_id_to_a_larger_sibling(monkeypatch):
    # The substring pass used to match BOTH directions, so a requested id that
    # was a fragment of a longer curated name inherited that name's window. That
    # is the over-claim direction and the shorter name is a different, smaller
    # model: `kimi-k2` (a real id on the live kimi channel) read `kimi-k2.5`'s
    # 262144, and `grok-4` (256k) read `grok-4.3`'s 1M. Both now take the
    # conservative default instead.
    _offline(monkeypatch)

    assert capabilities.get_context_limit("kimi-k2") == 128000
    assert capabilities.get_context_limit("grok-4") == 128000

    # The surviving direction (a known name inside a longer requested id) still
    # resolves variant and dated spellings, which is what it is for.
    assert capabilities.get_context_limit("grok-4.3-latest") == 1000000
    assert capabilities.get_context_limit("grok-code-fast-1-0825") == 256000


def test_cliproxy_subscription_defaults_resolve_a_real_window(monkeypatch):
    # The five distinct default models behind the six CLIProxy OAuth channels
    # (gemini-cli and antigravity share one). Two of them used to fall through
    # every tier to the 128k "_default", because the bundled catalog carries
    # moonshot and xai rows only under vendor prefixes that a bare id cannot
    # reach, which then capped the compaction threshold far below the real
    # window. Numbers are the vendors' published context lengths.
    _offline(monkeypatch)

    for model_id, expected in (
        ("claude-opus-4-7", 1000000),
        ("gemini-3-pro-preview", 1048576),
        ("kimi-k2.5", 262144),
        ("grok-4.3", 1000000),
        # 2026-08-07 kimi/grok pass rows (proxy live registry; source-audit
        # verified). kimi-k3-256k is the over-claim trap: it CONTAINS
        # kimi-k3, so without its own row the longest-first substring pass
        # would hand the 256k variant k3's 1M window and delay compaction
        # 4x. kimi-k2.7-code-highspeed proves the shortest-alias rule
        # answers the sibling.
        ("kimi-k3", 1048576),
        ("kimi-k3-256k", 262144),
        ("kimi-k2.6", 262144),
        ("kimi-k2.7-code", 262144),
        ("kimi-k2.7-code-highspeed", 262144),
        ("grok-4.5", 500000),
        ("grok-composer-2.5-fast", 200000),
    ):
        assert capabilities.get_context_limit(model_id) == expected, model_id

    # gpt-5.5 is pinned separately because its number is DISPUTED, not verified:
    # the public OpenAI model is 1,050,000 while the Codex subscription route
    # reports 272,000 for the same id, and nothing here can tell which one this
    # request will reach (see §1.1 of the capability-resolution plan). This
    # asserts today's behavior so a change is deliberate, NOT that 1,050,000 is
    # right; settling it needs route-aware resolution.
    assert capabilities.get_context_limit("gpt-5.5") == 1050000

    # A model NOT on a known channel still takes the conservative default: the
    # fix is per-model knowledge, not a blanket assumption that every gateway
    # model is large-context.
    assert capabilities.get_context_limit("some-unlisted-model-q") == 128000


def test_context_limit_family_rule_outranks_the_catalog(monkeypatch):
    # Family knowledge is maintained here against the vendor's published
    # windows; the bundled snapshot records whatever tier a third party wrote
    # down. On the shipped bundle they disagree on exactly one first-party row
    # (claude-sonnet-4-20250514, where the catalog carries Sonnet 4's 1M beta
    # tier as the default) and the family rule is the correct one.
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {"claude-opus-5": {"max_input_tokens": 424242}})
    assert capabilities.get_context_limit("claude-opus-5") == 1000000

    # A gateway id is abstained on, so the catalog still answers it.
    _set_catalog(
        monkeypatch, {"azure_ai/claude-opus-4-9": {"max_input_tokens": 424242}}
    )
    assert capabilities.get_context_limit("azure_ai/claude-opus-4-9") == 424242


def test_context_limit_live_and_curated_still_outrank_the_family_rule(monkeypatch):
    # The rule sits below REAL metadata, only above the third-party catalog.
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {})

    # Curated exact wins (claude-opus-4 is curated at 200k, and the rule would
    # also say 200k, so use a row where they would differ if consulted).
    assert capabilities.get_context_limit("claude-sonnet-4-6") == 1000000

    # Live provider metadata wins outright.
    _set_model_cache(
        monkeypatch,
        {"claude-opus-5": ModelInfo(id="claude-opus-5", name="x", context_length=333333)},
    )
    assert capabilities.get_context_limit("claude-opus-5") == 333333


def test_context_limit_family_rule_ignores_non_anthropic(monkeypatch):
    # Other providers keep the global default; the rule is Claude-specific
    # family knowledge, not a general optimism.
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {})
    assert (
        capabilities.get_context_limit("some-unknown-model-v9")
        == capabilities.DEFAULT_CONTEXT_LIMITS["_default"]
    )


def test_unknown_context_limit_warns_once(monkeypatch, caplog):
    # A silently wrong context window is not cosmetic: compact_trigger_tokens
    # clamps to usable_context_ceiling(limit), so the guess moves the
    # operator's configured compaction threshold. Mirror the "[LLM] No output ceiling
    # known" precedent and say so, once, not on every turn.
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {})
    monkeypatch.setattr(capabilities, "_context_default_warned", set())

    with caplog.at_level("WARNING", logger=capabilities.logger.name):
        for _ in range(3):
            capabilities.get_context_limit("some-unknown-model-v9")

    warnings = [
        r for r in caplog.records if "No context window known" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "some-unknown-model-v9" in warnings[0].getMessage()


def test_unknown_context_limit_does_not_warn_for_resolved_models(monkeypatch):
    # A model the family rule answers is not a degradation, so it must stay
    # silent or the warning becomes noise operators learn to ignore.
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {})
    monkeypatch.setattr(capabilities, "_context_default_warned", set())

    capabilities.get_context_limit("claude-opus-5")
    assert capabilities._context_default_warned == set()


@pytest.mark.parametrize(
    "model_id,expected",
    [
        # Bare-major dated ids: the date used to be eaten by the minor group,
        # parsing claude-opus-4-20250514 as (4, 20250514). That compares
        # >= (4, 7), so _create_anthropic_llm treated the original Opus 4 and
        # Sonnet 4 as the 4.7+ API shape: it suppressed temperature and picked
        # adaptive thinking over the budget-token path those models take.
        ("claude-opus-4-20250514", (4, 0)),
        ("claude-sonnet-4-20250514", (4, 0)),
        # providers.py passes config.model verbatim, so decorated shapes reach
        # the helper raw and must parse without any caller-side normalization.
        ("claude-opus-4-20250514(xhigh)", (4, 0)),
        ("claude-sonnet-4-20250514(max)", (4, 0)),
        ("  Claude-Opus-4-20250514  ", (4, 0)),
        # Arbitrary trailing decoration. An end-anchored pre-strip could not
        # handle these, which is why the date is matched inside the pattern.
        ("claude-opus-4-20250514:beta", (4, 0)),
        ("us.anthropic.claude-opus-4-20250514-v1:0", (4, 0)),
        ("bedrock/us-west-2/anthropic.claude-opus-4-20250514-v1:0", (4, 0)),
        # Dated ids carrying an explicit minor were always parsed correctly,
        # which is why the bug hid.
        ("claude-opus-4-1-20250805", (4, 1)),
        ("claude-sonnet-4-5-20250929", (4, 5)),
        ("claude-haiku-4-5-20251001", (4, 5)),
        # Undated modern ids, hyphen and dot separated.
        ("claude-opus-4-8", (4, 8)),
        ("claude-sonnet-4.6", (4, 6)),
        ("claude-opus-5", (5, 0)),
        # Legacy version-first ids take the legacy path.
        ("claude-3-7-sonnet-20250219", None),
        ("claude-3-5-sonnet", None),
        ("", None),
    ],
)
def test_anthropic_model_version_ignores_dated_snapshot(model_id, expected):
    assert capabilities.anthropic_model_version(model_id) == expected


def test_original_opus_4_is_not_treated_as_47_plus():
    # Pins the consequence rather than the parse: providers.py gates the 4.7+
    # wire shape (no sampling params, adaptive thinking) on this comparison.
    for model_id in (
        "claude-opus-4-20250514",
        "claude-sonnet-4-20250514",
        "claude-opus-4-20250514(xhigh)",
        "claude-opus-4-20250514:beta",
        "us.anthropic.claude-opus-4-20250514-v1:0",
    ):
        version = capabilities.anthropic_model_version(model_id)
        assert version is not None
        assert version < (4, 7), model_id

    # ...and the models that genuinely are 4.7+ must still read as such, or the
    # fix would have swung the wire shape the other way.
    for model_id in ("claude-opus-4-7", "claude-opus-4-8", "claude-opus-5"):
        version = capabilities.anthropic_model_version(model_id)
        assert version is not None
        assert version >= (4, 7), model_id


def test_supports_vision_from_catalog_for_uncurated_model(monkeypatch):
    _offline(monkeypatch)
    _set_catalog(
        monkeypatch,
        {
            "sighted-model": {"supports_vision": True},
            "blind-model": {"supports_vision": False},
        },
    )

    assert capabilities.supports_vision("sighted-model") is True
    assert capabilities.supports_vision("blind-model") is False


def test_supports_documents_from_catalog_for_uncurated_model(monkeypatch):
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {"filing-model": {"supports_pdf_input": True}})

    assert capabilities.supports_documents("filing-model") is True


def test_curated_vision_only_verdict_beats_catalog_pdf_flag(monkeypatch):
    # The real bundle claims supports_pdf_input for the codex family, but the
    # curated tables deliberately classify codex as vision-only. The curated
    # verdict must win in both directions for any model the tables know.
    _offline(monkeypatch)

    assert capabilities.supports_vision("gpt-5.2-codex") is True
    assert capabilities.supports_documents("gpt-5.2-codex") is False


def test_catalog_absent_vision_flag_falls_through_to_optimistic_default(monkeypatch):
    _offline(monkeypatch)
    # Catalog knows the context window but carries no vision flag; the model is
    # uncurated and not a non-visual type, so vision resolves to the OPTIMISTIC
    # default (True), not a blanket False. The context limit still comes from
    # the catalog.
    _set_catalog(monkeypatch, {"opaque-model": {"max_input_tokens": 32000}})

    assert capabilities.supports_vision("opaque-model") is True
    assert capabilities.get_context_limit("opaque-model") == 32000


def test_uncurated_modern_models_default_optimistic(monkeypatch):
    # A capability-blind gateway (CLIProxy) reports no modalities and a brand-new
    # slug is in neither the curated tables nor the offline catalog. The
    # optimistic terminal default keeps such models vision + document capable so
    # image input is not silently stripped (the claude-sonnet-5 non-vision bug).
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {})

    for model in (
        "claude-sonnet-5",
        "claude-opus-5",
        "anthropic/claude-sonnet-5",
        "gpt-5.9",
        "google/gemini-9-pro",
    ):
        assert capabilities.supports_vision(model) is True, model
        assert capabilities.supports_documents(model) is True, model


def test_non_visual_model_types_stay_non_vision(monkeypatch):
    # Isolates the marker tier: with the catalog forced EMPTY, the optimistic
    # terminal default excludes model TYPES that do not take image input. NOTE
    # the real LiteLLM catalog outranks this guard, so a catalogued image/tts
    # model (e.g. gpt-image-2) may still resolve vision=True in production via
    # its catalog verdict; the marker only decides when the catalog is silent.
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {})

    for model in (
        "text-embedding-3-large",
        "openai/text-embedding-ada-002",
        "whisper-1",
        "tts-1-hd",
        "dall-e-3",
        "gpt-image-2",
        "black-forest-labs/flux-1.1-pro",
        "some/reranker-v2",
    ):
        assert capabilities.supports_vision(model) is False, model
        assert capabilities.supports_documents(model) is False, model


def test_catalog_negative_vision_flag_still_denies_uncurated_model(monkeypatch):
    # A model the catalog positively marks text-only stays non-vision: the
    # catalog verdict wins one tier above the optimistic terminal default.
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {"legacy-chat-model": {"supports_vision": False}})

    assert capabilities.supports_vision("legacy-chat-model") is False


def test_documents_follow_vision_at_optimistic_default(monkeypatch):
    # Document is a subset of vision, so the optimistic terminal default must
    # NOT grant documents to a model that resolves non-vision. A catalog model
    # with a definite supports_vision=False and no pdf flag resolves BOTH axes
    # False (regression guard: the documents fallback defers to the vision
    # verdict, not the marker guard independently).
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {"text-only-chat": {"supports_vision": False}})

    assert capabilities.supports_vision("text-only-chat") is False
    assert capabilities.supports_documents("text-only-chat") is False


def test_max_output_tokens_from_catalog_with_safety_cap(monkeypatch):
    _offline(monkeypatch)
    _set_catalog(
        monkeypatch,
        {
            "chatty-model": {"max_input_tokens": 10000, "max_output_tokens": 9000},
            "modest-model": {"max_input_tokens": 100000, "max_output_tokens": 8000},
        },
    )

    # 9000 exceeds 50% of the 10000-token context; capped to 5000.
    assert capabilities.get_max_output_tokens("chatty-model") == 5000
    assert capabilities.get_max_output_tokens("modest-model") == 8000
    assert capabilities.get_max_output_tokens("absent-model") is None


def test_anthropic_gateway_fallback_uses_catalog_for_uncurated_model(monkeypatch):
    # A capabilities-less gateway response for a model the curated tables do
    # not know: the catalog supplies the modality bits for the live cache.
    _offline(monkeypatch)
    _set_catalog(
        monkeypatch,
        {"claude-newline-9": {"supports_vision": True, "supports_pdf_input": True}},
    )

    sample_response = {
        "data": [
            {
                "id": "claude-newline-9",
                "display_name": "Claude Newline 9",
                "max_input_tokens": 500000,
            }
        ]
    }

    class _FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return sample_response

    monkeypatch.setattr(capabilities.httpx, "get", lambda *a, **k: _FakeResponse())

    count = capabilities.refresh_anthropic_models(
        base_url="http://cli-proxy-api:8317",
        api_key="sk-test",
    )

    assert count == 1
    info = capabilities._lookup_model("claude-newline-9")
    assert info is not None
    assert "image" in info.input_modalities
    assert "file" in info.input_modalities


def test_mark_model_input_unsupported_drops_image_and_file(monkeypatch):
    # A model the live cache believes is fully multimodal (the optimistic
    # default, or a real capabilities response) is corrected in place when the
    # provider rejects the attachment: image/file go, text stays.
    _offline(monkeypatch)
    capabilities._live_model_cache["some-model"] = ModelInfo(
        id="some-model", input_modalities={"text", "image", "file"}
    )

    capabilities.mark_model_input_unsupported("some-model", "image", "file")

    info = capabilities.get_model_info("some-model")
    assert info is not None
    assert info.input_modalities == {"text"}
    assert capabilities.supports_vision("some-model") is False
    assert capabilities.supports_documents("some-model") is False


def test_mark_model_input_unsupported_creates_text_only_when_absent(monkeypatch):
    # An uncached model (the common CLIProxy case) gets a fresh text-only entry
    # so the optimistic default stops firing for it.
    _offline(monkeypatch)

    capabilities.mark_model_input_unsupported("brand-new-model")  # defaults to image+file

    info = capabilities.get_model_info("brand-new-model")
    assert info is not None
    assert info.input_modalities == {"text"}
    assert capabilities.supports_vision("brand-new-model") is False


def test_mark_model_input_unsupported_preserves_other_modalities(monkeypatch):
    # Dropping only "image" leaves "file" intact (a hypothetical image-blind but
    # PDF-capable model).
    _offline(monkeypatch)
    capabilities._live_model_cache["doc-only-model"] = ModelInfo(
        id="doc-only-model", input_modalities={"text", "image", "file"}
    )

    capabilities.mark_model_input_unsupported("doc-only-model", "image")

    info = capabilities.get_model_info("doc-only-model")
    assert info is not None
    assert info.input_modalities == {"text", "file"}


def test_mark_model_input_unsupported_ignores_empty_and_text_only(monkeypatch):
    # No-op guards: empty id, and a request to drop only "text".
    _offline(monkeypatch)
    capabilities._live_model_cache["keep-model"] = ModelInfo(
        id="keep-model", input_modalities={"text", "image"}
    )

    capabilities.mark_model_input_unsupported("")
    capabilities.mark_model_input_unsupported("keep-model", "text")

    info = capabilities.get_model_info("keep-model")
    assert info is not None
    assert info.input_modalities == {"text", "image"}


def test_mark_model_input_unsupported_absent_selective_drop_keeps_others(monkeypatch):
    # Dropping only "image" on an UNCACHED model must not also strip file/doc:
    # the fresh entry seeds from the optimistic default minus only what was named.
    _offline(monkeypatch)

    capabilities.mark_model_input_unsupported("uncached-doc-model", "image")

    info = capabilities.get_model_info("uncached-doc-model")
    assert info is not None
    assert info.input_modalities == {"text", "file"}
    assert capabilities.supports_vision("uncached-doc-model") is False
    assert capabilities.supports_documents("uncached-doc-model") is True


def test_mark_model_input_unsupported_canonicalizes_key(monkeypatch):
    # The write key must match the read canonicalization (reasoning-suffix
    # stripped) so the learned verdict is actually resolvable and does not
    # re-mark forever under an unreachable key.
    _offline(monkeypatch)

    capabilities.mark_model_input_unsupported("gpt-suffix-5(xhigh)", "image", "file")

    # Both the suffixed and the bare form resolve to the same marked entry.
    assert capabilities.supports_vision("gpt-suffix-5(xhigh)") is False
    assert capabilities.supports_vision("gpt-suffix-5") is False
    assert "gpt-suffix-5" in capabilities._input_unsupported_marks


def test_mark_overrides_curated_and_catalog_vision_verdict(monkeypatch):
    # The learned live-cache entry must win the tiering over BOTH a curated
    # vision verdict and a catalog vision flag (this override is the whole point
    # of the self-correcting learning).
    _offline(monkeypatch)
    _set_catalog(monkeypatch, {"catalog-vision-model": {"supports_vision": True}})

    # Curated model (gpt-4o) and a catalog-vision model both start True.
    assert capabilities.supports_vision("gpt-4o") is True
    assert capabilities.supports_vision("catalog-vision-model") is True

    capabilities.mark_model_input_unsupported("gpt-4o", "image", "file")
    capabilities.mark_model_input_unsupported("catalog-vision-model", "image", "file")

    assert capabilities.supports_vision("gpt-4o") is False
    assert capabilities.supports_vision("catalog-vision-model") is False


def test_mark_model_input_unsupported_self_heals_after_ttl(monkeypatch):
    # A mark is a backstop, not a durable verdict: once its TTL lapses it is
    # evicted on the next lookup so a (rare) misclassified model re-derives its
    # real capability instead of staying blind for the whole process.
    _offline(monkeypatch)

    capabilities.mark_model_input_unsupported("gpt-4o", "image", "file")
    # Within the TTL the learned verdict holds.
    assert capabilities.supports_vision("gpt-4o") is False

    # Force the mark to be considered expired: the next lookup evicts it.
    monkeypatch.setattr(capabilities, "_INPUT_UNSUPPORTED_MARK_TTL_SECONDS", -1.0)
    assert capabilities.supports_vision("gpt-4o") is True
    assert "gpt-4o" not in capabilities._input_unsupported_marks


# ---------------------------------------------------------------------------
# The probe is blocking HTTP and its callers run on the API event loop.
# ---------------------------------------------------------------------------


class TestProbeNeverBlocksTheEventLoop:
    """The probe must never do HTTP on a running loop, but must still work.

    Both halves matter and they pull against each other. Blocking the loop
    stalls EVERY request in the process for up to the probe timeout; refusing to
    probe at all reinstates the 4096 cap the probe exists to discover past. The
    split (cache hit inline, miss warms on a worker thread) is what buys both,
    so both halves are pinned here.
    """

    def _rejecting_post(self, calls, loop_calls):
        import asyncio as _asyncio

        class _Rejected:
            status_code = 400
            text = ""

            @staticmethod
            def json():
                return {
                    "error": {
                        "message": (
                            "max_tokens: 99999999 > 4096000, which is the maximum "
                            "allowed number of output tokens for probe-model"
                        )
                    }
                }

        def _post(url, **kwargs):
            calls.append(url)
            try:
                _asyncio.get_running_loop()
                loop_calls.append(url)
            except RuntimeError:
                pass
            return _Rejected()

        return _post

    def test_off_loop_callers_probe_normally(self, monkeypatch):
        calls: list = []
        loop_calls: list = []
        monkeypatch.setattr(
            capabilities.httpx, "post", self._rejecting_post(calls, loop_calls)
        )
        capabilities._probe_cache.clear()
        capabilities._probe_cache_ts.clear()
        capabilities._probe_transient_streak.clear()

        got = capabilities.probe_max_output_tokens(
            "probe-model", base_url="https://api.anthropic.com", api_key="k"
        )
        assert got == 4096000
        assert len(calls) == 1
        assert loop_calls == []

    def test_a_running_loop_gets_no_http_and_the_warm_lands_anyway(self, monkeypatch):
        """A miss on the loop: zero on-loop HTTP now, correct answer shortly.

        Asserting the background warm actually POPULATES the cache (not merely
        that the loop was spared) is the point: a version that skipped the probe
        entirely would also record zero on-loop HTTP, and would silently pin
        every Claude model to 4096 forever.
        """
        import asyncio as _asyncio

        calls: list = []
        loop_calls: list = []
        monkeypatch.setattr(
            capabilities.httpx, "post", self._rejecting_post(calls, loop_calls)
        )
        capabilities._probe_cache.clear()
        capabilities._probe_cache_ts.clear()
        capabilities._probe_transient_streak.clear()

        async def _on_the_loop():
            first = capabilities.probe_max_output_tokens(
                "probe-model", base_url="https://api.anthropic.com", api_key="k"
            )
            for _ in range(100):
                await _asyncio.sleep(0.02)
                hit, cached = capabilities._probe_cached(
                    capabilities._probe_cache_key(
                        "probe-model", "https://api.anthropic.com"
                    )
                )
                if hit:
                    return first, cached
            return first, "warm never landed"

        first, warmed = _asyncio.run(_on_the_loop())

        assert first is None, "a cold miss on the loop must not block for an answer"
        assert loop_calls == [], f"probe HTTP ran on the event loop: {loop_calls}"
        assert warmed == 4096000, "the background warm must populate the cache"

    def test_a_warm_cache_answers_inline_even_on_the_loop(self, monkeypatch):
        """The steady state: a hit is pure memory, so the loop is never involved."""
        import asyncio as _asyncio

        calls: list = []
        loop_calls: list = []
        monkeypatch.setattr(
            capabilities.httpx, "post", self._rejecting_post(calls, loop_calls)
        )
        capabilities._probe_cache.clear()
        capabilities._probe_cache_ts.clear()
        capabilities._probe_transient_streak.clear()
        capabilities.probe_max_output_tokens(
            "probe-model", base_url="https://api.anthropic.com", api_key="k"
        )
        assert len(calls) == 1

        async def _on_the_loop():
            return capabilities.probe_max_output_tokens(
                "probe-model", base_url="https://api.anthropic.com", api_key="k"
            )

        assert _asyncio.run(_on_the_loop()) == 4096000
        assert len(calls) == 1, "a warm hit must not re-issue HTTP"
        assert loop_calls == []
