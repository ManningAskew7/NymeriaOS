"""Precise file editing tool for Nymeria."""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal, Optional

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool
from pydantic import BaseModel, Field, ValidationError

from .filesystem import (
    admin_only_write_error,
    config_principal,
    protected_path_error,
    resolve_workspace_write_path,
    runtime_visibility_note,
    secrets_path_error,
)

logger = logging.getLogger(__name__)

TOOL_VERSION = "2026-11-24.1"
MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024
# How much of a mismatched replace_range's actual lines the error carries.
_RANGE_TEXT_PREVIEW_CHARS = 1000


class FileEditOperation(BaseModel):
    """One exact edit operation for ``file_edit``."""

    operation: Literal[
        "replace",
        "delete",
        "insert_before",
        "insert_after",
        "replace_range",
    ] = Field(
        description=(
            "Edit operation to apply. insert_before and insert_after splice at "
            "the exact match boundary and never add a newline, so a whole-line "
            "insert carries its own: after an anchor that ends a line, start "
            'new_text with a newline ("\\nline B2"); before an anchor that '
            'starts a line, end new_text with one ("line A2\\n"). Otherwise '
            "the new text shares the anchor's line."
        )
    )
    old_text: Optional[str] = Field(
        default=None,
        description=(
            "Exact text to match. Required for every operation. Line endings "
            "are matched leniently: \\n in old_text also matches a CRLF "
            "file's \\r\\n. For replace_range it must equal the selected line "
            "range; the range's final line break may be left off, and is "
            "then kept (new_text gets one if it lacks it; an empty new_text "
            "still deletes the lines)."
        ),
    )
    new_text: str = Field(
        default="",
        description=(
            "Replacement or inserted text, spliced in character-exactly: no "
            "newline is added for you (on a CRLF or CR file, newlines in "
            "new_text are converted to the file's ending). Ignored for delete."
        ),
    )
    occurrence: Optional[int] = Field(
        default=None,
        ge=1,
        description=(
            "1-based occurrence to edit. Omit only when old_text appears "
            "exactly once."
        ),
    )
    start_line: Optional[int] = Field(
        default=None,
        ge=1,
        description=(
            "1-based inclusive start line for replace_range. Lines split on "
            "\\n, matching grep -n and file_read's windowed line numbers."
        ),
    )
    end_line: Optional[int] = Field(
        default=None,
        ge=1,
        description="1-based inclusive end line for replace_range.",
    )


class FileEditInput(BaseModel):
    """Input schema for ``file_edit``."""

    file_path: str = Field(
        description=(
            "Absolute or relative path to an existing file. Relative paths "
            "resolve from Nymeria's detected default tool cwd."
        ),
    )
    edits: list[FileEditOperation] = Field(
        description="Ordered exact edit operations to apply all-or-nothing.",
    )
    encoding: str = Field(default="utf-8", description="File encoding.")
    dry_run: bool = Field(default=False, description="Return diff without writing.")
    expected_sha256: Optional[str] = Field(
        default=None,
        description="Optional SHA-256 of the current file bytes.",
    )
    max_diff_chars: int = Field(
        default=20000,
        ge=0,
        description="Maximum unified diff characters to return.",
    )


def _json_result(**payload: Any) -> str:
    return json.dumps({"tool_version": TOOL_VERSION, **payload}, indent=2, default=str)


def _error_result(
    error_type: str,
    message: str,
    *,
    file_path: Optional[str] = None,
    dry_run: bool = False,
    edit_index: Optional[int] = None,
    original_sha256: Optional[str] = None,
    details: Optional[dict[str, Any]] = None,
) -> str:
    error: dict[str, Any] = {"type": error_type, "message": message}
    if edit_index is not None:
        error["edit_index"] = edit_index
    if details:
        error["details"] = details
    result: dict[str, Any] = {
        "ok": False,
        "dry_run": dry_run,
        "error": error,
    }
    if file_path is not None:
        result["file_path"] = file_path
    if original_sha256 is not None:
        result["original_sha256"] = original_sha256
    return _json_result(**result)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _detect_newline(content: str) -> str:
    crlf = content.count("\r\n")
    without_crlf = content.replace("\r\n", "")
    lf = without_crlf.count("\n")
    cr = without_crlf.count("\r")
    if crlf >= lf and crlf >= cr and crlf > 0:
        return "\r\n"
    if cr > lf and cr > 0:
        return "\r"
    return "\n"


def _normalize_newlines(text: str, newline: str) -> str:
    if newline == "\n":
        return text
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.replace("\n", newline)


def _split_lines_keepends(content: str) -> list[str]:
    """Split on \\n ONLY, keeping ends.

    The same line convention grep -n and file_read's windowed reads use.
    Deliberately not splitlines(), which also breaks on \\x0c/\\x0b/\\u2028
    and made replace_range's "line N" disagree with every other surface
    that numbers lines.
    """
    if not content:
        return []
    parts = content.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _normalize_for_compare(text: str) -> str:
    """CRLF-vs-LF tolerance ONLY, deliberately not bare \\r.

    Folding bare \\r as well would let an old_text with the WRONG line count
    match a range whose content contains a stray CR (review finding D2,
    tmp/file-read-offset-plan.md), and no legitimate caller produces it: a
    file_read window keeps a mid-line \\r as content.
    """
    return text.replace("\r\n", "\n")


def _find_occurrence(
    content: str,
    old_text: str,
    occurrence: Optional[int],
) -> tuple[Optional[tuple[int, int]], Optional[dict[str, Any]]]:
    if old_text == "":
        return None, {
            "type": "empty_match",
            "message": "old_text must not be empty",
        }

    spans = _match_spans(content, old_text)

    if occurrence is None:
        if len(spans) != 1:
            return None, {
                "type": "match_count",
                "message": (
                    f"old_text matched {len(spans)} time(s); omit occurrence "
                    "only when it matches exactly once"
                ),
                "match_count": len(spans),
            }
        return spans[0], None

    if occurrence > len(spans):
        return None, {
            "type": "occurrence_not_found",
            "message": (
                f"Requested occurrence {occurrence}, but old_text matched "
                f"{len(spans)} time(s)"
            ),
            "match_count": len(spans),
            "occurrence": occurrence,
        }

    return spans[occurrence - 1], None


_LINE_BREAK_RE = re.compile(r"\r?\n")


def _match_spans(content: str, old_text: str) -> list[tuple[int, int]]:
    """Non-overlapping, left-to-right matches of ``old_text`` in ``content``.

    Each line break in old_text (``\\n`` or ``\\r\\n``) matches either
    spelling in the file. A model writes ``\\n`` in JSON and file_read shows a
    CRLF file exactly like an LF one, so a multi-line anchor could otherwise
    never match a CRLF file (or the CRLF region of a mixed one). One pass over
    both spellings, rather than exact-then-translated, keeps a ``\\r\\n`` pair
    whole: an exact ``"\\ntwo"`` landed on the LF half and split it. A bare
    ``\\r`` is NOT a line break here (same reasoning as
    ``_normalize_for_compare``), so it still matches only itself.
    """
    if "\n" not in old_text:
        spans: list[tuple[int, int]] = []
        start = 0
        while True:
            index = content.find(old_text, start)
            if index == -1:
                return spans
            spans.append((index, index + len(old_text)))
            start = index + len(old_text)
    # A bare LF in the file matches only when no CR precedes it, so a literal
    # CR at the end of a segment ("b\r" + break) cannot borrow a CRLF's CR.
    pattern = re.compile(
        r"(?:\r\n|(?<!\r)\n)".join(
            re.escape(part) for part in _LINE_BREAK_RE.split(old_text)
        )
    )
    return [match.span() for match in pattern.finditer(content)]


def _replace_line_range(
    content: str,
    op: FileEditOperation,
    newline: str,
) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    if op.start_line is None or op.end_line is None:
        return None, {
            "type": "invalid_range",
            "message": "replace_range requires start_line and end_line",
        }
    if op.end_line < op.start_line:
        return None, {
            "type": "invalid_range",
            "message": "end_line must be greater than or equal to start_line",
        }
    if op.old_text is None or op.old_text == "":
        return None, {
            "type": "missing_old_text",
            "message": "replace_range requires non-empty old_text",
        }

    lines = _split_lines_keepends(content)
    if not lines:
        return None, {
            "type": "invalid_range",
            "message": "Cannot replace a line range in an empty file",
            "line_count": 0,
        }
    if op.end_line > len(lines):
        return None, {
            "type": "invalid_range",
            "message": (
                f"Requested lines {op.start_line}-{op.end_line}, but file "
                f"has {len(lines)} line(s)"
            ),
            "line_count": len(lines),
        }

    prefix = "".join(lines[: op.start_line - 1])
    selected = "".join(lines[op.start_line - 1 : op.end_line])
    suffix = "".join(lines[op.end_line :])
    # Newline-tolerant compare: old_text lifted from an LF-normalized view
    # (a file_read window, a diff, a chat transcript) must still match a
    # CRLF file's range. Content differences beyond newline flavor still
    # mismatch, and the splice below stays byte-honest.
    selected_cmp = _normalize_for_compare(selected)
    old_cmp = _normalize_for_compare(op.old_text)
    matches = selected == op.old_text or selected_cmp == old_cmp
    if not matches and op.end_line == len(lines) and not selected_cmp.endswith("\n"):
        # The file's last line has no trailing newline, which a numbered
        # file_read window cannot convey, so the natural reconstruction
        # appends one. Forgive exactly that, only at EOF (review finding D3).
        matches = old_cmp == selected_cmp + "\n"
    # The mirror case: old_text copied line-by-line from a file_read window
    # leaves off the range's final line break. Forgive that one omission and
    # keep the break, so new_text written the same way does not weld onto
    # the next line. Only when old_text ends WITHOUT a break: one that already
    # ends in "\n" and still falls one break short is a range one line too long
    # whose last line is blank (an off-by-one range), the wrong-line-count
    # match D2 above exists to refuse; forgiving it deleted that blank line.
    keep_break = ""
    if (
        not matches
        and not old_cmp.endswith("\n")
        and old_cmp + "\n" == selected_cmp
    ):
        matches = True
        keep_break = "\r\n" if selected.endswith("\r\n") else "\n"
    if not matches:
        error: dict[str, Any] = {
            "type": "range_context_mismatch",
            "message": (
                "old_text does not match the selected line range; range_text "
                "is what those lines hold now"
            ),
            "range_text": selected[:_RANGE_TEXT_PREVIEW_CHARS],
        }
        if len(selected) > _RANGE_TEXT_PREVIEW_CHARS:
            error["range_text_truncated"] = True
        return None, error

    replacement = _normalize_newlines(op.new_text, newline)
    if keep_break and replacement and not replacement.endswith(_NEWLINE_CHARS):
        replacement += keep_break
    return prefix + replacement + suffix, None


_NEWLINE_CHARS = ("\n", "\r")


def _fused_line_note(
    content: str,
    operation: str,
    insertion: str,
    position: int,
) -> Optional[dict[str, Any]]:
    """The #114 insurance: a non-fatal note when a whole-line insert lands on
    an existing line because the newline sits at the wrong end of new_text.

    Inserts splice character-exactly (the documented contract), so the signal
    comes from new_text's own shape: it carries a newline at exactly one end,
    the splice sits at a line boundary beyond that end, and the other seam
    joins two non-newline characters. ``"line B2\\n"`` after an anchor that
    ends a line, or ``"\\nline A2"`` before one that starts a line, are the
    shapes. Interior-only newlines (``",\\n  \"b\": 2"`` after the last JSON
    member, a block opener) are the normal append-then-continue edit and stay
    silent, as does an insert with no newline at all (indistinguishable from
    an intra-line append such as ``" four"``).
    """
    starts_nl = insertion.startswith(_NEWLINE_CHARS)
    ends_nl = insertion.endswith(_NEWLINE_CHARS)
    if starts_nl == ends_nl:
        return None
    left_open = position > 0 and content[position - 1] not in _NEWLINE_CHARS
    right_open = position < len(content) and content[position] not in _NEWLINE_CHARS
    if ends_nl and left_open and not right_open:
        side = "the end of the line before the splice point"
        shape = (
            "ends with a newline but does not start with one, so its first "
            "line continues that line"
        )
        recipe = "start new_text with a newline"
    elif starts_nl and right_open and not left_open:
        side = "the start of the line after the splice point"
        shape = (
            "starts with a newline but does not end with one, so its last "
            "line runs into that line"
        )
        recipe = "end new_text with a newline"
    else:
        return None
    return {
        "type": "fused_line",
        "message": (
            f"{operation} spliced new_text onto {side}: new_text {shape}. "
            "Inserts are character-exact and add no newline. For a whole-line "
            f"insert here, {recipe}. Check the diff."
        ),
    }


def _apply_operation(
    content: str,
    op: FileEditOperation,
    newline: str,
) -> tuple[Optional[str], Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """Apply one edit: ``(new_content, error, note)``. Exactly one of
    ``new_content`` and ``error`` is set; ``note`` is a non-fatal advisory
    (today only ``fused_line``, #114) that rides a successful edit."""
    if op.operation == "replace_range":
        ranged, error = _replace_line_range(content, op, newline)
        return ranged, error, None

    if op.old_text is None or op.old_text == "":
        return None, {
            "type": "missing_old_text",
            "message": f"{op.operation} requires non-empty old_text",
        }, None

    span, error = _find_occurrence(content, op.old_text, op.occurrence)
    if error is not None:
        return None, error, None
    assert span is not None
    start, end = span

    if op.operation == "replace":
        replacement = _normalize_newlines(op.new_text, newline)
        return content[:start] + replacement + content[end:], None, None
    if op.operation == "delete":
        return content[:start] + content[end:], None, None
    if op.operation == "insert_before":
        insertion = _normalize_newlines(op.new_text, newline)
        note = _fused_line_note(content, op.operation, insertion, start)
        return content[:start] + insertion + content[start:], None, note
    if op.operation == "insert_after":
        insertion = _normalize_newlines(op.new_text, newline)
        note = _fused_line_note(content, op.operation, insertion, end)
        return content[:end] + insertion + content[end:], None, note

    return None, {
        "type": "invalid_operation",
        "message": f"Unsupported operation: {op.operation}",
    }, None


def _diff_text(
    before: str,
    after: str,
    path: Path,
    max_diff_chars: int,
) -> tuple[str, bool]:
    diff = "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"{path} (before)",
            tofile=f"{path} (after)",
        )
    )
    if max_diff_chars == 0:
        return "", bool(diff)
    if len(diff) <= max_diff_chars:
        return diff, False
    marker = "\n[Diff truncated]\n"
    return diff[: max(0, max_diff_chars - len(marker))] + marker, True


def _atomic_write(path: Path, content: str, encoding: str, mode: int) -> None:
    tmp_name: Optional[str] = None
    fd = -1
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=str(path.parent),
        )
        with os.fdopen(fd, "w", encoding=encoding, newline="") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path = Path(tmp_name)
        tmp_path.chmod(stat.S_IMODE(mode))
        os.replace(tmp_path, path)
    finally:
        if fd != -1:
            os.close(fd)
        if tmp_name:
            tmp_path = Path(tmp_name)
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    logger.warning("Failed to remove temp file: %s", tmp_path)


def _parse_edits(edits: list[Any]) -> tuple[Optional[list[FileEditOperation]], Optional[str]]:
    parsed: list[FileEditOperation] = []
    for edit in edits:
        try:
            parsed.append(
                edit
                if isinstance(edit, FileEditOperation)
                else FileEditOperation.model_validate(edit)
            )
        except ValidationError as exc:
            return None, str(exc)
    return parsed, None


@tool(args_schema=FileEditInput)
def file_edit(
    file_path: str,
    edits: list[dict[str, Any]],
    encoding: str = "utf-8",
    dry_run: bool = False,
    expected_sha256: Optional[str] = None,
    max_diff_chars: int = 20000,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """
    Precisely edit an existing text file with exact, all-or-nothing operations.

    Use this instead of rewriting a full file when you need surgical edits.
    Each edit is applied in order to the in-memory result of previous edits.
    Nothing is written unless every edit validates successfully.

    Args:
        file_path: Absolute or relative path to an existing file. Relative
            paths resolve from Nymeria's detected default tool cwd.
        edits: Ordered edit objects. operation is replace, delete,
            insert_before, insert_after, or replace_range. Inserts splice
            at the exact match boundary and add no newline, so a whole-line
            insert carries its own (insert_after: start new_text with a newline;
            insert_before: end new_text with one). A newline at the wrong end
            of new_text that lands on an existing line returns a fused_line note.
        encoding: File encoding (default utf-8)
        dry_run: If true, return the diff without writing
        expected_sha256: Optional SHA-256 of the current file bytes. If set,
            the edit fails unless the file still matches this hash.
        max_diff_chars: Maximum characters of unified diff to return

    Returns:
        JSON string with success/error details and a unified diff.
    """
    logger.info("Editing file: %s (dry_run=%s)", file_path, dry_run)

    if max_diff_chars < 0:
        return _error_result(
            "invalid_argument",
            "max_diff_chars must be 0 or greater",
            file_path=file_path,
            dry_run=dry_run,
        )
    if not edits:
        return _error_result(
            "invalid_argument",
            "edits must contain at least one operation",
            file_path=file_path,
            dry_run=dry_run,
        )

    try:
        path, workspace_error = resolve_workspace_write_path(file_path)
        if workspace_error:
            return _error_result(
                "path_outside_workspace",
                workspace_error,
                file_path=file_path,
                dry_run=dry_run,
            )
        assert path is not None

        protected_error = protected_path_error(path)
        if protected_error:
            return _error_result(
                "protected_path",
                protected_error,
                file_path=str(path),
                dry_run=dry_run,
            )

        secrets_error = secrets_path_error(path)
        if secrets_error:
            return _error_result(
                "secrets_path",
                secrets_error,
                file_path=str(path),
                dry_run=dry_run,
            )

        admin_only_error = admin_only_write_error(path, config_principal(config))
        if admin_only_error:
            return _error_result(
                "admin_only_path",
                admin_only_error,
                file_path=str(path),
                dry_run=dry_run,
            )

        if not path.exists():
            return _error_result(
                "file_not_found",
                f"File not found: {file_path}.{runtime_visibility_note(path, file_path)}",
                file_path=str(path),
                dry_run=dry_run,
            )
        if not path.is_file():
            return _error_result(
                "not_a_file",
                f"Not a file: {file_path}",
                file_path=str(path),
                dry_run=dry_run,
            )

        stat_result = path.stat()
        if stat_result.st_size > MAX_FILE_SIZE_BYTES:
            return _error_result(
                "file_too_large",
                (
                    f"File too large ({stat_result.st_size} bytes). "
                    f"Max size is {MAX_FILE_SIZE_BYTES} bytes."
                ),
                file_path=str(path),
                dry_run=dry_run,
            )

        original_bytes = path.read_bytes()
        original_sha256 = _sha256_bytes(original_bytes)
        if expected_sha256 and expected_sha256.lower() != original_sha256:
            return _error_result(
                "hash_mismatch",
                "expected_sha256 does not match the current file",
                file_path=str(path),
                dry_run=dry_run,
                original_sha256=original_sha256,
                details={"expected_sha256": expected_sha256.lower()},
            )

        try:
            original_content = original_bytes.decode(encoding)
        except UnicodeDecodeError:
            return _error_result(
                "decode_error",
                f"Cannot decode file as {encoding}. Try a different encoding.",
                file_path=str(path),
                dry_run=dry_run,
                original_sha256=original_sha256,
            )

        parsed_edits, parse_error = _parse_edits(edits)
        if parse_error:
            return _error_result(
                "invalid_edit",
                parse_error,
                file_path=str(path),
                dry_run=dry_run,
                original_sha256=original_sha256,
            )
        assert parsed_edits is not None

        newline = _detect_newline(original_content)
        current_content = original_content
        notes: list[dict[str, Any]] = []
        for index, op in enumerate(parsed_edits):
            current_content, edit_error, note = _apply_operation(current_content, op, newline)
            if note is not None:
                notes.append({"edit_index": index, **note})
            if edit_error is not None:
                return _error_result(
                    edit_error.get("type", "edit_failed"),
                    edit_error.get("message", "Edit failed"),
                    file_path=str(path),
                    dry_run=dry_run,
                    edit_index=index,
                    original_sha256=original_sha256,
                    details={
                        k: v
                        for k, v in edit_error.items()
                        if k not in {"type", "message"}
                    },
                )
            assert current_content is not None

        new_bytes = current_content.encode(encoding)
        new_sha256 = _sha256_bytes(new_bytes)
        diff, diff_truncated = _diff_text(
            original_content,
            current_content,
            path,
            max_diff_chars,
        )

        if not dry_run:
            _atomic_write(path, current_content, encoding, stat_result.st_mode)

        return _json_result(
            ok=True,
            dry_run=dry_run,
            file_path=str(path),
            edits_requested=len(parsed_edits),
            edits_applied=len(parsed_edits),
            original_sha256=original_sha256,
            new_sha256=new_sha256,
            bytes_written=0 if dry_run else len(new_bytes),
            changed=original_sha256 != new_sha256,
            diff=diff,
            diff_truncated=diff_truncated,
            # Additive: present only when an edit raised an advisory (#114).
            **({"notes": notes} if notes else {}),
        )

    except PermissionError:
        return _error_result(
            "permission_denied",
            f"Permission denied editing: {file_path}",
            file_path=file_path,
            dry_run=dry_run,
        )
    except Exception as exc:
        logger.error("file_edit failed: %s", exc, exc_info=True)
        return _error_result(
            "unexpected_error",
            f"Failed to edit file: {exc}",
            file_path=file_path,
            dry_run=dry_run,
        )


FILE_EDIT_TOOLS = [file_edit]
