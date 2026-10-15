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
  by the Anthropic model wrapper in ``providers.py``) and accrues the number
  of prefix-binding drops that are NEW for the thread (a stale block is
  re-dropped on every later round until compaction removes it, so only
  growth is news).

Notices accrue per thread and are delivered once, on the final answer of a
user turn (``take_notice``), so sync callers that read only the final message
see them too; the streaming driver re-emits the attached text as a trailing
chunk. Internal turns never carry one: dream turns discard theirs, and
compaction's summary calls leave them pending for the next user turn.

Process-local memory is deliberate: after a restart a thread pays at most one
extra failed request before re-learning, and nothing here is persisted state.
"""

from __future__ import annotations

import logging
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
# thread_id -> prefix-binding drop count on the last response (growth check).
# Only non-zero counts are stored.
_last_prefix_drops: dict[str, int] = {}
# thread_id -> recovery notices queued for the next delivered final answer.
_pending_notices: dict[str, list[str]] = {}
# thread_id -> newly dropped blocks accrued since the last delivered notice.
_pending_drops: dict[str, int] = {}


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
    """Remember that this thread's account rejects stale blocks with a 400."""
    if thread_id:
        with _lock:
            _drop_block_threads.add(thread_id)
            _queue_notice(thread_id, _BINDING_RETRY_NOTICE)


def forget_binding_retry(thread_id: Optional[str]) -> None:
    """Stop sending ``drop_block`` for this thread (the endpoint rejected it)."""
    if thread_id:
        with _lock:
            _drop_block_threads.discard(thread_id)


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
    exist directly or only in ``model_extra``. Returns plain dicts, or None
    when absent or empty.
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
    if not raw or not isinstance(raw, (list, tuple)):
        return None
    out: list[dict[str, Any]] = []
    for item in raw:
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        if isinstance(item, dict):
            out.append(dict(item))
    return out or None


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


def review_response(response: Any, thread_id: Optional[str], model: str = "") -> int:
    """Log what the API did with replayed thinking; accrue new drops.

    Returns how many prefix-binding drops are NEW for this thread (the count
    grew since its last response). The growth accrues toward the thread's
    next delivered notice. Other transformation kinds are logged only: no
    other reason has been observed, and a model switch is not a loss the
    user caused or can act on.
    """
    metadata = getattr(response, "response_metadata", None) or {}
    entries = metadata.get("input_transformations") or []
    if not isinstance(entries, list):
        entries = []
    prefix_drops = 0
    by_kind: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = f"{entry.get('type')}:{entry.get('reason')}"
        by_kind[key] = by_kind.get(key, 0) + 1
        if entry.get("type") == "thinking_dropped" and entry.get("reason") == PREFIX_DROP_REASON:
            prefix_drops += 1
    if by_kind:
        logger.info(
            "[LLM THINKING] thread=%s model=%s input_transformations=%s",
            thread_id or "?",
            model or "?",
            ", ".join(f"{k} x{v}" for k, v in sorted(by_kind.items())),
        )
    if not thread_id:
        return 0
    with _lock:
        previous = _last_prefix_drops.get(thread_id, 0)
        if prefix_drops:
            _last_prefix_drops[thread_id] = prefix_drops
        else:
            _last_prefix_drops.pop(thread_id, None)
        grown = max(prefix_drops - previous, 0)
        if grown:
            _pending_drops[thread_id] = _pending_drops.get(thread_id, 0) + grown
    return grown


def take_notice(thread_id: Optional[str]) -> Optional[str]:
    """Pop the thread's pending notice text (for a user turn's final answer).

    A queued binding-retry notice already says stale reasoning was dropped, so
    it absorbs any accrued drop count; otherwise the count gets its own line.
    """
    if not thread_id:
        return None
    with _lock:
        notices = _pending_notices.pop(thread_id, [])
        drops = _pending_drops.pop(thread_id, 0)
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
        had_drops = bool(_pending_drops.pop(thread_id, 0))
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
        _last_prefix_drops.clear()
        _pending_notices.clear()
        _pending_drops.clear()
