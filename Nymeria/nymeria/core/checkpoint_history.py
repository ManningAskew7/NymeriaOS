"""Checkpoint-history access that never materializes a thread's chain.

LangGraph's ``Pregel.get_state_history`` wraps ``checkpointer.list(...)`` in
``list(...)`` (``langgraph/pregel/main.py``), so every checkpoint of the
thread is deserialized into RAM before the first snapshot is yielded, and
each checkpoint is a full copy of the whole ``messages`` channel. On a long
un-compacted thread with pasted images the chain runs to gigabytes: measured
2026-11-03 on one long-running thread, 156 checkpoints x 14.5 MB, 1.86 GB
live on the FIRST snapshot, OOM-killing the 1280m container on every
``/history`` fetch (the web client fetches history on thread open).

:func:`message_first_seen_timestamps` answers "when was each message
created" without reading a single checkpoint blob: the per-step ``writes``
rows hold only the messages ADDED at each step (kilobytes to a few megabytes
per thread), and every checkpoint id is a uuid6 minted at the instant the
checkpoint was stamped, so the id is a free timestamp. It is the ``/history``
timestamp source; ``agent_history.build_message_timestamp_map`` keeps the old
chain walk only as the fallback for stores this module cannot read.

The raw SQL per backend follows the ``checkpoint_cleanup`` / ``thread_branch``
precedent: LangGraph exposes no read API that skips the blob column.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Iterator, Optional, Tuple

from .checkpoint_sql import postgres_table_exists, sqlite_table_exists

logger = logging.getLogger(__name__)

# uuid v1/v6 timestamps count 100 ns ticks from the Gregorian reform date.
_UUID_EPOCH = datetime(1582, 10, 15, tzinfo=timezone.utc)
_MESSAGES_CHANNEL = "messages"


def uuid6_timestamp(checkpoint_id: Any) -> Optional[str]:
    """ISO-8601 UTC creation time embedded in a LangGraph checkpoint id, or None.

    LangGraph mints checkpoint ids with ``uuid6()`` at the same instant it
    stamps the checkpoint's ``ts`` (measured 34 us apart on a production
    store), so the id carries the time with no blob decode. Anything that is
    not a version-6 UUID yields None: a guessed time is worse than none.
    """
    try:
        parsed = uuid.UUID(str(checkpoint_id))
    except (ValueError, TypeError, AttributeError):
        return None
    if parsed.version != 6:
        return None
    # v6 layout: time_high (32) | time_mid (16) | version (4) | time_low (12).
    ticks = ((parsed.int >> 80) << 12) | ((parsed.int >> 64) & 0x0FFF)
    try:
        return (_UUID_EPOCH + timedelta(microseconds=ticks // 10)).isoformat()
    except OverflowError:
        return None


def unwrap_checkpointer(checkpointer: Any) -> Any:
    """The sync saver behind ``checkpointer``.

    ``AsyncCheckpointSaverWrapper`` (``vendor/react_agent/graph.py``) keeps
    the real saver as ``_saver``; anything else is returned as is.
    """
    inner = getattr(checkpointer, "_saver", None)
    return inner if inner is not None else checkpointer


class _RawCheckpointRows:
    """Backend-specific reads of the two LangGraph tables, blob column untouched."""

    def checkpoint_links(self, thread_id: str) -> Iterator[Tuple[str, Optional[str]]]:
        """``(checkpoint_id, parent_checkpoint_id)`` of the root namespace, oldest first."""
        raise NotImplementedError

    def message_writes(self, thread_id: str) -> Iterator[Tuple[str, Optional[str], Any]]:
        """``(checkpoint_id, type, blob)`` of every messages-channel write, oldest first."""
        raise NotImplementedError


class _SqliteRows(_RawCheckpointRows):
    def __init__(self, saver: Any) -> None:
        self._saver = saver

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        # A separate read connection keeps the saver's lock free for turns
        # while the scan runs (WAL readers never block writers). An in-memory
        # database has no path and is read on the saver's own connection
        # under its lock (tests).
        with self._saver.lock:
            row = self._saver.conn.execute("PRAGMA database_list").fetchone()
        path = row[2] if row else ""
        if not path:
            with self._saver.lock:
                yield self._saver.conn
            return
        with closing(sqlite3.connect(path, timeout=5.0)) as conn:
            yield conn

    def checkpoint_links(self, thread_id: str) -> Iterator[Tuple[str, Optional[str]]]:
        with self._connection() as conn:
            if not sqlite_table_exists(conn, "checkpoints"):
                return
            cur = conn.execute(
                "SELECT checkpoint_id, parent_checkpoint_id FROM checkpoints "
                "WHERE thread_id = ? AND checkpoint_ns = '' ORDER BY checkpoint_id ASC",
                (thread_id,),
            )
            for checkpoint_id, parent_id in cur:
                yield str(checkpoint_id), (str(parent_id) if parent_id else None)

    def message_writes(self, thread_id: str) -> Iterator[Tuple[str, Optional[str], Any]]:
        with self._connection() as conn:
            if not sqlite_table_exists(conn, "writes"):
                return
            cur = conn.execute(
                "SELECT checkpoint_id, type, value FROM writes "
                "WHERE thread_id = ? AND checkpoint_ns = '' AND channel = ? "
                "ORDER BY checkpoint_id ASC, task_id ASC, idx ASC",
                (thread_id, _MESSAGES_CHANNEL),
            )
            for checkpoint_id, type_, value in cur:
                yield str(checkpoint_id), type_, value


class _PostgresRows(_RawCheckpointRows):
    def __init__(self, saver: Any) -> None:
        self._saver = saver

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        # ``saver.conn`` is a psycopg_pool.ConnectionPool (the shared pool the
        # graph factory builds) or a single psycopg connection, the two shapes
        # ``PostgresSaver._cursor`` accepts; a pooled connection leaves the
        # saver's lock free, a single connection shares it.
        conn: Any = self._saver.conn
        connection_cm: Any = getattr(conn, "connection", None)
        if callable(connection_cm):
            pooled_cm: Any = connection_cm()
            with pooled_cm as pooled:
                with pooled.cursor() as cur:
                    yield cur
            return
        with self._saver.lock, conn.cursor() as cur:
            yield cur

    def checkpoint_links(self, thread_id: str) -> Iterator[Tuple[str, Optional[str]]]:
        with self._cursor() as cur:
            if not postgres_table_exists(cur, "checkpoints"):
                return
            cur.execute(
                "SELECT checkpoint_id, parent_checkpoint_id FROM checkpoints "
                "WHERE thread_id = %s AND checkpoint_ns = '' ORDER BY checkpoint_id ASC",
                (thread_id,),
            )
            for checkpoint_id, parent_id in cur:
                yield str(checkpoint_id), (str(parent_id) if parent_id else None)

    def message_writes(self, thread_id: str) -> Iterator[Tuple[str, Optional[str], Any]]:
        with self._cursor() as cur:
            if not postgres_table_exists(cur, "checkpoint_writes"):
                return
            cur.execute(
                "SELECT checkpoint_id, type, blob FROM checkpoint_writes "
                "WHERE thread_id = %s AND checkpoint_ns = '' AND channel = %s "
                "ORDER BY checkpoint_id ASC, task_id ASC, idx ASC",
                (thread_id, _MESSAGES_CHANNEL),
            )
            for checkpoint_id, type_, blob in cur:
                if isinstance(blob, memoryview):
                    blob = blob.tobytes()
                yield str(checkpoint_id), type_, blob


def raw_checkpoint_rows(checkpointer: Any) -> Optional[_RawCheckpointRows]:
    """Raw row access for ``checkpointer``, or None for a store this cannot read.

    Covers the two persistent savers Nymeria builds (``vendor/react_agent/graph.py``),
    wrapped or not. In-memory savers and test fakes get None, which sends the
    caller to the chain walk.
    """
    saver = unwrap_checkpointer(checkpointer)
    if saver is None:
        return None
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver
    except ImportError:  # pragma: no cover - the sqlite saver is a hard dependency
        SqliteSaver = None  # type: ignore[assignment,misc]
    if SqliteSaver is not None and isinstance(saver, SqliteSaver):
        return _SqliteRows(saver)
    # psycopg is optional (slim installs lack it), so the Postgres saver class
    # is not importable everywhere: match it by name. ``conn`` (connection or
    # pool), ``serde`` and ``lock`` are the surface used, which the fake in
    # tests mirrors.
    if type(saver).__name__ == "PostgresSaver" and hasattr(saver, "conn"):
        return _PostgresRows(saver)
    return None


def _serde_for(saver: Any) -> Any:
    serde = getattr(saver, "serde", None)
    if serde is not None and hasattr(serde, "loads_typed"):
        return serde
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    return JsonPlusSerializer()


def message_first_seen_checkpoints(
    rows: _RawCheckpointRows,
    serde: Any,
    thread_id: str,
    target_ids: Optional[Iterable[str]] = None,
) -> Optional[Dict[str, str]]:
    """Map message id -> id of the first checkpoint whose state holds the message.

    Semantics match the chain walk this replaces: a message written while
    checkpoint X was being processed first appears in the state of X's oldest
    child, so the child is the answer (a write whose checkpoint has no child
    yet is still in flight and gets nothing, as the walk never saw it either).
    Target ids no surviving write mentions (their writes were pruned by a
    compaction) map to the thread's oldest surviving checkpoint, where the
    walk would first meet them too. With no ``target_ids`` every message found
    in the writes is mapped.

    Returns None when the thread has no decodable messages write at all:
    nothing to go on, the caller decides what to walk. Undecodable rows are
    skipped individually.
    """
    wanted = {str(mid) for mid in target_ids} if target_ids else None
    first_write: Dict[str, str] = {}
    decoded_any = False
    for checkpoint_id, type_, blob in rows.message_writes(thread_id):
        try:
            value = serde.loads_typed((type_, blob))
        except Exception:
            logger.debug(
                "[Timestamps] Skipped an undecodable messages write for thread %s at checkpoint %s",
                thread_id,
                checkpoint_id,
                exc_info=True,
            )
            continue
        decoded_any = True
        for msg in value if isinstance(value, (list, tuple)) else (value,):
            mid = getattr(msg, "id", None)
            if not mid:
                continue
            mid = str(mid)
            if wanted is not None and mid not in wanted:
                continue
            first_write.setdefault(mid, checkpoint_id)  # ascending: first seen is oldest
    if not decoded_any:
        return None

    oldest_child: Dict[str, str] = {}
    oldest_checkpoint: Optional[str] = None
    for checkpoint_id, parent_id in rows.checkpoint_links(thread_id):
        if oldest_checkpoint is None:
            oldest_checkpoint = checkpoint_id
        if parent_id:
            oldest_child.setdefault(parent_id, checkpoint_id)

    resolved: Dict[str, str] = {}
    for mid, write_checkpoint in first_write.items():
        child = oldest_child.get(write_checkpoint)
        if child:
            resolved[mid] = child
    if wanted and oldest_checkpoint:
        for mid in wanted:
            if mid not in first_write:
                resolved[mid] = oldest_checkpoint
    return resolved


def message_first_seen_timestamps(
    checkpointer: Any,
    thread_id: str,
    target_ids: Optional[Iterable[str]] = None,
) -> Optional[Dict[str, str]]:
    """Map message id -> ISO creation time, from writes rows and uuid6 ids only.

    None when ``checkpointer`` is not a store this module can read or the
    thread has no decodable messages write; an empty map when no resolved
    checkpoint id carries a uuid6 time. Either way the caller falls back to
    the chain walk. A partial map (some ids unresolved) is final: those ids
    are in flight or predate the surviving chain, and the walk would do no
    better.
    """
    rows = raw_checkpoint_rows(checkpointer)
    if rows is None:
        return None
    checkpoints = message_first_seen_checkpoints(
        rows, _serde_for(unwrap_checkpointer(checkpointer)), thread_id, target_ids
    )
    if checkpoints is None:
        return None
    timestamps: Dict[str, str] = {}
    for mid, checkpoint_id in checkpoints.items():
        ts = uuid6_timestamp(checkpoint_id)
        if ts:
            timestamps[mid] = ts
    return timestamps
