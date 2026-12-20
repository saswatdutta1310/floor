"""Tests for event reducer, proof card, markdown receipt, and exports."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from rich.cells import cell_len
from typer.testing import CliRunner

from floor.card import jsonl, plain_lines, reduce, reduce_until, render_card, render_md
from floor.cli import app as cli_app
from floor.db import Event, append, connect


def _ev(seq: int, kind: str, data: dict, task_id: str = "20260101-000000-abcd") -> Event:
    return Event(task_id=task_id, seq=seq, ts_ms=1000 + seq, kind=kind, data=data,
                 prev="0" * 64, hash=f"{seq:064x}")


def test_reduce_empty_and_unknown_events() -> None:
    s0 = reduce([])
    assert s0.task_id == "" and s0.status == "RUNNING" and s0.cost == "unverified"
    evs = [
        _ev(0, "snapshot", {"backend": "copy", "snap_id": "x"}),
        _ev(1, "future_unknown_kind", {"foo": "bar"}),
        _ev(2, "task_start", {"goal": "fix", "check": "pytest -q"}),
    ]
    s = reduce(evs)
    assert s.snapshot_backend == "copy"
    assert s.check_cmd == "pytest -q"
    assert s.phase == "SNAP"
    with pytest.raises(FrozenInstanceError):
        s.status = "PASS"  # type: ignore[misc]


def test_reduce_attempts_cost_tamper_and_scrub() -> None:
    evs = [
        _ev(0, "snapshot", {"backend": "copy", "snap_id": "t1"}),
        _ev(1, "task_start", {"goal": "fix bug", "check": "pytest -q", "allow_test_edits": False}),
        _ev(2, "model_call", {"model": "qwen", "tokens_in": 100, "tokens_out": 50,
                              "latency_ms": 200, "privacy": "local", "cost": 0.0}),
        _ev(3, "tool_call", {"name": "edit", "args": {"path": "a.py", "old": "x", "new": "y\nz"}}),
        _ev(4, "tool_result", {"name": "edit", "output": '{"ok": true, "path": "a.py"}'}),
        _ev(5, "check_start", {"cmd": "pytest -q", "attempt": 1}),
        _ev(6, "check_result", {"exit_code": 1, "duration_ms": 50, "timed_out": False, "tail": ""}),
        _ev(7, "retry", {"attempt": 2, "model": "qwen", "reason": "CHECK_FAILED"}),
        _ev(8, "model_call", {"model": "gpt", "tokens_in": None, "tokens_out": 20,
                              "latency_ms": 300, "privacy": "code-sent-to-remote", "cost": None}),
        _ev(9, "check_result", {"exit_code": 0, "duration_ms": 40, "timed_out": False, "tail": ""}),
        _ev(10, "task_end", {"status": "PASS", "reason": "PASS", "tests_status": "clean", "attempt": 2}),  # noqa: E501
    ]
    full = reduce(evs)
    assert full.status == "PASS" and full.phase == "PROOF"
    assert len(full.attempts) == 2
    assert full.attempts[0].exit_code == 1 and full.attempts[0].tokens_in == 100
    assert full.attempts[1].exit_code == 0 and full.attempts[1].tokens_in is None
    assert full.cost == "unverified"
    assert full.files_touched == ("a.py",) and full.lines_touched == 3
    assert full.privacy_tags == ("local", "code-sent-to-remote")

    mid = reduce_until(evs, 7)
    assert mid.status == "RUNNING" and mid.phase == "RETRY"
    assert len(mid.attempts) == 1 and mid.cost == 0.0


def test_reduce_cost_sum_and_blocks_and_tamper() -> None:
    evs = [
        _ev(0, "task_start", {"goal": "g", "check": "pytest", "allow_test_edits": False}),
        _ev(1, "model_call", {"model": "r1", "tokens_in": 10, "tokens_out": 10,
                              "latency_ms": 10, "privacy": "code-sent-to-r", "cost": 0.002}),
        _ev(2, "policy_block", {"name": "read", "reason": "denied"}),
        _ev(3, "approval", {"kind": "escalate", "approved": True}),
        _ev(4, "tamper", {"path": "tests/test_a.py"}),
        _ev(5, "model_call", {"model": "r1", "tokens_in": 20, "tokens_out": 10,
                              "latency_ms": 15, "privacy": "code-sent-to-r", "cost": 0.003}),
        _ev(6, "check_result", {"exit_code": 1}),
        _ev(7, "task_end", {"status": "FAIL", "reason": "TESTS_MODIFIED", "tests_status": "MODIFIED"}),  # noqa: E501
    ]
    s = reduce(evs, chain_ok=False)
    assert s.cost == pytest.approx(0.005)
    assert s.tests_status == "MODIFIED" and s.tamper_paths == ("tests/test_a.py",)
    assert len(s.blocks) == 1 and len(s.approvals) == 1
    assert not s.chain_ok
    assert s.attempts[0].tokens_in == 30 and s.attempts[0].latency_ms == 25


def test_render_card_bounds_unverified_and_invalid_chain() -> None:
    evs = [
        _ev(0, "task_start", {"goal": "g", "check": "pytest -q"}),
        _ev(1, "model_call", {"model": "m1", "tokens_in": None, "tokens_out": None,
                              "latency_ms": 12, "privacy": "local", "cost": None}),
        _ev(2, "check_result", {"exit_code": 0}),
        _ev(3, "task_end", {"status": "PASS", "reason": "PASS", "tests_status": "clean", "attempt": 1}),  # noqa: E501
    ]
    card = render_card(reduce(evs))
    lines = card.splitlines()
    assert len(lines) <= 24
    assert all(len(ln) <= 80 for ln in lines)
    assert lines[0] == "PASS: your check `pytest -q` exited 0 on attempt 1. Tests untouched."
    assert "unverified" in card
    assert "Not covered by undo: shell side effects outside the repo" in card
    assert "LOG INVALID" not in card

    bad_card = render_card(reduce(evs, chain_ok=False))
    assert "LOG INVALID" in bad_card
    assert len(bad_card.splitlines()) <= 24


def test_render_md_and_exports() -> None:
    evs = [
        _ev(0, "task_start", {"goal": "g", "check": "pytest -q"}),
        _ev(1, "model_call", {"model": "m1", "tokens_in": 10, "tokens_out": 5,
                              "latency_ms": 12, "privacy": "local", "cost": 0.0}),
        _ev(2, "check_result", {"exit_code": 0}),
        _ev(3, "task_end", {"status": "PASS", "reason": "PASS", "tests_status": "clean"}),
    ]
    md = render_md(reduce(evs))
    assert "PASS:" in md and "`pytest -q`" in md and "exit 0" in md
    assert "m1" in md and "local" in md and "floor undo" in md
    assert evs[-1].hash[:12] in md and "verified" in md

    bad_md = render_md(reduce(evs, chain_ok=False))
    assert "verified" not in bad_md.lower()
    assert "LOG INVALID" in bad_md

    jl = jsonl(evs)
    assert len(jl.splitlines()) == 4 and '"kind":"task_start"' in jl
    pl = plain_lines(evs)
    assert "[0] task_start" in pl and "[3] task_end" in pl


def test_reduce_purity_determinism_and_monotonicity() -> None:
    evs = [
        _ev(0, "snapshot", {"backend": "copy", "snap_id": "s1"}),
        _ev(1, "task_start", {"goal": "fix", "check": "pytest -q"}),
        _ev(2, "model_call", {"model": "m1", "tokens_in": 10, "tokens_out": 5,
                              "latency_ms": 20, "privacy": "local", "cost": 0.001}),
        _ev(3, "tool_call", {"name": "edit", "args": {"path": "a.py", "old": "1", "new": "2"}}),
        _ev(4, "tool_result", {"name": "edit", "output": '{"ok": true}'}),
        _ev(5, "policy_block", {"name": "read", "reason": "denied"}),
        _ev(6, "approval", {"kind": "escalate", "approved": True}),
        _ev(7, "tamper", {"path": "tests/test_a.py"}),
        _ev(8, "check_result", {"exit_code": 1}),
        _ev(9, "model_call", {"model": "m2", "tokens_in": 20, "tokens_out": 10,
                              "latency_ms": 30, "privacy": "remote", "cost": 0.002}),
        _ev(10, "check_result", {"exit_code": 0}),
        _ev(11, "task_end", {"status": "PASS", "reason": "PASS", "tests_status": "MODIFIED"}),
    ]
    s1 = reduce(evs)
    s2 = reduce(evs)
    assert s1 == s2
    assert reduce_until(evs, evs[-1].seq) == s1

    prev = reduce_until(evs, -1)
    assert prev.event_count == 0
    for seq in range(len(evs)):
        cur = reduce_until(evs, seq)
        assert cur.event_count >= prev.event_count
        assert len(cur.attempts) >= len(prev.attempts)
        assert len(cur.files_touched) >= len(prev.files_touched)
        assert cur.lines_touched >= prev.lines_touched
        assert len(cur.blocks) >= len(prev.blocks)
        assert len(cur.approvals) >= len(prev.approvals)
        assert len(cur.tamper_paths) >= len(prev.tamper_paths)
        assert len(cur.privacy_tags) >= len(prev.privacy_tags)
        prev = cur


def test_cost_unverified_when_any_attempt_lacks_price() -> None:
    # First attempt lacks price, second has price -> still unverified
    evs = [
        _ev(0, "task_start", {"goal": "g", "check": "pytest -q"}),
        _ev(1, "model_call", {"model": "m1", "tokens_in": 10, "tokens_out": 5,
                              "latency_ms": 10, "privacy": "local", "cost": None}),
        _ev(2, "check_result", {"exit_code": 1}),
        _ev(3, "model_call", {"model": "m2", "tokens_in": 10, "tokens_out": 5,
                              "latency_ms": 10, "privacy": "remote", "cost": 0.005}),
        _ev(4, "check_result", {"exit_code": 0}),
        _ev(5, "task_end", {"status": "PASS", "reason": "PASS", "tests_status": "clean"}),
    ]
    st = reduce(evs)
    assert st.cost == "unverified"
    assert "cost: unverified" in render_card(st)


def test_unknown_event_kind_with_non_dict_data_does_not_crash() -> None:
    evs = [
        _ev(0, "unknown_future_event", None),  # type: ignore[arg-type]
        _ev(1, "another_unknown", ["list", "payload"]),  # type: ignore[arg-type]
    ]
    st = reduce(evs)
    assert st.event_count == 2
    assert st.status == "RUNNING"
    assert "LOG INVALID" in render_card(reduce(evs, chain_ok=False))
    assert "verified" not in render_md(reduce(evs, chain_ok=False)).lower()


def test_golden_replay_plain_and_card_nocolor_80x24(tmp_path: Path) -> None:
    golden_dir = Path(__file__).parent / "golden"
    db_path = tmp_path / "events.db"
    conn = connect(db_path)
    tid = "20260101-000000-gold"
    hi = "जांच विफल: यह एक लंबा हिंदी स्पष्टीकरण है जो अस्सी कॉलम से अधिक है"
    bn = "প্রবেশ নিষেধ: এটি একটি বাংলা ব্যাখ্যা"
    append(conn, tid, "task_start", {"goal": hi, "check": "pytest -q"}, ts_ms=1)
    append(conn, tid, "model_call", {
        "model": "qwen-7b", "tokens_in": 120, "tokens_out": 45,
        "latency_ms": 250, "privacy": "local", "cost": 0.0,
    }, ts_ms=2)
    append(conn, tid, "policy_block", {"name": "read", "reason": bn}, ts_ms=3)
    append(conn, tid, "check_result", {
        "exit_code": None, "duration_ms": 100, "timed_out": True, "tail": "",
    }, ts_ms=4)
    append(conn, tid, "task_end", {
        "status": "FAIL", "reason": hi, "tests_status": "clean",
    }, ts_ms=5)
    conn.close()

    runner = CliRunner()
    rep = runner.invoke(cli_app, ["replay", tid, "--plain", "--db", str(db_path)])
    assert rep.exit_code == 0
    assert rep.output == (golden_dir / "replay_plain.txt").read_text(encoding="utf-8")

    crd = runner.invoke(
        cli_app,
        ["card", tid, "--db", str(db_path)],
        env={"NO_COLOR": "1", "COLUMNS": "80", "LINES": "24"},
    )
    assert crd.exit_code == 0
    assert "\x1b" not in crd.output
    assert crd.output == (golden_dir / "card_nocolor_80x24.txt").read_text(encoding="utf-8")
    lines = crd.output.splitlines()
    assert len(lines) <= 24
    assert all(cell_len(ln) <= 80 for ln in lines)

    # Also verify Bengali explanation in card verdict stays within 80x24 under NO_COLOR
    bn_long = "পরীক্ষা ব্যর্থ: এটি একটি খুব দীর্ঘ বাংলা ব্যাখ্যা যা আশি কলামের বেশি হতে পারে।"
    bn_card = render_card(reduce([
        _ev(0, "task_start", {"goal": bn_long, "check": "pytest -q"}),
        _ev(1, "task_end", {"status": "FAIL", "reason": bn_long, "tests_status": "clean"}),
    ]))
    bn_lines = bn_card.splitlines()
    assert len(bn_lines) <= 24
    assert all(cell_len(ln) <= 80 for ln in bn_lines)


