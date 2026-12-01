"""User requests: the routing key behind an ``@thread`` prompt (2026-12-01).

A user who writes ``@<thread> <prompt>`` from any surface (desktop, CLI, a
Telegram or Discord chat) is not watching the target thread. The chat route
records one request here (who asked, which thread they wrote from, which
thread they addressed) and hands the target a ``[User Request]`` block with
the request id. The target answers with ``notify(request_id=...)``, which
sends to the chat the request came from instead of the user's notification
profile.

Deliberately NOT the thread-request ledger (``core/thread_requests.py``):
there is no open/close, no reminder, no exactly-once. A thread runs on its
own and messages the user whenever the user would want to hear from it, so
the id is only a routing key, reusable until it expires. A ``notify``
without it (forgotten, lost to compaction) still reaches the user through
the configured profile.

Durable (``ApprovalRecordStore("user_requests")``) so a reply sent after an
API restart still routes. A record is honoured only for the user who made it
and only from the thread it addressed (``lookup_for``), so a record can never
steer one thread's messages into a chat that did not write to it.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

from .approval_records import ApprovalRecordStore
from .time_utils import parse_usage_timestamp, utc_now

logger = logging.getLogger(__name__)

#: How long a request id keeps routing. Long on purpose: a thread may answer
#: days later (a slow task, a scheduled follow-up), and the cost of a stale
#: id is only that the reply lands in the profile instead.
USER_REQUEST_TTL_SECONDS = 30 * 24 * 3600

#: Prefix of every id, so the agent and a reader can tell it from a
#: thread-request id (``req-``).
ID_PREFIX = "ureq-"

_STORE = ApprovalRecordStore("user_requests", noun="user request")

#: Origins whose bot shows only an ack for an ``@thread`` dispatch and posts
#: a bus ``notification`` on the origin thread, so a request is recorded and
#: answered through ``notify``. Every other origin (desktop, CLI, MCP, Slack,
#: Teams, WhatsApp, Twitch) still renders the dispatched stream and gets no
#: request: telling the thread "they see only notify" would be false there.
REQUEST_REPLY_SURFACES = {"telegram": "Telegram", "discord": "Discord"}


@dataclass(frozen=True)
class UserRequest:
    id: str
    user_id: str
    origin_thread_id: str
    origin_platform: str
    target_thread_id: str
    created_at: str
    expires_at: str


def _from_record(record: dict) -> Optional[UserRequest]:
    try:
        return UserRequest(
            id=str(record["record_id"]),
            user_id=str(record["user_id"]),
            origin_thread_id=str(record["origin_thread_id"]),
            origin_platform=str(record.get("origin_platform") or ""),
            target_thread_id=str(record["target_thread_id"]),
            created_at=str(record.get("created_at") or ""),
            expires_at=str(record["expires_at"]),
        )
    except (KeyError, TypeError):
        return None


def record_user_request(
    *,
    user_id: str,
    origin_thread_id: str,
    origin_platform: str,
    target_thread_id: str,
) -> UserRequest:
    """Persist one request and return it. Raises on a store failure (the
    caller decides whether the prompt still runs without an id)."""
    now = utc_now()
    record = {
        "record_id": f"{ID_PREFIX}{secrets.token_hex(6)}",
        "user_id": user_id,
        "origin_thread_id": origin_thread_id,
        "origin_platform": origin_platform or "",
        "target_thread_id": target_thread_id,
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=USER_REQUEST_TTL_SECONDS)).isoformat(),
    }
    _STORE.write(record)
    request = _from_record(record)
    assert request is not None
    return request


def lookup(request_id: str) -> Optional[UserRequest]:
    """The live request for ``request_id``, or None (unknown, malformed,
    expired). An expired record is deleted on sight."""
    rid = (request_id or "").strip()
    if not rid.startswith(ID_PREFIX) or _STORE.canonical_id(rid) != rid:
        return None
    record = _STORE.load(rid)
    if record is None:
        return None
    expires = parse_usage_timestamp(record.get("expires_at"))
    if expires is None or utc_now() > expires:
        _STORE.delete(rid)
        return None
    return _from_record(record)


def lookup_for(
    request_id: str, *, user_id: str, thread_id: str,
) -> tuple[Optional[UserRequest], str]:
    """``(request, "")`` when ``request_id`` may route a message sent by
    ``thread_id`` for ``user_id``; else ``(None, reason)``. The reason is
    short prose for the tool result."""
    request = lookup(request_id)
    if request is None:
        return None, f"request_id '{request_id}' is unknown or expired"
    if request.user_id != user_id or request.target_thread_id != thread_id:
        return None, f"request_id '{request_id}' was not addressed to this thread"
    return request, ""


NOTIFY_TOOL_NAME = "notify"


def ensure_notify_bound(agent, user_id: str, thread_id: str) -> bool:
    """Make sure ``thread_id`` can answer a user request: bind ``notify``
    permanently when the thread's effective tools lack it.

    ``notify`` is a seed tool, so this only acts on a thread where it was
    turned off (``disabled_tools``) or whose defaults omit it. The binding
    is PERMANENT (``enabled_tools``, the user-facing list), never a TTL or a
    per-request toggle: a tools block that changes between turns costs a
    full provider prompt-cache miss each time, and this way it costs one,
    once. Returns True when it changed the config. Never raises.
    """
    try:
        from .agent_graph import select_tools_for_graph

        tools, tc = select_tools_for_graph(
            agent, user_id, thread_id, persist_evictions=False,
        )
        if any(getattr(t, "name", "") == NOTIFY_TOOL_NAME for t in tools):
            return False
        from .thread_config import ThreadConfig

        manager = agent.thread_config_manager
        tc = manager.get_config(thread_id) or ThreadConfig(thread_id=thread_id)
        tc.disabled_tools = [n for n in tc.disabled_tools if n != NOTIFY_TOOL_NAME]
        if NOTIFY_TOOL_NAME not in tc.enabled_tools:
            tc.enabled_tools = [*tc.enabled_tools, NOTIFY_TOOL_NAME]
        if not manager.save_config(tc):
            return False
        agent.invalidate_thread_config_cache(thread_id)
        logger.info("user request: bound notify on thread %s", thread_id)
        return True
    except Exception:  # noqa: BLE001 - the prompt still runs; notify is best effort
        logger.warning("user request: could not bind notify on %s", thread_id, exc_info=True)
        return False


def sweep_expired() -> int:
    """Delete expired records (and ones with an unreadable expiry)."""
    return _STORE.sweep_stale(0)


def surface_name(origin_platform: str) -> str:
    """How the block names where the user wrote from."""
    return REQUEST_REPLY_SURFACES.get((origin_platform or "").lower(), "a chat app")


def format_user_request_block(request: UserRequest) -> str:
    """The block prefixed to the addressed thread's prompt.

    States the routing fact and the one rule that follows from it (only
    ``notify`` reaches the user) without prescribing a cadence: how often to
    report is the user's preference, which they tell the thread.
    """
    return (
        "[User Request]\n"
        f"The user sent this from {surface_name(request.origin_platform)} by "
        "addressing this thread with @. They are not watching this thread: "
        "they see only what you send with the notify tool, and the rest of "
        "your output here is your own working space. To answer in the chat "
        f'they wrote from, call notify with request_id="{request.id}" '
        "(without it, notify reaches them through their usual notification "
        "channels). Send whatever they would want to see: the result, and "
        "key progress on longer work, unless they have told you otherwise.\n"
        "[/User Request]\n\n"
    )


__all__ = [
    "ID_PREFIX",
    "USER_REQUEST_TTL_SECONDS",
    "NOTIFY_TOOL_NAME",
    "REQUEST_REPLY_SURFACES",
    "UserRequest",
    "ensure_notify_bound",
    "format_user_request_block",
    "lookup",
    "lookup_for",
    "record_user_request",
    "surface_name",
    "sweep_expired",
]
