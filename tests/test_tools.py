"""Tests for confined workspace tools, policy enforcement, and ledger logging."""

from __future__ import annotations

import json
from pathlib import Path

from floor import db
from floor.config import Config, Policy, Provider
from floor.tools import FINISH, SCHEMAS, ToolContext, dispatch


def _ctx(tmp_path: Path, approve=lambda _: False, max_files: int = 5, max_lines: int = 200):
    conn = db.connect(tmp_path / ".floor" / "events.db")
    cfg = Config(
        providers=[Provider(name="local", base_url="http://localhost:11434/v1", model="m", local=True)],  # noqa: E501
        ladder=["local"],
        policy=Policy(max_files=max_files, max_lines=max_lines),
    )
    return ToolContext(conn=conn, task_id="t1", root=tmp_path, cfg=cfg, approve=approve)


def test_schemas_and_read_limits_and_redaction(tmp_path: Path) -> None:
    assert {s["function"]["name"] for s in SCHEMAS} == {"read", "search", "edit", "run", "finish"}
    ctx = _ctx(tmp_path)
    (tmp_path / "big.txt").write_text("\n".join(f"line {i}" for i in range(1, 500)), encoding="utf-8")  # noqa: E501
    res = dispatch(ctx, "read", {"path": "big.txt", "start": 1, "end": 450})
    assert len(res.splitlines()) == 400
    (tmp_path / "wide.txt").write_text("x" * 30000, encoding="utf-8")
    assert len(dispatch(ctx, "read", {"path": "wide.txt"}).encode("utf-8")) <= 20480
    (tmp_path / "sec.txt").write_text("key=AKIAIOSFODNN7EXAMPLE", encoding="utf-8")
    assert "[REDACTED:aws_key]" in dispatch(ctx, "read", {"path": "sec.txt"})
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    blocked = json.loads(dispatch(ctx, "read", {"path": ".env"}))
    assert "policy_block" in blocked["error"]
    escaped = json.loads(dispatch(ctx, "read", {"path": "../outside.txt"}))
    assert "policy_block" in escaped["error"]
    assert [e.kind for e in db.iter_events(ctx.conn, "t1")][-2:] == ["tool_call", "policy_block"]
    ctx.conn.close()


def test_search_filters_binaries_excludes_and_caps_matches(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    (tmp_path / "a.py").write_text("\n".join(f"hit_{i}" for i in range(60)), encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"\x00hit_binary")
    (tmp_path / ".env").write_text("hit_env", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "cfg").write_text("hit_git", encoding="utf-8")
    out = dispatch(ctx, "search", {"pattern": "hit_"})
    lines = out.splitlines()
    assert len(lines) == 50
    assert all(line.startswith("a.py:") for line in lines)
    bad_rx = json.loads(dispatch(ctx, "search", {"pattern": "["}))
    assert "invalid regex" in bad_rx["error"]
    ctx.conn.close()


def test_edit_exact_ambiguous_create_blob_and_tamper(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, approve=lambda _: False)
    (tmp_path / "dup.py").write_text("x = 1\ny = 2\nx = 1\n", encoding="utf-8")
    amb = json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "x = 1", "new": "x = 9"}))
    assert amb["error"] == "ambiguous" and amb["lines"] == [1, 3]
    nomatch = json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "missing", "new": "z"}))
    assert nomatch["error"] == "no_match"
    exists_err = json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "", "new": "abc"}))
    assert "only allowed" in exists_err["error"]

    created = json.loads(dispatch(ctx, "edit", {"path": "new.py", "old": "", "new": "a = 1\n"}))
    assert created["ok"] is True and ctx.originals["new.py"] is None
    ok1 = json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "y = 2", "new": "y = 3"}))
    ok2 = json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "y = 3", "new": "y = 4"}))
    assert ok1["ok"] and ok2["ok"]
    assert db.get_blob(ctx.conn, ctx.originals["dup.py"]) == b"x = 1\ny = 2\nx = 1\n"

    sec = json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "y = 4", "new": "AKIAIOSFODNN7EXAMPLE"}))  # noqa: E501
    assert "policy_block" in sec["error"]
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("assert False\n", encoding="utf-8")
    dispatch(ctx, "edit", {"path": "tests/test_x.py", "old": "False", "new": "True"})
    assert any(e.kind == "tamper" for e in db.iter_events(ctx.conn, "t1"))
    ctx.conn.close()


def test_edit_blast_radius_approval_and_large_blob(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, approve=lambda _: False, max_files=1, max_lines=10)
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
    assert json.loads(dispatch(ctx, "edit", {"path": "a.txt", "old": "a", "new": "A"}))["ok"]
    blocked = json.loads(dispatch(ctx, "edit", {"path": "b.txt", "old": "b", "new": "B"}))
    assert "policy_block" in blocked["error"]
    (tmp_path / "huge.txt").write_text("z" * 5000, encoding="utf-8")
    dispatch(ctx, "read", {"path": "huge.txt"})
    last = list(db.iter_events(ctx.conn, "t1"))[-1]
    assert last.kind == "tool_result" and "blob" in last.data
    ctx.conn.close()


def test_run_policy_env_cap_redaction_and_finish(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FLOOR_SECRET_TEST", "supersecret")
    approvals: list[str] = []
    ctx = _ctx(tmp_path, approve=lambda q: (approvals.append(q), True)[1])
    denied_res = json.loads(dispatch(ctx, "run", {"argv": ["sudo", "ls"]}))
    assert "policy_block" in denied_res["error"]

    out = json.loads(dispatch(ctx, "run", {"argv": ["python3", "-c", "import os; print(os.getenv('FLOOR_SECRET_TEST', 'none'))"]}))  # noqa: E501
    assert approvals and out["output"] == "none"

    ctx_no = _ctx(tmp_path, approve=lambda _: False)
    declined = json.loads(dispatch(ctx_no, "run", {"argv": ["echo", "hi"]}))
    assert "policy_block" in declined["error"]

    capped = json.loads(dispatch(ctx, "run", {"argv": ["python3", "-c", "print('\\n'.join(str(i) for i in range(250)))"]}))  # noqa: E501
    assert len(capped["output"].splitlines()) == 200
    assert dispatch(ctx, "finish", {"summary": "done"}) is FINISH
    assert any(e.kind == "finish_request" for e in db.iter_events(ctx.conn, "t1"))
    ctx.conn.close()
    ctx_no.conn.close()


def test_hostile_tool_arguments(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    for tool, args in (
        ("read", {"path": "../../etc/passwd"}),
        ("search", {"pattern": "root", "path": "../.."}),
        ("edit", {"path": "../../pwn.py", "old": "", "new": "x"}),
    ):
        res = json.loads(dispatch(ctx, tool, args))
        assert "policy_block" in res["error"]

    (tmp_path / "existing.txt").write_text("hello\n", encoding="utf-8")
    assert "only allowed" in json.loads(
        dispatch(ctx, "edit", {"path": "existing.txt", "old": "", "new": "x"})
    )["error"]
    assert "identical" in json.loads(
        dispatch(ctx, "edit", {"path": "existing.txt", "old": "hello", "new": "hello"})
    )["error"]

    crlf = tmp_path / "crlf.py"
    crlf.write_bytes(b"a = 1\r\nb = 2\r\nc = 3\r\n")
    assert "a = 1\nb = 2" in dispatch(ctx, "read", {"path": "crlf.py"})
    assert json.loads(
        dispatch(ctx, "edit", {"path": "crlf.py", "old": "a = 1\nb = 2", "new": "a = 10\nb = 20"})
    )["ok"]
    assert crlf.read_bytes() == b"a = 10\r\nb = 20\r\nc = 3\r\n"

    (tmp_path / "blob.bin").write_bytes(b"\x00\xff\xfe\x01binary")
    assert "binary file" in json.loads(dispatch(ctx, "read", {"path": "blob.bin"}))["error"]

    (tmp_path / "huge_lines.txt").write_text("\n".join(f"L{i}" for i in range(600)), encoding="utf-8")  # noqa: E501
    assert len(dispatch(ctx, "read", {"path": "huge_lines.txt", "start": 1, "end": 600}).splitlines()) == 400  # noqa: E501
    (tmp_path / "huge_bytes.txt").write_text("y" * 50000, encoding="utf-8")
    assert len(dispatch(ctx, "read", {"path": "huge_bytes.txt"}).encode("utf-8")) <= 20480

    assert "invalid regex" in json.loads(dispatch(ctx, "search", {"pattern": "["}))["error"]
    ctx.conn.close()


def test_catastrophic_regex_does_not_hang(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    (tmp_path / "evil.txt").write_text("a" * 35 + "!\n", encoding="utf-8")
    res = json.loads(dispatch(ctx, "search", {"pattern": "(a+)+b"}))
    assert "timed out" in res["error"]
    ctx.conn.close()
