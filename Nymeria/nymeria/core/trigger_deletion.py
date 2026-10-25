"""Trigger deletion, with the thread a trigger made for itself (#504).

A trigger created without a ``thread_id`` gets a throwaway ``trigger-<uuid>``
thread, and since #411 its ``create_todo`` fires land there. Deleting only
the trigger row left that thread behind: its TODOs stayed active (counting
toward ``MAX_TODOS``, nudged by the watchdog, scheduled ones still firing),
along with its checkpoints, config, schedule rows and owner row. Only the
thread-deletion cascade removes a thread for good, so a trigger that owns
its thread now takes the thread with it.

This is the ONE path every delete door uses (REST ``DELETE /triggers/{id}``,
the ``trigger_config(action="delete")`` tool, ``/triggers delete``), so
they agree on what a delete removes. "Owns its thread" is the exact shape
the manager mints (``trigger-<uuid4>``, ``is_owned_trigger_thread``; the REST
route used to key on the bare ``trigger-`` prefix, which also matched a thread
a user had named ``trigger-testing`` themselves), narrowed by a shared-thread
guard: a thread that another trigger (any user) still runs on is kept, which
is the data-loss case a ``PATCH thread_id`` re-point can set up. A bound
thread (a real chat thread the trigger was pointed at) is never touched.

Known, accepted window: the shared-thread check reads the stores without the
thread lock, so a re-point or a trigger create landing in the milliseconds
between that check and the cascade is deleted with the thread (the cascade's
own trigger sweep), and two concurrent deletes of two sharing triggers can
both keep the thread. The Docker worker's stale-store write (#249) is the
same hazard every trigger write already carries.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Collection, Dict, List, Optional

from .thread_deletion import ThreadDeletionBusy, ThreadDeletionResult, cascade_delete_thread
from .trigger_manager import is_owned_trigger_thread

if TYPE_CHECKING:
    from .agent import NymeriaAgent
    from .trigger_manager import TriggerManager
    from ..config.settings import Settings

logger = logging.getLogger(__name__)


@dataclass
class TriggerDeletionResult:
    """What one trigger delete removed. ``thread_deleted`` is True only when
    the trigger's own throwaway thread went through the cascade; otherwise
    ``thread_note`` says why the thread (owned or not) was left alone."""

    trigger_id: str
    thread_id: str
    executions_deleted: int = 0
    owned_thread: bool = False
    thread_deleted: bool = False
    thread_note: Optional[str] = None
    thread_deletion: Optional[ThreadDeletionResult] = None

    @property
    def todos_deleted(self) -> int:
        if self.thread_deletion is None:
            return 0
        return int(self.thread_deletion.deleted.get("todos_deleted", 0))

    def model_dump(self) -> Dict[str, Any]:
        return {
            "status": "ok",
            "trigger_id": self.trigger_id,
            "deleted": True,
            "thread_id": self.thread_id,
            "owned_thread": self.owned_thread,
            "thread_deleted": self.thread_deleted,
            "thread_note": self.thread_note,
            "executions_deleted": self.executions_deleted,
            "thread_deletion": (
                self.thread_deletion.model_dump() if self.thread_deletion is not None else None
            ),
        }

    def summary(self) -> str:
        """One sentence for the tool and slash-command doors."""
        if self.thread_deleted:
            todos = self.todos_deleted
            todo_part = f"{todos} TODO{'s' if todos != 1 else ''} removed"
            return (
                f"Trigger {self.trigger_id} deleted, with its own thread "
                f"{self.thread_id} ({todo_part})."
            )
        if self.thread_note:
            return f"Trigger {self.trigger_id} deleted. {self.thread_note}"
        return f"Trigger {self.trigger_id} deleted."


def other_triggers_on_thread(
    manager: "TriggerManager", thread_id: str, *, exclude_id: str
) -> List[str]:
    """Ids of every trigger (any user) still bound to ``thread_id``."""
    others: List[str] = []
    for owner_id in manager.get_all_users_with_triggers():
        for trigger in manager.get_triggers(owner_id):
            if trigger.thread_id == thread_id and trigger.id != exclude_id:
                others.append(trigger.id)
    return others


def delete_trigger_with_owned_thread(
    agent: Optional["NymeriaAgent"],
    settings: "Settings",
    manager: "TriggerManager",
    user_id: str,
    trigger_id: str,
    *,
    calling_thread_ids: Optional[Collection[str]] = None,
    origin_client_id: str = "",
    lock_timeout_seconds: float = 10.0,
) -> Optional[TriggerDeletionResult]:
    """Delete ``trigger_id`` and, when it owns its thread, that thread too.

    Returns None when the trigger does not exist. The trigger row and its
    execution log are always removed first; the thread cleanup is best
    effort after that and reports through ``thread_note`` when it is
    skipped or fails. Synchronous (the cascade takes the thread lock):
    async callers run it off the event loop.

    ``calling_thread_ids`` are the threads whose TURN is making this call (a
    tool call's own thread, plus the parent a dream shadow turn acts for).
    A delete issued from inside the owned thread cannot cascade: the cascade
    would abort the very turn making the call and then wait on the lock that
    turn holds, so the thread is kept and the note says to delete it after.
    """
    trigger = manager.get_trigger(user_id, trigger_id)
    if trigger is None or not manager.delete_trigger(user_id, trigger_id):
        return None
    executions_deleted = int(manager.delete_executions_for_triggers(user_id, [trigger_id]) or 0)
    thread_id = trigger.thread_id or ""
    result = TriggerDeletionResult(
        trigger_id=trigger_id, thread_id=thread_id, executions_deleted=executions_deleted
    )
    if not is_owned_trigger_thread(thread_id):
        return result

    others = other_triggers_on_thread(manager, thread_id, exclude_id=trigger_id)
    if others:
        result.thread_note = (
            f"Thread {thread_id} is kept: trigger(s) {', '.join(sorted(others))} still run there."
        )
        return result
    result.owned_thread = True

    if calling_thread_ids and thread_id in calling_thread_ids:
        result.thread_note = (
            f"Thread {thread_id} is kept because this delete ran inside it (its "
            "turn holds the thread lock). Delete the thread once this turn ends "
            "(DELETE /threads/{id} or /thread delete; it shows as a recovered "
            "thread in the default thread list until then)."
        )
        return result
    if agent is None:
        result.thread_note = (
            f"Thread {thread_id} is kept: no agent is available here for the "
            "thread cleanup. Delete the thread separately."
        )
        return result

    try:
        deletion = cascade_delete_thread(
            agent, settings, user_id, thread_id, lock_timeout_seconds=lock_timeout_seconds
        )
    except ThreadDeletionBusy as exc:
        result.thread_note = f"Thread {thread_id} is kept: {exc}"
        return result
    except Exception as exc:  # noqa: BLE001 - the trigger is gone; report, never raise
        logger.warning(
            "Owned thread %s cleanup failed after deleting trigger %s",
            thread_id, trigger_id, exc_info=True,
        )
        result.thread_note = (
            f"Thread {thread_id} cleanup failed ({type(exc).__name__}: {exc}). "
            "Delete the thread separately."
        )
        return result

    result.thread_deleted = True
    result.thread_deletion = deletion
    try:
        from .event_bus import publish_sync_event

        publish_sync_event(
            event_type="thread_deleted",
            thread_id=thread_id,
            user_id=user_id,
            data={},
            origin_client_id=origin_client_id,
        )
    except Exception as exc:  # noqa: BLE001 - a missed sync event is not a failed delete
        logger.warning("thread_deleted publish failed for %s: %s", thread_id, exc)
    logger.info(
        "Trigger %s deleted with its own thread %s: %s", trigger_id, thread_id, deletion.deleted
    )
    return result
