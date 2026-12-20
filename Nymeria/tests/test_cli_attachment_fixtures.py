"""The shared attachment fixtures, run through the Python client.

``conformance/cli/attachments/`` holds the attachment rules every terminal
client follows: the type lists, the extension table and the size caps
(``types.json``), what a file of a given name and size is sent as or why it
is refused, and how a typed message's ``@`` tokens become files, text and
errors (``parse.json``). The Python client is the reference: these tests
hold the files to ``triggers/attachment_helpers.py`` and
``triggers/cli/input.py`` ``parse_composer_submission``, run on real files
in a temporary directory. The Rust client (``nymeria-cli``, ``nym-core``
``attach.rs``) reads the same files; where it differs on purpose a vector's
``expected`` carries ``rust`` and ``deviation`` (the README's contract).
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from nymeria.triggers import attachment_helpers
from nymeria.triggers.cli import input as cli_input

REPO_ROOT = Path(__file__).resolve().parents[2]
ATTACHMENTS = REPO_ROOT / "conformance" / "cli" / "attachments"
DEVIATIONS = REPO_ROOT / "nymeria-cli" / "parity" / "deviations"


def _load(name: str) -> dict[str, Any]:
    return json.loads((ATTACHMENTS / name).read_text(encoding="utf-8"))


TYPES = _load("types.json")
VECTORS = _load("parse.json")["vectors"]


@pytest.mark.parametrize("name", ["types.json", "parse.json"])
def test_the_files_are_in_the_corpus_format(name: str) -> None:
    text = (ATTACHMENTS / name).read_text(encoding="utf-8")
    assert text == json.dumps(json.loads(text), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def test_the_lists_and_caps_are_the_helpers() -> None:
    assert set(TYPES["image_types"]) == attachment_helpers.ALLOWED_IMAGE_MIME
    assert set(TYPES["document_types"]) == attachment_helpers.ALLOWED_DOC_MIME
    assert TYPES["extension_types"] == attachment_helpers.EXT_TO_MIME
    assert set(TYPES["generic_types"]) == attachment_helpers._GENERIC_BINARY_TYPES
    assert TYPES["max_image_bytes"] == attachment_helpers.MAX_IMAGE_BYTES
    assert TYPES["max_document_bytes"] == attachment_helpers.MAX_DOC_BYTES
    assert TYPES["supported"] == attachment_helpers.supported_types_message()


def _decoded_size(attachment: dict[str, Any]) -> int:
    head, _, data = attachment["data_url"].partition(",")
    assert head == f"data:{attachment['mime_type']};base64"
    return len(base64.b64decode(data, validate=True))


@pytest.mark.parametrize(
    "vector",
    TYPES["check_vectors"],
    ids=[f"{i}-{v['file_name'] or 'unnamed'}" for i, v in enumerate(TYPES["check_vectors"])],
)
def test_each_file_is_sent_or_refused_as_build_attachment_decides(vector: dict[str, Any]) -> None:
    attachment, error = attachment_helpers.build_attachment(
        b"\0" * vector["size"], vector["declared"], vector["file_name"]
    )
    expected = vector["expected"]
    if "error" in expected:
        assert (attachment, error) == (None, expected["error"])
        return
    assert error is None and attachment is not None
    assert attachment["file_type"] == expected["file_type"]
    assert attachment["mime_type"] == expected["mime_type"]
    assert attachment["file_name"] == vector["file_name"]
    assert _decoded_size(attachment) == vector["size"]


@pytest.mark.parametrize("vector", TYPES["unreadable_vectors"])
def test_an_unreadable_file_is_refused_with_the_reason(
    vector: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / vector["file_name"]
    path.write_bytes(b"x")

    def refuse(_self: Path) -> bytes:
        raise OSError(vector["reason"])

    monkeypatch.setattr(Path, "read_bytes", refuse)
    attachment, error = cli_input._build_path_attachment(path)
    assert attachment is None
    assert error == vector["expected"].replace("{cwd}", str(tmp_path))


def _lay_out(files: dict[str, Any], cwd: Path, home: Path) -> None:
    for name, entry in files.items():
        path = home / name[2:] if name.startswith("~/") else cwd / name
        if entry == "dir":
            path.mkdir(parents=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            handle.truncate(entry)


@pytest.mark.parametrize("vector", VECTORS, ids=[v["id"] for v in VECTORS])
def test_each_message_parses_as_the_composer_parses_it(
    vector: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd, home = tmp_path / "cwd", tmp_path / "home"
    cwd.mkdir()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    _lay_out(vector["files"], cwd, home)

    submission = cli_input.parse_composer_submission(vector["text"], cwd=cwd)

    expected = vector["expected"]
    assert submission.message == expected["message"]
    assert list(submission.attachment_errors) == [
        error.replace("{cwd}", str(cwd)).replace("{home}", str(home))
        for error in expected["errors"]
    ]
    sent = [
        {
            "file_name": attachment["file_name"],
            "file_type": attachment["file_type"],
            "mime_type": attachment["mime_type"],
            "size": _decoded_size(attachment),
        }
        for attachment in submission.attachments
    ]
    assert sent == expected["attachments"]


def test_every_rust_difference_names_its_deviation_and_still_differs() -> None:
    overridden = [v for v in VECTORS if "rust" in v["expected"]]
    assert len(overridden) >= 4
    for vector in overridden:
        expected = vector["expected"]
        if DEVIATIONS.is_dir():  # the public mirror ships without the Rust client
            assert list(DEVIATIONS.glob(f"{expected['deviation']}-*.md")), vector["id"]
        for key, rust_value in expected["rust"].items():
            # Equal to Python's value: the deviation no longer shows here.
            assert rust_value != expected.get(key, []), (vector["id"], key)
