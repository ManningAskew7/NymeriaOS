"""Preserved-thinking binding: recovery state, telemetry and the user notice.

Some Claude models (measured through CLIProxy v8, 2026-10-15: Opus 5.5,
Fable 5.1, Haiku 5.5; NOT Opus 4.8, Opus 5, Fable 5, Sonnet 5, Haiku 4.5) bind
each replayed ``thinking`` block to the exact history before it (the top-level
``system``, the ``tools`` array, every earlier message). When Nymeria's history
changes under a live thread (a deploy re-rendering a tool description or
``soul.md``, a mid-turn tool rebind, ``/prune``), the API either:

- drops the stale blocks and reports each one in the response's
  ``input_transformations`` as ``thinking_dropped`` /
  ``prefix_binding_mismatch`` (the operator's subscription account with
  ``block_binding`` unset; a streamed response carries the list on
  ``message_start.message``), or
- rejects the request with a 400 "... Invalid `signature` in `thinking` block.
  The block is bound to a different conversation ..." (accounts that enforce
  the check by default, or ``prefix_mismatch_behavior: "error"``).

A separate 400, "Invalid `signature` in `thinking` block" WITHOUT the binding
sentence, means a signature was corrupted in transit (a proxy rewrite, a
storage bug); no prefix setting helps there. The predicates for both 400s live
in ``nodes.py`` beside the other provider-error predicates.

Owner policy (2026-10-15): never wedge a thread on either 400, and tell the
user when earlier reasoning could not be reused. The agent node therefore:

- on a binding 400, retries with ``prefix_mismatch_behavior: "drop_block"``
  and keeps sending it for that thread for the rest of the process, so the
  API drops only the stale blocks (every measured model accepts the field;
  an endpoint that rejects it makes the node forget the thread again);
- on a corrupted-signature 400, retries with the thinking stripped from every
  assistant message that existed at the time (remembered per thread, so later
  rounds do not 400 again), keeping new thinking intact;
- after each successful response, reads ``input_transformations`` (captured
  by the Anthropic model wrapper in ``providers.py``) and accrues the
  prefix-binding drops that are NEW for the thread, by block ``path``. A stale
  block is re-dropped on every later round until compaction removes it (or
  until the system and tools it was minted under come back: measured
  2026-11-24, a tool list that changes and changes back revalidates it), so
  only new paths are news, judged against the paths the API reported for the
  newest assistant message BY THE SAME MODEL in the replayed history
  (persisted in its ``response_metadata``; an empty report is stored as
  ``[]``). Messages from other models (a fallback, a ``/model`` switch) and
  synthetic ones are skipped: a non-binding model reports ``[]`` while stale
  blocks are present. Paths already pending but not yet delivered never
  count twice (a rewind re-drops them against an older baseline). A restart
  or deploy therefore never re-announces old drops on this path. When the
  matched message carries no report at all (written before the proxy
  forwarded thinking), or the thread has assistant messages but none by this
  model, the baseline is unknown and the current drops are accepted
  silently: the CLIProxy v8 cutover must not announce reasoning that v7.1.61
  had already stripped.

Paths are only comparable within one history, so pending entries are keyed
by the id of the history's first message as well (compaction replaces it, a
rewind keeps it). Stored and current model names both come from the API's
echo of the model (CLIProxy rewrites only the request); were they ever to
diverge, the result is silence, never a repeat.

Notices accrue per thread and are delivered once, on the final answer of a
user turn (``take_notice``), so sync callers that read only the final message
see them too; the streaming driver re-emits the attached text as a trailing
chunk. Internal turns never carry one: dream turns discard theirs, and
compaction's summary calls leave them pending for the next user turn.

A notice is for the person reading the thread and is never sent back to a
model: it stays in the stored message, and the agent node removes it from the
copy it replays (``without_notices``, which carries the measurements). Replayed,
it was behind every ``reasoning_extraction`` refusal on Opus 5.5; the stale
blocks themselves, which the API drops before the model sees them, cost
reasoning but were never refused.

The recovery policies (``drop_block`` threads, stripped message ids) and the
pending notices are process-local on purpose: after a restart a thread pays at
most one extra failed request before re-learning. The drop baseline is read
from persisted history instead, because re-announcing on every restart would
be wrong rather than merely slower; so the binding retry announces through the
retried response's own report, judged against an empty baseline when the
stored history has none (routes that report only under ``drop_block``: the
direct API, Haiku 5.5 through CLIProxy). The generic retry text is only a
fallback for a retried response that reports nothing. One residual: a corrupted-signature strip
is re-learned, and re-announced, after a restart (backlog #499; no such
signature has been observed through CLIProxy v8).
"""

from __future__ import annotations

import logging
import re
import threading
from contextvars import ContextVar
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"

# Set around one agent-node call; read by the Anthropic model wrapper's
# request-payload hook. A ContextVar rather than a per-call kwarg because
# langchain-anthropic overwrites any per-call ``thinking`` with the model's own
# configured value, and the agent node reaches the model through several
# retry/fallback layers that should not each learn a new parameter.
THINKING_PREFIX_MISMATCH_BEHAVIOR: ContextVar[Optional[str]] = ContextVar(
    "nymeria_thinking_prefix_mismatch_behavior", default=None
)

PREFIX_DROP_REASON = "prefix_binding_mismatch"

_lock = threading.Lock()
# thread_id -> True once a binding 400 was seen: send drop_block from then on.
_drop_block_threads: set[str] = set()
# thread_id -> ids of assistant messages whose thinking must not be replayed
# (their signatures were rejected as invalid).
_strip_ids: dict[str, set[str]] = {}
# thread_id -> recovery notices queued for the next delivered final answer.
_pending_notices: dict[str, list[str]] = {}
# thread_id -> (history anchor, path) of newly dropped blocks accrued since the
# last delivered notice (a set, so a rewind's re-drop of the same blocks is not
# counted twice; the anchor keeps paths from different histories apart).
_pending_drop_paths: dict[str, set[tuple[Optional[str], str]]] = {}
# The thread whose binding retry, in THIS node call, has not yet seen its
# response's report. A ContextVar so a retry that raises cannot leak the flag
# into a later, unrelated response.
_RETRY_AWAITING_REPORT: ContextVar[Optional[str]] = ContextVar(
    "nymeria_thinking_retry_awaiting_report", default=None
)


def mismatch_behavior_for(thread_id: Optional[str]) -> Optional[str]:
    """The ``prefix_mismatch_behavior`` to send for this thread, or None (unset)."""
    if not thread_id:
        return None
    with _lock:
        return "drop_block" if thread_id in _drop_block_threads else None


def _queue_notice(thread_id: str, notice: str) -> None:
    queued = _pending_notices.setdefault(thread_id, [])
    if notice not in queued:
        queued.append(notice)


def record_binding_retry(thread_id: Optional[str]) -> None:
    """Remember that this thread's account rejects stale blocks with a 400.

    No notice is queued here: the ``drop_block`` retry's response reports the
    dropped paths and ``review_response`` announces only new ones (after a
    restart, none). It falls back to the generic text when that response
    reports no prefix drops at all.
    """
    if thread_id:
        with _lock:
            _drop_block_threads.add(thread_id)
        _RETRY_AWAITING_REPORT.set(thread_id)


def forget_binding_retry(thread_id: Optional[str]) -> None:
    """Stop sending ``drop_block`` for this thread (the endpoint rejected it)."""
    if thread_id:
        with _lock:
            _drop_block_threads.discard(thread_id)
        if _RETRY_AWAITING_REPORT.get() == thread_id:
            _RETRY_AWAITING_REPORT.set(None)


def _message_has_thinking(message: Any) -> bool:
    content = getattr(message, "content", None)
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") in ("thinking", "redacted_thinking")
        for block in content
    )


def record_signature_strip(thread_id: Optional[str], messages: Iterable[Any]) -> int:
    """Mark every assistant message that carries thinking as strip-on-replay.

    Returns how many messages were newly marked. Every one, not only those from
    the rejected block onward: the API's ``messages.N`` index counts the
    request after Nymeria's conversion (system extraction, merged turns), so
    it does not map reliably back onto state, and a corrupted signature is
    rare enough that losing the earlier reasoning once is the safe trade.
    Without a thread id the strip cannot be remembered, so the caller's
    rebuild would strip nothing and the retry would repeat the 400: callers
    treat 0 as "cannot recover".
    """
    if not thread_id:
        return 0
    ids = {
        str(getattr(message, "id", "") or "")
        for message in messages
        if getattr(message, "type", "") == "ai" and _message_has_thinking(message)
    }
    ids.discard("")
    with _lock:
        known = _strip_ids.setdefault(thread_id, set())
        new = ids - known
        known.update(new)
        if new:
            _queue_notice(thread_id, _SIGNATURE_STRIP_NOTICE)
    return len(new)


def strip_ids_for(thread_id: Optional[str]) -> frozenset[str]:
    if not thread_id:
        return frozenset()
    with _lock:
        return frozenset(_strip_ids.get(thread_id, ()))


def strip_thinking_blocks(content: Any) -> tuple[Any, int]:
    """Remove thinking/redacted_thinking blocks from one message's content."""
    if not isinstance(content, list):
        return content, 0
    kept = [
        block
        for block in content
        if not (isinstance(block, dict) and block.get("type") in ("thinking", "redacted_thinking"))
    ]
    removed = len(content) - len(kept)
    return (kept if removed else content), removed


# --- input_transformations (captured into response_metadata) ---------------


def input_transformations_of(message: Any) -> Optional[list[dict[str, Any]]]:
    """Read ``input_transformations`` off an Anthropic SDK message object.

    The SDK keeps unknown response fields as model extras, so the attribute may
    exist directly or only in ``model_extra``. Returns plain dicts; an EMPTY
    report comes back as ``[]`` (the API said "nothing dropped", which the
    growth baseline needs to tell apart from no report), None when absent.
    """
    if message is None:
        return None
    raw = getattr(message, "input_transformations", None)
    if raw is None:
        extra = getattr(message, "model_extra", None)
        if isinstance(extra, dict):
            raw = extra.get("input_transformations")
    if isinstance(message, dict) and raw is None:
        raw = message.get("input_transformations")
    if not isinstance(raw, (list, tuple)):
        return None
    out: list[dict[str, Any]] = []
    for item in raw:
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        if isinstance(item, dict):
            out.append(dict(item))
    return out


def _prefix_drop_paths(entries: Any) -> set[str]:
    """Distinct ``path`` values of the prefix-binding drops in one report."""
    if not isinstance(entries, (list, tuple)):
        return set()
    return {
        str(entry.get("path") or f"#{index}")
        for index, entry in enumerate(entries)
        if isinstance(entry, dict)
        and entry.get("type") == "thinking_dropped"
        and entry.get("reason") == PREFIX_DROP_REASON
    }


def _model_of(metadata: dict) -> str:
    return str(metadata.get("model_name") or metadata.get("model") or "")


def _baseline_paths(history: Iterable[Any], model: str) -> Optional[set[str]]:
    """Prefix-drop paths the API reported for the newest assistant message by
    ``model`` in ``history`` (any model when ``model`` is empty).

    Empty for a thread with no assistant message yet; None (unknown) when the
    matched message carries no report, or when assistant messages exist but
    none is by this model.
    """
    saw_assistant = False
    for message in reversed(list(history)):
        # AIMessageChunk too: a merged stream response is normally converted
        # before it is stored, but a chunk is still an assistant message.
        if getattr(message, "type", None) not in ("ai", "AIMessageChunk"):
            continue
        saw_assistant = True
        metadata = getattr(message, "response_metadata", None) or {}
        if model and _model_of(metadata) != model:
            continue
        if "input_transformations" not in metadata:
            return None
        return _prefix_drop_paths(metadata.get("input_transformations"))
    return None if saw_assistant else set()


_BINDING_RETRY_NOTICE = (
    "_Note: some of my earlier reasoning in this conversation could not be "
    "reused because the conversation's setup changed since it was written "
    "(for example a tool or system prompt update). The work continues; only "
    "that private reasoning was lost._"
)
_SIGNATURE_STRIP_NOTICE = (
    "_Note: the model provider rejected my saved reasoning from earlier in "
    "this conversation as damaged, so it was set aside. The work continues; "
    "only that private reasoning was lost._"
)


def _prefix_drop_notice(count: int) -> str:
    blocks = "block" if count == 1 else "blocks"
    return (
        f"_Note: {count} earlier reasoning {blocks} in this conversation could "
        "not be reused because the conversation's setup changed since they were "
        "written (for example a tool or system prompt update). The work "
        "continues; only that private reasoning was lost._"
    )


def review_response(
    response: Any,
    thread_id: Optional[str],
    model: str = "",
    history: Iterable[Any] = (),
) -> int:
    """Log what the API did with replayed thinking; accrue new drops.

    ``history`` is the message list the request replayed (the thread state
    before this response). Returns how many prefix-binding drops are NEW: paths
    in this report that are neither in the baseline report (the newest
    assistant message by the same model, module docstring) nor already pending.
    They accrue toward the thread's next delivered notice. Other transformation
    kinds are logged only: no other reason has been observed, and a model
    switch is not a loss the user caused or can act on.
    """
    metadata = getattr(response, "response_metadata", None) or {}
    entries = metadata.get("input_transformations") or []
    if not isinstance(entries, (list, tuple)):
        entries = []
    current_model = _model_of(metadata) or model
    by_kind: dict[str, int] = {}
    for entry in entries:
        if isinstance(entry, dict):
            key = f"{entry.get('type')}:{entry.get('reason')}"
            by_kind[key] = by_kind.get(key, 0) + 1
    if by_kind:
        logger.info(
            "[LLM THINKING] thread=%s model=%s input_transformations=%s",
            thread_id or "?",
            current_model or "?",
            ", ".join(f"{k} x{v}" for k, v in sorted(by_kind.items())),
        )
    if not thread_id:
        return 0
    history = list(history)
    current = _prefix_drop_paths(entries)
    baseline = _baseline_paths(history, current_model)
    retried = _RETRY_AWAITING_REPORT.get() == thread_id
    if retried:
        _RETRY_AWAITING_REPORT.set(None)
        if baseline is None:
            # The 400 proves these blocks went stale now; a route that reports
            # only under drop_block has no stored report to compare against.
            baseline = set()
    anchor = getattr(history[0], "id", None) if history else None
    with _lock:
        if retried and not current:
            # A binding retry whose response reports nothing: say it anyway.
            _queue_notice(thread_id, _BINDING_RETRY_NOTICE)
        pending = _pending_drop_paths.get(thread_id, set())
        new = (
            set()
            if baseline is None
            else {(anchor, path) for path in current - baseline} - pending
        )
        if new:
            _pending_drop_paths[thread_id] = pending | new
    return len(new)


# Every notice text this module has ever attached, as a pattern. A reworded
# notice ADDS an alternative here: the old wording is still in stored history.
_NOTICE_TEXT = "(?:{})".format(
    "|".join(
        (
            re.escape(_BINDING_RETRY_NOTICE),
            re.escape(_SIGNATURE_STRIP_NOTICE),
            re.escape(_prefix_drop_notice(2)).replace("2", r"\d+").replace("blocks", "blocks?"),
        )
    )
)
# One or more notices at the END of a text. Nothing is required in front of
# the first: stored history holds replies whose answer and notice sit in one
# text block with no separator between them (4 of 31 sampled). The pattern
# starts on the notice's literal text, never on ``\s*``: a leading ``\s*``
# makes the search quadratic in any long whitespace run (23 s on 100k
# newlines, measured), and this runs on every stored reply on every request.
_NOTICE_MARK = "_Note: "
_NOTICE_TAIL = re.compile(rf"{_NOTICE_TEXT}(?:\s*{_NOTICE_TEXT})*\Z")


def _without_trailing_notice(text: str) -> str:
    if _NOTICE_MARK not in text:
        return text
    trimmed = text.rstrip()
    match = _NOTICE_TAIL.search(trimmed)
    return text if match is None else trimmed[: match.start()].rstrip()


def without_notices(content: Any) -> tuple[Any, int]:
    """One assistant message's content without the notices attached to it.

    The notice is written for the person reading the thread. Replayed to the
    model it reads as the assistant talking about its own lost private
    reasoning, and Opus 5.5 refuses the next turn (``stop_details.category``
    ``reasoning_extraction``). Measured 2026-11-24 over eight days of proxy
    logs, Opus 5.5: all 37 refusals had a notice in the replayed history (36 of
    100 turn-opening requests, 1 of 170 mid-turn); none of the 1,346 requests
    without one was refused, 96 of which carried stale thinking blocks.
    Sonnet 5.5 refused none of 226. Live, with the notice kept out of the
    replay and the stale blocks left in: 14 turn openers, none refused.

    Removes a notice from the end of a text (block or string), where
    ``with_notice`` puts it; a notice quoted with text after it is left alone.
    A message that was nothing but the notice (a quiet completion after tool
    work, which stores no text of its own) becomes the empty message that
    completion would have stored: ``[]`` or ``""``, which every provider
    funnel already replays safely (``nodes._turn_did_tool_work``). Returns
    ``(content, texts changed)``; the input is never modified.
    """
    if isinstance(content, str):
        stripped = _without_trailing_notice(content)
        if stripped == content:
            return content, 0
        return (stripped if stripped.strip() else ""), 1
    if not isinstance(content, list):
        return content, 0
    kept: list[Any] = []
    changed = 0
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = str(block.get("text") or "")
            stripped = _without_trailing_notice(text)
            if stripped != text:
                changed += 1
                if stripped.strip():
                    kept.append({**block, "text": stripped})
                continue
        kept.append(block)
    if not changed:
        return content, 0
    says_something = any(
        not (isinstance(block, dict) and block.get("type") == "text")
        or str(block.get("text") or "").strip()
        for block in kept
    )
    return (kept if says_something else []), changed


def take_notice(thread_id: Optional[str]) -> Optional[str]:
    """Pop the thread's pending notice text (for a user turn's final answer).

    A queued binding-retry notice already says stale reasoning was dropped, so
    it absorbs any accrued drop count; otherwise the count gets its own line.
    """
    if not thread_id:
        return None
    with _lock:
        notices = _pending_notices.pop(thread_id, [])
        drops = len(_pending_drop_paths.pop(thread_id, set()))
    parts = list(notices)
    if drops and _BINDING_RETRY_NOTICE not in parts:
        parts.append(_prefix_drop_notice(drops))
    return "\n\n".join(parts) or None


def discard_notice(thread_id: Optional[str]) -> bool:
    """Drop the thread's pending notice (internal turns); True if one existed."""
    if not thread_id:
        return False
    with _lock:
        had_notices = bool(_pending_notices.pop(thread_id, None))
        had_drops = bool(_pending_drop_paths.pop(thread_id, None))
    return had_notices or had_drops


def with_notice(response: Any, notice: str) -> Any:
    """Return a copy of ``response`` carrying ``notice`` as visible text.

    Inserted after any leading thinking blocks and before the first tool_use
    block, so thinking stays first (its signature binds only the history
    BEFORE it) and no text follows a tool call in the same message.
    """
    try:
        content = response.content
        block = {"type": "text", "text": notice}
        if isinstance(content, list):
            insert_at = len(content)
            for index, existing in enumerate(content):
                if isinstance(existing, dict) and existing.get("type") == "tool_use":
                    insert_at = index
                    break
            new_content: Any = [*content[:insert_at], block, *content[insert_at:]]
        elif isinstance(content, str):
            new_content = f"{content}\n\n{notice}" if content else notice
        else:
            return response
        return response.model_copy(update={"content": new_content})
    except Exception as exc:  # noqa: BLE001
        logger.debug("[LLM THINKING] could not attach notice: %s", exc)
        return response


def _reset_for_tests() -> None:
    with _lock:
        _drop_block_threads.clear()
        _strip_ids.clear()
        _pending_notices.clear()
        _pending_drop_paths.clear()
    _RETRY_AWAITING_REPORT.set(None)
