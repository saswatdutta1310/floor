"""Tests for the read-only Textual TUI using Textual's Pilot API."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
from textual.widgets import Static
from typer.testing import CliRunner

from floor import snapshot
from floor.cli import app as cli_app
from floor.db import append, connect
from floor.tui import FloorApp, UndoModal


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


def test_tui_undo_modal_disabled_when_running_and_plain_fallback(
    tmp_path: Path, monkeypatch: object
) -> None:
    (tmp_path / "a.txt").write_text("orig\n")
    db_path = tmp_path / ".floor" / "events.db"
    conn = connect(db_path)
    tid = "20260101-000000-u1"
    snapshot.take_snapshot(conn, tmp_path, tid)
    append(conn, tid, "task_start", {"goal": "g", "check": "true"}, ts_ms=10)
    conn.close()
    (tmp_path / "a.txt").write_text("changed\n")

    async def _run() -> None:
        app = FloorApp(db_path, tmp_path, tid)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            assert app.state.status == "RUNNING"
            await pilot.press("u")
            assert not isinstance(app.screen, UndoModal)

            conn2 = connect(db_path)
            append(conn2, tid, "task_end", {"status": "PASS", "reason": "PASS", "tests_status": "clean"}, ts_ms=11)  # noqa: E501
            conn2.close()
            await pilot.pause(0.35)
            assert app.state.status == "PASS"

            await pilot.press("u")
            await pilot.pause()
            assert isinstance(app.screen, UndoModal)
            await pilot.press("y")
            await pilot.pause()
            assert app.state.undone
            assert (tmp_path / "a.txt").read_text() == "orig\n"

    asyncio.run(_run())

    res = CliRunner().invoke(cli_app, ["ui", "--plain", "--root", str(tmp_path)])
    assert res.exit_code == 0 and "[0] snapshot" in res.output and "PASS:" in res.output

    monkeypatch.setenv("NO_COLOR", "1")  # type: ignore[attr-defined]
    res2 = CliRunner().invoke(cli_app, ["ui", tid[:8], "--root", str(tmp_path)])
    assert res2.exit_code == 0 and "[0] snapshot" in res2.output


def test_tui_scrub_bounds_and_empty_db(tmp_path: Path) -> None:
    # Missing DB and empty DB must not crash
    empty_db = tmp_path / ".floor" / "empty.db"
    conn = connect(empty_db)
    conn.close()

    async def _run_empty() -> None:
        for dbp in (tmp_path / ".floor" / "missing.db", empty_db):
            app = FloorApp(dbp, tmp_path)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                await pilot.press("[")
                await pilot.press("]")
                await pilot.press("u")
                await pilot.press("c")
                assert app.events == []
                assert app.scrub_seq is None
                assert not isinstance(app.screen, UndoModal)

    asyncio.run(_run_empty())

    # Scrub bounds at both ends + undo guard when scrubbed to RUNNING
    db_path, tid = _seed_db(tmp_path)

    async def _run_bounds() -> None:
        app = FloorApp(db_path, tmp_path, tid)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            # ] at live tail is a no-op
            await pilot.press("]")
            assert app.scrub_seq is None

            # Press [ past seq 0 -> clamps at 0
            for _ in range(len(app.events) + 3):
                await pilot.press("[")
            assert app.scrub_seq == 0
            assert app.state.status == "RUNNING"

            # Undo is disabled while scrubbed state is RUNNING
            await pilot.press("u")
            assert not isinstance(app.screen, UndoModal)

            # Press ] past end -> returns to live tail (None)
            for _ in range(len(app.events) + 3):
                await pilot.press("]")
            assert app.scrub_seq is None
            assert app.state.status == "FAIL"

    asyncio.run(_run_bounds())


def test_tui_polling_survives_locked_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path, tid = _seed_db(tmp_path)
    calls = {"n": 0}
    real_connect = connect

    def _flaky_connect(path: Path | str) -> sqlite3.Connection:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_connect(path)

    monkeypatch.setattr("floor.tui.connect", _flaky_connect)

    async def _run() -> None:
        app = FloorApp(db_path, tmp_path, tid)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.6)
            assert calls["n"] >= 3
            assert app.state.status == "FAIL"
            assert app.state.task_id == tid

    asyncio.run(_run())


