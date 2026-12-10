"""Tests for nymeria.triggers.attachment_helpers.

Focused on finalize_attachments (slice 21 F12): the per-message file-count cap
shared by the Telegram and Discord bots. The module had no prior direct
coverage, so a couple of build_attachment characterization cases (which also
exercise classify/infer_mime_type indirectly) are included alongside.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

from nymeria.config import model_capabilities
from nymeria.triggers import attachment_helpers
from nymeria.triggers.attachment_helpers import MAX_FILES_PER_MESSAGE, finalize_attachments


def _att(name: str) -> Dict[str, Any]:
    return {"file_type": "image", "data_url": "data:,", "mime_type": "image/png", "file_name": name}


def test_finalize_under_cap_passthrough():
    atts: List[Dict[str, Any]] = [_att("a"), _att("b")]
    errors: List[str] = []
    out_atts, out_errors = finalize_attachments(atts, errors)
    assert out_atts == atts
    assert out_atts is atts  # no truncation -> same object returned
    assert out_errors == []
    assert out_errors is errors


def test_finalize_at_cap_no_truncation():
    atts = [_att(str(i)) for i in range(MAX_FILES_PER_MESSAGE)]
    errors: List[str] = []
    out_atts, out_errors = finalize_attachments(atts, errors)
    assert len(out_atts) == MAX_FILES_PER_MESSAGE
    assert out_errors == []


def test_finalize_over_cap_truncates_and_appends_notice():
    atts = [_att(str(i)) for i in range(MAX_FILES_PER_MESSAGE + 2)]
    errors: List[str] = []
    out_atts, out_errors = finalize_attachments(atts, errors)
    # Keeps the first MAX_FILES_PER_MESSAGE, drops the tail.
    assert len(out_atts) == MAX_FILES_PER_MESSAGE
    assert out_atts == atts[:MAX_FILES_PER_MESSAGE]
    # Exactly one notice with the canonical wording.
    assert out_errors == [
        f"Skipped 2 extra file(s). Max is {MAX_FILES_PER_MESSAGE} per message."
    ]


def test_finalize_preserves_existing_errors_and_appends_after():
    atts = [_att(str(i)) for i in range(MAX_FILES_PER_MESSAGE + 1)]
    errors = ["earlier problem"]
    _out_atts, out_errors = finalize_attachments(atts, errors)
    assert out_errors == [
        "earlier problem",
        f"Skipped 1 extra file(s). Max is {MAX_FILES_PER_MESSAGE} per message.",
    ]
    # Mutates the same errors list in place.
    assert out_errors is errors


def test_finalize_empty_is_noop():
    out_atts, out_errors = finalize_attachments([], [])
    assert out_atts == []
    assert out_errors == []


def test_build_attachment_rejects_unsupported_type():
    att, err = attachment_helpers.build_attachment(b"data", "application/zip", "a.zip")
    assert att is None
    assert err is not None
    assert "Unsupported file type" in err


def test_build_attachment_accepts_png():
    att, err = attachment_helpers.build_attachment(b"\x89PNG", "image/png", "a.png")
    assert err is None
    assert att is not None
    assert att["file_type"] == "image"
    assert att["mime_type"] == "image/png"
    assert att["data_url"].startswith("data:image/png;base64,")


def test_build_attachment_accepts_parameterized_mime():
    # Discord's CDN reports Content-Type header values with parameters
    # ("text/markdown; charset=utf-8"); the bare type must still classify.
    att, err = attachment_helpers.build_attachment(
        b"# handoff", "text/markdown; charset=utf-8", "handoff.md"
    )
    assert err is None
    assert att is not None
    assert att["file_type"] == "document"
    assert att["mime_type"] == "text/markdown"
    assert att["data_url"].startswith("data:text/markdown;base64,")


def test_infer_mime_type_strips_parameters():
    assert attachment_helpers.infer_mime_type("text/plain; charset=utf-8", None) == "text/plain"
    # Parameterized octet-stream is still generic: extension fallback fires.
    assert (
        attachment_helpers.infer_mime_type("application/octet-stream; charset=binary", "notes.md")
        == "text/markdown"
    )


def test_build_attachment_rejects_parameterized_unsupported_type():
    att, err = attachment_helpers.build_attachment(
        b"PK", "application/zip; charset=binary", "a.zip"
    )
    assert att is None
    assert err is not None
    assert "Unsupported file type" in err


_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.mark.parametrize(
    "mime, name, expected",
    [
        (_XLSX, "book.xlsx", _XLSX),
        (_DOCX, "letter.docx", _DOCX),
        # Telegram often sends no MIME, Discord a generic one: the name decides.
        (None, "book.xlsx", _XLSX),
        ("application/octet-stream", "Letter.DOCX", _DOCX),
    ],
)
def test_build_attachment_accepts_office_documents(mime, name, expected):
    """#674: every bot refused .xlsx and .docx the backend can read."""
    att, err = attachment_helpers.build_attachment(b"PK\x03\x04", mime, name)
    assert err is None
    assert att is not None
    assert att["file_type"] == "document"
    assert att["mime_type"] == expected
    assert att["data_url"].startswith(f"data:{expected};base64,")
    assert att["file_name"] == name


def test_refusal_copy_names_every_supported_document_kind():
    _att_, err = attachment_helpers.build_attachment(b"data", "application/zip", "a.zip")
    assert err is not None
    for kind in ("PDF", "DOCX", "XLSX", "TXT", "MD", "CSV"):
        assert kind in err


def _ts_list(source: str, section: str) -> set[str]:
    """The TYPES array of one FILE_CONSTRAINTS section in fileProcessing.ts."""
    block = re.search(rf"{section}:\s*\{{(.*?)\}}", source, re.S)
    assert block, f"no {section} section in fileProcessing.ts"
    types = re.search(r"TYPES:\s*\[(.*?)\]", block.group(1), re.S)
    assert types, f"no TYPES in the {section} section"
    return set(re.findall(r"'([^']+)'", types.group(1)))


@pytest.mark.parametrize("app", ["nymeria-desktop", "nymeria-mobile"])
def test_every_surface_accepts_the_same_attachment_types(app):
    """One list, four copies (#674 was the copies drifting from what the
    backend reads): the GUI validators, the bots' helper and the backend
    classifier must agree on images and documents."""
    path = Path(__file__).resolve().parents[2] / app / "src/lib/utils/fileProcessing.ts"
    if not path.exists():
        pytest.skip(f"{app} sources are not in this checkout")
    source = path.read_text(encoding="utf-8")

    documents = _ts_list(source, "document")
    assert documents == attachment_helpers.ALLOWED_DOC_MIME
    assert documents == model_capabilities.SUPPORTED_DOCUMENT_MIME_TYPES
    assert _ts_list(source, "image") == attachment_helpers.ALLOWED_IMAGE_MIME

    fallbacks = dict(re.findall(r"'(\.[a-z0-9]+)':\s*'([^']+)'", source))
    assert fallbacks == attachment_helpers.EXT_TO_MIME
    assert fallbacks == model_capabilities.EXTENSION_MIME_FALLBACKS
