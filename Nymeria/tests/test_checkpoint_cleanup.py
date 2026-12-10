"""Regression tests for shared checkpoint cleanup helpers."""

from __future__ import annotations

import sqlite3
import sys
import types
from contextlib import closing
from pathlib import Path

from nymeria.core.checkpoint_cleanup import (
    PostgresCheckpointCleaner,
    SQLiteCheckpointCleaner,
)


def _real_sqlite_store(db_path: Path, threads: dict[str, list[tuple[str, str]]]) -> None:
    """Build a store with LangGraph's OWN SQLite saver, not hand-made tables.

    The cleaner once targeted the Postgres saver's table names on SQLite, and
    hand-made fixtures spelled the same wrong names, so the tests agreed with
    the bug (backlog #512). ``threads`` maps a thread id to its
    ``(checkpoint_ns, checkpoint_id)`` rows; each gets one pending write.
    """
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.sqlite import SqliteSaver

    with closing(sqlite3.connect(db_path, check_same_thread=False)) as conn:
        saver = SqliteSaver(conn)
        saver.setup()
        for thread_id, rows in threads.items():
            for checkpoint_ns, checkpoint_id in rows:
                checkpoint = empty_checkpoint()
                checkpoint["id"] = checkpoint_id
                saver.put(
                    {"configurable": {"thread_id": thread_id, "checkpoint_ns": checkpoint_ns}},
                    checkpoint,
                    {},
                    {},
                )
                saver.put_writes(
                    {
                        "configurable": {
                            "thread_id": thread_id,
                            "checkpoint_ns": checkpoint_ns,
                            "checkpoint_id": checkpoint_id,
                        }
                    },
                    [("messages", "pending")],
                    task_id="task",
                )


def _thread_rows(db_path: Path) -> dict[str, list[tuple[str, str, str]]]:
    """Every ``(thread_id, checkpoint_ns, checkpoint_id)`` row, per table.

    Reads whatever tables the saver created, so a table a later saver version
    adds is covered without naming it here.
    """
    found: dict[str, list[tuple[str, str, str]]] = {}
    with closing(sqlite3.connect(db_path)) as conn:
        tables = [
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        ]
        for table in tables:
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if "thread_id" not in columns:
                continue
            found[table] = sorted(
                conn.execute(
                    f"SELECT thread_id, checkpoint_ns, checkpoint_id FROM {table}"
                ).fetchall()
            )
    return found


def test_sqlite_delete_thread_removes_every_row_the_saver_wrote(tmp_path: Path) -> None:
    db_path = tmp_path / "nymeria.db"
    _real_sqlite_store(
        db_path,
        {
            "thread-delete": [("", "0001"), ("", "0002")],
            "thread-keep": [("", "0001")],
        },
    )
    assert set(_thread_rows(db_path)) == {"checkpoints", "writes"}

    counts = SQLiteCheckpointCleaner(db_path).delete_thread("thread-delete")

    assert counts == {
        "checkpoint_writes_deleted": 2,
        "checkpoint_blobs_deleted": 0,
        "checkpoints_deleted": 2,
        "checkpoint_rows_remaining": 0,
    }
    assert _thread_rows(db_path) == {
        "checkpoints": [("thread-keep", "", "0001")],
        "writes": [("thread-keep", "", "0001")],
    }


def test_sqlite_delete_thread_tolerates_missing_checkpoint_tables(tmp_path: Path) -> None:
    counts = SQLiteCheckpointCleaner(tmp_path / "empty.db").delete_thread("thread")

    assert counts == {
        "checkpoint_writes_deleted": 0,
        "checkpoint_blobs_deleted": 0,
        "checkpoints_deleted": 0,
        "checkpoint_rows_remaining": 0,
    }


def test_sqlite_prune_before_keeps_boundary_namespace_and_survivor_rows(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "nymeria.db"
    _real_sqlite_store(
        db_path,
        {
            "thread": [("", "0001"), ("", "0002"), ("other", "0001")],
            "survivor": [("", "0001")],
        },
    )

    counts = SQLiteCheckpointCleaner(db_path).prune_before(
        "thread",
        "0002",
        {"messages": "2", "bad": "not-an-int"},
    )

    # One checkpoint and its one write; the SQLite saver has no blob table.
    assert counts == (1, 1, 0)
    kept = [
        ("survivor", "", "0001"),
        ("thread", "", "0002"),
        ("thread", "other", "0001"),
    ]
    assert _thread_rows(db_path) == {"checkpoints": kept, "writes": kept}


def test_sqlite_prune_reports_a_missing_table_instead_of_raising(tmp_path: Path) -> None:
    # A store that has never run a turn has no tables yet; compaction's prune
    # must come back with zeros, never fail the compaction it follows.
    counts = SQLiteCheckpointCleaner(tmp_path / "empty.db").prune_before(
        "thread", "0002", {"messages": "2"}
    )

    assert counts == (0, 0, 0)


class _FakePostgresCursor:
    def __init__(self) -> None:
        self.commands: list[tuple[str, tuple[object, ...]]] = []
        self.rowcount = 0
        self._fetchone: tuple[object, ...] = (None,)

    def __enter__(self) -> "_FakePostgresCursor":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def execute(self, sql: str, params: tuple[object, ...]) -> "_FakePostgresCursor":
        self.commands.append((sql, params))
        if sql == "SELECT to_regclass(%s)":
            self._fetchone = (params[0],)
            self.rowcount = 0
        elif sql.startswith("SELECT COUNT(*)"):
            self._fetchone = (0,)
            self.rowcount = 0
        elif sql.startswith("DELETE FROM checkpoint_writes"):
            self.rowcount = 2
        elif sql.startswith("DELETE FROM checkpoint_blobs"):
            self.rowcount = 3
        elif sql.startswith("DELETE FROM checkpoints"):
            self.rowcount = 4
        else:
            raise AssertionError(f"unexpected SQL: {sql}")
        return self

    def fetchone(self) -> tuple[object, ...]:
        return self._fetchone


class _FakePostgresConnection:
    def __init__(self, cursor: _FakePostgresCursor) -> None:
        self.cursor_obj = cursor
        self.commits = 0

    def __enter__(self) -> "_FakePostgresConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def cursor(self) -> _FakePostgresCursor:
        return self.cursor_obj

    def commit(self) -> None:
        self.commits += 1


def _install_fake_psycopg(monkeypatch, conn: _FakePostgresConnection) -> None:
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        types.SimpleNamespace(connect=lambda uri: conn),
    )


def test_postgres_delete_thread_uses_shared_backend_cleaner(monkeypatch) -> None:
    cursor = _FakePostgresCursor()
    conn = _FakePostgresConnection(cursor)
    _install_fake_psycopg(monkeypatch, conn)

    counts = PostgresCheckpointCleaner("postgres://example").delete_thread("thread")

    assert counts == {
        "checkpoint_writes_deleted": 2,
        "checkpoint_blobs_deleted": 3,
        "checkpoints_deleted": 4,
        "checkpoint_rows_remaining": 0,
    }
    assert conn.commits == 1
    assert ("SELECT to_regclass(%s)", ("checkpoint_writes",)) in cursor.commands
    assert (
        "DELETE FROM checkpoints WHERE thread_id = %s",
        ("thread",),
    ) in cursor.commands


def test_postgres_prune_before_uses_backend_placeholders(monkeypatch) -> None:
    cursor = _FakePostgresCursor()
    conn = _FakePostgresConnection(cursor)
    _install_fake_psycopg(monkeypatch, conn)

    counts = PostgresCheckpointCleaner("postgres://example").prune_before(
        "thread",
        "0002",
        {"messages": 2},
    )

    assert counts == (4, 2, 3)
    assert conn.commits == 1
    assert (
        "DELETE FROM checkpoint_writes "
        "WHERE thread_id = %s AND checkpoint_ns = '' AND checkpoint_id < %s",
        ("thread", "0002"),
    ) in cursor.commands
    assert (
        "DELETE FROM checkpoint_blobs "
        "WHERE thread_id = %s AND channel = %s AND CAST(version AS INTEGER) < %s",
        ("thread", "messages", 2),
    ) in cursor.commands
