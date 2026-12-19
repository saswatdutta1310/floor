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
    assert {s["function"]["name"] for s in SCHEMAS} == {"read", "search"}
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
