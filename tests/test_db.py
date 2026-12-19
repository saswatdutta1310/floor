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
