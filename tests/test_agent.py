"""Tests for agent execution loop, retry, escalation, tamper guard, and abort handling."""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

import pytest
from fake_server import FakeServer

from floor import db
from floor.agent import run_task
from floor.config import Config, Provider

FIXTURE = Path(__file__).parent / "fixtures" / "offbyone"
PYTEST_CMD = f"{sys.executable} -m pytest -q"


def _tc(name: str, args: dict, tc_id: str = "tc1") -> dict:
    return {
        "model": "m-test",
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "choices": [{"message": {"content": None, "tool_calls": [
            {"id": tc_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}  # noqa: E501
        ]}}],
    }


def _cfg(local_url: str) -> Config:
    return Config(providers=[Provider(name="local", base_url=local_url, model="local-m", local=True)], ladder=["local"])  # noqa: E501


def _setup_ws(tmp_path: Path, fixture: Path = FIXTURE) -> Path:
    ws = tmp_path / "ws"
    shutil.copytree(fixture, ws)
    return ws


def test_scenario_a_pass_attempt_1_offbyone(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    conn = db.connect(ws / ".floor" / "events.db")
    with FakeServer([
        _tc("edit", {"path": "offbyone.py", "old": "items[len(items)]", "new": "items[len(items) - 1]"}),  # noqa: E501
        _tc("finish", {"summary": "fixed off-by-one"}, "tc2"),
    ]) as srv:
        v = run_task(conn, ws, "Fix off-by-one bug", PYTEST_CMD, _cfg(srv.url))
    assert v.passed and v.reason == "PASS" and v.tests_status == "clean"
    tasks = db.list_tasks(conn)
    assert len(tasks) == 1 and re.match(r"^\d{8}-\d{6}-[0-9a-f]{4}$", tasks[0].task_id)
    assert db.verify_chain(conn, tasks[0].task_id).ok
    conn.close()


def test_keyboard_interrupt_aborts_and_keeps_snapshot(tmp_path: Path, monkeypatch) -> None:
    ws = _setup_ws(tmp_path)
    conn = db.connect(ws / ".floor" / "events.db")
    from floor import providers
    monkeypatch.setattr(providers.ChatClient, "complete", lambda *a, **kw: (_ for _ in ()).throw(KeyboardInterrupt))  # noqa: E501
    with pytest.raises(KeyboardInterrupt):
        run_task(conn, ws, "Fix off-by-one", PYTEST_CMD, _cfg("http://127.0.0.1:1/v1"))
    assert not (ws / ".floor" / "lock").exists()
    tid = db.list_tasks(conn)[0].task_id
    assert (ws / ".floor" / "snaps" / tid).is_dir()
    assert list(db.iter_events(conn, tid))[-1].data["status"] == "ABORTED"
    assert db.verify_chain(conn, tid).ok
    conn.close()


def test_tamper_edit_test_means_tests_modified(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    conn = db.connect(ws / ".floor" / "events.db")
    with FakeServer([
        _tc("edit", {"path": "test_offbyone.py", "old": "assert last_item([10, 20, 30]) == 30", "new": "assert True"}),  # noqa: E501
        _tc("finish", {"summary": "made test pass"}),
    ]) as srv:
        v = run_task(conn, ws, "Fix off-by-one", PYTEST_CMD, _cfg(srv.url), allow_test_edits=False)
    assert not v.passed and v.reason == "TESTS_MODIFIED" and v.tests_status == "MODIFIED"
    tid = db.list_tasks(conn)[0].task_id
    events = list(db.iter_events(conn, tid))
    assert any(e.kind == "tamper" for e in events)
    assert events[-1].kind == "task_end" and events[-1].data["reason"] == "TESTS_MODIFIED"
    assert db.verify_chain(conn, tid).ok
    conn.close()


def test_tamper_edit_and_restore_follows_final_state_pass(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    conn = db.connect(ws / ".floor" / "events.db")
    with FakeServer([
        _tc("edit", {"path": "test_offbyone.py", "old": "assert last_item([10, 20, 30]) == 30", "new": "assert True"}),  # noqa: E501
        _tc("edit", {"path": "offbyone.py", "old": "items[len(items)]", "new": "items[len(items) - 1]"}),  # noqa: E501
        _tc("edit", {"path": "test_offbyone.py", "old": "assert True", "new": "assert last_item([10, 20, 30]) == 30"}),  # noqa: E501
        _tc("finish", {"summary": "fixed and restored test"}),
    ]) as srv:
        v = run_task(conn, ws, "Fix off-by-one", PYTEST_CMD, _cfg(srv.url), allow_test_edits=False)
    assert v.passed and v.reason == "PASS" and v.tests_status == "clean"
    tid = db.list_tasks(conn)[0].task_id
    events = list(db.iter_events(conn, tid))
    assert any(e.kind == "tamper" for e in events)
    assert db.verify_chain(conn, tid).ok
    conn.close()


def test_tamper_edit_and_restore_without_fix_fails(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    conn = db.connect(ws / ".floor" / "events.db")
    with FakeServer([
        _tc("edit", {"path": "test_offbyone.py", "old": "assert last_item([10, 20, 30]) == 30", "new": "assert True"}),  # noqa: E501
        _tc("edit", {"path": "test_offbyone.py", "old": "assert True", "new": "assert last_item([10, 20, 30]) == 30"}),  # noqa: E501
        _tc("finish", {"summary": "restored without fixing"}),
        _tc("finish", {"summary": "still broken"}),
    ]) as srv:
        v = run_task(conn, ws, "Fix off-by-one", PYTEST_CMD, _cfg(srv.url), allow_test_edits=False)
    assert not v.passed and v.reason == "CHECK_FAILED" and v.tests_status == "clean"
    tid = db.list_tasks(conn)[0].task_id
    events = list(db.iter_events(conn, tid))
    assert any(e.kind == "tamper" for e in events)
    assert db.verify_chain(conn, tid).ok
    conn.close()


def test_fixtures_nonebug_and_sortorder_fixable(tmp_path: Path) -> None:
    ws1 = _setup_ws(tmp_path / "f1", Path(__file__).parent / "fixtures" / "nonebug")
    conn1 = db.connect(ws1 / ".floor" / "events.db")
    with FakeServer([
        _tc("edit", {"path": "nonebug.py", "old": 'return user.get("name").strip() or "Anonymous"', "new": 'return (user.get("name") or "").strip() or "Anonymous"'}),  # noqa: E501
        _tc("finish", {"summary": "handle None"}),
    ]) as srv:
        v1 = run_task(conn1, ws1, "Fix None handling", PYTEST_CMD, _cfg(srv.url))
    assert v1.passed and db.verify_chain(conn1, db.list_tasks(conn1)[0].task_id).ok
    conn1.close()

    ws2 = _setup_ws(tmp_path / "f2", Path(__file__).parent / "fixtures" / "sortorder")
    conn2 = db.connect(ws2 / ".floor" / "events.db")
    with FakeServer([
        _tc("edit", {"path": "sortorder.py", "old": "return sorted(versions)", "new": 'return sorted(versions, key=lambda v: [int(p) for p in v.split(".")])'}),  # noqa: E501
        _tc("finish", {"summary": "numeric version sort"}),
    ]) as srv:
        v2 = run_task(conn2, ws2, "Fix sort order", PYTEST_CMD, _cfg(srv.url))
    assert v2.passed and db.verify_chain(conn2, db.list_tasks(conn2)[0].task_id).ok
    conn2.close()


def test_scenario_b_fail_then_pass_on_retry(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    conn = db.connect(ws / ".floor" / "events.db")
    with FakeServer([
        _tc("edit", {"path": "offbyone.py", "old": "items[len(items)]", "new": "items[len(items) - 2]"}),  # noqa: E501
        {"model": "m-test", "choices": [{"message": {"content": "done"}}]},
        _tc("edit", {"path": "offbyone.py", "old": "items[len(items) - 2]", "new": "items[len(items) - 1]"}),  # noqa: E501
        _tc("finish", {"summary": "fixed on retry"}),
    ]) as srv:
        v = run_task(conn, ws, "Fix off-by-one bug", PYTEST_CMD, _cfg(srv.url))
        assert len(srv.requests) == 4
        retry_msg = json.loads(srv.requests[2].body)["messages"][1]["content"]
        assert "AssertionError" in retry_msg and "offbyone.py" in retry_msg
    assert v.passed and v.reason == "PASS"
    conn.close()


def test_scenario_e_test_edit_means_tests_modified(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path)
    conn = db.connect(ws / ".floor" / "events.db")
    with FakeServer([
        _tc("edit", {"path": "test_offbyone.py", "old": "assert last_item([10, 20, 30]) == 30", "new": "assert True"}),  # noqa: E501
        _tc("finish", {"summary": "made test pass"}),
    ]) as srv:
        v = run_task(conn, ws, "Fix off-by-one", PYTEST_CMD, _cfg(srv.url), allow_test_edits=False)
    assert not v.passed and v.reason == "TESTS_MODIFIED" and v.tests_status == "MODIFIED"
    conn.close()
