"""Tests for append-only SQLite event log and blob store."""

from __future__ import annotations

import multiprocessing
import sqlite3
from pathlib import Path

import pytest

from floor.db import append, canonical, connect, iter_events, verify_chain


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


def _append_worker(db_path: str, task_id: str, worker_id: int, count: int) -> None:
    conn = connect(db_path)
    try:
        for i in range(count):
            append(conn, task_id, "tool_call", {"worker": worker_id, "i": i}, ts_ms=1000 + i)
    finally:
        conn.close()


def test_thousand_event_chain_verifies(tmp_path: Path) -> None:
    conn = connect(tmp_path / "ledger.db")
    last = None
    for i in range(1000):
        last = append(conn, "t1k", "tool_call", {"step": i}, ts_ms=10_000 + i)
    res = verify_chain(conn, "t1k")
    assert res.ok
    assert res.count == 1000
    assert last is not None and res.head == last.hash
    conn.close()


def test_concurrent_appends_same_task_yield_contiguous_chain(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent.db"
    connect(db_path).close()

    per_worker = 100
    args1 = (str(db_path), "shared", 1, per_worker)
    args2 = (str(db_path), "shared", 2, per_worker)
    p1 = multiprocessing.Process(target=_append_worker, args=args1)
    p2 = multiprocessing.Process(target=_append_worker, args=args2)
    p1.start()
    p2.start()
    p1.join(timeout=30)
    p2.join(timeout=30)
    assert p1.exitcode == 0
    assert p2.exitcode == 0

    conn = connect(db_path)
    res = verify_chain(conn, "shared")
    assert res.ok
    assert res.count == per_worker * 2
    seqs = [e.seq for e in iter_events(conn, "shared")]
    assert seqs == list(range(per_worker * 2))
    conn.close()


def _make_chain(db_path: Path, n: int = 5) -> tuple[sqlite3.Connection, list[str]]:
    conn = connect(db_path)
    hashes = [append(conn, "t1", "tool_call", {"i": i}, ts_ms=100 + i).hash for i in range(n)]
    conn.execute("DROP TRIGGER events_no_update")
    conn.execute("DROP TRIGGER events_no_delete")
    return conn, hashes


def test_tampering_detection_with_triggers_dropped(tmp_path: Path) -> None:
    # 1. Edit data at seq 2 -> bad_seq=2
    c1, _ = _make_chain(tmp_path / "edit.db")
    c1.execute("UPDATE events SET data = '{\"i\":999}' WHERE task_id = 't1' AND seq = 2")
    r1 = verify_chain(c1, "t1")
    assert not r1.ok and r1.bad_seq == 2 and r1.reason == "hash mismatch"
    c1.close()

    # 2. Swap two seq values (seq 1 and seq 3) -> bad_seq=1 (prev mismatch)
    c2, _ = _make_chain(tmp_path / "swap.db")
    c2.execute("UPDATE events SET seq = 99 WHERE task_id = 't1' AND seq = 1")
    c2.execute("UPDATE events SET seq = 1 WHERE task_id = 't1' AND seq = 3")
    c2.execute("UPDATE events SET seq = 3 WHERE task_id = 't1' AND seq = 99")
    r2 = verify_chain(c2, "t1")
    assert not r2.ok and r2.bad_seq == 1 and r2.reason == "prev mismatch"
    c2.close()

    # 3. Delete a middle row (seq 2) -> bad_seq=3 (expected seq 2, got 3)
    c3, _ = _make_chain(tmp_path / "delete_mid.db")
    c3.execute("DELETE FROM events WHERE task_id = 't1' AND seq = 2")
    r3 = verify_chain(c3, "t1")
    assert not r3.ok and r3.bad_seq == 3 and "expected seq 2, got 3" in (r3.reason or "")
    c3.close()

    # 4. Forge a hash at seq 3 -> bad_seq=3
    c4, _ = _make_chain(tmp_path / "forge.db")
    c4.execute("UPDATE events SET hash = ? WHERE task_id = 't1' AND seq = 3", ("f" * 64,))
    r4 = verify_chain(c4, "t1")
    assert not r4.ok and r4.bad_seq == 3 and r4.reason == "hash mismatch"
    c4.close()


def test_deleting_last_event_leaves_valid_shorter_chain(tmp_path: Path) -> None:
    conn, hashes = _make_chain(tmp_path / "truncate.db", n=5)
    before = verify_chain(conn, "t1")
    assert before.ok and before.head == hashes[-1]

    # Known limitation: tail truncation without an external head anchor remains a valid chain.
    conn.execute("DELETE FROM events WHERE task_id = 't1' AND seq = 4")
    after = verify_chain(conn, "t1")
    assert after.ok
    assert after.count == 4
    assert after.head == hashes[-2]
    assert after.head != before.head
    conn.close()


def test_canonical_json_rejects_invalid_types_and_roundtrips_indic_text(tmp_path: Path) -> None:
    conn = connect(tmp_path / "canonical.db")

    # Unknown kind, set(), NaN/Inf, and bytes are all rejected.
    with pytest.raises(ValueError, match="unknown event kind"):
        append(conn, "t1", "not_a_real_kind", {"ok": True})
    for bad_obj, exc_type in [
        ({"s": {1, 2}}, TypeError),
        ({"b": b"raw-bytes"}, TypeError),
        ({"n": float("nan")}, ValueError),
        ({"inf": float("inf")}, ValueError),
    ]:
        with pytest.raises(exc_type):
            canonical(bad_obj)
        with pytest.raises(exc_type):
            append(conn, "t1", "tool_call", bad_obj)

    # Hindi and Bengali strings round-trip and hash stably regardless of key order.
    hi = "नमस्ते दुनिया: फ़ाइल नहीं मिली"
    bn = "হ্যালো বিশ্ব: ফাইল পাওয়া যায়নি"
    payload_a = {"bn": bn, "hi": hi, "nested": {"z": 1, "a": [hi, bn]}}
    payload_b = {"hi": hi, "nested": {"a": [hi, bn], "z": 1}, "bn": bn}

    assert canonical(payload_a) == canonical(payload_b)
    assert hi in canonical(payload_a) and bn in canonical(payload_a)

    e0 = append(conn, "t_indic", "task_start", payload_a, ts_ms=12345)
    e1 = append(conn, "t_indic_2", "task_start", payload_b, ts_ms=12345)
    # Different task_ids yield different hashes, but same payload canonicalization.
    assert e0.hash != e1.hash

    # Same task_id + ts_ms + kind + reordered keys -> identical hash.
    conn2 = connect(tmp_path / "canonical2.db")
    e0_copy = append(conn2, "t_indic", "task_start", payload_b, ts_ms=12345)
    assert e0_copy.hash == e0.hash

    events = list(iter_events(conn, "t_indic"))
    assert len(events) == 1
    assert events[0].data == payload_a
    assert events[0].data["hi"] == hi
    assert events[0].data["bn"] == bn
    assert verify_chain(conn, "t_indic").ok

    conn.close()
    conn2.close()
