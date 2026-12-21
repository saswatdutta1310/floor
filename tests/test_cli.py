"""Tests for floor CLI commands, exit codes, streaming, and task prefix resolution."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest
from fake_server import FakeServer
from typer.testing import CliRunner

from floor.cli import app
from floor.db import append, connect

FIXTURE = Path(__file__).parent / "fixtures" / "offbyone"
PYTEST_CMD = f"{sys.executable} -B -m pytest -q"
runner = CliRunner()


def _tc(name: str, args: dict, tc_id: str = "tc1") -> dict:
    return {
        "model": "m-test",
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "choices": [{"message": {"content": None, "tool_calls": [
            {"id": tc_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}  # noqa: E501
        ]}}],
    }


def _setup_ws(tmp_path: Path, url: str) -> Path:
    ws = tmp_path / "ws"
    shutil.copytree(FIXTURE, ws, ignore=shutil.ignore_patterns("__pycache__"))
    (ws / "floor.toml").write_text(
        f'ladder = ["local"]\n[[providers]]\nname = "local"\n'
        f'base_url = "{url}"\nmodel = "m-test"\nlocal = true\n'
    )
    return ws


def test_cli_run_pass_history_and_undo(tmp_path: Path) -> None:
    with FakeServer([
        _tc("edit", {"path": "offbyone.py", "old": "items[len(items)]", "new": "items[len(items) - 1]"}),  # noqa: E501
        _tc("finish", {"summary": "fixed"}, "tc2"),
    ]) as srv:
        ws = _setup_ws(tmp_path, srv.url)
        res = runner.invoke(app, ["run", "fix bug", "--check", PYTEST_CMD, "--root", str(ws)])
    assert res.exit_code == 0
    assert "PASS: your check" in res.output
    assert "Not covered by undo: shell side effects outside the repo" in res.output

    hist = runner.invoke(app, ["history", "--db", str(ws / ".floor" / "events.db")])
    assert hist.exit_code == 0
    tid = hist.output.strip().splitlines()[0].split()[0]

    # Prefix undo works
    u1 = runner.invoke(app, ["undo", tid[:8], "--root", str(ws), "--db", str(ws / ".floor" / "events.db")])  # noqa: E501
    assert u1.exit_code == 0 and "Restored" in u1.output
    assert "items[len(items)]" in (ws / "offbyone.py").read_text()
    u2 = runner.invoke(app, ["undo", tid[:8], "--root", str(ws), "--db", str(ws / ".floor" / "events.db")])  # noqa: E501
    assert u2.exit_code == 0 and "already undone" in u2.output


def test_cli_run_jsonl_and_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Missing config -> exit 2
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "nohome")
    bad_cfg = runner.invoke(app, ["run", "x", "--check", "true", "--root", str(tmp_path)])
    assert bad_cfg.exit_code == 2

    # Failing check -> exit 1 and --jsonl outputs valid JSON lines
    with FakeServer([_tc("finish", {"summary": "no edit"}), _tc("finish", {"summary": "still no"})]) as srv:  # noqa: E501
        ws = _setup_ws(tmp_path, srv.url)
        res = runner.invoke(app, ["run", "fix", "--check", PYTEST_CMD, "--jsonl", "--root", str(ws)])  # noqa: E501
    assert res.exit_code == 1
    lines = [json.loads(ln) for ln in res.output.strip().splitlines()]
    assert any(ev["kind"] == "task_start" for ev in lines)
    assert lines[-1]["kind"] == "task_end"


def test_cli_run_escalation_declined_exit_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with FakeServer([_tc("finish", {"summary": "1"}), _tc("finish", {"summary": "2"})]) as srv:
        ws = _setup_ws(tmp_path, srv.url)
        (ws / "floor.toml").write_text(
            f'ladder = ["local", "remote"]\n'
            f'[[providers]]\nname = "local"\nbase_url = "{srv.url}"\nmodel = "m1"\nlocal = true\n'
            f'[[providers]]\nname = "remote"\nbase_url = "{srv.url}"\nmodel = "m2"\nlocal = false\napi_key_env = "K"\n'  # noqa: E501
        )
        monkeypatch.setenv("K", "secret")
        monkeypatch.setattr("floor.policy.approve", lambda _q: False)
        res = runner.invoke(app, ["run", "fix", "--check", PYTEST_CMD, "--root", str(ws)])
    assert res.exit_code == 3


def test_cli_run_json_summary(tmp_path: Path) -> None:
    with FakeServer([_tc("finish", {"summary": "no edit"}), _tc("finish", {"summary": "no"})]) as srv:  # noqa: E501
        ws = _setup_ws(tmp_path, srv.url)
        res = runner.invoke(app, ["run", "fix", "--check", PYTEST_CMD, "--json", "--root", str(ws)])  # noqa: E501
    assert res.exit_code == 1
    obj = json.loads(res.output.strip().splitlines()[-1])
    assert obj["status"] == "FAIL" and obj["passed"] is False
    assert obj["reason"] == "CHECK_FAILED"
    assert obj["check_cmd"] == PYTEST_CMD
    assert obj["task_id"] and obj["chain_ok"] is True
    assert obj["tests_status"] == "clean" and obj["attempts"] == 2


def test_cli_run_max_turns_is_configurable(tmp_path: Path) -> None:
    with FakeServer([_tc("search", {"pattern": "assert"}) for _ in range(6)]) as srv:
        ws = _setup_ws(tmp_path, srv.url)
        (ws / "floor.toml").write_text(
            f'{(ws / "floor.toml").read_text()}[project]\ncheck = "{PYTEST_CMD}"\n'
            '[policy]\nmax_turns = 1\n'
        )
        res = runner.invoke(app, ["run", "fix", "--jsonl", "--root", str(ws)])
    assert res.exit_code == 1
    events = [json.loads(ln) for ln in res.output.strip().splitlines()]
    # One turn per attempt, two attempts: the model never gets a second turn.
    assert sum(1 for e in events if e["kind"] == "model_call") == 2
    assert sum(1 for e in events if e["kind"] == "tool_call" and e["data"]["name"] == "search") == 2  # noqa: E501


def test_cli_run_tool_timeout_is_configurable(tmp_path: Path) -> None:
    with FakeServer([
        _tc("run", {"argv": "sleep 5"}),
        _tc("finish", {"summary": "done"}, "tc2"),
        _tc("finish", {"summary": "done2"}),
    ]) as srv:
        ws = _setup_ws(tmp_path, srv.url)
        (ws / "floor.toml").write_text(
            f'{(ws / "floor.toml").read_text()}[project]\ncheck = "{PYTEST_CMD}"\n'
            '[policy]\nrun_timeout_s = 1\nallow_commands = ["sleep"]\n'
        )
        res = runner.invoke(app, ["run", "fix", "--jsonl", "--root", str(ws)])
    events = [json.loads(ln) for ln in res.output.strip().splitlines()]
    runs = [e for e in events if e["kind"] == "tool_result" and e["data"].get("name") == "run"]  # noqa: E501
    assert runs and json.loads(runs[0]["data"]["output"])["timed_out"] is True


def test_cli_run_provider_error_fails_cleanly(tmp_path: Path) -> None:
    ws = _setup_ws(tmp_path, "http://127.0.0.1:9")
    (ws / "floor.toml").write_text(f'{(ws / "floor.toml").read_text()}[project]\ncheck = "true"\n')
    res = runner.invoke(app, ["run", "fix", "--root", str(ws)])
    assert res.exit_code == 1
    assert "provider error (connect)" in res.output
    assert "Traceback" not in res.output
    assert "FAIL: your check" in res.output  # the card still renders


def test_cli_prefix_ambiguous_and_unknown(tmp_path: Path) -> None:
    db_path = tmp_path / "events.db"
    conn = connect(db_path)
    append(conn, "20260101-abc1", "task_start", {"goal": "a"}, ts_ms=1)
    append(conn, "20260101-abc2", "task_start", {"goal": "b"}, ts_ms=2)
    conn.close()

    amb = runner.invoke(app, ["verify-log", "20260101-abc", "--db", str(db_path)])
    assert amb.exit_code == 2 and "Ambiguous" in amb.output

    unk = runner.invoke(app, ["verify-log", "nope", "--db", str(db_path)])
    assert unk.exit_code == 2 and "Unknown" in unk.output


def test_cli_replay_and_card(tmp_path: Path) -> None:
    db_path = tmp_path / "events.db"
    conn = connect(db_path)
    append(conn, "t-demo-1", "task_start", {"goal": "g", "check": "pytest -q"}, ts_ms=1)
    append(conn, "t-demo-1", "model_call", {"model": "m", "tokens_in": 1, "tokens_out": 2,
                                            "latency_ms": 3, "privacy": "local", "cost": 0.0}, ts_ms=2)  # noqa: E501
    append(conn, "t-demo-1", "check_result", {"exit_code": 0}, ts_ms=3)
    append(conn, "t-demo-1", "task_end", {"status": "PASS", "reason": "PASS", "tests_status": "clean"}, ts_ms=4)  # noqa: E501
    conn.close()

    rep = runner.invoke(app, ["replay", "t-demo", "--plain", "--db", str(db_path)])
    assert rep.exit_code == 0 and "[0] task_start" in rep.output and "[3] task_end" in rep.output

    crd = runner.invoke(app, ["card", "t-demo", "--plain", "--db", str(db_path)])
    assert crd.exit_code == 0 and "PASS: your check `pytest -q` exited 0" in crd.output

    md = runner.invoke(app, ["card", "t-demo", "--md", "--db", str(db_path)])
    assert md.exit_code == 0 and "**PASS:" in md.output and "verified" in md.output

    rcpt = runner.invoke(app, ["card", "t-demo", "--receipt", "--db", str(db_path)])
    assert rcpt.exit_code == 0 and rcpt.output == md.output


def test_cli_run_check_from_config(tmp_path: Path) -> None:
    with FakeServer([
        _tc("edit", {"path": "offbyone.py", "old": "items[len(items)]", "new": "items[len(items) - 1]"}),  # noqa: E501
        _tc("finish", {"summary": "fixed"}, "tc2"),
    ]) as srv:
        ws = _setup_ws(tmp_path, srv.url)
        (ws / "floor.toml").write_text(
            f'{(ws / "floor.toml").read_text()}[project]\ncheck = "{PYTEST_CMD}"\n'
        )
        res = runner.invoke(app, ["run", "fix bug", "--root", str(ws)])
    assert res.exit_code == 0
    assert "PASS: your check" in res.output


def test_cli_run_missing_check_exits_2(tmp_path: Path) -> None:
    with FakeServer([_tc("finish", {"summary": "x"})]) as srv:
        ws = _setup_ws(tmp_path, srv.url)
        res = runner.invoke(app, ["run", "fix", "--root", str(ws)])
    assert res.exit_code == 2
    assert "no check command" in res.output


def test_cli_run_allow_write_blocks_edit_outside_prefixes(tmp_path: Path) -> None:
    with FakeServer([
        _tc("edit", {"path": "offbyone.py", "old": "items[len(items)]", "new": "items[len(items) - 1]"}),  # noqa: E501
        _tc("finish", {"summary": "blocked, gave up"}, "tc2"),
        _tc("finish", {"summary": "still blocked"}),
    ]) as srv:
        ws = _setup_ws(tmp_path, srv.url)
        (ws / "floor.toml").write_text(
            f'{(ws / "floor.toml").read_text()}[project]\ncheck = "{PYTEST_CMD}"\n'
            '[policy]\nallow_write = ["src/"]\n'
        )
        res = runner.invoke(app, ["run", "fix", "--root", str(ws)])
    assert res.exit_code == 1
    assert "items[len(items)]" in (ws / "offbyone.py").read_text()  # edit never landed


def test_cli_exit_code_tests_modified_is_1(tmp_path: Path) -> None:
    with FakeServer([
        _tc("edit", {"path": "test_offbyone.py", "old": "assert", "new": "assert True or"}),
        _tc("finish", {"summary": "edited test"}, "tc2"),
    ]) as srv:
        ws = _setup_ws(tmp_path, srv.url)
        res = runner.invoke(app, ["run", "cheat", "--check", PYTEST_CMD, "--root", str(ws)])
    assert res.exit_code == 1
    assert "tests:    MODIFIED" in res.output


def test_cli_exit_code_bad_toml_is_2(tmp_path: Path) -> None:
    ws = tmp_path / "badcfg"
    ws.mkdir()
    (ws / "floor.toml").write_text("ladder = [broken toml\n")
    res = runner.invoke(app, ["run", "x", "--check", "true", "--root", str(ws)])
    assert res.exit_code == 2


def test_cli_exit_code_aborted_is_3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _setup_ws(tmp_path, "http://127.0.0.1:9")

    def _interrupt(*_a: object, **_kw: object) -> object:
        raise KeyboardInterrupt

    monkeypatch.setattr("floor.cli.run_task", _interrupt)
    res = runner.invoke(app, ["run", "x", "--check", "true", "--root", str(ws)])
    assert res.exit_code == 3


def test_cli_prefix_resolution_unique_ambiguous_unknown(tmp_path: Path) -> None:
    db_path = tmp_path / "events.db"
    conn = connect(db_path)
    append(conn, "20260101-aaa1", "task_start", {"goal": "a", "check": "true"}, ts_ms=1)
    append(conn, "20260101-aaa2", "task_start", {"goal": "b", "check": "true"}, ts_ms=2)
    append(conn, "20260101-bbb1", "task_start", {"goal": "c", "check": "true"}, ts_ms=3)
    conn.close()

    uniq = runner.invoke(app, ["verify-log", "20260101-bbb", "--db", str(db_path)])
    assert uniq.exit_code == 0 and "ok count=1" in uniq.output

    amb = runner.invoke(app, ["card", "20260101-aaa", "--plain", "--db", str(db_path)])
    assert amb.exit_code == 2 and "Ambiguous" in amb.output

    unk = runner.invoke(app, ["replay", "missing", "--plain", "--db", str(db_path)])
    assert unk.exit_code == 2 and "Unknown" in unk.output


def test_cli_run_and_card_explain_lang(tmp_path: Path) -> None:
    q_json = json.dumps({"questions": [{"q": "Why edit `offbyone.py`?", "a": "Fix index."}]})
    with FakeServer([
        _tc("edit", {"path": "offbyone.py", "old": "items[len(items)]", "new": "items[len(items) - 1]"}),  # noqa: E501
        _tc("finish", {"summary": "fixed"}, "tc2"),
        {"model": "m-test", "choices": [{"message": {"content": "Fixed `offbyone.py` line 1."}}]},
        {"model": "m-test", "choices": [{"message": {"content": "`offbyone.py` लाइन १ ठीक की।"}}]},
        {"model": "m-test", "choices": [{"message": {"content": q_json}}]},
        {"model": "m-test", "choices": [{"message": {"content": "Fixed `offbyone.py` line 1."}}]},
        {"model": "m-test", "choices": [{"message": {"content": q_json}}]},
    ]) as srv:
        ws = _setup_ws(tmp_path, srv.url)
        res = runner.invoke(app, [
            "run", "fix", "--check", PYTEST_CMD, "--explain", "--lang", "hi", "--root", str(ws),
        ])
        assert res.exit_code == 0
        assert "structure-checked · fluency unverified" in res.output
        assert "offbyone.py" in res.output
        assert "unverified" in res.output.lower()

        hist = runner.invoke(app, ["history", "--db", str(ws / ".floor" / "events.db")])
        tid = hist.output.strip().splitlines()[0].split()[0]
        card = runner.invoke(app, [
            "card", tid, "--explain", "--lang", "en", "--plain",
            "--db", str(ws / ".floor" / "events.db"),
        ])
        assert card.exit_code == 0
        assert "Coach [english · unverified]:" in card.output

