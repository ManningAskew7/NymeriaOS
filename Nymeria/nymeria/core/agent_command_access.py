"""Which commands an agent may run through the ``slash_command`` tool.

Every command declares one of three agent levels (``CommandAgentAccess`` in
``command_service``): ``open`` (any agent), ``full`` (only an agent with
full command access) and ``never`` (no agent, with a recorded reason). This
module answers the one question the ``full`` level asks: does THIS agent, on
THIS thread, have full command access?

Full access means the agent may do through commands what the account's
owner could type. It therefore needs all of:

1. an ADMIN account (the ``slash_command`` tool reads the role from the
   accounts store; a role nobody resolved counts as not an admin);
2. the instance setting ``AGENT_COMMAND_ACCESS=full`` (the runtime form of
   the Unleashed security profile, and the default while that is the only
   profile);
3. a thread whose content the owner alone writes. A thread other people
   write into (a guild channel, a group chat, a stream chat, or any thread
   bound to one or currently rendered in one) carries text the owner never
   saw, so a prompt injection there would otherwise act with the owner's
   whole command surface. Such a thread gets standard access unless an
   admin names it in ``AGENT_COMMAND_ACCESS_THREADS``.

``AGENT_COMMAND_ACCESS_THREADS`` holds the per-thread exceptions, as
comma-separated ``thread_id=full`` or ``thread_id=standard`` entries. It
lives in instance settings rather than in the thread's own config because a
thread config file is reachable by the agent's file tools, and an agent
must not be able to raise its own access. Both settings are in
``AGENT_WRITE_BLOCKED_SETTINGS`` for the same reason. ``standard`` on the
instance is a ceiling: no per-thread entry raises a thread above it.

The consent plane (hook approvals, fallback approvals, ``/auth``, the
scheduler's held work) is ``never`` and is not affected by any of this.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

logger = logging.getLogger(__name__)

AgentCommandAccessLevel = Literal["full", "standard"]

ACCESS_LEVELS: tuple[AgentCommandAccessLevel, ...] = ("full", "standard")


@dataclass(frozen=True)
class AgentCommandAccess:
    """One agent's command access on one thread, with the reason for it.

    ``why_standard`` is a clause that completes "...because <clause>." and
    is empty when ``level`` is ``full``.
    """

    level: AgentCommandAccessLevel
    why_standard: str = ""

    @property
    def full(self) -> bool:
        return self.level == "full"


def parse_thread_access(raw: Any) -> dict[str, AgentCommandAccessLevel]:
    """Read ``AGENT_COMMAND_ACCESS_THREADS`` into ``{thread_id: level}``.

    An entry that is not ``thread_id=full|standard`` is skipped with a
    warning and grants nothing: a typo must never read as an opt-in.
    """
    entries: dict[str, AgentCommandAccessLevel] = {}
    for part in str(raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        thread_id, sep, level = part.rpartition("=")
        thread_id, level = thread_id.strip(), level.strip().lower()
        if not sep or not thread_id or level not in ACCESS_LEVELS:
            logger.warning(
                "AGENT_COMMAND_ACCESS_THREADS: ignoring %r (want thread_id=full or "
                "thread_id=standard)",
                part,
            )
            continue
        entries[thread_id] = "full" if level == "full" else "standard"
    return entries


def _instance_settings() -> Any:
    from ..config.settings import get_settings

    return get_settings()


def thread_is_shared(thread_id: str | None) -> bool:
    """Can people other than the owner write into, or read, this thread's
    turn? True for a shared platform thread, a thread bound to a shared
    chat, and a turn currently rendered in one. Unanswerable reads as True.
    """
    if not thread_id:
        return False
    try:
        from .credential_requests import resolve_origin
        from .turn_render import turn_render_targets

        return resolve_origin(thread_id, targets=turn_render_targets(thread_id)).shared_space
    except Exception:  # noqa: BLE001 - fail toward the narrower access
        logger.warning("could not classify thread %s; treating as shared", thread_id)
        return True


def resolve_agent_command_access(
    *, is_admin: bool | None, thread_id: str | None, settings: Any = None
) -> AgentCommandAccess:
    """Decide full or standard command access for an agent's call.

    ``is_admin`` is the account's resolved role; ``None`` (role not
    resolved) is treated as not an admin.
    """
    if is_admin is not True:
        return AgentCommandAccess("standard", "this account is not an admin")
    if settings is None:
        settings = _instance_settings()
    if str(getattr(settings, "agent_command_access", "full") or "full").lower() != "full":
        return AgentCommandAccess(
            "standard", "this instance sets AGENT_COMMAND_ACCESS=standard"
        )
    pinned = parse_thread_access(getattr(settings, "agent_command_access_threads", "")).get(
        thread_id or ""
    )
    if pinned == "standard":
        return AgentCommandAccess(
            "standard", "an admin set this thread to standard in AGENT_COMMAND_ACCESS_THREADS"
        )
    if pinned != "full" and thread_is_shared(thread_id):
        return AgentCommandAccess(
            "standard",
            "other people can write in this thread's chat (an admin can opt it in "
            "with AGENT_COMMAND_ACCESS_THREADS)",
        )
    return AgentCommandAccess("full")
