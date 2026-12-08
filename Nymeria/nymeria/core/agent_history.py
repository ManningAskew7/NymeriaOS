"""Conversation history projection helpers for NymeriaAgent."""

from __future__ import annotations

import ast
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from .agent_text_extract import (  # noqa: F401  (re-export surface; several also used internally below)
    THINK_CLOSE,
    THINK_OPEN,
    InlineThinkingTextStripper,
    _walk_reasoning_value,
    extract_content_parts,
    extract_mime_from_data_url,
    extract_reasoning_parts,
    extract_reasoning_text_from_block,
    extract_reasoning_text_from_details,
    strip_inline_thinking_text,
    trailing_marker_prefix_length,
)
from .checkpoint_history import iter_thread_states, message_first_seen_timestamps

logger = logging.getLogger(__name__)


def _normalize_legacy_compaction_summary(summary: Any) -> str:
    """Render summaries that were stored as Python repr of content-block lists.

    Pre-fix compactions stored `str(content)` where `content` was a list of
    Anthropic content blocks like `[{'type': 'text', 'text': '...'}]`. Parse
    those back into the joined text so historical compaction notices render
    as markdown instead of raw repr.
    """
    if not isinstance(summary, str):
        return str(summary) if summary is not None else ""
    stripped = summary.lstrip()
    if not (stripped.startswith("[{") and stripped.rstrip().endswith("}]")):
        return summary
    try:
        parsed = ast.literal_eval(stripped)
    except (ValueError, SyntaxError):
        return summary
    if not isinstance(parsed, list):
        return summary
    parts: List[str] = []
    for block in parsed:
        if isinstance(block, dict):
            block_type = block.get("type")
            if block_type in (None, "text", "output_text"):
                text = block.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
        elif isinstance(block, str) and block:
            parts.append(block)
    return "\n".join(parts) if parts else summary


# Regex to strip injected time context from user messages in history.
# Matches: [Current Time: ...]\n[Trigger: ...]\n\n  OR  [Time: ...]\n[Trigger: ...]\n\n
CONTEXT_PREFIX_PATTERN = re.compile(
    r"^\[(?:Current )?Time:[^\]]+\]\n\[Trigger:[^\]]+\]\n\n",
    re.MULTILINE,
)


# Harness notice inserted directly under the metadata block (a lapsed tool
# TTL, agent_streaming_input._apply_tool_expiry_notice). Bracket-free inside
# by construction (agent_tools.render_tool_expiry_notice), so the frame is
# exact. Persists in the checkpoint like the block above; stripped from the
# same readers.
SYSTEM_NOTICE_PATTERN = re.compile(r"^\[System: [^\]]*\]\n\n")  # string start only


# Regex to extract the timestamp string from the time context prefix.
TIMESTAMP_EXTRACT_PATTERN = re.compile(
    r"^\[(?:Current )?Time:\s*(.+?)\s*\((\S+)\)\s*\]",
    re.MULTILINE,
)


# Sentinel wrapping hook-injected PROMPT_SUBMIT context on the message tail.
# Injected context persists in the checkpoint (like the time prefix) but is
# stripped from display/RAG so it does not pollute history views or the index.
HOOK_CONTEXT_OPEN = "<hook_context>"
HOOK_CONTEXT_CLOSE = "</hook_context>"
HOOK_CONTEXT_PATTERN = re.compile(
    r"\n*<hook_context>\n.*?\n</hook_context>",
    re.DOTALL,
)


def wrap_hook_context(text: str) -> str:
    """Wrap hook-injected turn context in the strippable sentinel."""
    return f"{HOOK_CONTEXT_OPEN}\n{text}\n{HOOK_CONTEXT_CLOSE}"


def strip_prompt_context(content: str) -> str:
    """Strip injected time/trigger metadata and hook context from a user message.

    Both persist in the checkpoint (so they reach the model in-turn) but are
    turn-local noise in history views and the RAG index, so display and pre-trim
    flush strip them here.
    """
    content = CONTEXT_PREFIX_PATTERN.sub("", content)
    content = SYSTEM_NOTICE_PATTERN.sub("", content)
    content = HOOK_CONTEXT_PATTERN.sub("", content)
    return content


def strip_fallback_note(msg: Any, content: str) -> str:
    """Strip a model-facing fallback note suffix from a message's text.

    The note (a model switch explained in-conversation;
    ``nodes.fallback_note_stamp``) persists in the checkpoint so the model
    keeps seeing it, but it is harness context, not the author's words. Every
    human-or-index-facing reader of a note-carrying message scrubs it here:
    history bubbles, composer restores, and the pre-trim RAG flush. The strip
    is exact-suffix (the stamp records the appended text byte for byte)."""
    note = (getattr(msg, "additional_kwargs", None) or {}).get("fallback_note")
    text = str(note.get("text") or "") if isinstance(note, dict) else ""
    if text and content:
        return content.removesuffix(text).rstrip()
    return content


#: Hard cap on how many checkpoints the FALLBACK chain walk in
#: ``build_message_timestamp_map`` decodes (one at a time, through
#: ``checkpoint_history.iter_thread_states``; never ``get_state_history``,
#: which materializes the whole window in RAM first). It bounds a count,
#: not bytes: each checkpoint is a full copy of the conversation. The
#: primary path (``checkpoint_history.message_first_seen_timestamps``) does
#: not walk the chain at all; this cap only matters for stores it cannot read.
TIMESTAMP_SCAN_LIMIT = 200


ToolResultCleaner = Callable[[str], str]
WorkspaceArtifactExtractor = Callable[[str], List[Dict[str, Any]]]


def extract_timestamp(text: str) -> Optional[str]:
    """Extract ISO timestamp from the injected time-context prefix."""
    from zoneinfo import ZoneInfo

    m = TIMESTAMP_EXTRACT_PATTERN.search(text)
    if not m:
        return None
    try:
        date_str = m.group(1).strip()
        tz_name = m.group(2).strip()
        date_str = date_str.replace(" at ", " ")
        dt = datetime.strptime(date_str, "%A, %B %d, %Y %I:%M %p")
        dt = dt.replace(tzinfo=ZoneInfo(tz_name))
        return dt.isoformat()
    except (ValueError, KeyError):
        return None


def build_message_timestamp_map(
    graph: Any,
    thread_id: str,
    target_ids: Optional[set] = None,
) -> Dict[str, str]:
    """Build a message_id -> ISO timestamp map for a thread's messages.

    Primary source: the per-step writes rows plus the uuid6 time embedded in
    each checkpoint id (``checkpoint_history.message_first_seen_timestamps``),
    which reads no checkpoint blob unless a write lost its message id, and
    costs O(messages added), not O(checkpoints x conversation size). Any
    non-empty answer is final.

    Fallback, for stores that path cannot read (no listable checkpointer,
    in-memory savers, test fakes) and for threads it finds nothing for: walk
    the checkpoint history through ``checkpoint_history.iter_thread_states``
    (one checkpoint in memory at a time). Each checkpoint records a
    ``created_at`` timestamp; messages are append-only within a compaction
    window, so a message's earliest appearance in the newest-first stream
    gives its creation time. The walk stops once every target id has aged
    out of older checkpoints and is capped at ``TIMESTAMP_SCAN_LIMIT``
    checkpoints (a count: on an image-heavy chain every decoded checkpoint
    is tens of MB of CPU work, which is why the primary path exists).

    A store that errors on the primary path gets NO timestamps for this
    call (the client renders a missing time as "now") rather than the walk:
    on the kind of thread that errors, the walk is the expensive part.
    """
    checkpointer = getattr(graph, "checkpointer", None)
    if checkpointer is not None:
        try:
            from_writes = message_first_seen_timestamps(checkpointer, thread_id, target_ids)
        except Exception as e:  # noqa: BLE001 - a broken store must not break /history
            logger.warning(
                "[Timestamps] Writes lookup failed for thread %s, no timestamps this call: %s",
                thread_id,
                e,
            )
            return {}
        if from_writes:
            return from_writes

    timestamp_map: Dict[str, str] = {}
    state_iter = iter_thread_states(graph, thread_id, limit=TIMESTAMP_SCAN_LIMIT)

    if not target_ids:
        try:
            for i, state in enumerate(state_iter):
                if i >= TIMESTAMP_SCAN_LIMIT:
                    break
                ts = getattr(state, "created_at", None)
                if not ts:
                    continue
                try:
                    msgs = state.values.get("messages", [])
                except Exception:
                    logger.debug("[Timestamps] Skipped a state with no readable messages", exc_info=True)
                    continue
                for msg in msgs:
                    try:
                        mid = getattr(msg, "id", None)
                        if mid:
                            timestamp_map[mid] = ts
                    except Exception:
                        logger.debug("[Timestamps] Skipped a message with no readable id", exc_info=True)
                        continue
        except Exception as e:
            logger.warning("[Timestamps] Failed to build checkpoint map for thread %s: %s", thread_id, e)
        return timestamp_map

    still_active: set = set(target_ids)
    try:
        for i, state in enumerate(state_iter):
            if not still_active or i >= TIMESTAMP_SCAN_LIMIT:
                break
            ts = getattr(state, "created_at", None)
            if not ts:
                continue
            try:
                msg_ids_here = {
                    getattr(msg, "id", None)
                    for msg in state.values.get("messages", [])
                }
                msg_ids_here.discard(None)
            except Exception:
                logger.debug("[Timestamps] Skipped a state with unreadable message ids", exc_info=True)
                continue

            for mid in still_active & msg_ids_here:
                timestamp_map[mid] = ts

            aged_out = still_active - msg_ids_here
            if aged_out:
                still_active -= aged_out
    except Exception as e:
        logger.warning("[Timestamps] Failed to build checkpoint map for thread %s: %s", thread_id, e)

    return timestamp_map


# Wake-up bodies the history badge recognizes, matched at the start of the
# message proper (ticker.py builds "Work on TODO <id>: ...", the watchdog
# sweep its "[WATCHDOG ALERT] ..." nudge). Anything else is "trigger".
_AUTONOMOUS_SOURCE_MARKERS = (
    ("Work on TODO ", "scheduler"),
    ("[WATCHDOG ALERT]", "watchdog"),
    # A failed scheduled run compacted to its record (core/missed_run.py,
    # which owns the wording; a test pins the two together). Trigger records
    # need no row: "trigger" is the default badge.
    ("[Missed run] Scheduled TODO ", "scheduler"),
)
_AUTONOMOUS_RULES_HEADING = "## Autonomous Run Rules"


def _autonomous_message_body(text: str) -> str:
    """``text`` without the autonomous run-rules block that leads it.

    Every autonomous wake-up persists as metadata, then the run rules, then
    the message (``agent_turn_metadata._assemble``). Each stored message
    keeps the rules wording it was sent with, and every wording that ever
    shipped (2026-05-29, 2026-08-26, 2026-10-01) is exactly three
    blank-line-delimited blocks: the heading, one prose paragraph, one bullet
    list. So the message is everything after the third block, whatever the
    wording: a marker quoted later in a trigger's body is never its start,
    and a body that itself opens with a bullet list is not taken for rules.
    A rules block of any other shape is unknown, so "" (badged "trigger").
    Trap for a future rules edit: keep the three-block shape, or teach this
    function the new one; stored history never changes.
    """
    if not text.startswith(_AUTONOMOUS_RULES_HEADING):
        return text
    blocks = text.split("\n\n", 3)
    if len(blocks) == 4 and blocks[2].startswith("- "):
        return blocks[3]
    return ""


def classify_autonomous_source(text: str) -> str:
    """Classify the source of an autonomous wake-up from its stored prompt.

    Accepts the raw stored content or an already stripped one: the
    ``[Time:]/[Trigger:]`` block and the run rules both lead the message, so
    both come off before the marker check (before 2026-10-01 only the
    metadata did, and every scheduled or watchdog wake-up read "trigger").
    """
    body = _autonomous_message_body(strip_prompt_context(text))
    for marker, source in _AUTONOMOUS_SOURCE_MARKERS:
        if body.startswith(marker):
            return source
    return "trigger"


def message_thinking_is_update(message: Any) -> bool:
    """True when a stored model message was requested under
    ``thinking.display: "updates"``: its thinking blocks that carry text are
    notes the model wrote for the user, not reasoning. Reads the stamp the
    provider left on the message (``providers._stamp_thinking_display``), the
    same one the live stream reads, so a reload shows what the stream showed.
    """
    metadata = getattr(message, "response_metadata", None)
    return isinstance(metadata, dict) and metadata.get("thinking_display") == "updates"


def _reasoning_text(steps: List[Dict[str, Any]]) -> Optional[str]:
    """The legacy ``intermediate_content`` field: a turn's REASONING, joined.
    A progress update is a note for the user, shown as text, so it stays out
    (the clients leave it out of their reasoning text the same way)."""
    return "\n".join(
        s["content"]
        for s in steps
        if s["type"] == "thinking" and not s.get("update")
    ) or None


def thinking_steps(
    thinking_blocks: List[str], *, update: bool = False
) -> List[Dict[str, Any]]:
    """Format thinking strings as frontend MessageStep entries.

    ``update`` marks them as progress updates (see
    :func:`message_thinking_is_update`); unmarked steps are unchanged.
    """
    steps: List[Dict[str, Any]] = []
    for thinking_text in thinking_blocks:
        if not thinking_text:
            continue
        step: Dict[str, Any] = {"type": "thinking", "content": thinking_text}
        if update:
            step["update"] = True
        steps.append(step)
    return steps


def _default_clean_tool_result(value: str) -> str:
    return value if isinstance(value, str) else str(value)


def _default_extract_workspace_artifacts(_value: str) -> List[Dict[str, Any]]:
    return []


@dataclass
class _HistoryFormatContext:
    thread_id: str
    timestamp_map: Dict[str, str]
    show_autonomous_prompts: bool
    show_prompt_metadata: bool
    tool_results: Dict[str, Any]
    clean_tool_result: ToolResultCleaner
    extract_workspace_artifacts: WorkspaceArtifactExtractor
    # When True, autonomous wakeups the show_autonomous_prompts filter would
    # drop are emitted as invisible stub entries (hidden: true, message_id
    # only) so live-attach viewers can anchor-trim precisely (backlog #90).
    include_hidden_anchors: bool = False
    tool_timings: Dict[str, Any] = field(default_factory=dict)
    history: List[Dict[str, Any]] = field(default_factory=list)
    msg_counter: int = 0
    current_turn: Optional[Dict[str, Any]] = None
    pending_reload_info: Optional[Dict[str, Any]] = None

    def next_entry_id(self) -> str:
        self.msg_counter += 1
        return f"{self.thread_id}-{self.msg_counter}"

    def flush_current_turn(self, *, populate_legacy_fields: bool = False) -> None:
        if not self.current_turn:
            return
        if populate_legacy_fields:
            _populate_legacy_turn_fields(self.current_turn)
        self.history.append(self.current_turn)
        self.current_turn = None


def format_conversation_history(
    messages: List[Any],
    *,
    thread_id: str,
    timestamp_map: Optional[Dict[str, str]] = None,
    include_internal: bool = False,
    show_autonomous_prompts: bool = False,
    show_prompt_metadata: bool = False,
    include_hidden_anchors: bool = False,
    clean_tool_result: Optional[ToolResultCleaner] = None,
    extract_workspace_artifacts: Optional[WorkspaceArtifactExtractor] = None,
) -> List[Dict[str, Any]]:
    """Format LangChain checkpoint messages for frontend display."""
    timestamp_map = timestamp_map or {}
    clean_tool_result = clean_tool_result or _default_clean_tool_result
    extract_workspace_artifacts = extract_workspace_artifacts or _default_extract_workspace_artifacts

    # Hidden-anchor stubs only make sense when the internal filter runs;
    # include_internal renders wakeups in full already.
    include_hidden_anchors = include_hidden_anchors and not include_internal

    if not include_internal:
        messages = _filter_internal_messages(
            messages,
            show_autonomous_prompts=show_autonomous_prompts,
            include_hidden_anchors=include_hidden_anchors,
        )

    tool_results: Dict[str, Any] = {}
    tool_timings: Dict[str, Any] = {}
    for msg in messages:
        if isinstance(msg, ToolMessage):
            tool_results[msg.tool_call_id] = msg.content
            timing = (msg.additional_kwargs or {}).get("tool_timing")
            if isinstance(timing, dict):
                tool_timings[msg.tool_call_id] = timing

    ctx = _HistoryFormatContext(
        thread_id=thread_id,
        timestamp_map=timestamp_map,
        show_autonomous_prompts=show_autonomous_prompts,
        show_prompt_metadata=show_prompt_metadata,
        tool_results=tool_results,
        clean_tool_result=clean_tool_result,
        extract_workspace_artifacts=extract_workspace_artifacts,
        include_hidden_anchors=include_hidden_anchors,
        tool_timings=tool_timings,
    )

    for msg in messages:
        if isinstance(msg, ToolMessage):
            continue

        handler = _get_history_message_handler(msg)
        if handler is not None:
            handler(ctx, msg)

    ctx.flush_current_turn(populate_legacy_fields=True)

    return ctx.history


MessageHistoryHandler = Callable[[_HistoryFormatContext, Any], None]


def _get_history_message_handler(msg: Any) -> Optional[MessageHistoryHandler]:
    for message_type, handler in _HISTORY_MESSAGE_HANDLERS.items():
        if isinstance(msg, message_type):
            return handler
    return None


def _handle_human_history_message(
    ctx: _HistoryFormatContext,
    msg: HumanMessage,
) -> None:
    queued = msg.additional_kwargs.get("queued_batch")
    if isinstance(queued, dict) and queued.get("id"):
        ctx.flush_current_turn()
        item = {**queued, "model_content": msg.content}
        if msg.id:
            item["message_id"] = msg.id
        previous = ctx.history[-1] if ctx.history else None
        if (previous and previous.get("kind") == "queued_batch"
                and previous["queued_batch"]["id"] == queued["id"]):
            entry = previous
            entry["queued_batch"]["inputs"].append(item)
        else:
            entry = {
                "id": ctx.next_entry_id(), "role": "system", "kind": "queued_batch",
                "queued_batch": {"id": queued["id"], "total": queued.get("total", 1), "inputs": [item]},
            }
            timestamp = ctx.timestamp_map.get(msg.id) if msg.id else None
            if timestamp:
                entry["timestamp"] = timestamp
            ctx.history.append(entry)
        inputs = entry["queued_batch"]["inputs"]
        title = "Batched inputs" if entry["queued_batch"]["total"] > 1 else "Queued input"
        entry["content"] = title + "\n\n" + "\n\n".join(str(i["model_content"]) for i in inputs)
        return

    if msg.additional_kwargs.get("internal_type") in ("compaction_marker", "memory_seed_marker"):
        ctx.flush_current_turn()

        marker_kwargs = msg.additional_kwargs or {}
        timestamp_iso = (
            marker_kwargs.get("timestamp")
            or (ctx.timestamp_map.get(msg.id) if msg.id else None)
        )
        entry: Dict[str, Any] = {
            "id": ctx.next_entry_id(),
            "role": "system",
            "kind": "compaction_notice",
            "content": "Context compacted",
            "context_summary": _normalize_legacy_compaction_summary(
                marker_kwargs.get("summary") or ""
            ),
            "messages_removed": marker_kwargs.get("messages_removed", 0),
            "auto_resumed": bool(marker_kwargs.get("auto_resumed", False)),
        }
        if timestamp_iso:
            entry["timestamp"] = timestamp_iso
        ctx.history.append(entry)
        return

    if msg.additional_kwargs.get("internal_type") == "tool_reload_resume":
        ctx.flush_current_turn()
        content_str = msg.content if isinstance(msg.content, str) else str(msg.content)
        ctx.pending_reload_info = {
            "tools": msg.additional_kwargs.get("tool_reload_tools", []),
            "ttl": msg.additional_kwargs.get("tool_reload_ttl", ""),
            "ttl_seconds": msg.additional_kwargs.get("tool_reload_ttl_seconds"),
            "source": msg.additional_kwargs.get("tool_reload_source", "tool_search"),
            "skill_name": msg.additional_kwargs.get("tool_reload_skill_name"),
            "reason": msg.additional_kwargs.get("tool_reload_reason"),
            "resume_prompt": content_str,
        }
        return

    if msg.additional_kwargs.get("internal_type") == "tool_expiry_notice":
        # Mid-turn form of the TTL notice (#320): the queued "system" prompt
        # itself. Rendered as the typed card only; its [Trigger: System
        # Notice] header stays in the checkpoint for the model.
        ctx.flush_current_turn()
        ctx.history.append(
            _tool_expiry_notice_entry(
                ctx,
                str(msg.additional_kwargs.get("tool_expiry_notice") or ""),
                ctx.timestamp_map.get(msg.id) if msg.id else None,
            )
        )
        return

    if (
        ctx.include_hidden_anchors
        and not ctx.show_autonomous_prompts
        and msg.additional_kwargs.get("internal_type") == "autonomous_wakeup"
    ):
        # Present only for anchoring: the show_autonomous_prompts filter
        # would have dropped this wakeup, so emit an invisible stub carrying
        # the graph message id. Clients render nothing for hidden entries
        # (and exclude them from rewind/edit targets); live-attach viewers
        # trim after the stub exactly as they would after a visible anchor.
        ctx.flush_current_turn()
        # A TTL notice prefixed to a hidden wakeup (TODO and trigger threads
        # are where TTL'd kits live) still gets its card, before the stub.
        wakeup_notice = str(msg.additional_kwargs.get("tool_expiry_notice") or "")
        if wakeup_notice:
            ctx.history.append(
                _tool_expiry_notice_entry(
                    ctx,
                    wakeup_notice,
                    ctx.timestamp_map.get(msg.id) if msg.id else None,
                )
            )
        stub: Dict[str, Any] = {
            "id": ctx.next_entry_id(),
            "role": "user",
            "hidden": True,
            "content": "",
        }
        if msg.id:
            stub["message_id"] = msg.id
        ctx.history.append(stub)
        return

    ctx.flush_current_turn()

    raw_content, attachments = _parse_human_content(
        msg.content,
        getattr(msg, "additional_kwargs", None) or {},
        ctx.msg_counter,
    )
    timestamp_iso = ctx.timestamp_map.get(msg.id) if msg.id else None
    if not timestamp_iso:
        timestamp_iso = extract_timestamp(raw_content)

    # A model-facing fallback note appended to this message (a model switch
    # explained to the model in-conversation; nodes.fallback_note_stamp) is
    # stripped from the rendered bubble and re-emitted below as a typed
    # system notice, so clients never paint harness context as user words.
    fallback_note = (getattr(msg, "additional_kwargs", None) or {}).get(
        "fallback_note"
    )
    note_text = (
        str(fallback_note.get("text") or "")
        if isinstance(fallback_note, dict)
        else ""
    )
    if note_text:
        raw_content = strip_fallback_note(msg, raw_content)

    # Next-turn form of the TTL notice (#320): the [System: ...] line
    # agent_streaming_input._apply_tool_expiry_notice inserted under the
    # metadata block. Removed from the stamp here (not only via
    # strip_prompt_context, which the show_prompt_metadata branch skips) and
    # emitted as a typed card BEFORE the user entry: reading order matches
    # the model's, and live-attach viewers trim everything after the anchor
    # user entry, so a card placed after it would vanish until reload.
    expiry_notice = str(
        (getattr(msg, "additional_kwargs", None) or {}).get("tool_expiry_notice")
        or ""
    )
    if expiry_notice:
        raw_content = raw_content.replace(expiry_notice + "\n\n", "", 1)
        ctx.history.append(_tool_expiry_notice_entry(ctx, expiry_notice, timestamp_iso))

    # Allocated after the card so entry ids stay in list order (the counter
    # is documented monotonic).
    entry: Dict[str, Any] = {
        "id": ctx.next_entry_id(),
        "role": "user",
    }

    if ctx.show_prompt_metadata:
        entry["content"] = raw_content
    else:
        entry["content"] = strip_prompt_context(raw_content)
    if attachments:
        entry["attachments"] = attachments
    if timestamp_iso:
        entry["timestamp"] = timestamp_iso

    if (
        ctx.show_autonomous_prompts
        and msg.additional_kwargs.get("internal_type") == "autonomous_wakeup"
    ):
        entry["autonomous_source"] = classify_autonomous_source(entry["content"])

    # Expose the underlying LangGraph message id so clients can target this
    # exact prompt with POST /threads/{id}/rewind to_message_id (the entry
    # "id" above is a synthetic per-render counter, not a stable graph id).
    if msg.id:
        entry["message_id"] = msg.id

    ctx.history.append(entry)

    if isinstance(fallback_note, dict) and note_text:
        # A composed stamp (#458) carries the notes it folded in under
        # ``merged_from``, oldest first; each is the user's only sight of that
        # fact (a refused endpoint is not a model switch), so each gets its
        # own typed entry ahead of the stamp's own.
        folded = [
            f
            for f in (fallback_note.get("merged_from") or [])
            if isinstance(f, dict) and f.get("text")
        ]
        for stamp in [*folded, fallback_note]:
            notice: Dict[str, Any] = {
                "id": ctx.next_entry_id(),
                "role": "system",
                "kind": "fallback_notice",
                "content": _fallback_notice_summary(stamp),
                "phase": str(stamp.get("phase") or "swap"),
                "note_kind": str(stamp.get("kind") or "transport"),
                "from_model": str(stamp.get("from_model") or ""),
                "to_model": str(stamp.get("to_model") or ""),
                "reason": str(stamp.get("reason") or ""),
            }
            if timestamp_iso:
                notice["timestamp"] = timestamp_iso
            ctx.history.append(notice)


def _tool_expiry_notice_entry(
    ctx: _HistoryFormatContext,
    text: str,
    timestamp_iso: Optional[str],
) -> Dict[str, Any]:
    """Typed ``tool_expiry_notice`` history entry (#320), shared by the
    next-turn and mid-turn forms. ``content`` is the exact framed line the
    model received, so the live ``prompt_injected`` path (which carries the
    same string in ``prompts[i].text``) and history render identically."""
    entry: Dict[str, Any] = {
        "id": ctx.next_entry_id(),
        "role": "system",
        "kind": "tool_expiry_notice",
        "content": text,
    }
    if timestamp_iso:
        entry["timestamp"] = timestamp_iso
    return entry


def _fallback_notice_summary(note: Dict[str, Any]) -> str:
    """One-line human copy for a ``fallback_notice`` entry (simple renderers,
    e.g. the CLI, can print ``content`` without knowing the taxonomy)."""
    from_model = str(note.get("from_model") or "the model")
    to_model = str(note.get("to_model") or "the fallback model")
    if note.get("phase") == "end":
        if note.get("reason") == "changed":
            return f"Fallback hold ended (model changed); this thread is now on {to_model}."
        if note.get("reason") == "recovered":
            return f"Fallback hold ended (primary recovered); this thread is back on {to_model}."
        how = "reverted" if note.get("reason") == "reverted" else "expired"
        return f"Fallback hold {how}; this thread is back on {to_model}."
    if note.get("kind") == "refusal":
        return f"{from_model} refused this turn; switched to {to_model}."
    if note.get("kind") == "destination":
        # Not a model switch. Reuses this notice channel because the shape is
        # the same (a persisted, once-only explanation that the effective
        # config differs from the requested one), but the model-name copy above
        # would be actively wrong here.
        return (
            "This thread's custom model endpoint was not used; the configured "
            "provider answered instead."
        )
    return f"{from_model} was failing; switched to {to_model}."


def _handle_ai_history_message(
    ctx: _HistoryFormatContext,
    msg: AIMessage,
) -> None:
    text_content, thinking_blocks = extract_content_parts(msg.content)
    reasoning_blocks = extract_reasoning_parts(msg)

    if msg.tool_calls:
        if ctx.current_turn is None:
            ctx.current_turn = {
                "id": ctx.next_entry_id(),
                "role": "assistant",
                "content": "",
                "steps": [],
            }
            if ctx.pending_reload_info:
                ctx.current_turn["tool_reload_info"] = ctx.pending_reload_info
                ctx.pending_reload_info = None
            turn_ts = ctx.timestamp_map.get(msg.id) if msg.id else None
            if turn_ts:
                ctx.current_turn["timestamp"] = turn_ts

        ctx.current_turn["steps"].extend(thinking_steps(reasoning_blocks))
        _append_tool_call_steps(
            ctx.current_turn,
            msg,
            text_content=text_content,
            tool_results=ctx.tool_results,
            clean_tool_result=ctx.clean_tool_result,
            extract_workspace_artifacts=ctx.extract_workspace_artifacts,
            tool_timings=ctx.tool_timings,
        )
        return

    if ctx.current_turn is not None:
        ctx.current_turn["steps"].extend(
            thinking_steps(reasoning_blocks)
            + thinking_steps(
                thinking_blocks, update=message_thinking_is_update(msg)
            )
        )

        if text_content:
            ctx.current_turn["steps"].append({
                "type": "response",
                "content": text_content,
            })

        ctx.current_turn["content"] = text_content

        if "timestamp" not in ctx.current_turn:
            backfill_ts = ctx.timestamp_map.get(msg.id) if msg.id else None
            if backfill_ts:
                ctx.current_turn["timestamp"] = backfill_ts

        ctx.flush_current_turn(populate_legacy_fields=True)
        return

    entry: dict[str, Any] = {
        "id": ctx.next_entry_id(),
        "role": "assistant",
        "content": text_content,
    }
    if ctx.pending_reload_info:
        entry["tool_reload_info"] = ctx.pending_reload_info
        ctx.pending_reload_info = None
    all_thinking_blocks = reasoning_blocks + thinking_blocks
    if all_thinking_blocks:
        steps = thinking_steps(reasoning_blocks) + thinking_steps(
            thinking_blocks, update=message_thinking_is_update(msg)
        )
        if text_content:
            steps.append({
                "type": "response",
                "content": text_content,
            })
        entry["steps"] = steps
        entry["intermediate_content"] = _reasoning_text(steps)
    standalone_ts = ctx.timestamp_map.get(msg.id) if msg.id else None
    if standalone_ts:
        entry["timestamp"] = standalone_ts
    ctx.history.append(entry)


def _handle_system_history_message(
    ctx: _HistoryFormatContext,
    msg: SystemMessage,
) -> None:
    ctx.flush_current_turn()
    ctx.history.append({
        "id": ctx.next_entry_id(),
        "role": "system",
        "content": msg.content if isinstance(msg.content, str) else str(msg.content),
    })


_HISTORY_MESSAGE_HANDLERS: Dict[type, MessageHistoryHandler] = {
    HumanMessage: _handle_human_history_message,
    AIMessage: _handle_ai_history_message,
    SystemMessage: _handle_system_history_message,
}


def _memory_readback_call_ids(msg: Any) -> set:
    """Tool-call ids of a seeded memory read-back AIMessage, else empty.

    The retained compaction tail's shape is fixed
    (``agent_memory_seed.build_memory_exchange``): the message right after
    the ``memory_seed_marker`` opener is an AIMessage whose tool calls are
    ALL ``memory_read``. That structural fact is the stop condition #206
    needs, and unlike a flag stamped at construction it also holds for the
    compacted checkpoints already in the store.
    """
    if not isinstance(msg, AIMessage):
        return set()
    calls = getattr(msg, "tool_calls", None) or []
    if not calls or any(c.get("name") != "memory_read" for c in calls):
        return set()
    return {c.get("id") for c in calls if c.get("id")}


def _filter_internal_messages(
    messages: List[Any],
    *,
    show_autonomous_prompts: bool,
    include_hidden_anchors: bool = False,
) -> List[Any]:
    """Filter internal system prompts while preserving displayable outputs."""
    filtered_messages = []
    skip_until_next_human = False
    # #206: the memory_seed_marker's suppression window. The seeded
    # read-back after the opener is bounded STRUCTURALLY (the next
    # all-memory_read AIMessage plus the ToolMessages answering it), never
    # "until the next human": the retained tail is terminal, so a mid-turn
    # compaction resumes the turn with no human in it, and an unbounded
    # window swallowed the resumed turn's tool steps AND its final answer,
    # leaving every polling client a lone "Context compacted" entry.
    readback_expected = False
    readback_ids: set = set()

    for msg in messages:
        if isinstance(msg, HumanMessage):
            readback_expected = False
            readback_ids = set()
            is_internal = msg.additional_kwargs.get("internal", False)
            if isinstance(msg.additional_kwargs.get("queued_batch"), dict):
                # A batch shows every attributed request the model received,
                # including autonomous inputs, independently of wakeup filtering.
                filtered_messages.append(msg)
                skip_until_next_human = False
                continue

            if is_internal:
                internal_type = msg.additional_kwargs.get("internal_type", "")
                if internal_type == "autonomous_wakeup":
                    skip_until_next_human = False
                    # include_hidden_anchors keeps an otherwise-filtered
                    # wakeup in the stream; the human handler renders it as
                    # an invisible stub so live-attach viewers can trim at
                    # its message_id (backlog #90).
                    if show_autonomous_prompts or include_hidden_anchors:
                        filtered_messages.append(msg)
                    continue
                if internal_type == "compaction_marker":
                    skip_until_next_human = False
                    filtered_messages.append(msg)
                    continue
                if internal_type == "memory_seed_marker":
                    # Keep the resume opener (rendered as a compaction
                    # notice) and arm the bounded read-back window above.
                    filtered_messages.append(msg)
                    skip_until_next_human = False
                    readback_expected = True
                    continue
                if internal_type == "auto_resume":
                    skip_until_next_human = False
                    continue
                if internal_type == "tool_reload_resume":
                    filtered_messages.append(msg)
                    skip_until_next_human = False
                    continue
                if internal_type == "tool_expiry_notice":
                    # Mid-turn TTL notice (#320): always shown as a typed
                    # card, independent of show_autonomous_prompts. Falling
                    # through to the generic branch would swallow the whole
                    # sub-turn the notice introduced.
                    filtered_messages.append(msg)
                    skip_until_next_human = False
                    continue
                skip_until_next_human = True
                continue

            skip_until_next_human = False
            filtered_messages.append(msg)
        elif skip_until_next_human:
            continue
        elif readback_expected:
            readback_expected = False
            ids = _memory_readback_call_ids(msg)
            if ids:
                readback_ids = ids
                continue
            filtered_messages.append(msg)
        elif (
            readback_ids
            and isinstance(msg, ToolMessage)
            and getattr(msg, "tool_call_id", None) in readback_ids
        ):
            readback_ids.discard(msg.tool_call_id)
            continue
        else:
            readback_ids = set()
            filtered_messages.append(msg)

    return filtered_messages


def _parse_human_content(
    content: Any,
    additional_kwargs: Dict[str, Any],
    msg_counter: int,
) -> tuple[str, List[Dict[str, Any]]]:
    """Parse user text plus image/document attachments from message content.

    Phase B+ turns persist attachment metadata on ``additional_kwargs`` so the
    original filename, byte size, and (for sandbox-routed documents) the
    attachment id survive a thread reload. Prefer that path when present;
    fall back to the legacy synthesis from content blocks for older history.
    """
    attachments: List[Dict[str, Any]] = []

    try:
        metadata = additional_kwargs.get("attachments") if additional_kwargs else None
        if isinstance(metadata, list) and metadata:
            return _parse_human_content_from_metadata(content, metadata, msg_counter)

        if isinstance(content, list):
            text_parts = []
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") in ("text", "output_text"):
                        text_parts.append(part.get("text", ""))
                    elif part.get("type") == "image_url":
                        data_url = part.get("image_url", {}).get("url", "")
                        mime = extract_mime_from_data_url(data_url)
                        attachments.append({
                            "id": f"att-{msg_counter}-{len(attachments)}",
                            "type": "image",
                            "dataUrl": data_url,
                            "mimeType": mime,
                            "name": f"image.{mime.split('/')[-1] if '/' in mime else 'png'}",
                            "size": len(data_url),
                        })
                    elif part.get("type") == "file":
                        file_mime = part.get("mime_type", "application/octet-stream")
                        file_data = part.get("data", "")
                        data_url = f"data:{file_mime};base64,{file_data}"
                        ext = file_mime.split("/")[-1] if "/" in file_mime else "bin"
                        attachments.append({
                            "id": f"att-{msg_counter}-{len(attachments)}",
                            "type": "document",
                            "dataUrl": data_url,
                            "mimeType": file_mime,
                            "name": f"document.{ext}",
                            "size": len(file_data),
                        })
                elif isinstance(part, str):
                    text_parts.append(part)
            return "\n".join(text_parts), attachments
        return content if isinstance(content, str) else str(content), attachments
    except Exception:
        logger.debug("Failed to parse human content; returning text-only fallback", exc_info=True)
        return str(content), []


def _parse_human_content_from_metadata(
    content: Any,
    metadata: List[Any],
    msg_counter: int,
) -> tuple[str, List[Dict[str, Any]]]:
    """Build attachment pills from the canonical additional_kwargs payload.

    The metadata list mirrors the shape written by ``agent_streaming_input``:
        - ``type: "image"`` entries carry the inline ``data_url`` so the
          original image still renders in the bubble.
        - ``type: "document"`` entries reference a sandbox file by ``id``; the
          frontend uses the owner-scoped download endpoint instead of an
          inline payload, so ``dataUrl`` is left empty here.
    """
    text_parts: List[str] = []
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                if part.get("type") in ("text", "output_text"):
                    text_parts.append(part.get("text", ""))
            elif isinstance(part, str):
                text_parts.append(part)
    elif isinstance(content, str):
        text_parts.append(content)

    # Defensive: pull image data URLs straight from the content blocks too, in
    # case a producer wrote metadata without echoing ``data_url`` on the image
    # entry. Order preserved so we can match them positionally.
    inline_image_urls: List[str] = []
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                inline_image_urls.append(part.get("image_url", {}).get("url", ""))

    attachments_out: List[Dict[str, Any]] = []
    image_idx = 0
    for entry in metadata:
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get("type")
        if entry_type == "image":
            data_url = entry.get("data_url") or (
                inline_image_urls[image_idx] if image_idx < len(inline_image_urls) else ""
            )
            image_idx += 1
            attachments_out.append({
                "id": entry.get("id") or f"att-{msg_counter}-{len(attachments_out)}",
                "type": "image",
                "dataUrl": data_url,
                "mimeType": entry.get("mime_type", "") or extract_mime_from_data_url(data_url),
                "name": entry.get("name") or "image",
                "size": entry.get("size") or len(data_url),
            })
        elif entry_type == "document":
            attachments_out.append({
                "id": entry.get("id") or f"att-{msg_counter}-{len(attachments_out)}",
                "type": "document",
                # Documents live in the per-thread sandbox; frontend fetches the
                # bytes via /threads/{tid}/attachments/{aid}/download when the
                # user clicks the pill.
                "dataUrl": "",
                "mimeType": entry.get("mime_type", "application/octet-stream"),
                "name": entry.get("name") or "document",
                "size": entry.get("size") or 0,
            })
    return "\n".join(text_parts), attachments_out


def _append_tool_call_steps(
    current_turn: Dict[str, Any],
    msg: AIMessage,
    *,
    text_content: str,
    tool_results: Dict[str, Any],
    clean_tool_result: ToolResultCleaner,
    extract_workspace_artifacts: WorkspaceArtifactExtractor,
    tool_timings: Optional[Dict[str, Any]] = None,
) -> None:
    """Append response/tool-call steps from an AIMessage with tool calls."""
    if isinstance(msg.content, list):
        tc_args_by_id = {}
        if msg.tool_calls:
            for tc in msg.tool_calls:
                tc_id = tc.get("id", "")
                if tc_id:
                    tc_args_by_id[tc_id] = tc.get("args", {})
        for block in msg.content:
            current_turn["steps"].extend(
                _content_block_to_steps(
                    block,
                    tc_args_by_id,
                    tool_results=tool_results,
                    clean_tool_result=clean_tool_result,
                    extract_workspace_artifacts=extract_workspace_artifacts,
                    tool_timings=tool_timings,
                    thinking_is_update=message_thinking_is_update(msg),
                )
            )
    else:
        if text_content:
            current_turn["steps"].append({
                "type": "response",
                "content": text_content,
            })
        for tc in msg.tool_calls:
            tool_call_id = tc.get("id") or ""
            current_turn["steps"].append(
                _tool_call_step(
                    tool_call_id=tool_call_id,
                    name=tc.get("name", ""),
                    arguments=tc.get("args", {}),
                    tool_results=tool_results,
                    clean_tool_result=clean_tool_result,
                    extract_workspace_artifacts=extract_workspace_artifacts,
                    tool_timings=tool_timings,
                )
            )


def _content_block_to_steps(
    block: Any,
    tc_args_by_id: Dict[str, Any],
    *,
    tool_results: Dict[str, Any],
    clean_tool_result: ToolResultCleaner,
    extract_workspace_artifacts: WorkspaceArtifactExtractor,
    tool_timings: Optional[Dict[str, Any]] = None,
    thinking_is_update: bool = False,
) -> List[Dict[str, Any]]:
    """Project a single AIMessage content block into history step dicts.

    Returns zero, one, or (for ``reasoning`` blocks) several step dicts. Non-dict
    string blocks render as response text; unknown block types yield no steps.
    """
    if not isinstance(block, dict):
        if isinstance(block, str) and block:
            text = strip_inline_thinking_text(block)
            if text:
                return [{"type": "response", "content": text}]
        return []

    block_type = block.get("type")
    if block_type == "thinking":
        return thinking_steps(
            [block.get("thinking", "")], update=thinking_is_update
        )
    if block_type == "reasoning":
        return thinking_steps(extract_reasoning_text_from_block(block))
    if block_type in ("text", "output_text"):
        text = strip_inline_thinking_text(block.get("text", ""))
        if text:
            return [{"type": "response", "content": text}]
        return []
    if block_type in ("tool_use", "function_call", "custom_tool_call"):
        return [
            _tool_call_block_to_step(
                block,
                tc_args_by_id,
                tool_results=tool_results,
                clean_tool_result=clean_tool_result,
                extract_workspace_artifacts=extract_workspace_artifacts,
                tool_timings=tool_timings,
            )
        ]
    return []


def _tool_call_block_to_step(
    block: Dict[str, Any],
    tc_args_by_id: Dict[str, Any],
    *,
    tool_results: Dict[str, Any],
    clean_tool_result: ToolResultCleaner,
    extract_workspace_artifacts: WorkspaceArtifactExtractor,
    tool_timings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a tool_call step from a tool_use/function_call/custom_tool_call block.

    Precondition: ``block`` is one of those three content-block types. Resolves
    the call id (``id``, or ``call_id`` for the non-``tool_use`` shapes) and the
    arguments (trying ``input``, then ``arguments``, then a JSON-decoded string,
    then the matching ``tool_calls`` entry), then delegates to ``_tool_call_step``.
    """
    block_type = block.get("type")
    tool_call_id = block.get("id", "")
    if block_type != "tool_use":
        tool_call_id = block.get("call_id", tool_call_id)
    block_input = block.get("input", {})
    if not block_input:
        block_input = block.get("arguments", {})
    if isinstance(block_input, str):
        try:
            block_input = json.loads(block_input)
        except json.JSONDecodeError:
            block_input = {"arguments": block_input}
    if not block_input and tool_call_id in tc_args_by_id:
        block_input = tc_args_by_id[tool_call_id]
    return _tool_call_step(
        tool_call_id=tool_call_id,
        name=block.get("name", ""),
        arguments=block_input,
        tool_results=tool_results,
        clean_tool_result=clean_tool_result,
        extract_workspace_artifacts=extract_workspace_artifacts,
        tool_timings=tool_timings,
    )


def _tool_result_status(raw_result: str) -> str:
    """"error" when a tool result carries the failure convention, else "success".

    Tools in this codebase signal failure by RETURNING text rather than by
    raising, so this prefix is the only outcome signal a history consumer has.
    The same convention is keyed on by ``agent_prune`` (which drops failed
    results first) and by ``mcp_backend_client._tool_result_status`` (the live
    MCP transcript). That client is a thin client and must not import the agent
    harness, which is why the predicate is spelled twice rather than shared.
    """
    return "error" if raw_result.lstrip().startswith("[Error]") else "success"


def _tool_call_step(
    *,
    tool_call_id: str,
    name: str,
    arguments: Any,
    tool_results: Dict[str, Any],
    clean_tool_result: ToolResultCleaner,
    extract_workspace_artifacts: WorkspaceArtifactExtractor,
    tool_timings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    step = {
        "type": "tool_call",
        "id": tool_call_id,
        "name": name,
        "arguments": arguments,
        "status": "success",
    }
    if tool_call_id in tool_results:
        raw_tool_result = tool_results[tool_call_id]
        raw_tool_result_text = (
            raw_tool_result if isinstance(raw_tool_result, str) else str(raw_tool_result)
        )
        # Derived from the RAW result, not the cleaned one, so a display
        # transform can never mask the tool's own verdict. Without this the
        # field was a CONSTANT: nothing raises, because tools here report
        # failure as a result string, so every refused call was stored as a
        # success in the durable history each surface reads back.
        step["status"] = _tool_result_status(raw_tool_result_text)
        step["result"] = clean_tool_result(raw_tool_result_text)
        artifacts = extract_workspace_artifacts(raw_tool_result_text)
        if artifacts:
            step["artifacts"] = artifacts
    _apply_tool_timing_to_step(step, (tool_timings or {}).get(tool_call_id))
    return step


def _apply_tool_timing_to_step(step: Dict[str, Any], timing: Any) -> None:
    """Surface SafeToolNode's checkpointed tool_timing stamp on a history step.

    Emits camelCase ``startTime``/``endTime`` ISO strings (the keys the
    desktop/mobile history normalizers already parse) plus ``duration_ms``
    for other API consumers. Best-effort: malformed stamps are ignored.
    """
    if not isinstance(timing, dict):
        return
    started_iso = timing.get("started_at")
    duration_ms = timing.get("duration_ms")
    if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool):
        step["duration_ms"] = int(duration_ms)
    if isinstance(started_iso, str) and started_iso:
        step["startTime"] = started_iso
        if "duration_ms" in step:
            try:
                started_dt = datetime.fromisoformat(started_iso)
                step["endTime"] = (
                    started_dt + timedelta(milliseconds=step["duration_ms"])
                ).isoformat()
            except ValueError:
                pass  # unparseable startTime: clients fall back to duration_ms


def _populate_legacy_turn_fields(turn: Dict[str, Any]) -> None:
    if "steps" in turn and "intermediate_content" not in turn:
        turn["intermediate_content"] = _reasoning_text(turn["steps"])
        turn["tool_calls"] = [
            s for s in turn["steps"] if s["type"] == "tool_call"
        ]
