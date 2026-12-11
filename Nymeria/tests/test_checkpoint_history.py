"""Tests for ``core/checkpoint_history.py``: message timestamps and chain access without a chain walk.

Background: ``graph.get_state_history`` materializes a thread's whole
checkpoint chain in RAM (LangGraph wraps the saver iterator in ``list``), and
``/history`` used to walk it on every fetch just to recover per-message
timestamps, OOM-killing an instance on an image-heavy thread. The writes-table
path must give the same answers the walk gave while never reading a
checkpoint blob, and the chain iterators must hold one checkpoint at a time
without holding the saver's lock across a suspension.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import uuid
from contextlib import aclosing, closing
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
from nymeria.core import checkpoint_history as checkpoint_history_module
from nymeria.core import thread_branch
from nymeria.core.agent_compaction import CompactionManager
from nymeria.core.agent_history import build_message_timestamp_map
from nymeria.core.checkpoint_history import (
    CheckpointState,
    _PostgresRows,
    _SqliteRows,
    aiter_thread_states,
    config_thread_id,
    iter_thread_states,
    message_first_seen_checkpoints,
    message_first_seen_timestamps,
    raw_checkpoint_rows,
    timestamp_cache,
    uuid6_timestamp,
)
from nymeria.vendor.react_agent.graph import AsyncCheckpointSaverWrapper

THREAD = "thread-ts"


@pytest.fixture(autouse=True)
def _fresh_timestamp_cache():
    timestamp_cache.clear()
    yield
    timestamp_cache.clear()


# ---------------------------------------------------------------------------
# Real-saver fixtures: a one-node graph run for a few turns.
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
    return _state_ids(graph)


def _state_ids(graph: Any) -> set[str]:
    return {m.id for m in graph.get_state({"configurable": {"thread_id": THREAD}}).values["messages"]}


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


def _close_in_time(a: str, b: str) -> bool:
    # The uuid6 clock and the ``ts`` clock are two ``now()`` reads a few
    # microseconds apart; a wrong bit layout is off by centuries.
    return abs(_parse(a) - _parse(b)).total_seconds() < 0.1


def _booby_trap_walk(monkeypatch, graph):
    def boom(*_args, **_kwargs):
        raise AssertionError("eager chain walk must not run")

    monkeypatch.setattr(type(graph), "get_state_history", boom)
    monkeypatch.setattr(type(graph), "aget_state_history", boom)


# ---------------------------------------------------------------------------
# Timestamps from the writes table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("make_saver", [_file_saver, lambda _tmp: _memory_sqlite_saver()], ids=["file", "memory"])
def test_writes_path_matches_the_chain_walk(tmp_path, make_saver):
    saver = make_saver(tmp_path)
    graph = _build_graph(saver)
    ids = _run_turns(graph, turns=3)
    expected = _walked(graph)
    assert set(expected) == ids and len(ids) == 6

    rows = raw_checkpoint_rows(saver)
    assert isinstance(rows, _SqliteRows)
    checkpoints = message_first_seen_checkpoints(rows, saver.serde, THREAD, ids)
    assert checkpoints == {mid: cid for mid, (cid, _) in expected.items()}

    timestamps = message_first_seen_timestamps(saver, THREAD, ids)
    assert timestamps is not None and set(timestamps) == ids
    for mid, (_, created_at) in expected.items():
        assert _close_in_time(timestamps[mid], created_at), (mid, timestamps[mid], created_at)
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
    _booby_trap_walk(monkeypatch, graph)

    assert build_message_timestamp_map(graph, THREAD, ids) == expected


def test_uuid6_timestamp_matches_checkpoint_ts_and_rejects_other_ids(tmp_path):
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph)
    seen = 0
    for tup in saver.list({"configurable": {"thread_id": THREAD, "checkpoint_ns": ""}}):
        derived = uuid6_timestamp(tup.config["configurable"]["checkpoint_id"])
        assert derived is not None and _close_in_time(derived, tup.checkpoint["ts"])
        seen += 1
    assert seen >= 4

    assert uuid6_timestamp("not-a-uuid") is None
    assert uuid6_timestamp(str(uuid.uuid4())) is None
    assert uuid6_timestamp(None) is None


def test_uuid6_floor_is_the_inverse_of_uuid6_timestamp_and_sorts_by_time():
    from nymeria.core.checkpoint_history import uuid6_floor

    moment = 1_800_000_000.123456
    floor = uuid6_floor(moment)
    derived = uuid6_timestamp(floor)
    assert derived is not None
    assert abs(_parse(derived).timestamp() - moment) < 0.001
    # Ids sort by creation time as plain strings: that is what lets the
    # store filter by recency without decoding anything.
    assert uuid6_floor(moment - 1) < floor < uuid6_floor(moment + 1)
    assert uuid6_floor(moment - 86_400) < uuid6_floor(moment - 3_600)


def test_newest_checkpoints_lists_each_recent_thread_once_without_a_blob(tmp_path):
    import time as _time

    from nymeria.core.checkpoint_history import raw_checkpoint_rows, uuid6_floor

    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    before = _time.time()
    for thread_id in ("thread-a", "thread-b"):
        for i in (1, 2):
            graph.invoke(
                {"messages": [HumanMessage(content=f"hi {i}", id=f"{thread_id}-u{i}")]},
                {"configurable": {"thread_id": thread_id}},
            )
    rows = raw_checkpoint_rows(saver)
    assert rows is not None

    newest = dict(rows.newest_checkpoints(uuid6_floor(before - 5)))
    assert set(newest) == {"thread-a", "thread-b"}
    for thread_id, tip in newest.items():
        # It is the thread's NEWEST checkpoint, the one a live read returns.
        live = graph.get_state({"configurable": {"thread_id": thread_id}})
        assert tip == live.config["configurable"]["checkpoint_id"]
        assert tip == rows.chain_bounds(thread_id)[1]

    # A subgraph's checkpoints share the thread id under their own namespace
    # and can be newer than the thread's own tip: they are not the thread's
    # newest checkpoint, and a thread with nothing else recent is not listed.
    later = uuid6_floor(_time.time() + 60)
    for thread_id in ("thread-a", "only-a-subgraph"):
        saver.conn.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, "
            "parent_checkpoint_id, type, checkpoint, metadata) "
            "SELECT ?, 'child:1', ?, parent_checkpoint_id, type, checkpoint, "
            "metadata FROM checkpoints WHERE thread_id = 'thread-a' LIMIT 1",
            (thread_id, later),
        )
    saver.conn.commit()
    assert dict(rows.newest_checkpoints(uuid6_floor(before - 5))) == newest

    # A floor after the last write finds nothing: recency is filtered in SQL.
    assert rows.newest_checkpoints(uuid6_floor(_time.time() + 120)) == []


def test_newest_checkpoints_on_a_store_with_no_table_is_empty():
    from nymeria.core.checkpoint_history import raw_checkpoint_rows, uuid6_floor

    rows = raw_checkpoint_rows(_memory_sqlite_saver())
    assert rows is not None
    assert rows.newest_checkpoints(uuid6_floor(0)) == []


def test_a_rewritten_message_keeps_its_first_appearance(tmp_path):
    # /prune and notice patches rewrite a message under the SAME id through
    # update_state, which stores a second, newer write for that id. The
    # oldest write must win, whatever order the rows come back in.
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    ids = _run_turns(graph, turns=2)
    first = _walked(graph)["u1"][0]
    config = {"configurable": {"thread_id": THREAD}}
    graph.update_state(config, {"messages": [HumanMessage(content="hi 1 (edited)", id="u1")]})
    assert _state_ids(graph) == ids  # same ids, u1 rewritten in place

    rows = raw_checkpoint_rows(saver)
    assert message_first_seen_checkpoints(rows, saver.serde, THREAD, ids)["u1"] == first
    assert message_first_seen_timestamps(saver, THREAD, ids)["u1"] == uuid6_timestamp(first)


def test_message_inserted_without_an_id_resolves_to_its_update_checkpoint(tmp_path, monkeypatch):
    # LangGraph stores an update_state write BEFORE the reducer assigns the
    # id, so the writes row cannot name the message; the walk's answer is
    # the update checkpoint itself, read without decoding the whole chain.
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph, turns=2)
    config = {"configurable": {"thread_id": THREAD}}
    graph.update_state(config, {"messages": [AIMessage(content="delivered reply, no id")]})
    ids = _state_ids(graph)
    inserted = next(iter(ids - {"u1", "a1", "u2", "a2"}))
    expected = _walked(graph)

    _booby_trap_walk(monkeypatch, graph)
    timestamps = build_message_timestamp_map(graph, THREAD, ids)
    assert timestamps[inserted] == uuid6_timestamp(expected[inserted][0])
    assert timestamps[inserted] != uuid6_timestamp(expected["u1"][0]), "not the thread's start"
    assert timestamps["u1"] == uuid6_timestamp(expected["u1"][0])


def test_fork_resolves_each_write_to_the_branch_that_holds_it(tmp_path, monkeypatch):
    # A rewind forks: update_state at an OLDER checkpoint X gives X a second
    # child. Writes under X then belong to different branches, and the time
    # of each message is the child that actually holds it, not X's oldest.
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph, turns=3)
    walked = _walked(graph)
    fork_point = walked["u2"][0]  # the state [u1, a1, u2] was reached from X = parent(fork_point)
    parent = next(p for cid, p in raw_checkpoint_rows(saver).checkpoint_links(THREAD) if cid == fork_point)
    graph.update_state(
        {"configurable": {"thread_id": THREAD, "checkpoint_ns": "", "checkpoint_id": parent}},
        {"messages": [AIMessage(content="rewind marker", id="marker")]},
    )
    children = [cid for cid, p in raw_checkpoint_rows(saver).checkpoint_links(THREAD) if p == parent]
    assert len(children) == 2 and children[0] == fork_point
    marker_checkpoint = children[1]
    expected = _walked(graph)
    assert expected["marker"][0] == marker_checkpoint and expected["u2"][0] == fork_point

    _booby_trap_walk(monkeypatch, graph)
    timestamps = build_message_timestamp_map(graph, THREAD, {"u2", "marker", "u1"})
    assert timestamps["marker"] == uuid6_timestamp(marker_checkpoint)
    assert timestamps["u2"] == uuid6_timestamp(fork_point)
    assert timestamps["u1"] == uuid6_timestamp(expected["u1"][0])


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


def _prune_chain_before(saver: SqliteSaver, boundary_parent: str, *, writes_too: bool) -> None:
    saver.conn.execute("DELETE FROM checkpoints WHERE checkpoint_id < ?", (boundary_parent,))
    if writes_too:
        saver.conn.execute("DELETE FROM writes WHERE checkpoint_id < ?", (boundary_parent,))
    saver.conn.commit()


@pytest.mark.parametrize("writes_too", [True, False], ids=["postgres-pattern", "sqlite-pattern"])
def test_pruned_chain_falls_back_to_the_oldest_surviving_checkpoint(tmp_path, writes_too):
    # A compaction prunes the chain under the kept tail. The Postgres cleaner
    # prunes the writes with it; the SQLite cleaner leaves them (#512). Either
    # way the kept messages get the oldest surviving checkpoint, where the
    # walk first met them, never "no time".
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    ids = _run_turns(graph, turns=2)
    walked = _walked(graph)
    boundary = walked["u2"][0]
    links = list(raw_checkpoint_rows(saver).checkpoint_links(THREAD))
    parent_of_boundary = next(p for cid, p in links if cid == boundary)
    _prune_chain_before(saver, parent_of_boundary, writes_too=writes_too)
    oldest_surviving = min(cid for cid, _ in raw_checkpoint_rows(saver).checkpoint_links(THREAD))

    timestamps = message_first_seen_timestamps(saver, THREAD, ids)
    assert timestamps is not None and set(timestamps) == ids
    assert timestamps["u2"] == uuid6_timestamp(walked["u2"][0])
    assert timestamps["a2"] == uuid6_timestamp(walked["a2"][0])
    assert timestamps["u1"] == timestamps["a1"] == uuid6_timestamp(oldest_surviving)
    assert timestamps["u1"] != uuid6_timestamp(walked["u1"][0])


def test_resolved_map_is_cached_until_the_chain_grows(tmp_path, monkeypatch):
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    ids = _run_turns(graph, turns=2)
    scans: list[str] = []
    real = _SqliteRows.message_writes

    def counting(self, thread_id):
        scans.append(thread_id)
        return real(self, thread_id)

    monkeypatch.setattr(_SqliteRows, "message_writes", counting)

    first = message_first_seen_timestamps(saver, THREAD, ids)
    again = message_first_seen_timestamps(saver, THREAD, ids)
    assert again == first and scans == [THREAD], "a repeat poll must not rescan the writes"
    assert again is not first, "the cached map is a copy, not the shared object"

    # A state change with the SAME ids (a rewrite in place) mints a newer
    # checkpoint, which alone must retire the memo.
    graph.update_state({"configurable": {"thread_id": THREAD}}, {"messages": [HumanMessage(content="edited", id="u1")]})
    assert _state_ids(graph) == ids
    third = message_first_seen_timestamps(saver, THREAD, ids)
    assert len(scans) == 2 and third == first

    message_first_seen_timestamps(saver, THREAD, {"u1"})  # a different target set recomputes
    assert len(scans) == 3


def test_a_prune_retires_the_memo_without_a_new_checkpoint(tmp_path):
    # Compaction's prune deletes rows and mints nothing, so a poll that landed
    # before it would keep serving times the prune just changed, until the
    # next state change. The oldest end of the chain moved: that alone retires
    # the memo.
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    ids = _run_turns(graph, turns=2)
    walked = _walked(graph)
    before = message_first_seen_timestamps(saver, THREAD, ids)
    assert before["u1"] == uuid6_timestamp(walked["u1"][0])

    links = list(raw_checkpoint_rows(saver).checkpoint_links(THREAD))
    parent_of_boundary = next(p for cid, p in links if cid == walked["u2"][0])
    newest_before = max(cid for cid, _ in links)
    _prune_chain_before(saver, parent_of_boundary, writes_too=False)
    surviving = list(raw_checkpoint_rows(saver).checkpoint_links(THREAD))
    assert max(cid for cid, _ in surviving) == newest_before, "the prune must mint nothing for this to prove anything"

    after = message_first_seen_timestamps(saver, THREAD, ids)
    assert after["u1"] == uuid6_timestamp(min(cid for cid, _ in surviving))
    assert after["u1"] != before["u1"]


def test_id_less_writes_are_decoded_once_across_cache_misses(tmp_path):
    # An id-less write costs one checkpoint decode to place, and a live turn
    # misses the memo every step (the web client polls every 5 s). A
    # checkpoint never changes, so each is decoded once, however many misses
    # follow. Each decode takes the saver lock against that live turn.
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph, turns=2)
    config = {"configurable": {"thread_id": THREAD}}
    graph.update_state(config, {"messages": [AIMessage(content="delivered one")]})
    graph.update_state(config, {"messages": [AIMessage(content="delivered two")]})

    decodes: list[Any] = []
    real_get_tuple = saver.get_tuple

    def resolve() -> dict[str, str]:
        ids = _state_ids(graph)  # its own state read is not part of what is counted
        decodes.clear()
        saver.get_tuple = lambda cfg: (decodes.append(cfg), real_get_tuple(cfg))[1]
        try:
            return message_first_seen_timestamps(saver, THREAD, ids)
        finally:
            saver.get_tuple = real_get_tuple

    first = resolve()
    assert len(decodes) == 2, "each id-less write is placed by one decode"
    assert len(first) == len(_state_ids(graph))

    # The chain grows (a memo miss), with nothing new to place.
    graph.invoke({"messages": [HumanMessage(content="hi 3", id="u3")]}, config)
    second = resolve()
    assert decodes == [], "a checkpoint already decoded must not be decoded again"
    assert {mid: second[mid] for mid in first} == first, "the placed times must not move"

    # One more id-less write costs exactly one more decode, and the answer
    # for it is still the walk's.
    graph.update_state(config, {"messages": [AIMessage(content="delivered three")]})
    third = resolve()
    assert len(decodes) == 1
    walked = _walked(graph)
    assert third == {mid: uuid6_timestamp(cid) for mid, (cid, _) in walked.items()}


def test_an_unreadable_checkpoint_is_retried_on_the_next_miss(tmp_path, monkeypatch):
    # The memo holds what a checkpoint IS, so a transient read failure must
    # not stick as "this checkpoint holds nothing".
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph, turns=1)
    config = {"configurable": {"thread_id": THREAD}}
    graph.update_state(config, {"messages": [AIMessage(content="delivered")]})
    ids = _state_ids(graph)
    inserted = next(iter(ids - {"u1", "a1"}))
    expected = uuid6_timestamp(_walked(graph)[inserted][0])

    real_get_tuple = saver.get_tuple

    def failing(_cfg):
        raise sqlite3.OperationalError("database is locked")

    saver.get_tuple = failing
    during_outage = message_first_seen_timestamps(saver, THREAD, ids)
    saver.get_tuple = real_get_tuple
    assert during_outage[inserted] != expected, "precondition: the failed read could not place it"

    timestamp_cache.clear_timestamps()  # the next poll is a miss
    assert message_first_seen_timestamps(saver, THREAD, ids)[inserted] == expected


def test_sqlite_scan_leaves_the_saver_lock_free_for_live_turns(tmp_path):
    # The whole point of the separate read connection: a long writes scan must
    # not stall every other thread's checkpoint I/O behind the saver lock.
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph, turns=2)
    rows = raw_checkpoint_rows(saver)

    for scan in (rows.message_writes(THREAD), rows.checkpoint_links(THREAD)):
        with closing(scan) as live:
            next(live)  # suspended mid-scan
            assert saver.lock.acquire(blocking=False), "saver lock held during a raw scan"
            saver.lock.release()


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

    def chain_bounds(self, thread_id):
        ids = [cid for cid, _ in self._links]
        return (min(ids), max(ids)) if ids else None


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
    # m1's only write is unreadable, so it is handled like a message no write
    # mentions: the oldest surviving checkpoint, never a crash and never nothing.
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


def test_anonymous_writes_children_are_decoded_only_for_unresolved_ids():
    # c2's write carries an id-less message (an update_state insert); the
    # message first appears in c2's child c3, which is the only checkpoint
    # ever decoded, and only because an id was unresolved.
    c1, c2, c3 = sorted(_u6() for _ in range(3))
    rows = _FakeRows(
        links=[(c1, None), (c2, c1), (c3, c2)],
        writes=[_write(c1, HumanMessage(content="a", id="m1")), _write(c2, AIMessage(content="no id"))],
    )
    decoded: list[str] = []

    def state_ids_of(checkpoint_id):
        decoded.append(checkpoint_id)
        return {"m1", "inserted"} if checkpoint_id == c3 else {"m1"}

    resolved = message_first_seen_checkpoints(
        rows, JsonPlusSerializer(), "t", {"m1", "inserted"}, state_ids_of=state_ids_of
    )
    assert resolved == {"m1": c2, "inserted": c3}
    assert decoded == [c3]

    decoded.clear()
    message_first_seen_checkpoints(rows, JsonPlusSerializer(), "t", {"m1"}, state_ids_of=state_ids_of)
    assert decoded == []


def test_no_decodable_writes_at_all_means_none():
    rows = _FakeRows(links=[(_u6(), None)], writes=[])
    assert message_first_seen_checkpoints(rows, JsonPlusSerializer(), "t", {"m1"}) is None


def test_non_uuid6_ids_yield_an_empty_map(monkeypatch):
    rows = _FakeRows(
        links=[("cp1", None), ("cp2", "cp1")],
        writes=[_write("cp1", HumanMessage(content="a", id="m1"))],
    )
    monkeypatch.setattr(checkpoint_history_module, "raw_checkpoint_rows", lambda _cp: rows)
    saver = SimpleNamespace(serde=JsonPlusSerializer(), get_tuple=lambda config: None)
    assert message_first_seen_timestamps(saver, "t", {"m1"}) == {}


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


def test_build_map_gives_no_timestamps_when_a_readable_store_errors(monkeypatch, caplog):
    # On the kind of thread whose store errors, the walk is the expensive
    # part, so a store error means no timestamps for this call, never a walk.
    def explode(*_a, **_k):
        raise RuntimeError("store on fire")

    walked: list[str] = []
    states = [SimpleNamespace(created_at="2026-05-03T10:01:00Z", values={"messages": [HumanMessage(content="x", id="m")]})]

    def get_state_history(config, limit=None):
        walked.append("walked")
        return iter(states)

    monkeypatch.setattr(agent_history_module, "message_first_seen_timestamps", explode)
    graph = SimpleNamespace(checkpointer=object(), get_state_history=get_state_history)
    with caplog.at_level(logging.WARNING, logger="nymeria.core.agent_history"):
        assert build_message_timestamp_map(graph, "t", {"m"}) == {}
    assert walked == [], "a store error must not trigger the chain walk"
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
        elif "FROM checkpoints" in sql and "LIMIT 1" in sql:
            newest = max((cid for cid, _ in self.links), default=None)
            self._rows = [(newest,)] if newest else []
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
        self.cursor_kwargs: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def cursor(self, **kwargs):
        self.cursor_kwargs.append(kwargs)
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
        self.conn = conn
        self.serde = JsonPlusSerializer()
        self.lock = threading.Lock()

    def get_tuple(self, config):  # pragma: no cover - only the residue cases read states
        raise AssertionError("no checkpoint state should be read here")


def test_postgres_rows_read_the_writes_table_through_the_pool():
    c1, c2, c3 = sorted(_u6() for _ in range(3))
    serde = JsonPlusSerializer()
    type_, blob = serde.dumps_typed([HumanMessage(content="a", id="m1")])
    cursor = _FakePgCursor(
        tables={"checkpoints", "checkpoint_writes"},
        links=[(c1, None), (c2, c1), (c3, c2)],
        writes=[(c1, type_, blob)],
    )
    pool = _FakePool(_FakePgConnection(cursor))
    saver = PostgresSaver(pool)

    rows = raw_checkpoint_rows(saver)
    assert isinstance(rows, _PostgresRows)
    assert message_first_seen_timestamps(saver, "t", {"m1"}) == {"m1": uuid6_timestamp(c2)}
    assert pool.checkouts == 3  # newest id, writes, links: one pooled connection each
    sql_texts = [sql for sql, _ in cursor.executed]
    assert any("FROM checkpoint_writes" in s and "%s" in s and "channel = %s" in s for s in sql_texts)
    assert not any(", checkpoint," in s or "checkpoint FROM" in s for s in sql_texts), "no blob column"
    write_params = next(p for s, p in cursor.executed if "checkpoint_writes" in s and "SELECT" in s)
    assert write_params == ("t", "messages")
    assert list(rows.checkpoint_links("t")) == [(c1, None), (c2, c1), (c3, c2)]
    assert not any("metadata" in s for s in sql_texts), "metadata sits after the blob: never read it"


def test_postgres_rows_without_the_writes_table_mean_none():
    cursor = _FakePgCursor(tables={"checkpoints"}, links=[(_u6(), None)], writes=[])
    saver = PostgresSaver(_FakePgConnection(cursor))  # single connection, shares the saver lock
    assert message_first_seen_timestamps(saver, "t", {"m1"}) is None
    assert saver.lock.acquire(blocking=False)  # released again after the read
    saver.lock.release()


# ---------------------------------------------------------------------------
# Chain iteration: rewind, the compaction fallbacks, message-index branching.
# ``graph.get_state_history`` materializes the whole scanned window in RAM;
# these page one checkpoint per query and hold nothing across a suspension.
# ---------------------------------------------------------------------------


def _snapshot_rows(graph):
    return [
        (
            s.config["configurable"]["checkpoint_id"],
            [m.id for m in s.values.get("messages", [])],
            s.created_at,
        )
        for s in graph.get_state_history({"configurable": {"thread_id": THREAD}})
    ]


def _newest_checkpoint_with_message_count(graph, count: int) -> str:
    for checkpoint_id, ids, _ in _snapshot_rows(graph):
        if len(ids) == count:
            return checkpoint_id
    raise AssertionError(f"no checkpoint with {count} messages")


def test_iter_thread_states_pages_newest_first_without_the_eager_walk(tmp_path, monkeypatch):
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph, turns=3)
    expected = _snapshot_rows(graph)
    assert len(expected) >= 6

    _booby_trap_walk(monkeypatch, graph)
    got = [
        (st.config["configurable"]["checkpoint_id"], [m.id for m in st.values.get("messages", [])], st.created_at)
        for st in iter_thread_states(graph, THREAD)
    ]
    assert got == expected
    limited = list(iter_thread_states(graph, THREAD, limit=2))
    assert len(limited) == 2 and all(isinstance(st, CheckpointState) for st in limited)
    assert [st.config["configurable"]["checkpoint_id"] for st in limited] == [row[0] for row in expected[:2]]


def test_iter_thread_states_never_holds_the_saver_lock_between_items(tmp_path):
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph)
    seen = 0
    with closing(iter_thread_states(graph, THREAD)) as states:
        for state in states:
            seen += 1
            # Another thread's turn could take the saver lock right now.
            assert saver.lock.acquire(blocking=False), "saver lock held while the scan is suspended"
            saver.lock.release()
            if seen == 2:
                break
    assert seen == 2
    assert saver.lock.acquire(blocking=False)
    saver.lock.release()


def test_iter_thread_states_falls_back_for_graphs_without_a_checkpointer():
    states = [SimpleNamespace(values={"messages": []}, config={"configurable": {"checkpoint_id": "x"}}, created_at="t")]
    seen: dict[str, Any] = {}

    def get_state_history(config, limit=None):
        seen["config"], seen["limit"] = config, limit
        return iter(states)

    graph = SimpleNamespace(get_state_history=get_state_history)
    assert list(iter_thread_states(graph, "t", limit=3)) == states
    assert seen == {"config": {"configurable": {"thread_id": "t"}}, "limit": 3}


def test_iterators_page_the_saver_one_checkpoint_per_query():
    # Without checkpoint_ns the SQLite list query cannot use its primary key
    # for ORDER BY and sorts the whole table (12 s to the first row on a 2 GB
    # store); without limit=1 + before= the Postgres saver fetches every row.
    seen: list[tuple[dict, Any, Any]] = []
    c1, c2, c3 = sorted(_u6() for _ in range(3))
    chain = [c3, c2, c1]  # newest first

    class _Saver:
        def list(self, config, *, filter=None, before=None, limit=None):
            seen.append((config, before, limit))
            older = [c for c in chain if before is None or c < before["configurable"]["checkpoint_id"]]
            for cid in older[: limit or len(older)]:
                yield SimpleNamespace(
                    config={"configurable": {"thread_id": "t", "checkpoint_ns": "", "checkpoint_id": cid}},
                    checkpoint={"channel_values": {}, "ts": "t"},
                )

    graph = SimpleNamespace(checkpointer=_Saver())
    got = [st.config["configurable"]["checkpoint_id"] for st in iter_thread_states(graph, "t", limit=2)]
    assert got == [c3, c2]
    assert [cfg for cfg, _, _ in seen] == [{"configurable": {"thread_id": "t", "checkpoint_ns": ""}}] * 2
    assert [lim for _, _, lim in seen] == [1, 1]
    assert [b and b["configurable"]["checkpoint_id"] for _, b, _ in seen] == [None, c3]


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["wrapper", "memory", "bare-sqlite"])
async def test_aiter_thread_states_matches_sync_iteration(tmp_path, monkeypatch, shape):
    if shape == "wrapper":
        checkpointer: Any = AsyncCheckpointSaverWrapper(_file_saver(tmp_path), "SQLite")
    elif shape == "memory":
        checkpointer = InMemorySaver()
    else:  # a bare SqliteSaver: its alist is an async generator that raises
        checkpointer = _file_saver(tmp_path)
    graph = _build_graph(checkpointer)
    _run_turns(graph, turns=2)
    sync_ids = [st.config["configurable"]["checkpoint_id"] for st in iter_thread_states(graph, THREAD)]
    assert len(sync_ids) >= 4

    _booby_trap_walk(monkeypatch, graph)
    got = []
    lock = getattr(checkpointer, "lock", None) or getattr(getattr(checkpointer, "_saver", None), "lock", None)
    async with aclosing(aiter_thread_states(graph, THREAD)) as states:
        async for st in states:
            got.append(st.config["configurable"]["checkpoint_id"])
            if lock is not None:
                assert lock.acquire(blocking=False), "saver lock held across an await"
                lock.release()
    assert got == sync_ids
    limited = [st async for st in aiter_thread_states(graph, THREAD, limit=3)]
    assert [st.config["configurable"]["checkpoint_id"] for st in limited] == sync_ids[:3]


def test_config_thread_id_requires_a_thread():
    assert config_thread_id({"configurable": {"thread_id": "t1", "user_id": "u"}}) == "t1"
    with pytest.raises(ValueError):
        config_thread_id({"configurable": {}})
    with pytest.raises(ValueError):
        config_thread_id(None)


def _manager() -> CompactionManager:
    manager = object.__new__(CompactionManager)
    manager._agent = SimpleNamespace(settings=SimpleNamespace(compact_keep_messages=2))
    return manager


def test_sync_rewind_scan_picks_the_same_checkpoint_without_the_eager_walk(tmp_path, monkeypatch):
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph, turns=6)
    config = {"configurable": {"thread_id": THREAD, "user_id": "default"}}
    current = graph.get_state(config).values["messages"]
    assert len(current) == 12
    # Six user turns now, so the scan wants the newest state with at most two.
    expected = _newest_checkpoint_with_message_count(graph, 4)

    _booby_trap_walk(monkeypatch, graph)
    state = _manager()._find_rewind_state_sync(graph, config, current)
    assert state is not None
    assert state.config["configurable"]["checkpoint_id"] == expected
    assert [m.id for m in state.values["messages"]] == ["u1", "a1", "u2", "a2"]
    assert saver.lock.acquire(blocking=False)
    saver.lock.release()


@pytest.mark.asyncio
async def test_async_rewind_scan_picks_the_same_checkpoint_without_the_eager_walk(tmp_path, monkeypatch):
    saver = _file_saver(tmp_path)
    graph = _build_graph(AsyncCheckpointSaverWrapper(saver, "SQLite"))
    _run_turns(graph, turns=6)
    config = {"configurable": {"thread_id": THREAD}}
    current = graph.get_state(config).values["messages"]
    expected = _newest_checkpoint_with_message_count(graph, 4)

    _booby_trap_walk(monkeypatch, graph)
    state = await _manager()._find_rewind_state(graph, config, current)
    assert state is not None
    assert state.config["configurable"]["checkpoint_id"] == expected
    assert saver.lock.acquire(blocking=False)
    saver.lock.release()


def test_rewind_scan_without_a_qualifying_state_returns_the_newest_shorter_one(tmp_path):
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph, turns=2)  # 2 user turns: target 0 turns, nothing qualifies
    config = {"configurable": {"thread_id": THREAD}}
    current = graph.get_state(config).values["messages"]
    state = _manager()._find_rewind_state_sync(graph, config, current)
    assert state is not None
    assert state.config["configurable"]["checkpoint_id"] == _newest_checkpoint_with_message_count(graph, 3)


def test_message_index_branch_point_streams_the_chain(tmp_path, monkeypatch):
    saver = _file_saver(tmp_path)
    graph = _build_graph(saver)
    _run_turns(graph, turns=3)
    expected = _newest_checkpoint_with_message_count(graph, 3)

    _booby_trap_walk(monkeypatch, graph)
    agent = SimpleNamespace(_default_graph=graph)
    assert thread_branch._checkpoint_id_for_message_index(agent, THREAD, 3) == expected
    assert saver.lock.acquire(blocking=False)
    saver.lock.release()
    with pytest.raises(thread_branch.ThreadBranchError):
        thread_branch._checkpoint_id_for_message_index(agent, THREAD, 99)
