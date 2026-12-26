"""Per-thread locking primitive shared by NymeriaAgent.

Extracted from ``NymeriaAgent``. The class is instantiated by the
agent's ``__init__`` (``self._thread_locks = ThreadLockManager()``)
and accessed by every external caller through ``agent._thread_locks``,
so the public interface to consumers is unchanged.

Uses ``threading.Lock`` (works across sync and async paths since
LangGraph releases the GIL during I/O). Tracks lock-holder metadata
for richer "queued" event info, and per-thread abort events for
cooperative cancellation.
"""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import contextmanager
from collections.abc import Iterator
from typing import Any, Dict, Optional

# Poll granularity for the async wait helpers below. The waits they serve are
# short by construction (a holder releasing at a sub-turn boundary), so a
# coarse interval costs little latency while keeping the loop free.
_ASYNC_WAIT_POLL_INTERVAL = 0.05

# Deletion invalidates requests authorized against the old thread, even if
# they do not reach lock admission until its owner row has been removed.
_EPOCH_LOCK = threading.RLock()
_THREAD_EPOCHS: Dict[str, int] = {}
_DELETING: set[str] = set()
THREAD_DELETED_MESSAGE = "This thread was deleted or is being deleted. Retry in a new thread."


def get_thread_epoch(thread_id: str) -> int:
    with _EPOCH_LOCK:
        return -1 if thread_id in _DELETING else _THREAD_EPOCHS.get(thread_id, 0)


@contextmanager
def thread_admission_guard(thread_id: str) -> Iterator[int]:
    """Keep the epoch snapshot and ownership claim atomic against deletion."""
    with _EPOCH_LOCK:
        yield get_thread_epoch(thread_id)


def thread_epoch_is_current(thread_id: str, epoch: int) -> bool:
    return epoch >= 0 and epoch == get_thread_epoch(thread_id)


def begin_thread_deletion(thread_id: str) -> None:
    with _EPOCH_LOCK:
        _THREAD_EPOCHS[thread_id] = _THREAD_EPOCHS.get(thread_id, 0) + 1
        _DELETING.add(thread_id)


def end_thread_deletion(thread_id: str) -> None:
    with _EPOCH_LOCK:
        _DELETING.discard(thread_id)


async def async_lock_acquire(
    lock: threading.Lock,
    timeout: float,
    poll_interval: float = _ASYNC_WAIT_POLL_INTERVAL,
) -> bool:
    """Bounded, cancellation-safe lock wait for async callers.

    Polls ``lock.acquire(blocking=False)`` between ``asyncio.sleep`` yields
    under a monotonic deadline instead of parking an executor thread on a
    blocking ``acquire()``. The thread-parking pattern
    (``wait_for(to_thread(lock.acquire))``) is unsafe: cancellation cannot
    interrupt a thread blocked inside ``Lock.acquire()``, so a timeout or a
    cancelled caller strands the worker thread, and when the holder later
    releases, the orphaned ``acquire()`` takes the lock with no coroutine left
    to release it (a permanent per-thread wedge). Polling makes that leak
    structurally impossible: cancellation lands in ``asyncio.sleep`` with the
    lock untaken, and no executor slot is ever consumed.

    Returns True if the lock was acquired, False on timeout.
    """
    deadline = time.monotonic() + timeout
    while True:
        if lock.acquire(blocking=False):
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(min(poll_interval, max(deadline - time.monotonic(), 0)))


async def async_event_wait(
    event: threading.Event,
    timeout: float,
    poll_interval: float = _ASYNC_WAIT_POLL_INTERVAL,
) -> bool:
    """Bounded wait for a ``threading.Event`` without occupying an executor.

    Same rationale as ``async_lock_acquire``: ``run_in_executor(None,
    event.wait, timeout)`` parks a scarce default-pool thread doing nothing
    for up to the full timeout. Polling ``is_set()`` keeps the wait free and
    cancellation-safe (an Event has no leak hazard, only the wasted slot).

    Returns True if the event was set, False on timeout.
    """
    deadline = time.monotonic() + timeout
    while True:
        if event.is_set():
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(min(poll_interval, max(deadline - time.monotonic(), 0)))


# The holders that run a turn; the others (a compaction, a prune, a delete)
# only keep one out.
_TURN_HOLDERS = frozenset({"user", "autonomous"})


class ThreadLockManager:
    """Per-thread locking to prevent concurrent access to the same conversation.

    Uses threading.Lock (works across both sync and async paths since
    LangGraph's graph invocations release the GIL during I/O).

    Also tracks lock holder metadata for richer "queued" event info.
    """

    def __init__(self):
        self._locks: Dict[str, threading.Lock] = {}
        self._lock_info: Dict[str, Dict[str, Any]] = {}
        self._abort_events: Dict[str, threading.Event] = {}
        self._turn_ended_at: Dict[str, float] = {}
        self._meta_lock = threading.Lock()

    def get_lock(self, thread_id: str) -> threading.Lock:
        """Get or create a lock for a specific thread_id."""
        with self._meta_lock:
            if thread_id not in self._locks:
                self._locks[thread_id] = threading.Lock()
            return self._locks[thread_id]

    def set_lock_info(self, thread_id: str, holder: str, task_id: Optional[str] = None):
        """Record who holds the lock and when it was acquired."""
        with self._meta_lock:
            self._lock_info[thread_id] = {
                "holder": holder,
                "task_id": task_id,
                "acquired_at": time.time(),
            }

    def clear_lock_info(self, thread_id: str):
        """Clear lock holder metadata, noting when a turn ended."""
        with self._meta_lock:
            info = self._lock_info.pop(thread_id, None)
            if info and info["holder"] in _TURN_HOLDERS:
                self._turn_ended_at[thread_id] = time.time()

    def turns_ended_since(self, since: float) -> set[str]:
        """Threads whose last turn, of any source, ended at or after ``since``.

        Epoch seconds, and this process only: a restart forgets.
        """
        with self._meta_lock:
            return {
                thread_id
                for thread_id, ended_at in self._turn_ended_at.items()
                if ended_at >= since
            }

    def get_abort_event(self, thread_id: str) -> threading.Event:
        """Get or create an abort event for a specific thread_id."""
        with self._meta_lock:
            if thread_id not in self._abort_events:
                self._abort_events[thread_id] = threading.Event()
            return self._abort_events[thread_id]

    def signal_abort(self, thread_id: str):
        """Signal the abort event for a thread, requesting cancellation."""
        with self._meta_lock:
            if thread_id not in self._abort_events:
                self._abort_events[thread_id] = threading.Event()
            self._abort_events[thread_id].set()

    def clear_abort(self, thread_id: str):
        """Clear the abort event so a new operation can start cleanly."""
        with self._meta_lock:
            if thread_id in self._abort_events:
                self._abort_events[thread_id].clear()

    def get_lock_info(self, thread_id: str) -> Optional[Dict[str, Any]]:
        """Get current lock holder info including held_seconds."""
        with self._meta_lock:
            info = self._lock_info.get(thread_id)
            if info:
                return {
                    **info,
                    "held_seconds": round(time.time() - info["acquired_at"], 1),
                }
            return None

    def is_thread_busy(self, thread_id: str) -> bool:
        """Non-blocking check whether a thread's lock is currently held."""
        lock = self.get_lock(thread_id)
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
            return False
        return True

    def active_locks(self) -> list[Dict[str, Any]]:
        """Snapshot of currently HELD locks with holder metadata.

        Serves ``GET /status/turns`` (the deploy-sync idle gate). A
        thread is listed only when its lock is actually held at read time
        (``locked()``, a pure read; NEVER the ``is_thread_busy``
        probe-acquire, which momentarily TAKES each free lock and can
        steal it from a real turn's concurrent non-blocking acquire,
        sending that turn into the queued-wait path against a holder that
        does not exist). Metadata left behind by a holder that skipped
        ``clear_lock_info`` cannot report phantom activity; the inverse (a
        held lock with no metadata) is still listed, because the held lock
        IS the activity signal. The read-then-read pair is deliberately
        unsynchronized: this is a monitoring snapshot, and a turn starting
        or ending mid-enumeration lands on the next poll.
        """
        with self._meta_lock:
            snapshot = list(self._locks.items())
        now = time.time()
        active: list[Dict[str, Any]] = []
        for thread_id, lock in snapshot:
            if not lock.locked():
                continue
            with self._meta_lock:
                info = dict(self._lock_info.get(thread_id) or {})
            acquired_at = info.get("acquired_at")
            active.append(
                {
                    "thread_id": thread_id,
                    "holder": info.get("holder") or "unknown",
                    "held_seconds": (
                        round(now - acquired_at, 1)
                        if isinstance(acquired_at, (int, float))
                        else None
                    ),
                }
            )
        return active
