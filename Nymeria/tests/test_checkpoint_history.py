"""Tests for ``core/checkpoint_history.py``: message timestamps without a chain walk.

Background: ``graph.get_state_history`` materializes a thread's whole
checkpoint chain in RAM (LangGraph wraps the saver iterator in ``list``), and
``/history`` used to walk it on every fetch just to recover per-message
timestamps, OOM-killing an instance on an image-heavy thread. The writes-table
path must give the same answers the walk gave, while never reading a
checkpoint blob.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, MessagesState, StateGraph

from nymeria.core import agent_history as agent_history_module
from nymeria.core.agent_history import build_message_timestamp_map
from nymeria.core.checkpoint_history import (
    _PostgresRows,
    message_first_seen_checkpoints,
    message_first_seen_timestamps,
    raw_checkpoint_rows,
    uuid6_timestamp,
)

THREAD = "thread-ts"


# ---------------------------------------------------------------------------
# Real-saver fixtures: a two-node graph run for a few turns.
# ---------------------------------------------------------------------------


def _build_graph(saver: Any):
    def agent(state):
        n = sum(1 for m in state["messages"] if isinstance(m, AIMessage)) + 1
        return {"messages": [AIMessage(content=f"reply {n}", id=f"a{n}")]}

    builder = StateGraph(MessagesState)
    builder.add_node("agent", agent)
    builder.add_edge(START, "agent")
    builder.add_edge("agent", END)
    return builder.compile(checkpointer=saver)


def _run_turns(graph: Any, turns: int = 2) -> set[str]:
    config = {"configurable": {"thread_id": THREAD}}
    for i in range(1, turns + 1):
        graph.invoke({"messages": [HumanMessage(content=f"hi {i}", id=f"u{i}")]}, config)
    state = graph.get_state(config)
    return {m.id for m in state.values["messages"]}


def _walked(graph: Any) -> dict[str, tuple[str, str]]:
    """What the eager chain walk answers: message id -> (earliest checkpoint id, its created_at)."""
    earliest: dict[str, tuple[str, str]] = {}
    # Newest-first stream: a later (older) state overwrites, so the oldest wins.
    for state in graph.get_state_history({"configurable": {"thread_id": THREAD}}):
        checkpoint_id = state.config["configurable"]["checkpoint_id"]
        for msg in state.values.get("messages", []):
            earliest[msg.id] = (checkpoint_id, state.created_at)
    return earliest


def _file_saver(tmp_path) -> SqliteSaver:
    conn = sqlite3.connect(str(tmp_path / "checkpoints.db"), check_same_thread=False)
    return SqliteSaver(conn)


def _memory_sqlite_saver() -> SqliteSaver:
    return SqliteSaver(sqlite3.connect(":memory:", check_same_thread=False))


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


@pytest.mark.parametrize("make_saver", [_file_saver, lambda _tmp: _memory_sqlite_saver()], ids=["file", "memory"])
def test_writes_path_matches_the_chain_walk(tmp_path, make_saver):
    saver = make_saver(tmp_path)
    graph = _build_graph(saver)
    ids = _run_turns(graph, turns=3)
    expected = _walked(graph)
    assert set(expected) == ids and len(ids) == 6

    rows = raw_checkpoint_rows(saver)
    assert rows is not None
    checkpoints = message_first_seen_checkpoints(rows, saver.serde, THREAD, ids)
    assert checkpoints == {mid: cid for mid, (cid, _) in expected.items()}

    timestamps = message_first_seen_timestamps(saver, THREAD, ids)
    assert timestamps is not None and set(timestamps) == ids
    for mid, (_, created_at) in expected.items():
        drift = abs(_parse(timestamps[mid]) - _parse(created_at))
        assert drift.total_seconds() < 0.005, (mid, timestamps[mid], created_at)
    # Later turns really are later: the map carries real ordering, not one value.
    assert _parse(timestamps["u1"]) < _parse(timestamps["a1"]) < _parse(timestamps["u3"])


def test_history_timestamps_need_no_checkpoint_blob_and_no_chain_walk(tmp_path, monkeypatch):
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    ids = _run_turns(graph)
    expected = {mid: uuid6_timestamp(cid) for mid, (cid, _) in _walked(graph).items()}

    # Booby-trap both things the old path needed: the blobs and the walk.
    saver.conn.execute("UPDATE checkpoints SET checkpoint = X'00'")
    saver.conn.commit()

    def boom(*_args, **_kwargs):
        raise AssertionError("chain walk must not run")

    monkeypatch.setattr(type(graph), "get_state_history", boom)

    assert build_message_timestamp_map(graph, THREAD, ids) == expected


def test_uuid6_timestamp_matches_checkpoint_ts_and_rejects_other_ids(tmp_path):
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph)
    seen = 0
    for tup in saver.list({"configurable": {"thread_id": THREAD, "checkpoint_ns": ""}}):
        derived = uuid6_timestamp(tup.config["configurable"]["checkpoint_id"])
        assert derived is not None
        assert abs(_parse(derived) - _parse(tup.checkpoint["ts"])).total_seconds() < 0.005
        seen += 1
    assert seen >= 4

    assert uuid6_timestamp("not-a-uuid") is None
    assert uuid6_timestamp(str(uuid.uuid4())) is None
    assert uuid6_timestamp(None) is None


def test_memory_saver_graph_falls_back_to_the_chain_walk(monkeypatch):
    graph = _build_graph(InMemorySaver())
    ids = _run_turns(graph)
    assert raw_checkpoint_rows(graph.checkpointer) is None

    calls: list[str] = []
    real = agent_history_module.message_first_seen_timestamps

    def spy(checkpointer, thread_id, target_ids=None):
        result = real(checkpointer, thread_id, target_ids)
        calls.append("none" if result is None else "map")
        return result

    monkeypatch.setattr(agent_history_module, "message_first_seen_timestamps", spy)

    walked = {mid: created_at for mid, (_, created_at) in _walked(graph).items()}
    assert build_message_timestamp_map(graph, THREAD, ids) == walked
    assert calls == ["none"]


def test_pruned_writes_fall_back_to_the_oldest_surviving_checkpoint(tmp_path):
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    ids = _run_turns(graph, turns=2)
    walked = _walked(graph)
    # Simulate a compaction prune: keep only the chain from the second turn's
    # first checkpoint on, writes included (the Postgres cleaner's shape).
    boundary = walked["u2"][0]
    links = list(raw_checkpoint_rows(saver).checkpoint_links(THREAD))
    parent_of_boundary = next(p for cid, p in links if cid == boundary)
    saver.conn.execute("DELETE FROM checkpoints WHERE checkpoint_id < ?", (parent_of_boundary,))
    saver.conn.execute("DELETE FROM writes WHERE checkpoint_id < ?", (parent_of_boundary,))
    saver.conn.commit()
    oldest_surviving = min(cid for cid, _ in raw_checkpoint_rows(saver).checkpoint_links(THREAD))

    timestamps = message_first_seen_timestamps(saver, THREAD, ids)
    assert timestamps is not None
    # Second-turn messages keep their true times; first-turn messages, whose
    # writes are gone, get the oldest surviving checkpoint (what the walk gave).
    assert timestamps["u2"] == uuid6_timestamp(walked["u2"][0])
    assert timestamps["a2"] == uuid6_timestamp(walked["a2"][0])
    assert timestamps["u1"] == timestamps["a1"] == uuid6_timestamp(oldest_surviving)
    assert timestamps["u1"] != uuid6_timestamp(walked["u1"][0])


# ---------------------------------------------------------------------------
# Pure resolution over a fake row provider.
# ---------------------------------------------------------------------------


class _FakeRows:
    def __init__(self, links, writes):
        self._links = links
        self._writes = writes

    def checkpoint_links(self, thread_id):
        return iter(self._links)

    def message_writes(self, thread_id):
        return iter(self._writes)


def _write(checkpoint_id: str, *messages, serde=None):
    serde = serde or JsonPlusSerializer()
    type_, blob = serde.dumps_typed(list(messages))
    return (checkpoint_id, type_, blob)


def _u6() -> str:
    from langgraph.checkpoint.base.id import uuid6

    return str(uuid6())


def test_duplicate_writes_resolve_to_the_oldest_checkpoint():
    c1, c2, c3, c4 = sorted(_u6() for _ in range(4))
    msg = HumanMessage(content="once", id="m1")
    rows = _FakeRows(
        links=[(c1, None), (c2, c1), (c3, c2), (c4, c3)],
        writes=[_write(c1, msg), _write(c3, msg)],
    )
    assert message_first_seen_checkpoints(rows, JsonPlusSerializer(), "t", {"m1"}) == {"m1": c2}


def test_undecodable_write_is_skipped_and_the_rest_resolve(caplog):
    c1, c2, c3 = sorted(_u6() for _ in range(3))
    rows = _FakeRows(
        links=[(c1, None), (c2, c1), (c3, c2)],
        writes=[(c1, "json", b"{not json"), _write(c2, AIMessage(content="ok", id="m2"))],
    )
    with caplog.at_level(logging.DEBUG, logger="nymeria.core.checkpoint_history"):
        resolved = message_first_seen_checkpoints(rows, JsonPlusSerializer(), "t", {"m1", "m2"})
    assert resolved is not None and resolved["m2"] == c3
    # m1 had no decodable write and the thread has checkpoints: oldest surviving.
    assert resolved["m1"] == c1
    assert any("undecodable" in r.message for r in caplog.records)


def test_in_flight_write_without_a_child_gets_no_time():
    c1, c2 = sorted(_u6() for _ in range(2))
    rows = _FakeRows(
        links=[(c1, None), (c2, c1)],
        writes=[_write(c1, HumanMessage(content="a", id="m1")), _write(c2, AIMessage(content="b", id="m2"))],
    )
    resolved = message_first_seen_checkpoints(rows, JsonPlusSerializer(), "t", None)
    assert resolved == {"m1": c2}


def test_no_decodable_writes_at_all_means_none():
    rows = _FakeRows(links=[(_u6(), None)], writes=[])
    assert message_first_seen_checkpoints(rows, JsonPlusSerializer(), "t", {"m1"}) is None


def test_non_uuid6_ids_yield_an_empty_map(monkeypatch):
    rows = _FakeRows(
        links=[("cp1", None), ("cp2", "cp1")],
        writes=[_write("cp1", HumanMessage(content="a", id="m1"))],
    )
    monkeypatch.setattr("nymeria.core.checkpoint_history.raw_checkpoint_rows", lambda _cp: rows)
    assert message_first_seen_timestamps(object(), "t", {"m1"}) == {}


@pytest.mark.parametrize("writes_result", [None, {}], ids=["unreadable-store", "no-uuid6-times"])
def test_build_map_walks_the_chain_when_the_writes_path_has_nothing(monkeypatch, writes_result):
    monkeypatch.setattr(
        agent_history_module, "message_first_seen_timestamps", lambda *_a, **_k: writes_result
    )
    user = HumanMessage(content="User", id="user-1")
    states = [
        SimpleNamespace(created_at="2026-05-03T10:01:00Z", values={"messages": [user]}),
        SimpleNamespace(created_at="2026-05-03T10:00:00Z", values={"messages": []}),
    ]
    graph = SimpleNamespace(
        checkpointer=object(),
        get_state_history=lambda config, limit=None: iter(states),
    )
    assert build_message_timestamp_map(graph, "t", {"user-1"}) == {"user-1": "2026-05-03T10:01:00Z"}


def test_build_map_survives_a_raising_writes_path(monkeypatch, caplog):
    def explode(*_a, **_k):
        raise RuntimeError("store on fire")

    monkeypatch.setattr(agent_history_module, "message_first_seen_timestamps", explode)
    states = [SimpleNamespace(created_at="2026-05-03T10:01:00Z", values={"messages": [HumanMessage(content="x", id="m")]})]
    graph = SimpleNamespace(checkpointer=object(), get_state_history=lambda config, limit=None: iter(states))
    with caplog.at_level(logging.WARNING, logger="nymeria.core.agent_history"):
        assert build_message_timestamp_map(graph, "t", {"m"}) == {"m": "2026-05-03T10:01:00Z"}
    assert any("store on fire" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Postgres rows: the saver is matched by name (psycopg is optional), so a
# fake with the same ``conn``/``serde``/``lock`` surface exercises the SQL.
# ---------------------------------------------------------------------------


class _FakePgCursor:
    def __init__(self, tables, links, writes):
        self.tables = tables
        self.links = links
        self.writes = writes
        self.executed: list[tuple[str, tuple]] = []
        self._rows: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        if "to_regclass" in sql:
            self._rows = [(params[0] if params[0] in self.tables else None,)]
        elif "FROM checkpoints" in sql:
            self._rows = list(self.links)
        elif "FROM checkpoint_writes" in sql:
            self._rows = list(self.writes)
        else:  # pragma: no cover - unexpected SQL is a test failure
            raise AssertionError(sql)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class _FakePgConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def cursor(self):
        return self._cursor


class _FakePool:
    def __init__(self, conn):
        self._conn = conn
        self.checkouts = 0

    def connection(self):
        self.checkouts += 1
        return self._conn


class PostgresSaver:  # name is the dispatch key in raw_checkpoint_rows
    def __init__(self, conn):
        import threading

        self.conn = conn
        self.serde = JsonPlusSerializer()
        self.lock = threading.Lock()


def test_postgres_rows_read_the_writes_table_through_the_pool():
    c1, c2, c3 = sorted(_u6() for _ in range(3))
    serde = JsonPlusSerializer()
    type_, blob = serde.dumps_typed([HumanMessage(content="a", id="m1")])
    cursor = _FakePgCursor(
        tables={"checkpoints", "checkpoint_writes"},
        links=[(c1, None), (c2, c1), (c3, c2)],
        writes=[(c1, type_, memoryview(blob))],
    )
    pool = _FakePool(_FakePgConnection(cursor))
    saver = PostgresSaver(pool)

    rows = raw_checkpoint_rows(saver)
    assert isinstance(rows, _PostgresRows)
    assert message_first_seen_timestamps(saver, "t", {"m1"}) == {"m1": uuid6_timestamp(c2)}
    assert pool.checkouts == 2
    sql_texts = [sql for sql, _ in cursor.executed]
    assert any("FROM checkpoint_writes" in s and "%s" in s and "channel = %s" in s for s in sql_texts)
    assert all("SELECT checkpoint_id, parent_checkpoint_id FROM checkpoints" in s or "checkpoint_writes" in s or "to_regclass" in s for s in sql_texts)
    assert not any(", checkpoint," in s or "checkpoint FROM" in s for s in sql_texts)
    write_params = next(p for s, p in cursor.executed if "checkpoint_writes" in s and "SELECT" in s)
    assert write_params == ("t", "messages")


def test_postgres_rows_without_the_writes_table_mean_none():
    cursor = _FakePgCursor(tables={"checkpoints"}, links=[(_u6(), None)], writes=[])
    saver = PostgresSaver(_FakePgConnection(cursor))  # single connection, shares the saver lock
    assert message_first_seen_timestamps(saver, "t", {"m1"}) is None
    assert saver.lock.acquire(blocking=False)  # released again after the read
    saver.lock.release()
