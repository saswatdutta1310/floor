"""Append-only, hash-chained SQLite event log and content-addressed blob store."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KINDS: frozenset[str] = frozenset({
    "task_start", "snapshot", "test_hash", "model_call", "tool_call", "tool_result",
    "policy_block", "approval", "check_start", "check_result", "retry", "escalate",
    "finish_request", "tamper", "task_end", "undo",
})
_GENESIS = "0" * 64
_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    task_id TEXT NOT NULL, seq INTEGER NOT NULL, ts_ms INTEGER NOT NULL,
    kind TEXT NOT NULL, data TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL,
    PRIMARY KEY (task_id, seq)
);
CREATE TABLE IF NOT EXISTS blobs (sha256 TEXT PRIMARY KEY, body BLOB NOT NULL);
-- Triggers stop accidental mutation; the chain is what detects deliberate edits.
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS blobs_no_update BEFORE UPDATE ON blobs
BEGIN SELECT RAISE(ABORT, 'blobs are append-only'); END;
CREATE TRIGGER IF NOT EXISTS blobs_no_delete BEFORE DELETE ON blobs
BEGIN SELECT RAISE(ABORT, 'blobs are append-only'); END;
"""


@dataclass(frozen=True)
class Event:
    """Immutable event record."""
    task_id: str; seq: int; ts_ms: int; kind: str; data: Any; prev: str; hash: str  # noqa: E702


@dataclass(frozen=True)
class ChainResult:
    """Result of verifying a task's hash chain."""
    ok: bool; count: int; head: str | None; bad_seq: int | None = None; reason: str | None = None  # noqa: E702,E501


@dataclass(frozen=True)
class TaskSummary:
    """Summary of a logged task."""
    task_id: str; first_ts: int; last_ts: int; count: int  # noqa: E702


def connect(path: Path | str) -> sqlite3.Connection:
    """Open or initialize the SQLite ledger database."""
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(_SCHEMA)
    return conn


def canonical(obj: Any) -> str:
    """Serialize obj as deterministic compact JSON."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _event_hash(prev: str, task_id: str, seq: int, ts_ms: int, kind: str, payload: str) -> str:
    return hashlib.sha256(f"{prev}|{task_id}|{seq}|{ts_ms}|{kind}|{payload}".encode()).hexdigest()


def append(
    conn: sqlite3.Connection, task_id: str, kind: str, data: Any, ts_ms: int | None = None
) -> Event:
    """Append a hash-chained event to the ledger."""
    if kind not in KINDS:
        raise ValueError(f"unknown event kind: {kind}")
    payload = canonical(data)
    ts = int(time.time() * 1000) if ts_ms is None else ts_ms
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT seq, hash FROM events WHERE task_id = ? ORDER BY seq DESC LIMIT 1", (task_id,)
        ).fetchone()
        seq, prev = (0, _GENESIS) if row is None else (row[0] + 1, row[1])
        digest = _event_hash(prev, task_id, seq, ts, kind, payload)
        conn.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, seq, ts, kind, payload, prev, digest),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return Event(task_id=task_id, seq=seq, ts_ms=ts, kind=kind, data=data, prev=prev, hash=digest)


def iter_events(conn: sqlite3.Connection, task_id: str) -> Iterator[Event]:
    """Yield events for a task in sequence order."""
    cur = conn.execute(
        "SELECT task_id, seq, ts_ms, kind, data, prev, hash"
        " FROM events WHERE task_id = ? ORDER BY seq",
        (task_id,),
    )
    for t_id, seq, ts_ms, kind, data_str, prev, digest in cur:
        yield Event(t_id, seq, ts_ms, kind, json.loads(data_str), prev, digest)


def verify_chain(conn: sqlite3.Connection, task_id: str) -> ChainResult:
    """Verify contiguous sequence numbers, prev links, and hashes for a task."""
    rows = conn.execute(
        "SELECT seq, ts_ms, kind, data, prev, hash FROM events WHERE task_id = ? ORDER BY seq",
        (task_id,),
    ).fetchall()
    expected_prev, head = _GENESIS, None
    for idx, (seq, ts_ms, kind, data_str, prev, digest) in enumerate(rows):
        if seq != idx:
            return ChainResult(False, len(rows), head, seq, f"expected seq {idx}, got {seq}")
        if prev != expected_prev:
            return ChainResult(False, len(rows), head, seq, "prev mismatch")
        try:
            payload = canonical(json.loads(data_str))
        except (ValueError, TypeError):
            return ChainResult(False, len(rows), head, seq, "invalid json")
        if _event_hash(prev, task_id, seq, ts_ms, kind, payload) != digest:
            return ChainResult(False, len(rows), head, seq, "hash mismatch")
        expected_prev = head = digest
    return ChainResult(True, len(rows), head)


def list_tasks(conn: sqlite3.Connection) -> list[TaskSummary]:
    """Return task summaries ordered newest first."""
    rows = conn.execute(
        "SELECT task_id, MIN(ts_ms), MAX(ts_ms), COUNT(*) FROM events "
        "GROUP BY task_id ORDER BY MAX(ts_ms) DESC, task_id DESC"
    ).fetchall()
    return [TaskSummary(t_id, first_ts, last_ts, count) for t_id, first_ts, last_ts, count in rows]


def put_blob(conn: sqlite3.Connection, body: bytes) -> str:
    """Store a content-addressed blob and return its sha256 hex digest."""
    digest = hashlib.sha256(body).hexdigest()
    conn.execute("INSERT OR IGNORE INTO blobs (sha256, body) VALUES (?, ?)", (digest, body))
    return digest


def get_blob(conn: sqlite3.Connection, sha256: str) -> bytes | None:
    """Retrieve a blob by sha256 hex digest, or None if absent."""
    row = conn.execute("SELECT body FROM blobs WHERE sha256 = ?", (sha256,)).fetchone()
    return None if row is None else bytes(row[0])
