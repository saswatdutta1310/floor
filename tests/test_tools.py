"""Tests for confined workspace tools, policy enforcement, and ledger logging."""

from __future__ import annotations

import json
from pathlib import Path

from floor import db
from floor.config import Config, Policy, Provider
from floor.tools import SCHEMAS, ToolContext, dispatch


def _ctx(tmp_path: Path, approve=lambda _: False, max_files: int = 5, max_lines: int = 200):
    conn = db.connect(tmp_path / ".floor" / "events.db")
    cfg = Config(
        providers=[Provider(name="local", base_url="http://localhost:11434/v1", model="m", local=True)],  # noqa: E501
        ladder=["local"],
        policy=Policy(max_files=max_files, max_lines=max_lines),
    )
    return ToolContext(conn=conn, task_id="t1", root=tmp_path, cfg=cfg, approve=approve)


def test_read_limits_and_redaction(tmp_path: Path) -> None:
    assert {s["function"]["name"] for s in SCHEMAS} == {"read", "search", "edit"}
    ctx = _ctx(tmp_path)
    (tmp_path / "big.txt").write_text("\n".join(f"line {i}" for i in range(1, 500)), encoding="utf-8")  # noqa: E501
    res = dispatch(ctx, "read", {"path": "big.txt", "start": 1, "end": 450})
    assert len(res.splitlines()) == 400
    (tmp_path / "wide.txt").write_text("x" * 30000, encoding="utf-8")
    assert len(dispatch(ctx, "read", {"path": "wide.txt"}).encode("utf-8")) <= 20480
    (tmp_path / "sec.txt").write_text("key=AKIAIOSFODNN7EXAMPLE", encoding="utf-8")
    assert "[REDACTED:aws_key]" in dispatch(ctx, "read", {"path": "sec.txt"})
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    assert "policy_block" in json.loads(dispatch(ctx, "read", {"path": ".env"}))["error"]
    assert "policy_block" in json.loads(dispatch(ctx, "read", {"path": "../outside.txt"}))["error"]
    ctx.conn.close()


def test_search_filters_binaries_excludes_and_caps_matches(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    (tmp_path / "a.py").write_text("\n".join(f"hit_{i}" for i in range(60)), encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"\x00hit_binary")
    (tmp_path / ".env").write_text("hit_env", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "cfg").write_text("hit_git", encoding="utf-8")
    lines = dispatch(ctx, "search", {"pattern": "hit_"}).splitlines()
    assert len(lines) == 50 and all(line.startswith("a.py:") for line in lines)
    assert "invalid regex" in json.loads(dispatch(ctx, "search", {"pattern": "["}))["error"]
    ctx.conn.close()


def test_edit_exact_ambiguous_create_and_tamper(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, approve=lambda _: False)
    (tmp_path / "dup.py").write_text("x = 1\ny = 2\nx = 1\n", encoding="utf-8")
    amb = json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "x = 1", "new": "x = 9"}))
    assert amb["error"] == "ambiguous" and amb["lines"] == [1, 3]
    assert json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "missing", "new": "z"}))["error"] == "no_match"  # noqa: E501
    assert "only allowed" in json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "", "new": "a"}))["error"]  # noqa: E501
    assert json.loads(dispatch(ctx, "edit", {"path": "new.py", "old": "", "new": "a = 1\n"}))["ok"]
    assert ctx.originals["new.py"] is None
    assert json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "y = 2", "new": "y = 3"}))["ok"]  # noqa: E501
    assert json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "y = 3", "new": "y = 4"}))["ok"]  # noqa: E501
    assert db.get_blob(ctx.conn, ctx.originals["dup.py"]) == b"x = 1\ny = 2\nx = 1\n"
    assert "policy_block" in json.loads(dispatch(ctx, "edit", {"path": "dup.py", "old": "y = 2", "new": "AKIAIOSFODNN7EXAMPLE"}))["error"]  # noqa: E501
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("assert False\n", encoding="utf-8")
    dispatch(ctx, "edit", {"path": "tests/test_x.py", "old": "False", "new": "True"})
    assert any(e.kind == "tamper" for e in db.iter_events(ctx.conn, "t1"))
    ctx.conn.close()
