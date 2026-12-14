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
   admin names it in ``AGENT_COMMAND_ACCESS_THREADS``. The same goes for
   a thread the owner did not start: one another thread spawned or calls
   (``spawned-``, ``agent-``), a trigger's thread (``trigger-``), a dream
   copy (``dream-``), and any thread while it owes a reply to a thread
   that itself has standard access. Without that, an agent held to
   standard access in a guild channel would reach full access in one hop,
   by handing the work to a thread of its own making.

Standard access is also what a regular user's agent has, so it excludes the
admin-only commands (``requires_admin``): an admin's agent runs those only
with full access.

This is defense in depth, not a sandbox. An agent that holds a shell tool
on an admin account is not contained by a command tier, and a thread keeps
whatever text a shared chat once put in its history.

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


# Thread ids the platform mints for work the owner did not start by hand:
# a thread another thread spawned or calls, a trigger's own thread, and a
# dream run's copy of a thread.
DELEGATED_THREAD_PREFIXES: tuple[str, ...] = ("spawned-", "agent-", "trigger-", "dream-")

_WHY_SHARED = "other people can write in this thread's chat"
_WHY_DELEGATED = (
    "this thread was started by another thread, a trigger or a dream run, "
    "not by its owner"
)
_WHY_ON_REQUEST = "it is working on a request from a thread that has standard access"
_WHY_UNKNOWN = "this thread could not be classified"


def _read_bindings_strictly(thread_id: str) -> None:
    """Raise when the chat binding store cannot be read.

    ``resolve_origin`` treats an unreadable store as "no bindings", which is
    right for its callers (no chat route to offer) and the permissive
    direction here: a thread bound to a guild channel would read as private.
    """
    from .agent import get_current_agent

    repo = getattr(get_current_agent(), "chat_bindings_repo", None)
    if repo is not None:
        repo.list_thread_bindings(thread_id)


def _requesting_threads(thread_id: str) -> list[str]:
    """Threads this thread owes a reply to right now."""
    from .thread_requests import CALLER_THREAD, open_requests

    return [
        req.caller_thread_id
        for req in open_requests()
        if req.target_thread_id == thread_id
        and req.caller_kind == CALLER_THREAD
        and req.caller_thread_id
    ]


def why_thread_is_standard(thread_id: str | None, _seen: frozenset[str] = frozenset()) -> str:
    """Why an agent on this thread is held to standard access, or "".

    Three reasons: people other than the owner can write into the thread
    (or read the turn now running on it), the owner did not start the
    thread, or the thread is doing work for a thread held to standard
    access. Unanswerable reads as a reason.
    """
    if not thread_id:
        return ""
    if thread_id.startswith(DELEGATED_THREAD_PREFIXES):
        return _WHY_DELEGATED
    try:
        from .credential_requests import resolve_origin
        from .turn_render import turn_render_targets

        _read_bindings_strictly(thread_id)
        if resolve_origin(thread_id, targets=turn_render_targets(thread_id)).shared_space:
            return _WHY_SHARED
        seen = _seen | {thread_id}
        for caller in _requesting_threads(thread_id):
            if caller not in seen and why_thread_is_standard(caller, seen):
                return _WHY_ON_REQUEST
    except Exception:  # noqa: BLE001 - fail toward the narrower access
        logger.warning("could not classify thread %s; treating as standard", thread_id)
        return _WHY_UNKNOWN
    return ""


def thread_is_shared(thread_id: str | None) -> bool:
    """Whether a thread is held to standard access by what it is (see
    ``why_thread_is_standard``): shared, delegated, or unclassifiable."""
    return bool(why_thread_is_standard(thread_id))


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
    why = "" if pinned == "full" else why_thread_is_standard(thread_id)
    if why:
        return AgentCommandAccess(
            "standard",
            f"{why} (an admin can opt it in with AGENT_COMMAND_ACCESS_THREADS)",
        )
    return AgentCommandAccess("full")
