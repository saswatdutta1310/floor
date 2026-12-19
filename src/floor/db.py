"""Append-only, hash-chained SQLite event log and content-addressed blob store."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KINDS: frozenset[str] = frozenset(
    {
        "task_start",
        "snapshot",
        "test_hash",
        "model_call",
        "tool_call",
        "tool_result",
        "policy_block",
        "approval",
        "check_start",
        "check_result",
        "retry",
        "escalate",
        "finish_request",
        "tamper",
        "task_end",
        "undo",
    }
)

_GENESIS = "0" * 64

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    task_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    ts_ms INTEGER NOT NULL,
    kind TEXT NOT NULL,
    data TEXT NOT NULL,
    prev TEXT NOT NULL,
    hash TEXT NOT NULL,
    PRIMARY KEY (task_id, seq)
);
CREATE TABLE IF NOT EXISTS blobs (
    sha256 TEXT PRIMARY KEY,
    body BLOB NOT NULL
);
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

    task_id: str
    seq: int
    ts_ms: int
    kind: str
    data: Any
    prev: str
    hash: str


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
    raw = f"{prev}|{task_id}|{seq}|{ts_ms}|{kind}|{payload}".encode()
    return hashlib.sha256(raw).hexdigest()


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
            "SELECT seq, hash FROM events WHERE task_id = ? ORDER BY seq DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        seq, prev = (0, _GENESIS) if row is None else (row[0] + 1, row[1])
        digest = _event_hash(prev, task_id, seq, ts, kind, payload)
        conn.execute(
            "INSERT INTO events (task_id, seq, ts_ms, kind, data, prev, hash)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, seq, ts, kind, payload, prev, digest),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return Event(task_id=task_id, seq=seq, ts_ms=ts, kind=kind, data=data, prev=prev, hash=digest)
