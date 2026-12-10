"""Per-thread attachment sandbox.

Non-image attachments land in ``<workspace>/threads/<thread_id>/attachments/``
and the agent inspects them via the existing ``file_read`` / ``bash_execute``
tools rather than receiving the file content inlined into every turn. This
matches the industry pattern (Anthropic code-execution / Claude Code / Cursor)
and reduces context-window cost dramatically for large documents.

The module is deliberately thin: file IO + per-format text extraction. It
does not depend on the agent. The agent calls ``write_attachment`` at chat
ingress time, gets back an ``AttachmentRecord``, and bakes that record's
paths into the user message via a synthetic preamble.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


# Reasonable defaults that match the frontend's hard ceilings (see
# nymeria-desktop/src/lib/utils/fileProcessing.ts). Per-model caps from
# config.model_capabilities.get_attachment_limits() are enforced separately
# at chat ingress.
_MAX_ATTACHMENT_BYTES = 64 * 1024 * 1024  # 64 MB defensive ceiling


_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass
class AttachmentRecord:
    """Metadata for a non-image attachment written to the per-thread sandbox.

    Returned by ``write_attachment`` and persisted in the
    ``HumanMessage.additional_kwargs["attachments"]`` list so thread history
    reload can rebuild attachment pills with the original filename + size.
    """

    id: str
    thread_id: str
    original_name: str
    mime_type: str
    byte_size: int
    sandbox_path: str
    extracted_text_path: Optional[str] = None
    sha256: str = ""
    pages: Optional[int] = None
    extracted_at: float = field(default_factory=time.time)

    def to_history_dict(self) -> dict:
        """Shape persisted in ``HumanMessage.additional_kwargs``.

        Keep small and JSON-serializable. ``data_url`` is intentionally omitted
        because the bytes live on disk; the frontend uses the download
        endpoint instead.
        """
        return {
            "id": self.id,
            "type": "document",
            "name": self.original_name,
            "size": self.byte_size,
            "mime_type": self.mime_type,
            "sandbox_path": self.sandbox_path,
            "extracted_text_path": self.extracted_text_path,
            "pages": self.pages,
            "sha256": self.sha256,
        }


def _workspace_root() -> Path:
    """Return the workspace root, deferring import so settings load lazily."""
    from ..tools.filesystem import get_workspace_dir
    return get_workspace_dir()


def get_thread_attachment_dir(thread_id: str) -> Path:
    """Resolve (and create) the per-thread attachment directory.

    Layout: ``<workspace>/threads/<thread_id>/attachments/``. Created with
    ``mode=0o700`` so other OS users cannot read other-thread uploads on a
    shared host. (The Docker image runs everything as the same user, so this
    is a defense-in-depth measure for slim/local installs.)
    """
    sanitized = _sanitize_thread_id(thread_id)
    base = _workspace_root() / "threads" / sanitized / "attachments"
    base.mkdir(parents=True, exist_ok=True)
    try:
        base.chmod(0o700)
    except (PermissionError, OSError):
        # On Windows / restricted hosts chmod can no-op; not fatal.
        logger.debug("Could not chmod %s; continuing", base)
    return base


def get_thread_fetch_dir(thread_id: str) -> Path:
    """Resolve (and create) the per-thread web-fetch spill directory.

    Layout: ``<workspace>/threads/<thread_id>/fetched/`` (sibling of
    ``attachments/``). Used by fetch tools to drop the full text of an
    over-length page so the agent can ``file_read`` / ``bash_execute`` it.
    ``cleanup_thread_attachments`` already removes the whole ``threads/<id>/``
    tree, so this directory is cleaned up with the thread.
    """
    sanitized = _sanitize_thread_id(thread_id)
    base = _workspace_root() / "threads" / sanitized / "fetched"
    base.mkdir(parents=True, exist_ok=True)
    try:
        base.chmod(0o700)
    except (PermissionError, OSError):
        logger.debug("Could not chmod %s; continuing", base)
    return base


def get_thread_command_dir(thread_id: str) -> Path:
    """Resolve (and create) the per-thread shell-output spill directory.

    Layout: ``<workspace>/threads/<thread_id>/commands/`` (sibling of
    ``fetched/``). Used by ``bash_execute`` to drop the full stdout/stderr of an
    over-length command so the agent can ``file_read`` / grep it. Like
    ``get_thread_fetch_dir``, the whole ``threads/<id>/`` tree is removed by
    ``cleanup_thread_attachments``, so this directory is cleaned up with the
    thread (no separate sweep needed for the foreground path).
    """
    sanitized = _sanitize_thread_id(thread_id)
    base = _workspace_root() / "threads" / sanitized / "commands"
    base.mkdir(parents=True, exist_ok=True)
    try:
        base.chmod(0o700)
    except (PermissionError, OSError):
        logger.debug("Could not chmod %s; continuing", base)
    return base


def get_thread_fitted_image_dir(thread_id: str, *, create: bool = True) -> Path:
    """Resolve (and create) the per-thread fitted-image spill directory.

    Layout: ``<workspace>/threads/<thread_id>/fitted/`` (sibling of ``fetched/``).
    Holds ONE derived artifact: a copy of an image downscaled to the model's
    pixel ceiling (`core/generated_image_context.py`). It exists so the resize is
    paid once rather than on every LLM call that replays the image, so every file
    here is disposable: delete it and the next replay simply re-fits. Cleaned up
    with the thread by ``cleanup_thread_attachments``, like its siblings, and
    trimmed to a byte ceiling by its writer.

    ``create=False`` for the LOOKUP path, which runs far more often than the
    write and has no business making (or re-chmodding) a directory it is only
    reading. The siblings have no such caller and so no such flag.
    """
    sanitized = _sanitize_thread_id(thread_id)
    base = _workspace_root() / "threads" / sanitized / "fitted"
    if not create:
        return base
    base.mkdir(parents=True, exist_ok=True)
    try:
        base.chmod(0o700)
    except (PermissionError, OSError):
        logger.debug("Could not chmod %s; continuing", base)
    return base


def _sanitize_thread_id(thread_id: str) -> str:
    """Defensive: thread ids come from auth-protected code paths, but we still
    refuse traversal characters here so the path stays inside the workspace.
    """
    if not thread_id:
        raise ValueError("thread_id is required for sandbox writes")
    cleaned = _SAFE_NAME_RE.sub("_", thread_id)
    if cleaned in {".", ".."}:
        raise ValueError(f"Refusing dangerous thread_id {thread_id!r}")
    return cleaned[:128]


def _sanitize_filename(name: str, fallback: str = "attachment") -> str:
    """Reduce a user-supplied filename to a safe slug while keeping the suffix."""
    stem = Path(name or "").stem or fallback
    suffix = Path(name or "").suffix
    safe_stem = _SAFE_NAME_RE.sub("_", stem).strip("._-") or fallback
    safe_suffix = _SAFE_NAME_RE.sub("", suffix)
    return (safe_stem + safe_suffix)[:200]


def _decode_data_url(data_url: str) -> bytes:
    """Extract base64-encoded bytes from a ``data:<mime>;base64,...`` URL."""
    if not data_url:
        return b""
    if "," in data_url:
        payload = data_url.split(",", 1)[1]
    else:
        payload = data_url
    return base64.b64decode(payload, validate=False)


_MAX_FRIENDLY_SUFFIX = 20


def _resolve_unique_path(directory: Path, filename: str) -> Path:
    """Return ``directory/filename``; on collision append ``_2``, ``_3``, ...

    The friendly ``_N`` probe is capped at a small bound: past it (a thread
    accumulating many same-named uploads) we fall back to a short random suffix
    rather than running an unbounded ``stat`` scan on the write path.
    """
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for i in range(2, _MAX_FRIENDLY_SUFFIX + 1):
        candidate = directory / f"{stem}_{i}{suffix}"
        if not candidate.exists():
            return candidate
    # Too many collisions; fall back to a random suffix.
    return directory / f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"


def _write_unique(directory: Path, filename: str, raw: bytes) -> Path:
    """Write ``raw`` under a name no other upload holds, and return the path.

    Exclusive create, not check-then-write: two prompts on one thread can
    sandbox the same file name at the same moment (the work runs in worker
    threads), and both used to resolve the same free name, the second write
    replacing the first prompt's bytes under it.
    """
    for _attempt in range(8):
        target = _resolve_unique_path(directory, filename)
        try:
            with open(target, "xb") as handle:
                handle.write(raw)
            return target
        except FileExistsError:
            continue
    target = directory / f"{Path(filename).stem}_{uuid.uuid4().hex}{Path(filename).suffix}"
    with open(target, "xb") as handle:
        handle.write(raw)
    return target


def write_attachment(
    thread_id: str,
    file_data: dict,
    *,
    max_bytes: int = _MAX_ATTACHMENT_BYTES,
) -> AttachmentRecord:
    """Persist a single non-image attachment to the per-thread sandbox.

    ``file_data`` is the dict shape the chat router passes through:
    ``{file_type, data_url, mime_type, file_name}``.

    Side effects:
        - Decodes the base64 payload to bytes.
        - Writes the original file to ``<sandbox>/<safe_name>``.
        - Runs ``extract_text`` to write an extraction sibling when supported.
        - Writes a ``<safe_name>.meta.json`` companion describing the upload.

    Raises:
        ValueError: when the payload is empty or exceeds ``max_bytes``.
        OSError: on filesystem failures.
    """
    raw = _decode_data_url(file_data.get("data_url", ""))
    if not raw:
        raise ValueError("Empty attachment payload")
    if len(raw) > max_bytes:
        raise ValueError(
            f"Attachment exceeds sandbox ceiling ({len(raw)} > {max_bytes} bytes)"
        )

    original_name = file_data.get("file_name") or "attachment"
    mime_type = (file_data.get("mime_type") or "application/octet-stream").lower()
    safe_name = _sanitize_filename(original_name)

    sandbox_dir = get_thread_attachment_dir(thread_id)
    target_path = _write_unique(sandbox_dir, safe_name, raw)
    try:
        target_path.chmod(0o600)
    except (PermissionError, OSError):
        logger.debug("Could not chmod %s; continuing", target_path)

    digest = hashlib.sha256(raw).hexdigest()
    extracted_path, pages = extract_text(target_path, mime_type)

    record = AttachmentRecord(
        id=uuid.uuid4().hex,
        thread_id=thread_id,
        original_name=original_name,
        mime_type=mime_type,
        byte_size=len(raw),
        sandbox_path=str(target_path),
        extracted_text_path=(str(extracted_path) if extracted_path else None),
        sha256=digest,
        pages=pages,
    )

    meta_path = target_path.with_suffix(target_path.suffix + ".meta.json")
    meta_path.write_text(json.dumps(asdict(record), indent=2), encoding="utf-8")
    try:
        meta_path.chmod(0o600)
    except (PermissionError, OSError):
        logger.debug("Could not chmod %s; continuing", meta_path)

    logger.info(
        "Sandboxed attachment %s (%s, %d bytes) for thread %s",
        original_name, mime_type, len(raw), thread_id,
    )
    return record


def extract_text(path: Path, mime_type: str) -> tuple[Optional[Path], Optional[int]]:
    """Write a plain-text extraction sibling next to ``path`` when supported.

    Returns ``(extracted_path, pages)``. ``extracted_path`` is ``None`` when
    the format doesn't need extraction (already-text) or isn't supported.
    ``pages`` is set for PDFs only.

    Extractors are deliberately lenient: any extractor exception is logged
    and surfaced as "no extraction" rather than failing the whole upload,
    because the original is still on disk for the agent to inspect via bash.
    """
    mime = (mime_type or "").lower()
    extracted_path = path.with_suffix(path.suffix + ".txt")

    try:
        if mime == "application/pdf":
            return _extract_pdf(path, extracted_path)
        # The modern zip formats only: python-docx and openpyxl cannot read
        # the legacy .doc/.xls, which stay in the sandbox with no text.
        if mime in _OFFICE_EXTRACTORS:
            return _extract_office_isolated(path, mime, extracted_path)
        if mime.startswith("text/") or mime in {"application/json", "application/xml"}:
            # Copy as a sibling so the agent can `file_read` the .txt path
            # uniformly across formats; the original is still on disk too.
            shutil.copyfile(path, extracted_path)
            return extracted_path, None
    except Exception as e:
        logger.warning("Text extraction failed for %s (%s): %s", path, mime, e)
        return None, None

    return None, None


def pdf_text_by_page(data: bytes) -> list[str]:
    """A PDF's text layer, one stripped string per page (empty where a page has none).

    Bytes in, so callers without a file (Outlook attachments) share the one
    pypdf reader with the prompt-attachment pipeline. A scanned PDF comes back
    as all-empty pages: callers decide what that means. Raises on a PDF pypdf
    cannot open at all (encrypted without a password, not a PDF).
    """
    import io

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages: list[str] = []
    for i, page in enumerate(reader.pages):
        try:
            text = page.extract_text() or ""
        except Exception as e:
            logger.debug("PDF page %d extract failed: %s", i, e)
            text = ""
        pages.append(text.strip())
    return pages


# A font-garbled text layer: fonts with no usable Unicode map extract as glyph
# soup ("ô õ ö ÷ ø ÷ ù ú ûü ý þ", a customer PO, harness report 2026-11-03):
# Latin-1 LETTERS (U+00C0..U+00FF), private-use code points, U+FFFD and stray
# controls, standing ALONE between spaces. Real text puts accented letters
# inside words next to ASCII letters ("Þetta", "révisé"), so the signal counts
# only suspects with no ASCII-letter neighbour. The Latin-1 symbol block
# (° ± ² µ · « », NBSP) and × ÷ are NOT suspects: they stand alone in real
# tables ("5° 7° 9°", "x ± y × z"). Nor is Ø/ø in front of a number, the
# diameter sign of a parts table ("Ø12", "Ø 40"): a column of those measured
# 0.36 to 0.50 before the rule and would have been thrown away as soup.
# Measured 2026-11-09 (share of non-space chars): glyph soup 0.67, soup under
# a clean header line 0.46, dense Icelandic 0.08, French 0.01,
# temperature/tolerance/symbol tables 0.00; hence 0.35, with a floor so a
# short page cannot trip it.
_GARBLE_MIN_ISOLATED = 20
_GARBLE_ISOLATED_RATIO = 0.35
GARBLED_PAGE_NOTE = (
    "[text layer unreadable: this page's fonts map glyphs to the wrong "
    "characters, so its extracted text is not the document's text and was left out]"
)
_NOT_GARBLE_SUSPECT = frozenset({"\u00d7", "\u00f7"})  # × ÷


def _is_garble_suspect(ch: str) -> bool:
    cp = ord(ch)
    return (
        (0xC0 <= cp <= 0xFF and ch not in _NOT_GARBLE_SUSPECT)
        or 0xE000 <= cp <= 0xF8FF
        or cp == 0xFFFD
        or (cp < 0x20 and ch not in "\t\n\r")
    )


def _is_ascii_letter(ch: str) -> bool:
    return ch.isascii() and ch.isalpha()


def _is_diameter_sign(text: str, i: int) -> bool:
    """``Ø``/``ø`` at ``i`` directly before a number, with at most one space."""
    if text[i] not in "\u00d8\u00f8":
        return False
    following = text[i + 1 : i + 3]
    return following[:1].isdigit() or (following[:1] == " " and following[1:2].isdigit())


def pdf_page_looks_garbled(text: str) -> bool:
    """True when a page's extracted text is font-encoded glyph soup."""
    non_space = sum(1 for ch in text if not ch.isspace())
    isolated = 0
    for i, ch in enumerate(text):
        if not _is_garble_suspect(ch) or _is_diameter_sign(text, i):
            continue
        before = text[i - 1] if i else " "
        after = text[i + 1] if i + 1 < len(text) else " "
        if not (_is_ascii_letter(before) or _is_ascii_letter(after)):
            isolated += 1
    return isolated >= _GARBLE_MIN_ISOLATED and isolated >= _GARBLE_ISOLATED_RATIO * non_space


def format_pdf_pages(pages: list[str]) -> str:
    """Render ``pdf_text_by_page`` output with one ``--- Page N ---`` header per page.

    A garbled page renders as ``GARBLED_PAGE_NOTE`` instead of its glyph soup,
    which a reader would otherwise take for the page's real (if odd) text.
    """
    return "\n".join(
        f"--- Page {i + 1} ---\n{GARBLED_PAGE_NOTE if pdf_page_looks_garbled(text) else text}\n"
        for i, text in enumerate(pages)
    )


def _extract_pdf(path: Path, out: Path) -> tuple[Optional[Path], Optional[int]]:
    pages = pdf_text_by_page(path.read_bytes())
    out.write_text(format_pdf_pages(pages), encoding="utf-8")
    return out, len(pages)


# Office extraction (#674). Both formats are zip packages of XML handed to a
# third-party parser (python-docx, openpyxl), and a parser's cost is set by
# the file, not by its size: MEASURED on the reference host, files between
# 1 KB and 100 KB cost minutes of CPU (a row numbered two billion, a table
# cell spanning ten million columns, a mile-high vertical merge) or more
# than a gigabyte of memory (two million style records, one shared string
# referenced five thousand times, one row of two million cells). No check
# of the zip directory can tell those from an honest large workbook, and
# the parts are found by content type, so a size cap by member name is
# only a first filter.
#
# So the parse runs in a CHILD PROCESS with hard limits (CPU seconds,
# address space, output size) under a wall-clock timeout, and the in-process
# budgets below keep an honest file's cost and output reasonable. A file
# that hits any limit keeps its place in the sandbox; its text sibling says
# why there is no (or only partial) text, so the agent can tell the user.
_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_OFFICE_MAX_UNCOMPRESSED_BYTES = 250 * 1024 * 1024
_DOCX_MAX_XML_BYTES = 10 * 1024 * 1024
_XLSX_MAX_SHARED_STRINGS_BYTES = 50 * 1024 * 1024
_XLSX_MAX_CELLS = 500_000
_XLSX_MAX_CELL_CHARS = 32_767  # Excel's own limit for one cell
_OFFICE_MAX_TEXT_CHARS = 5_000_000

_EXTRACT_CHILD_WALL_SECONDS = 60
_EXTRACT_CHILD_CPU_SECONDS = 40
_EXTRACT_CHILD_MEMORY_BYTES = 1024 * 1024 * 1024
_EXTRACT_CHILD_OUTPUT_BYTES = 64 * 1024 * 1024


class _TextBudget:
    """Collects extracted lines up to ``_OFFICE_MAX_TEXT_CHARS``."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.chars = 0
        self.full = False

    def add(self, line: str) -> bool:
        """Append ``line``; False once the budget is spent (nothing added)."""
        if self.full or self.chars + len(line) > _OFFICE_MAX_TEXT_CHARS:
            self.full = True
            return False
        self.lines.append(line)
        self.chars += len(line) + 1
        return True

    def write(self, out: Path, *, stopped: Optional[str] = None) -> None:
        lines = list(self.lines)
        if stopped is None and self.full:
            stopped = f"after {_OFFICE_MAX_TEXT_CHARS:,} characters of text"
        if stopped:
            lines.append(
                f"[Extraction stopped {stopped}: the file holds more. "
                "The original file is beside this one; read it with code for the rest.]"
            )
        out.write_text("\n".join(lines), encoding="utf-8")


def _office_package_refusal(path: Path, *, docx: bool) -> Optional[str]:
    """Why this package must not be parsed, or None when it passes the filter.

    Reads only the zip directory (declared uncompressed sizes; the zip
    reader never yields more than a member declares). A first filter, not
    the bound: see the section comment.
    """
    import zipfile

    try:
        with zipfile.ZipFile(path) as package:
            members = package.infolist()
    except zipfile.BadZipFile:
        kind = ".docx" if docx else ".xlsx"
        return f"it is not a readable {kind} file (password-protected, damaged, or another format)"
    total = sum(m.file_size for m in members)
    mb = 1024 * 1024
    if total > _OFFICE_MAX_UNCOMPRESSED_BYTES:
        return (
            f"the file unpacks to {total // mb} MB, over the "
            f"{_OFFICE_MAX_UNCOMPRESSED_BYTES // mb} MB extraction limit"
        )
    if docx:
        xml = sum(m.file_size for m in members if m.filename.lower().endswith(".xml"))
        if xml > _DOCX_MAX_XML_BYTES:
            return (
                f"the document holds {xml // mb} MB of XML, over the "
                f"{_DOCX_MAX_XML_BYTES // mb} MB extraction limit"
            )
    else:
        shared = sum(
            m.file_size for m in members if m.filename.lower() == "xl/sharedstrings.xml"
        )
        if shared > _XLSX_MAX_SHARED_STRINGS_BYTES:
            return (
                f"the workbook's text table is {shared // mb} MB, over the "
                f"{_XLSX_MAX_SHARED_STRINGS_BYTES // mb} MB extraction limit"
            )
    return None


def _write_no_extraction_note(out: Path, reason: str) -> tuple[Optional[Path], Optional[int]]:
    out.write_text(
        f"[No text was extracted: {reason}. The original file is beside this one; "
        "read it with code if a tool for that is available.]\n",
        encoding="utf-8",
    )
    return out, None


def _extract_docx(path: Path, out: Path) -> tuple[Optional[Path], Optional[int]]:
    refusal = _office_package_refusal(path, docx=True)
    if refusal:
        return _write_no_extraction_note(out, refusal)
    from docx import Document
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    doc = Document(str(path))
    tag_p, tag_tbl, tag_tr, tag_tc = qn("w:p"), qn("w:tbl"), qn("w:tr"), qn("w:tc")
    text = _TextBudget()

    def paragraph_text(element) -> str:
        return Paragraph(element, doc).text

    # The body in document order, each paragraph and each table cell read
    # ONCE from the XML. python-docx's ``row.cells`` repeats a cell for every
    # column it spans and resolves vertical merges recursively, so a table's
    # cost was whatever its XML claimed (a 34 KB file: over a minute; a tall
    # merged column in an honest document: RecursionError and no text).
    for block in doc.element.body.iterchildren():
        if block.tag == tag_p:
            line = paragraph_text(block)
            if line and not text.add(line):
                break
        elif block.tag == tag_tbl:
            for row in block.iter(tag_tr):
                cells = [
                    " ".join(filter(None, (paragraph_text(p) for p in cell.iter(tag_p)))).strip()
                    for cell in row.iterchildren(tag_tc)
                ]
                line = " | ".join(cells)
                if line.strip(" |") and not text.add(line):
                    break
            if text.full:
                break
    text.write(out)
    return out, None


def _extract_xlsx(path: Path, out: Path) -> tuple[Optional[Path], Optional[int]]:
    refusal = _office_package_refusal(path, docx=False)
    if refusal:
        return _write_no_extraction_note(out, refusal)
    from openpyxl import load_workbook
    wb = load_workbook(str(path), data_only=True, read_only=True)
    text = _TextBudget()
    cells_read = 0
    stopped: Optional[str] = None
    try:
        # ``worksheets`` only: a chart sheet has no rows, and reaching one
        # through ``sheetnames`` raised and cost the whole workbook its text.
        for ws in wb.worksheets:
            if not text.add(f"--- Sheet: {ws.title} ---"):
                break
            # A sheet's declared dimensions are a claim, not a fact: a 5 KB
            # file can declare A1:XFD1048576 and read-only mode then pads
            # every row to 16,384 cells. Without them it reads what is there.
            ws.reset_dimensions()
            for row in ws.iter_rows(values_only=True):
                # An empty row still costs a step: openpyxl yields one for
                # every row NUMBER a sheet skips, so a single row numbered in
                # the billions is billions of steps that hold no cell.
                cells_read += len(row) or 1
                if cells_read > _XLSX_MAX_CELLS:
                    stopped = f"after {_XLSX_MAX_CELLS:,} cells"
                    break
                cells = ["" if c is None else str(c)[:_XLSX_MAX_CELL_CHARS] for c in row]
                if any(c.strip() for c in cells) and not text.add(",".join(cells)):
                    break
            if stopped or text.full:
                break
    finally:
        wb.close()  # read-only mode holds the file open until closed
    text.write(out, stopped=stopped)
    return out, None


_OFFICE_EXTRACTORS = {_DOCX_MIME: _extract_docx, _XLSX_MIME: _extract_xlsx}


def _extract_office_isolated(
    path: Path, mime: str, out: Path
) -> tuple[Optional[Path], Optional[int]]:
    """Run an Office extractor in a limited child process (see the section comment).

    Always returns ``out``: the extracted text, or a one-line note saying
    why there is none.
    """
    import subprocess
    import sys

    from ..exec_sandbox import SandboxError, shim_refusal
    from ..oom import oom_score_preexec
    from ..subprocess_env import scrubbed_subprocess_env
    from .exec_policy import sandbox_argv_launch

    over_budget = "reading it needed more time or memory than extraction allows"
    spawn_kwargs = dict(
        cwd=str(out.parent),
        capture_output=True,
        text=True,
        timeout=_EXTRACT_CHILD_WALL_SECONDS,
        # A parse that balloons must be the OOM victim, not the API.
        preexec_fn=oom_score_preexec(),
        # The child reads one upload and writes one text file: no secret of
        # this process is of any use to it. PYTHONPATH keeps a non-standard
        # install layout's parsers importable.
        env=scrubbed_subprocess_env(("PYTHONPATH",)),
    )
    # -P: do not put this file's directory on sys.path (core/ holds modules
    # named like stdlib ones). The script form needs no package import, so
    # the child starts in a fraction of a second.
    argv = [sys.executable, "-P", str(Path(__file__).resolve()), str(path), mime, str(out)]
    reason: Optional[str] = None
    try:
        launch = sandbox_argv_launch(argv, spawn_kwargs, creation_roots=[str(out.parent)])
        result = subprocess.run(launch, **spawn_kwargs)
    except subprocess.TimeoutExpired:
        reason = over_budget
    except SandboxError as exc:
        logger.warning("Office extraction of %s could not be confined: %s", path, exc)
        reason = "the extractor could not be started safely on this host"
    else:
        if result.returncode != 0:
            refusal = shim_refusal(result.returncode, result.stderr)
            logger.warning(
                "Office extraction of %s ended with status %s: %s",
                path,
                result.returncode,
                refusal or (result.stderr or "").strip()[-300:],
            )
            reason = (
                "the extractor could not be started safely on this host"
                if refusal
                else over_budget
                if result.returncode < 0 or result.returncode == _CHILD_EXIT_OVER_BUDGET
                else "the file could not be read as the type it claims to be"
            )
        elif not out.is_file():
            reason = "the extractor produced no text"
    if reason is None:
        return out, None
    try:
        out.unlink(missing_ok=True)  # a partial write from a killed child
    except OSError:
        logger.debug("Could not remove partial extraction %s", out, exc_info=True)
    return _write_no_extraction_note(out, reason)


_CHILD_EXIT_FAILED = 2
_CHILD_EXIT_OVER_BUDGET = 3


def _apply_extraction_child_limits() -> None:
    """Cap this (child) process: CPU seconds, address space, file size.

    POSIX only; elsewhere the parent's wall-clock timeout is the bound.
    """
    try:
        import resource
    except ImportError:
        return
    for name, soft, hard in (
        ("RLIMIT_CPU", _EXTRACT_CHILD_CPU_SECONDS, _EXTRACT_CHILD_CPU_SECONDS + 2),
        ("RLIMIT_AS", _EXTRACT_CHILD_MEMORY_BYTES, _EXTRACT_CHILD_MEMORY_BYTES),
        ("RLIMIT_FSIZE", _EXTRACT_CHILD_OUTPUT_BYTES, _EXTRACT_CHILD_OUTPUT_BYTES),
    ):
        limit = getattr(resource, name, None)
        if limit is None:
            continue
        try:
            resource.setrlimit(limit, (soft, hard))
        except (ValueError, OSError):
            pass  # an inherited hard limit below ours already binds


def _extraction_child_main(argv: list[str]) -> int:
    """Entry point of the extraction child: ``<path> <mime> <out>``."""
    import sys

    if len(argv) != 3 or argv[1] not in _OFFICE_EXTRACTORS:
        return _CHILD_EXIT_FAILED
    _apply_extraction_child_limits()
    path, mime, out = Path(argv[0]), argv[1], Path(argv[2])
    try:
        _OFFICE_EXTRACTORS[mime](path, out)
    except (MemoryError, RecursionError):
        return _CHILD_EXIT_OVER_BUDGET
    except OSError as exc:
        import errno

        if exc.errno in (errno.EFBIG, errno.ENOMEM):
            return _CHILD_EXIT_OVER_BUDGET
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return _CHILD_EXIT_FAILED
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return _CHILD_EXIT_FAILED
    return 0


def find_attachment_by_id(thread_id: str, attachment_id: str) -> Optional[AttachmentRecord]:
    """Locate a sandboxed attachment by its record id.

    Scans the per-thread attachment directory for ``*.meta.json`` files and
    returns the first record whose ``id`` matches. O(n) in number of
    attachments per thread, which is fine for typical thread sizes; if that
    ever becomes a hotspot we can add an index.

    Returns ``None`` if no matching record is found.
    """
    sanitized = _sanitize_thread_id(thread_id)
    base = _workspace_root() / "threads" / sanitized / "attachments"
    if not base.exists():
        return None

    for meta_path in base.glob("*.meta.json"):
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("id") != attachment_id:
            continue
        return AttachmentRecord(
            id=data.get("id", ""),
            thread_id=data.get("thread_id", thread_id),
            original_name=data.get("original_name", ""),
            mime_type=data.get("mime_type", ""),
            byte_size=int(data.get("byte_size", 0) or 0),
            sandbox_path=data.get("sandbox_path", ""),
            extracted_text_path=data.get("extracted_text_path"),
            sha256=data.get("sha256", ""),
            pages=data.get("pages"),
            extracted_at=float(data.get("extracted_at", 0.0) or 0.0),
        )
    return None


def cleanup_thread_attachments(thread_id: str) -> int:
    """Remove the entire per-thread attachment directory tree.

    Called from the thread-delete path. Idempotent — returns 0 when the
    directory doesn't exist. Returns the count of files removed (best effort,
    used for logging).
    """
    sanitized = _sanitize_thread_id(thread_id)
    base = _workspace_root() / "threads" / sanitized
    if not base.exists():
        return 0
    file_count = sum(1 for _ in base.rglob("*") if _.is_file())
    try:
        shutil.rmtree(base)
    except OSError as e:
        logger.warning("Could not remove %s: %s", base, e)
        return 0
    logger.info("Removed %d attachment files for thread %s", file_count, thread_id)
    return file_count


def build_attachment_preamble(records: list[AttachmentRecord]) -> str:
    """Compose the text snippet prepended to the user's message.

    Lists each sandboxed attachment with the path the agent can read via
    ``file_read`` / ``bash_execute``. Kept short to avoid hijacking context;
    the original message follows the preamble.
    """
    if not records:
        return ""
    sandbox_root = str(_workspace_root() / "threads" / records[0].thread_id / "attachments")
    bullets: list[str] = []
    for record in records:
        size_kb = max(1, record.byte_size // 1024)
        path = record.sandbox_path
        bits = [f"- {record.original_name} ({size_kb} KB) at {path}"]
        if record.extracted_text_path:
            bits.append(f"extracted text: {record.extracted_text_path}")
        if record.pages:
            bits.append(f"{record.pages} pages")
        bullets.append(" — ".join(bits))
    intro = (
        f"The user attached {len(records)} file"
        + ("s" if len(records) != 1 else "")
        + f" in your sandbox under {sandbox_root}. "
        "Use file_read for extracted text and bash_execute for binary inspection."
    )
    return intro + "\n" + "\n".join(bullets) + "\n\n"


# --------------------------------------------------------------------------- #
# Persistent user-attached images (cross-thread, survive compaction)
# --------------------------------------------------------------------------- #

_IMAGE_EXT_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
}


def prompt_attached_images_dir(user_id: str) -> Path:
    """Resolve (and create) the per-user directory for user-attached images.

    Layout: ``<workspace>/images/prompt-attached/<user_id>/`` (sibling of the
    ``images/generated/<user_id>/`` dir used by image-generation tools). Unlike
    the per-thread sandbox, these persist across threads and survive compaction,
    so the agent can re-view a previously attached image with file_read/bash
    instead of the user re-attaching it. Scoped per-user to mirror the
    generated-image layout (note: the workspace download endpoint currently
    serves only ``generated/``; these are read server-side by the agent).
    """
    safe = _SAFE_NAME_RE.sub("_", user_id) or "default"
    base = _workspace_root() / "images" / "prompt-attached" / safe
    base.mkdir(parents=True, exist_ok=True)
    try:
        base.chmod(0o700)
    except (PermissionError, OSError):
        logger.debug("Could not chmod %s; continuing", base)
    return base


def _data_url_mime(data_url: str) -> str:
    header = data_url.split(",", 1)[0]
    if header.startswith("data:"):
        return header[len("data:"):].split(";", 1)[0].strip()
    return ""


def _image_ext_for(mime: str, file_name: str) -> str:
    ext = _IMAGE_EXT_BY_MIME.get((mime or "").lower())
    if ext:
        return ext
    suffix = Path(file_name).suffix.lower()
    return suffix if suffix else ".png"


def _image_stem_for(file_name: str) -> str:
    stem = Path(file_name).stem if file_name else ""
    cleaned = _SAFE_NAME_RE.sub("_", stem).strip("_")
    return cleaned[:48] or "image"


def persist_prompt_attached_image(
    user_id: str,
    *,
    data_url: str,
    file_name: str = "",
    mime_type: str = "",
) -> Optional[Path]:
    """Persist a user-attached image to the per-user images dir; return its path.

    The file is named ``<original-stem>-<sha8><ext>``: the original filename
    gives a content hint for later browsing, and the content hash dedups
    re-attaches of the same image (same bytes -> same path, written once).
    Returns ``None`` on any failure so the caller keeps the inline image and the
    turn is unaffected.
    """
    if not data_url or not data_url.startswith("data:"):
        return None
    try:
        raw = _decode_data_url(data_url)
    except Exception:
        logger.warning("persist_prompt_attached_image: could not decode data URL", exc_info=True)
        return None
    if not raw or len(raw) > _MAX_ATTACHMENT_BYTES:
        return None

    mime = mime_type or _data_url_mime(data_url) or "image/png"
    digest = hashlib.sha256(raw).hexdigest()[:8]
    filename = f"{_image_stem_for(file_name)}-{digest}{_image_ext_for(mime, file_name)}"
    target = prompt_attached_images_dir(user_id) / filename
    try:
        if not target.exists():
            target.write_bytes(raw)
    except OSError:
        logger.warning("persist_prompt_attached_image: write failed", exc_info=True)
        return None
    return target


def build_attached_image_note(paths: list[str]) -> str:
    """Preamble recording where user-attached images were saved on disk.

    The images are ALSO sent inline this turn (the model sees them directly), so
    this note exists only to (a) record the on-disk path for re-viewing in a
    later turn/thread and (b) act as a fallback if the image did not reach the
    model. It explicitly tells the agent NOT to re-read a visible image.
    """
    if not paths:
        return ""
    if len(paths) == 1:
        location = f"Attached image saved to: {paths[0]}"
        plural = "this image"
    else:
        listing = "\n".join(f"  - {p}" for p in paths)
        location = f"Attached images saved to (matching the images below, in order):\n{listing}"
        plural = "these images"
    return (
        f"[{location}\n"
        f"You can already see {plural} directly in this message (unless a note "
        "below says one was not shown), so do NOT re-read with file_read just to "
        "be safe. Use a saved path only if an image did not come through, or to "
        "view it again in a later turn or thread (past images live under "
        "workspace/images/). You may rename or organize files there.]\n\n"
    )


if __name__ == "__main__":  # the Office extraction child (see _extract_office_isolated)
    import sys as _sys

    raise SystemExit(_extraction_child_main(_sys.argv[1:]))
