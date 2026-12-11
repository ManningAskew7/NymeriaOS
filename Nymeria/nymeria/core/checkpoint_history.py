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
created" without reading the chain: the per-step ``writes`` rows hold only
the messages ADDED at each step (kilobytes to tens of megabytes per thread),
and every checkpoint id is a uuid6 minted at the instant the checkpoint was
stamped, so the id is a free timestamp. It is the ``/history`` timestamp
source; ``agent_history.build_message_timestamp_map`` keeps the chain walk
only as the fallback for stores this module cannot read, and that walk now
streams too. No checkpoint blob is read unless a write lost its message id
(see :func:`message_first_seen_checkpoints`); each such write then costs one
checkpoint decode, once per process. SQLite streams the writes rows;
psycopg's client-side cursor holds a thread's whole result at once, about one
copy of the conversation, which is what bounds the Postgres path.

:func:`iter_thread_states` / :func:`aiter_thread_states` serve the callers
that genuinely need per-checkpoint state (rewind, the compaction fallbacks,
message-index branching): one ``list(limit=1, before=...)`` query per
checkpoint, so one checkpoint is in memory at a time on every backend
(``PostgresSaver.list`` fetches all its rows before yielding) and the saver's
lock is never held across a suspension (``SqliteSaver.list`` takes it inside
its generator; a turn's pre-flight takes the same lock synchronously on the
event loop, so holding it across an ``await`` would freeze the process).

The raw SQL per backend follows the ``checkpoint_cleanup`` / ``thread_branch``
precedent: LangGraph exposes no read API that skips the blob column.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import sqlite3
import threading
import uuid
from collections import OrderedDict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    AsyncGenerator,
    Callable,
    Dict,
    FrozenSet,
    Generator,
    Iterable,
    Iterator,
    List,
    Optional,
    Set,
    Tuple,
)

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


def uuid6_floor(timestamp: float) -> str:
    """The smallest version-6 UUID string minted at ``timestamp`` (epoch seconds).

    The inverse of ``uuid6_timestamp``. Version-6 ids sort by creation time
    as plain strings, so ``checkpoint_id >= uuid6_floor(t)`` selects exactly
    the checkpoints written at or after ``t``, in SQL, with no decode. The
    fourth group is ``8000``: the RFC 4122 variant with a zero clock
    sequence, the lowest value a real id can carry there.
    """
    delta = datetime.fromtimestamp(timestamp, tz=timezone.utc) - _UUID_EPOCH
    ticks = max(
        0, (delta.days * 86_400 + delta.seconds) * 10_000_000 + delta.microseconds * 10
    )
    return (
        f"{(ticks >> 28) & 0xFFFFFFFF:08x}-{(ticks >> 12) & 0xFFFF:04x}"
        f"-6{ticks & 0x0FFF:03x}-8000-000000000000"
    )


def unwrap_checkpointer(checkpointer: Any) -> Any:
    """The sync saver behind ``checkpointer``.

    ``AsyncCheckpointSaverWrapper`` (``vendor/react_agent/graph.py``) keeps
    the real saver as ``_saver``; anything else is returned as is.
    """
    inner = getattr(checkpointer, "_saver", None)
    return inner if inner is not None else checkpointer


# A checkpoint's place in the chain: ``(checkpoint_id, parent_checkpoint_id)``.
# Only those two columns are ever read from ``checkpoints``: SQLite reads a
# row's columns in order, so selecting anything stored AFTER the blob (the
# ``metadata`` column) drags the whole blob off disk (measured: 5.8 s instead
# of 0.24 s on the 156 x 14.5 MB thread).
CheckpointLink = Tuple[str, Optional[str]]


class _RawCheckpointRows:
    """Backend-specific reads of the two LangGraph tables, blob column untouched."""

    def checkpoint_links(self, thread_id: str) -> Iterator[CheckpointLink]:
        """Links of the root namespace, oldest first."""
        raise NotImplementedError

    def message_writes(self, thread_id: str) -> Iterator[Tuple[str, Optional[str], Any]]:
        """``(checkpoint_id, type, blob)`` of every messages-channel write, oldest first."""
        raise NotImplementedError

    def chain_bounds(self, thread_id: str) -> Optional[Tuple[str, str]]:
        """``(oldest, newest)`` checkpoint id of the root namespace, no blob read."""
        raise NotImplementedError

    def newest_checkpoints(self, floor_id: str) -> List[Tuple[str, str]]:
        """``(thread_id, newest checkpoint id)`` for every thread whose root
        namespace has a checkpoint at or after ``floor_id`` (``uuid6_floor``).
        One pass over ids, no blob read, every thread in the store."""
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

    def checkpoint_links(self, thread_id: str) -> Iterator[CheckpointLink]:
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

    def chain_bounds(self, thread_id: str) -> Optional[Tuple[str, str]]:
        with self._connection() as conn:
            if not sqlite_table_exists(conn, "checkpoints"):
                return None
            row = conn.execute(
                "SELECT MIN(checkpoint_id), MAX(checkpoint_id) FROM checkpoints "
                "WHERE thread_id = ? AND checkpoint_ns = ''",
                (thread_id,),
            ).fetchone()
            return (str(row[0]), str(row[1])) if row and row[0] else None

    def newest_checkpoints(self, floor_id: str) -> List[Tuple[str, str]]:
        with self._connection() as conn:
            if not sqlite_table_exists(conn, "checkpoints"):
                return []
            rows = conn.execute(
                "SELECT thread_id, MAX(checkpoint_id) FROM checkpoints "
                "WHERE checkpoint_ns = '' AND checkpoint_id >= ? "
                "GROUP BY thread_id",
                (floor_id,),
            ).fetchall()
            return [(str(row[0]), str(row[1])) for row in rows]


def _tuple_row_kwargs() -> Dict[str, Any]:
    try:
        from psycopg.rows import tuple_row  # type: ignore[import-untyped]
    except ImportError:  # the test environment has no psycopg; fakes return tuples
        return {}
    return {"row_factory": tuple_row}


class _PostgresRows(_RawCheckpointRows):
    def __init__(self, saver: Any) -> None:
        self._saver = saver

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        # ``saver.conn`` is a psycopg_pool.ConnectionPool (the shared pool the
        # graph factory builds) or a single psycopg connection, the two shapes
        # ``PostgresSaver._cursor`` accepts; a pooled connection leaves the
        # saver's lock free, a single connection shares it. Rows come back
        # as tuples whatever row factory the connection carries.
        conn: Any = self._saver.conn
        connection_cm: Any = getattr(conn, "connection", None)
        if callable(connection_cm):
            pooled_cm: Any = connection_cm()
            with pooled_cm as pooled:
                with pooled.cursor(**_tuple_row_kwargs()) as cur:
                    yield cur
            return
        with self._saver.lock, conn.cursor(**_tuple_row_kwargs()) as cur:
            yield cur

    def checkpoint_links(self, thread_id: str) -> Iterator[CheckpointLink]:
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
                yield str(checkpoint_id), type_, blob

    def chain_bounds(self, thread_id: str) -> Optional[Tuple[str, str]]:
        with self._cursor() as cur:
            if not postgres_table_exists(cur, "checkpoints"):
                return None
            cur.execute(
                "SELECT MIN(checkpoint_id), MAX(checkpoint_id) FROM checkpoints "
                "WHERE thread_id = %s AND checkpoint_ns = ''",
                (thread_id,),
            )
            row = cur.fetchone()
            return (str(row[0]), str(row[1])) if row and row[0] else None

    def newest_checkpoints(self, floor_id: str) -> List[Tuple[str, str]]:
        with self._cursor() as cur:
            if not postgres_table_exists(cur, "checkpoints"):
                return []
            cur.execute(
                "SELECT thread_id, MAX(checkpoint_id) FROM checkpoints "
                "WHERE checkpoint_ns = '' AND checkpoint_id >= %s "
                "GROUP BY thread_id",
                (floor_id,),
            )
            return [(str(row[0]), str(row[1])) for row in cur.fetchall()]


def _is_sync_sqlite_saver(saver: Any) -> bool:
    from langgraph.checkpoint.sqlite import SqliteSaver

    return isinstance(saver, SqliteSaver)


def raw_checkpoint_rows(checkpointer: Any) -> Optional[_RawCheckpointRows]:
    """Raw row access for ``checkpointer``, or None for a store this cannot read.

    Covers the two persistent savers Nymeria builds (``vendor/react_agent/graph.py``),
    wrapped or not. In-memory savers and test fakes get None, which sends the
    caller to the chain walk.
    """
    saver = unwrap_checkpointer(checkpointer)
    if saver is None:
        return None
    if _is_sync_sqlite_saver(saver):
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


StateIdsOf = Callable[[str], FrozenSet[str]]


def _state_ids_reader(saver: Any, thread_id: str) -> StateIdsOf:
    """Message ids held by one checkpoint's state, decoded through the saver.

    Used only for the residue cases (fork points, writes that lost their
    message id), one targeted checkpoint at a time. A checkpoint never
    changes, so a decode is kept across calls (:data:`timestamp_cache`); a
    live turn misses the timestamp memo every step, and each decode holds the
    SQLite saver's lock against that turn. An unreadable checkpoint reads as
    empty for this call only, so a transient failure is not remembered.
    """
    unreadable: Set[str] = set()

    def state_ids_of(checkpoint_id: str) -> FrozenSet[str]:
        cached = timestamp_cache.get_state_ids(thread_id, checkpoint_id)
        if cached is not None:
            return cached
        if checkpoint_id in unreadable:
            return frozenset()
        try:
            tup = saver.get_tuple(
                {"configurable": {"thread_id": thread_id, "checkpoint_ns": "", "checkpoint_id": checkpoint_id}}
            )
            messages = ((getattr(tup, "checkpoint", None) or {}).get("channel_values") or {}).get(
                _MESSAGES_CHANNEL, []
            )
            ids = frozenset(str(m.id) for m in messages if getattr(m, "id", None))
        except Exception:
            logger.debug(
                "[Timestamps] Could not read checkpoint %s of thread %s", checkpoint_id, thread_id, exc_info=True
            )
            unreadable.add(checkpoint_id)
            return frozenset()
        timestamp_cache.put_state_ids(thread_id, checkpoint_id, ids)
        return ids

    return state_ids_of


def message_first_seen_checkpoints(
    rows: _RawCheckpointRows,
    serde: Any,
    thread_id: str,
    target_ids: Optional[Iterable[str]] = None,
    *,
    state_ids_of: Optional[StateIdsOf] = None,
) -> Optional[Dict[str, str]]:
    """Map message id -> id of the first checkpoint whose state holds the message.

    Semantics match the chain walk this replaces, case by case:

    - A message written while checkpoint X was being processed first appears
      in the state of X's child. At a fork (two children, a rewind) the child
      that actually holds it wins, read through ``state_ids_of``; without a
      reader, the oldest child.
    - A write whose checkpoint X is still the newest (no child yet) is in
      flight: no answer, the walk never saw it either.
    - A write can carry a message with no id (an "anonymous" write) two ways.
      ``update_state`` stores its write BEFORE the reducer assigns the id, so
      an id-less insert always does. A node's write is serialized on a
      background thread racing the same reducer, so an id-less message can
      lose that race, more often the larger it is (reproduced 2026-11-06;
      #513 removes the cause). An unresolved target id is looked for in the
      children of the anonymous writes' checkpoints (oldest first, each
      decoded once through ``state_ids_of``), which is where such a message
      first appears.
    - A write whose checkpoint X is gone (a compaction pruned the chain under
      a kept message) and a target id nothing above explains both predate
      the surviving chain: they map to the thread's oldest surviving
      checkpoint, where the walk first met them too.

    With no ``target_ids`` every message found in the writes is mapped.
    Returns None when the thread has no decodable messages write at all:
    nothing to go on, the caller decides what to walk. Undecodable rows are
    skipped individually.
    """
    wanted = {str(mid) for mid in target_ids} if target_ids else None
    first_write: Dict[str, str] = {}
    anonymous_writes: List[str] = []  # checkpoints whose write carried an id-less message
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
                if getattr(msg, "content", None) is not None and checkpoint_id not in anonymous_writes:
                    anonymous_writes.append(checkpoint_id)
                continue
            mid = str(mid)
            if wanted is not None and mid not in wanted:
                continue
            first_write.setdefault(mid, checkpoint_id)  # ascending: first seen is oldest
    if not decoded_any:
        return None

    links: List[CheckpointLink] = list(rows.checkpoint_links(thread_id))
    present = {checkpoint_id for checkpoint_id, _ in links}
    children: Dict[str, List[str]] = {}
    for checkpoint_id, parent_id in links:
        if parent_id:
            children.setdefault(parent_id, []).append(checkpoint_id)  # ascending: oldest first
    oldest_checkpoint = links[0][0] if links else None

    resolved: Dict[str, str] = {}
    unresolved: Set[str] = set()
    for mid, write_checkpoint in first_write.items():
        if write_checkpoint not in present:
            unresolved.add(mid)  # the chain under this message was pruned
            continue
        kids = children.get(write_checkpoint)
        if not kids:
            continue  # in flight
        chosen = kids[0]
        if len(kids) > 1 and state_ids_of is not None:
            chosen = next((kid for kid in kids if mid in state_ids_of(kid)), kids[0])
        resolved[mid] = chosen
    if wanted:
        unresolved.update(mid for mid in wanted if mid not in first_write)

    if unresolved and state_ids_of is not None:
        for write_checkpoint in anonymous_writes:
            for child in children.get(write_checkpoint, ()):
                if not unresolved:
                    break
                hit = unresolved & state_ids_of(child)
                for mid in hit:
                    resolved[mid] = child
                unresolved -= hit
    if unresolved and oldest_checkpoint:
        for mid in unresolved:
            resolved[mid] = oldest_checkpoint
    return resolved


class _TimestampCache:
    """Per-thread memo of the resolved map, plus decoded checkpoint id sets.

    The web client polls ``/history`` every 5 s while a thread is open; a
    chatty thread's writes scan costs about a second (18k rows on one
    long-running thread), so between state changes the answer is reused. It is valid
    while both ends of the chain are unchanged: every state change (a step,
    ``update_state``, a compaction, a rewind fork) mints a newer checkpoint,
    and a prune mints nothing but moves the oldest one, which changes what
    the kept messages resolve to.

    The id sets need no invalidation at all: a checkpoint is immutable. They
    are bounded in entries (128 states of a thousand messages is about 15 MB),
    and a thread with more id-less writes than that just decodes again.
    """

    def __init__(self, maxsize: int = 256, max_state_ids: int = 128) -> None:
        self._lock = threading.Lock()
        self._maxsize = maxsize
        self._max_state_ids = max_state_ids
        self._entries: "OrderedDict[str, Tuple[Tuple[str, str], FrozenSet[str], Dict[str, str]]]" = OrderedDict()
        self._state_ids: "OrderedDict[Tuple[str, str], FrozenSet[str]]" = OrderedDict()

    def get(self, thread_id: str, bounds: Tuple[str, str], wanted: FrozenSet[str]) -> Optional[Dict[str, str]]:
        with self._lock:
            entry = self._entries.get(thread_id)
            if entry is None or entry[0] != bounds or entry[1] != wanted:
                return None
            self._entries.move_to_end(thread_id)
            return dict(entry[2])

    def put(self, thread_id: str, bounds: Tuple[str, str], wanted: FrozenSet[str], value: Dict[str, str]) -> None:
        with self._lock:
            self._entries[thread_id] = (bounds, wanted, dict(value))
            self._entries.move_to_end(thread_id)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def get_state_ids(self, thread_id: str, checkpoint_id: str) -> Optional[FrozenSet[str]]:
        key = (thread_id, checkpoint_id)
        with self._lock:
            ids = self._state_ids.get(key)
            if ids is not None:
                self._state_ids.move_to_end(key)
            return ids

    def put_state_ids(self, thread_id: str, checkpoint_id: str, ids: FrozenSet[str]) -> None:
        key = (thread_id, checkpoint_id)
        with self._lock:
            self._state_ids[key] = ids
            self._state_ids.move_to_end(key)
            while len(self._state_ids) > self._max_state_ids:
                self._state_ids.popitem(last=False)

    def clear_timestamps(self) -> None:
        with self._lock:
            self._entries.clear()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._state_ids.clear()


timestamp_cache = _TimestampCache()


def message_first_seen_timestamps(
    checkpointer: Any,
    thread_id: str,
    target_ids: Optional[Iterable[str]] = None,
) -> Optional[Dict[str, str]]:
    """Map message id -> ISO creation time, from writes rows and uuid6 ids.

    None when ``checkpointer`` is not a store this module can read or the
    thread has no decodable messages write; an empty map when no resolved
    checkpoint id carries a uuid6 time. Either way the caller falls back to
    the chain walk. A partial map (some ids unresolved) is final: those ids
    are in flight, and the walk would do no better.
    """
    rows = raw_checkpoint_rows(checkpointer)
    if rows is None:
        return None
    saver = unwrap_checkpointer(checkpointer)
    wanted = frozenset(str(mid) for mid in target_ids) if target_ids else frozenset()
    bounds = rows.chain_bounds(thread_id)
    if bounds:
        cached = timestamp_cache.get(thread_id, bounds, wanted)
        if cached is not None:
            return cached
    checkpoints = message_first_seen_checkpoints(
        rows,
        _serde_for(saver),
        thread_id,
        target_ids,
        state_ids_of=_state_ids_reader(saver, thread_id),
    )
    if checkpoints is None:
        return None
    timestamps: Dict[str, str] = {}
    for mid, checkpoint_id in checkpoints.items():
        ts = uuid6_timestamp(checkpoint_id)
        if ts:
            timestamps[mid] = ts
    if bounds and timestamps:
        timestamp_cache.put(thread_id, bounds, wanted, timestamps)
    return timestamps


# ---------------------------------------------------------------------------
# Lazy chain iteration for the callers that need per-checkpoint state
# ---------------------------------------------------------------------------


@dataclass
class CheckpointState:
    """The slice of LangGraph's ``StateSnapshot`` the chain readers use.

    Built from one ``CheckpointTuple``: ``values`` are the checkpoint's
    channel values (``messages`` among them), ``config`` carries the
    checkpoint id, ``created_at`` is the checkpoint's ``ts``.
    """

    values: Dict[str, Any]
    config: Dict[str, Any]
    created_at: Optional[str]


def _state_from_tuple(tup: Any) -> CheckpointState:
    checkpoint = getattr(tup, "checkpoint", None) or {}
    return CheckpointState(
        values=dict(checkpoint.get("channel_values") or {}),
        config=dict(getattr(tup, "config", None) or {}),
        created_at=checkpoint.get("ts"),
    )


def _list_config(thread_id: str) -> Dict[str, Any]:
    # ``checkpoint_ns`` is load-bearing: without it the SQLite list query
    # cannot serve ORDER BY from the primary key and sorts the whole table
    # through a temp b-tree (12 s to the first row on a 2 GB store).
    return {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}


def config_thread_id(config: Any) -> str:
    """The thread id a LangGraph run config addresses; raises when absent."""
    configurable = (config or {}).get("configurable") if isinstance(config, dict) else None
    thread_id = (configurable or {}).get("thread_id")
    if not thread_id:
        raise ValueError("config carries no thread_id")
    return str(thread_id)


def _close_quietly(iterator: Any) -> None:
    close = getattr(iterator, "close", None)
    if callable(close):
        close()


def _next_older(lister: Any, thread_id: str, before: Optional[Dict[str, Any]]) -> Any:
    """The newest checkpoint tuple older than ``before`` (or the newest of all).

    One complete ``list(limit=1)`` call: the saver's generator is consumed and
    closed before this returns, so its lock is released.
    """
    gen = lister(_list_config(thread_id), before=before, limit=1)
    try:
        return next(iter(gen), None)
    finally:
        _close_quietly(gen)


async def _anext_older(alister: Any, thread_id: str, before: Optional[Dict[str, Any]]) -> Any:
    agen: Any = alister(_list_config(thread_id), before=before, limit=1)
    try:
        async for tup in agen:
            return tup
        return None
    finally:
        await agen.aclose()


def iter_thread_states(
    graph: Any, thread_id: str, *, limit: Optional[int] = None
) -> Generator[Any, None, None]:
    """Newest-first checkpoint states of a thread, one in memory at a time.

    Pages through the saver's ``list`` one checkpoint per query (``before=``
    the previous one) instead of ``graph.get_state_history``, which
    materializes every scanned checkpoint before yielding the first. Yields
    :class:`CheckpointState`; a graph with no listable checkpointer (test
    fakes) falls back to ``get_state_history`` and yields its snapshots
    unchanged. Break out as soon as the wanted state is found: each further
    item is another query and another blob decode.
    """
    checkpointer = getattr(graph, "checkpointer", None)
    lister: Any = getattr(checkpointer, "list", None)
    if not callable(lister):
        yield from graph.get_state_history({"configurable": {"thread_id": thread_id}}, limit=limit)
        return
    before: Optional[Dict[str, Any]] = None
    produced = 0
    while limit is None or produced < limit:
        tup = _next_older(lister, thread_id, before)
        if tup is None:
            return
        yield _state_from_tuple(tup)
        produced += 1
        before = getattr(tup, "config", None)
        if not before:
            return


async def aiter_thread_states(
    graph: Any, thread_id: str, *, limit: Optional[int] = None
) -> AsyncGenerator[Any, None]:
    """Async twin of :func:`iter_thread_states`, same one-query-per-checkpoint paging.

    A saver whose ``alist`` is a real async generator (the in-memory saver)
    is paged through it. The sync ``SqliteSaver`` declares ``alist`` as an
    async generator that raises on first use, and Nymeria's
    ``AsyncCheckpointSaverWrapper`` exposes ``alist`` as a coroutine returning
    the SYNC generator, so both are paged through ``list`` with one thread
    hop per checkpoint; nothing is held across the ``await``.
    """
    checkpointer = getattr(graph, "checkpointer", None)
    alister: Any = getattr(checkpointer, "alist", None)
    lister: Any = getattr(checkpointer, "list", None)
    use_async = (
        alister is not None
        and inspect.isasyncgenfunction(alister)
        and not _is_sync_sqlite_saver(unwrap_checkpointer(checkpointer))
    )
    if not use_async and not callable(lister):
        async for state in graph.aget_state_history(
            {"configurable": {"thread_id": thread_id}}, limit=limit
        ):
            yield state
        return
    before: Optional[Dict[str, Any]] = None
    produced = 0
    while limit is None or produced < limit:
        if use_async:
            tup = await _anext_older(alister, thread_id, before)
        else:
            tup = await asyncio.to_thread(_next_older, lister, thread_id, before)
        if tup is None:
            return
        yield _state_from_tuple(tup)
        produced += 1
        before = getattr(tup, "config", None)
        if not before:
            return
