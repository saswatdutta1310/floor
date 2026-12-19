"""Tests for append-only SQLite event log and blob store."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from floor.db import connect


def test_connect_creates_schema_and_blocks_mutations(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "ledger.db"
    conn = connect(db_path)
    assert db_path.exists()
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    assert fk == 1

    conn.execute(
        "INSERT INTO events VALUES ('t1', 0, 1, 'task_start', '{}', '0', 'h')"
    )
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE events SET kind='undo' WHERE task_id='t1'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM events WHERE task_id='t1'")

    conn.execute("INSERT INTO blobs VALUES ('abc', X'0102')")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE blobs SET body=X'03' WHERE sha256='abc'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM blobs WHERE sha256='abc'")
    conn.close()


def test_canonical_and_append(tmp_path: Path) -> None:
    from floor.db import append, canonical

    assert canonical({"b": 1, "a": "α"}) == '{"a":"α","b":1}'
    with pytest.raises(ValueError):
        canonical({"x": float("nan")})
    with pytest.raises(TypeError):
        canonical({"x": {1, 2}})

    conn = connect(tmp_path / "ledger.db")
    with pytest.raises(ValueError, match="unknown event kind"):
        append(conn, "t1", "bogus", {})

    e0 = append(conn, "t1", "task_start", {"goal": "fix"}, ts_ms=1000)
    e1 = append(conn, "t1", "task_end", {"ok": True}, ts_ms=2000)
    assert e0.seq == 0 and e0.prev == "0" * 64
    assert e1.seq == 1 and e1.prev == e0.hash and e1.hash != e0.hash
    conn.close()


def test_verify_chain_iter_list_and_blobs(tmp_path: Path) -> None:
    from floor.db import append, get_blob, iter_events, list_tasks, put_blob, verify_chain

    conn = connect(tmp_path / "ledger.db")
    empty = verify_chain(conn, "missing")
    assert empty.ok and empty.count == 0 and empty.head is None

    append(conn, "t1", "task_start", {"a": 1}, ts_ms=100)
    e1 = append(conn, "t1", "task_end", {"b": 2}, ts_ms=200)
    append(conn, "t2", "task_start", {"a": 2}, ts_ms=300)

    res = verify_chain(conn, "t1")
    assert res.ok and res.count == 2 and res.head == e1.hash
    assert [e.kind for e in iter_events(conn, "t1")] == ["task_start", "task_end"]

    tasks = list_tasks(conn)
    assert [t.task_id for t in tasks] == ["t2", "t1"]
    assert tasks[1].first_ts == 100 and tasks[1].last_ts == 200 and tasks[1].count == 2

    sha = put_blob(conn, b"hello")
    assert put_blob(conn, b"hello") == sha
    assert get_blob(conn, sha) == b"hello"
    assert get_blob(conn, "0" * 64) is None

    # Simulate deliberate tampering by dropping trigger.
    conn.execute("DROP TRIGGER events_no_update")
    conn.execute("UPDATE events SET data='{\"b\":99}' WHERE task_id='t1' AND seq=1")
    bad = verify_chain(conn, "t1")
    assert not bad.ok and bad.bad_seq == 1 and bad.reason == "hash mismatch"
    conn.close()
