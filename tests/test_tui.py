"""Tests for the read-only Textual TUI using Textual's Pilot API."""

from __future__ import annotations

import asyncio
from pathlib import Path

from textual.widgets import Static

from floor.db import append, connect
from floor.tui import FloorApp


def _seed_db(tmp_path: Path) -> tuple[Path, str]:
    db_path = tmp_path / ".floor" / "events.db"
    conn = connect(db_path)
    tid = "20260101-000000-abcd"
    append(conn, tid, "snapshot", {"backend": "copy", "snap_id": tid}, ts_ms=1)
    append(conn, tid, "task_start", {"goal": "fix bug", "check": "pytest -q"}, ts_ms=2)
    append(conn, tid, "model_call", {"model": "m1", "tokens_in": 10, "tokens_out": 5,
                                      "latency_ms": 20, "privacy": "local", "cost": 0.0}, ts_ms=3)
    append(conn, tid, "tool_call", {"name": "edit", "args": {"path": "a.py", "old": "x", "new": "y"}}, ts_ms=4)  # noqa: E501
    append(conn, tid, "tool_result", {"name": "edit", "output": '{"ok": true}'}, ts_ms=5)
    append(conn, tid, "policy_block", {"name": "read", "reason": "denied secret"}, ts_ms=6)
    append(conn, tid, "check_result", {"exit_code": 1, "duration_ms": 10, "timed_out": False, "tail": ""}, ts_ms=7)  # noqa: E501
    append(conn, tid, "task_end", {"status": "FAIL", "reason": "CHECK_FAILED", "tests_status": "clean"}, ts_ms=8)  # noqa: E501
    conn.close()
    return db_path, tid


def test_tui_three_lanes_coach_and_small_terminal(tmp_path: Path) -> None:
    db_path, tid = _seed_db(tmp_path)

    async def _run() -> None:
        app = FloorApp(db_path, tmp_path, tid)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            left = str(app.query_one("#left", Static).render())
            center = str(app.query_one("#center-body", Static).render())
            bottom = str(app.query_one("#bottom", Static).render())
            assert "PROOF" in left and "1/5 files" in left
            assert "POLICY BLOCK" in center and "CHECK FAILED" in center
            assert "FAIL: your check `pytest -q`" in bottom

            coach = app.query_one("#coach")
            assert coach.styles.display == "none"
            await pilot.press("c")
            assert coach.styles.display == "block"
            await pilot.press("c")
            assert coach.styles.display == "none"

        small_app = FloorApp(db_path, tmp_path, tid)
        async with small_app.run_test(size=(60, 20)) as pilot:
            await pilot.pause()
            assert small_app.query_one("#too-small").styles.display == "block"
            assert small_app.query_one("#workspace").styles.display == "none"

    asyncio.run(_run())


def test_tui_scrub_and_live_tail(tmp_path: Path) -> None:
    db_path, tid = _seed_db(tmp_path)

    async def _run() -> None:
        app = FloorApp(db_path, tmp_path)  # None -> tails latest task
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            assert app.state.phase == "PROOF"
            await pilot.press("[")
            assert app.state.phase == "CHECK" and app.state.status == "RUNNING"
            await pilot.press("]")
            assert app.state.phase == "PROOF" and app.state.status == "FAIL"

            # Append an undo event and wait for 250ms poll
            conn = connect(db_path)
            append(conn, tid, "undo", {"backend": "copy", "snap_id": tid}, ts_ms=9)
            conn.close()
            await pilot.pause(0.35)
            assert app.state.undone

    asyncio.run(_run())
