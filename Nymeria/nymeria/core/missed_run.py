"""Missed-run records: what a failed scheduled run leaves in thread history.

An autonomous turn that fails before the model produces anything (a lapsed
provider login, an outage) used to leave its whole prompt in the checkpoint,
once per attempt. The ticker makes three attempts per occurrence, so a
multi-day outage handed the recovering agent dozens of full, duplicated
prompts with no hint of why they went unanswered (2026-11-10 incident: 27
dead prompts, three per missed occurrence).

This module replaces such a prompt, in place, with ONE compact record per
missed occurrence: what was due, when, how many attempts failed, and the
error. Later attempts at the same occurrence update that record instead of
adding a message. The agent keeps the what/when/why and can look the TODO up
by id for the full text.

Scope, deliberately narrow:

- Only turns whose caller passed ``source_occurrence``: the ticker for a
  scheduled TODO occurrence, ``TriggerManager`` for a fire whose events it
  parks for retry. The key is the caller's assertion that the prompt's
  content is recoverable elsewhere. A webhook or REST trigger fire does not
  park its event, so its prompt is the only copy and stays untouched.
- Only when the checkpoint tail is still this turn's own input message. Any
  model text or tool call after it means real work happened, and that
  history is left exactly as it is.
- Never a prompt that carries attachments or image blocks. A trigger's
  parked event keeps attachment NAMES only, so the prompt is the one place
  that still points at the files already written to the thread's sandbox.
- Folding is consecutive: a later attempt updates the record only while
  nothing but other records sits between them. An exchange in between (the
  user chatted mid-outage) starts a fresh record, so history a model has
  already answered is never rewritten behind it.

The record is written by the API's turn-failure path
(``NymeriaAgent.astream``) while the turn still holds the thread lock, which
both runtime shapes share. It stays an ``autonomous_wakeup`` internal message
(same id as the prompt it replaces), so every history reader treats it like
the wake-up it stands in for. ``additional_kwargs["missed_run"]`` carries the
structured facts; the text is always re-rendered from that stamp.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

from langchain_core.messages import HumanMessage, RemoveMessage

from .agent_history import CONTEXT_PREFIX_PATTERN
from .time_utils import format_user_time_compact, utc_now

logger = logging.getLogger(__name__)

#: ``additional_kwargs`` key of the structured stamp on a record.
MISSED_RUN_KEY = "missed_run"

#: Leading marker of every record body. ``agent_history`` keys its
#: autonomous-source badge off the ticker form (``_AUTONOMOUS_SOURCE_MARKERS``).
MISSED_RUN_MARKER = "[Missed run]"

#: Sources that may leave a record (the two with a recoverable prompt).
RECORDED_SOURCES = frozenset({"ticker", "trigger"})

ERROR_MAX_CHARS = 300
LABEL_MAX_CHARS = 80
OCCURRENCE_MAX_CHARS = 64

#: System notes (a fallback switch, a lapsed tool TTL) that rode on a later
#: failed attempt when the record already carries one of that kind. Bounded:
#: a worker restart resets the ticker's attempt budget, so attempts at one
#: occurrence are not strictly capped at three.
EXTRA_NOTES_MAX = 3

_ERROR_PREFIX = "An error occurred: "


def missed_run_stamp(message: Any) -> Optional[dict[str, Any]]:
    """The record stamp on ``message``, or ``None`` when it is not a record."""
    if not isinstance(message, HumanMessage):
        return None
    stamp = (message.additional_kwargs or {}).get(MISSED_RUN_KEY)
    return stamp if isinstance(stamp, dict) else None


def records_missed_runs(
    source: Optional[str], source_id: Optional[str], source_occurrence: Optional[str]
) -> bool:
    """Whether a failed turn with this origin may be compacted to a record."""
    return bool(source in RECORDED_SOURCES and source_id and source_occurrence)


def _one_line(value: Any, max_chars: int) -> str:
    """Flatten free text to one printable line, clipped with an ellipsis.

    The label and the error both come from outside the harness (a TODO's
    task text, a provider's error body). One line with no control characters
    means neither can open a line that reads as harness metadata.
    """
    text = " ".join(str(value or "").split())
    text = "".join(ch for ch in text if ch.isprintable())
    if len(text) > max_chars:
        return text[: max(0, max_chars - 3)].rstrip() + "..."
    return text


def _error_fields(source: str, error_chunk: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The ``error`` / ``code`` / ``http_status`` stamp fields for a failure.

    A TODO record carries the error TEXT: its prompt is the owner's own task,
    and the same text already reaches the agent through the TODO's
    ``last_failure``. A trigger record carries the error's class and HTTP
    status only. A trigger prompt is built from external content (an email,
    a webhook body) and a provider can echo part of a rejected request, so
    the text could plant outside words in a harness-authored message; the
    trigger retry prompt withholds it for the same reason (#265,
    ``trigger_manager._retry_note``).
    """
    chunk = error_chunk or {}
    details = chunk.get("details")
    status = details.get("http_status") if isinstance(details, dict) else None
    content = str(chunk.get("content") or "")
    if content.startswith(_ERROR_PREFIX):
        content = content[len(_ERROR_PREFIX):]
    return {
        "error": "" if source == "trigger" else _one_line(content, ERROR_MAX_CHARS),
        "code": _one_line(chunk.get("code"), 64),
        "http_status": status if isinstance(status, int) else None,
    }


def _attempts(stamp: dict[str, Any]) -> int:
    try:
        return max(1, int(stamp.get("attempts") or 1))
    except (TypeError, ValueError):
        return 1


def render_missed_run(stamp: dict[str, Any]) -> str:
    """The model-facing record body for ``stamp`` (one paragraph)."""
    source_id = str(stamp.get("source_id") or "")
    label = str(stamp.get("label") or "")
    name = f' ("{label}")' if label else ""
    occurrence = format_user_time_compact(stamp.get("occurrence"))
    last = format_user_time_compact(stamp.get("last_attempt_at"))
    # "Returned a response", not "produced anything": the stream-recovery
    # loop can show a viewer partial tokens that are then rolled back. What
    # the record asserts is what the checkpoint proves: no reply was saved
    # and no tool ran (a tool runs only after its call is checkpointed).
    if stamp.get("source") == "trigger":
        failure = str(stamp.get("code") or "") or "unknown"
        if isinstance(stamp.get("http_status"), int):
            failure += f" (HTTP {stamp['http_status']})"
        # "Parked for redelivery", never "will be redelivered": the fire path
        # parks AFTER this record is written, and a paused, deleted or
        # over-full trigger does not redeliver. trigger_info is the truth.
        return (
            f"{MISSED_RUN_MARKER} Trigger {source_id}{name} fired at {occurrence}, "
            "but the turn failed before the model returned a response. "
            f"Error class: {failure}. No tool ran and nothing was saved. The "
            "events this fire carried are parked on the trigger for redelivery "
            "on a later fire; trigger_info shows what is parked and the last error."
        )

    # Quoted and labelled as reported text: it is a provider's words inside a
    # harness-authored message, and must read as data.
    error = str(stamp.get("error") or "").replace('"', "'")
    reported = f'Error as reported: "{error}".' if error else "No error text was reported."

    attempts = _attempts(stamp)
    if attempts == 1:
        how = f"the attempt at {last} failed before the model returned a response"
    else:
        how = (
            f"{attempts} attempts failed before the model returned a response, "
            f"the last at {last}"
        )
    return (
        f"{MISSED_RUN_MARKER} Scheduled TODO {source_id}{name} due {occurrence} "
        f"did not run: {how}. {reported} No tool ran and nothing was saved for "
        "this run. Look the TODO up by id for its full text."
    )


def _carried_parts(message: HumanMessage) -> tuple[str, str, Optional[dict[str, Any]]]:
    """``(metadata header, tool-expiry notice, fallback-note stamp)`` on a
    prompt or record: the harness context that must survive the rewrite.

    The fallback note and the expiry notice are each delivered to the model
    exactly once (their latches are consumed when the turn's input is built),
    so dropping them with a dead prompt would lose them for good.
    """
    kwargs = message.additional_kwargs or {}
    # Always string content here: a block-list (image) prompt is never
    # compacted, and a record is built as text.
    text = message.content if isinstance(message.content, str) else ""
    match = CONTEXT_PREFIX_PATTERN.match(text)
    header = match.group(0) if match else ""
    expiry = str(kwargs.get("tool_expiry_notice") or "")
    fallback = kwargs.get("fallback_note")
    if not (isinstance(fallback, dict) and fallback.get("text")):
        fallback = None
    return header, expiry, fallback


def _build_record(
    message_id: str,
    stamp: dict[str, Any],
    header: str,
    expiry: str,
    fallback: Optional[dict[str, Any]],
) -> HumanMessage:
    """Assemble a record message in the shapes history readers strip by:
    metadata header first, the expiry notice directly under it, the fallback
    note as an exact suffix (``append_fallback_note`` owns that shape)."""
    extras = [str(note) for note in (stamp.get("extra_notes") or []) if note]
    body = "\n\n".join([render_missed_run(stamp), *extras])
    kwargs: dict[str, Any] = {
        "internal": True,
        "internal_type": "autonomous_wakeup",
        MISSED_RUN_KEY: stamp,
    }
    if expiry:
        kwargs["tool_expiry_notice"] = expiry
    record = HumanMessage(
        content=f"{header}{expiry}\n\n{body}" if expiry else f"{header}{body}",
        id=message_id,
        additional_kwargs=kwargs,
    )
    if fallback:
        from ..vendor.react_agent.nodes import append_fallback_note

        record = append_fallback_note(record, fallback)
    return record


def _earlier_record(
    messages: list, *, source: str, source_id: str, occurrence: str
) -> Optional[HumanMessage]:
    """The record for this same occurrence in the run of records directly
    before the dead prompt, if any.

    The whole contiguous run is searched, not only the neighbour: two TODOs
    due together on one thread fail in interleaved attempts (X, Y, X, Y),
    and each must still fold into its own record.
    """
    for candidate in reversed(messages):
        stamp = missed_run_stamp(candidate)
        if stamp is None:
            return None
        if (
            candidate.id
            and stamp.get("source") == source
            and stamp.get("source_id") == source_id
            and stamp.get("occurrence") == occurrence
        ):
            return candidate
    return None


async def arecord_missed_run(
    graph: Any,
    config: dict[str, Any],
    *,
    thread_id: str,
    turn_message_id: Optional[str],
    source: Optional[str],
    source_id: Optional[str],
    source_label: Optional[str] = None,
    source_occurrence: Optional[str] = None,
    error_chunk: Optional[dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """Compact a failed turn's dead prompt into its missed-run record.

    Call from the turn-failure path while the turn still holds the thread
    lock. Returns the written stamp, or ``None`` when nothing was changed
    (not an eligible turn, the turn produced output, or the rewrite itself
    failed). Never raises: the turn's own error is what the caller reports,
    and a fault here leaves the original prompt in place.
    """
    try:
        occurrence = _one_line(source_occurrence, OCCURRENCE_MAX_CHARS)
        if not turn_message_id or not records_missed_runs(source, source_id, occurrence):
            return None
        source = str(source)
        source_id = str(source_id)

        state = await graph.aget_state(config)
        messages = list((getattr(state, "values", None) or {}).get("messages") or [])
        if not messages:
            return None
        dead = messages[-1]
        if not isinstance(dead, HumanMessage) or dead.id != turn_message_id:
            # Something follows this turn's input (model text, tool calls),
            # or the input never reached the checkpoint: nothing to compact.
            return None
        if missed_run_stamp(dead) is not None:
            return None
        if isinstance(dead.content, list) or (dead.additional_kwargs or {}).get(
            "attachments"
        ):
            # The prompt is the only thing in the thread still pointing at
            # these files (a parked trigger event keeps their names only),
            # so it stays whole.
            return None

        stamped_at = (now or utc_now()).isoformat()
        header, expiry, fallback = _carried_parts(dead)
        earlier = _earlier_record(
            messages[:-1], source=source, source_id=source_id, occurrence=occurrence
        )

        if earlier is None:
            stamp: dict[str, Any] = {
                "source": source,
                "source_id": source_id,
                "label": _one_line(source_label, LABEL_MAX_CHARS).replace('"', "'"),
                "occurrence": occurrence,
                "attempts": 1,
                "first_attempt_at": stamped_at,
                "last_attempt_at": stamped_at,
                **_error_fields(source, error_chunk),
            }
            updates: list[Any] = [
                _build_record(turn_message_id, stamp, header, expiry, fallback)
            ]
        else:
            previous = missed_run_stamp(earlier) or {}
            kept_header, kept_expiry, kept_fallback = _carried_parts(earlier)
            extras = [str(note) for note in (previous.get("extra_notes") or []) if note]
            # A note kind the record already carries keeps its stamp (the
            # strip contracts are per message); the newer one of that kind
            # rides as plain text so the model still reads it.
            # A note the record already shows word for word is not repeated.
            carried = {kept_expiry, str((kept_fallback or {}).get("text") or ""), *extras}
            if expiry and kept_expiry and expiry not in carried:
                extras.append(expiry)
            if fallback and kept_fallback and str(fallback["text"]) not in carried:
                extras.append(str(fallback["text"]))
            stamp = {
                **previous,
                "attempts": _attempts(previous) + 1,
                "last_attempt_at": stamped_at,
                **_error_fields(source, error_chunk),
            }
            if extras:
                stamp["extra_notes"] = extras[-EXTRA_NOTES_MAX:]
            updates = [
                _build_record(
                    str(earlier.id),
                    stamp,
                    kept_header,
                    kept_expiry or expiry,
                    kept_fallback or fallback,
                ),
                RemoveMessage(id=turn_message_id),
            ]

        await graph.aupdate_state(config, {"messages": updates})
        logger.info(
            "Thread %s: recorded missed run for %s %s (occurrence %s, attempt %d)",
            thread_id,
            source,
            source_id,
            occurrence,
            stamp["attempts"],
        )
        return stamp
    except Exception:  # noqa: BLE001 - best effort, never masks the turn's own error
        logger.warning(
            "Thread %s: could not record the missed run; the failed prompt stays in history",
            thread_id,
            exc_info=True,
        )
        return None
