"""Task execution loop: snapshot, tool turns, verification, focused retry, and escalation."""
from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from floor import db, policy, snapshot, tools, verify
from floor.config import Config, Provider
from floor.providers import ChatClient, Ladder

_SYS = "You are a focused coding agent. Use the provided tools to solve the task, then call finish."


def _run_attempt(
    ctx: tools.ToolContext, prov: Provider, prompt: str, check: str,
    before: dict[str, str], allow_test_edits: bool, attempt: int,
) -> tuple[verify.CheckResult, verify.Verdict]:
    client = ChatClient(prov)
    msgs: list[dict[str, Any]] = [{"role": "system", "content": _SYS}, {"role": "user", "content": prompt}]  # noqa: E501
    for _ in range(25):
        comp = client.complete(msgs, tools.SCHEMAS)
        db.append(ctx.conn, ctx.task_id, "model_call", {
            "model": comp.model, "tokens_in": comp.tokens_in, "tokens_out": comp.tokens_out,
            "latency_ms": comp.latency_ms, "privacy": Ladder.privacy_tag(prov),
            "cost": Ladder.cost(prov, comp),
        })
        if not comp.tool_calls:
            break
        msgs.append({"role": "assistant", "content": comp.text or None, "tool_calls": [
            {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}  # noqa: E501
            for tc in comp.tool_calls]})
        finished = False
        for tc in comp.tool_calls:
            if (res := tools.dispatch(ctx, tc.name, tc.arguments)) is tools.FINISH:
                finished = True
                break
            msgs.append({"role": "tool", "tool_call_id": tc.id, "content": res})
        if finished:
            break
    db.append(ctx.conn, ctx.task_id, "check_start", {"cmd": check, "attempt": attempt})
    chk = verify.run_check(ctx.root, check, timeout=ctx.cfg.policy.check_timeout_s)
    db.append(ctx.conn, ctx.task_id, "check_result", {
        "exit_code": chk.exit_code, "duration_ms": chk.duration_ms,
        "timed_out": chk.timed_out, "tail": chk.tail,
    })
    tamper = verify.diff_surface(before, verify.hash_test_surface(ctx.root))
    return chk, verify.verdict(chk, tamper, allow_test_edits)


def run_task(
    conn: Any, root: Path | str, text: str, check: str, cfg: Config,
    allow_test_edits: bool = False, approve: Callable[[str], bool] = policy.approve,
) -> verify.Verdict:
    """Run a task end-to-end with snapshot, tool loop, verification, retry, and escalation."""
    root_p = Path(root).resolve()
    task_id = f"{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    snapshot.acquire_lock(root_p)
    try:
        snapshot.take_snapshot(conn, root_p, task_id)
        before = verify.hash_test_surface(root_p)
        db.append(conn, task_id, "test_hash", {"files": before})
        db.append(conn, task_id, "task_start", {"goal": text, "check": check, "allow_test_edits": allow_test_edits})  # noqa: E501
        ctx, ladder = tools.ToolContext(conn, task_id, root_p, cfg, approve, set(before)), Ladder(cfg)  # noqa: E501
        _, v = _run_attempt(ctx, ladder.current(), text, check, before, allow_test_edits, 1)
        db.append(conn, task_id, "task_end", {
            "status": "PASS" if v.passed else "FAIL",
            "reason": v.reason, "tests_status": v.tests_status, "attempt": 1,
        })
        return v
    except KeyboardInterrupt:
        db.append(conn, task_id, "task_end", {"status": "ABORTED", "reason": "INTERRUPTED"})
        raise
    finally:
        snapshot.release_lock(root_p)
