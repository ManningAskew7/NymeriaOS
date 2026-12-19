"""Canonical projection of the Python CLI reducer state.

The projection is the shape both terminal clients must agree on after every
event of a stream fixture: what the user sees in the transcript, how the turn
ended, and the state that later behavior reads (queue, compaction, context,
session usage). Everything else in ``CLIUIState`` is an implementation detail
of the Python client and is left out on purpose; the README's projection
table says what each field is and what was left out.

The projection is plain JSON: objects, arrays, strings, integers, floats,
booleans and null. ``canonical_bytes`` is the byte form both languages hash
for the per-line digests.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

PROJECTION_VERSION = 1
DIGEST_HEX_CHARS = 16


def project(state: Any) -> dict[str, Any]:
    """Project a ``CLIUIState`` onto the documented conformance shape."""

    from nymeria.triggers.cli.state.model import (
        AssistantMessage,
        ResponseStep,
        SystemMessage,
        ThinkingStep,
        ToolCallStep,
        UserMessage,
    )

    tool_refs: dict[str, int] = {}

    def tool_ref(tool_id: str) -> int:
        return tool_refs.setdefault(tool_id, len(tool_refs) + 1)

    def step_entry(step: Any) -> dict[str, Any]:
        if isinstance(step, ThinkingStep):
            return {"kind": "thinking", "text": step.content}
        if isinstance(step, ResponseStep):
            return {"kind": "response", "text": step.content, "update": step.update}
        if isinstance(step, ToolCallStep):
            return {
                "kind": "tool",
                "ref": tool_ref(step.id),
                "name": step.name,
                "status": step.status,
                "args": _jsonable(step.arguments),
                "result": _jsonable(step.result),
                "duration_ms": step.duration_ms,
                "artifacts": [artifact.path for artifact in step.artifacts],
            }
        raise TypeError(f"unprojected step type: {type(step).__name__}")

    def message_entry(message: Any) -> dict[str, Any]:
        if isinstance(message, UserMessage):
            return {
                "kind": "user",
                "text": message.content,
                "attachments": len(message.attachments),
                "context_summary": message.context_summary,
            }
        if isinstance(message, AssistantMessage):
            streaming = message.status == "streaming"
            reload = message.tool_reload_info
            return {
                "kind": "assistant",
                "status": message.status,
                "activity": {
                    "phase": message.activity_phase,
                    "reasoning_call": message.llm_call_reasoning,
                }
                if streaming
                else None,
                "steps": [step_entry(step) for step in message.steps],
                "dispatch": _jsonable(message.dispatch_info) or None,
                "tool_reload": {
                    "tools": list(reload.tools),
                    "ttl": reload.ttl,
                    "ttl_seconds": reload.ttl_seconds,
                    "source": reload.source,
                    "skill_name": reload.skill_name,
                    "reason": reload.reason,
                }
                if reload is not None
                else None,
            }
        if isinstance(message, SystemMessage):
            if message.kind == "compaction_notice":
                details: Any = {
                    "summary": message.context_summary,
                    "messages_removed": message.messages_removed,
                    "auto_resumed": message.auto_resumed,
                }
            else:
                details = _jsonable(message.details)
            return {
                "kind": "system",
                "notice": message.kind,
                "text": message.content,
                "dedupe_key": message.id.removeprefix("notice:")
                if message.id.startswith("notice:")
                else None,
                "details": details,
            }
        raise TypeError(f"unprojected message type: {type(message).__name__}")

    queue = state.queue
    last_compaction = state.last_compact_result
    usage = state.session_usage
    return {
        "thread_id": state.thread_id,
        "turn": {
            "status": state.turn_status,
            "outcome": state.last_turn_outcome,
            "tool_call_count": state.tool_call_count,
            "queued": state.is_queued,
            "queue": {
                "message": queue.message,
                "holder": queue.holder,
                "held_seconds": queue.held_seconds,
            }
            if queue is not None
            else None,
            "queued_request_ids": list(state.queued_request_ids),
            "compacting": state.compacting_message if state.is_compacting else None,
        },
        "transcript": [message_entry(message) for message in state.messages],
        "errors": [{"code": error.code, "text": error.content} for error in state.errors],
        "diagnostics": [
            {"source_type": notice.source_type, "message": notice.message}
            for notice in state.diagnostics
        ],
        "context_stats": _jsonable(state.context_stats),
        "model": state.active_model,
        "session_usage": {
            "input": usage.total_input,
            "output": usage.total_output,
            "turns": usage.turn_count,
            "per_model": {
                model: [tokens_in, tokens_out]
                for model, (tokens_in, tokens_out) in usage.per_model.items()
            },
        },
        "last_compaction": {
            "summary": last_compaction.summary,
            "messages_removed": last_compaction.messages_removed,
            "auto_resumed": last_compaction.auto_resumed,
        }
        if last_compaction is not None
        else None,
        "context_attached": state.context_attached_message,
        "artifacts": [
            {
                "path": artifact.path,
                "name": artifact.name,
                "mime_type": artifact.mime_type,
                "size_bytes": artifact.size_bytes,
            }
            for artifact in state.artifacts
        ],
    }


def canonical_bytes(value: Any) -> bytes:
    """The digest input: sorted keys, no whitespace, UTF-8, no NaN."""

    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()[:DIGEST_HEX_CHARS]


def _jsonable(value: Any) -> Any:
    """Copy reducer-held wire data into plain JSON types (tuples to lists)."""

    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError(f"not JSON data: {type(value).__name__}")
