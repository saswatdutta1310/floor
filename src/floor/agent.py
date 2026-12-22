"""Task execution loop: snapshot, tool turns, verification, focused retry, and escalation."""
from __future__ import annotations

import difflib
import json
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from floor import db, policy, snapshot, tools, verify
from floor.config import Config, Provider
from floor.providers import ChatClient, Ladder, ProviderError

_SYS = "You are a focused coding agent. Use the provided tools to solve the task, then call finish."
_CTX_LIMIT = 4000


def clip_context(text: str, limit: int = _CTX_LIMIT) -> str:
    """Clip long tool results before they enter the conversation context."""
    if len(text) <= limit:
        return text
    keep = limit // 2
    return f"{text[:keep]}\n...[clipped {len(text) - limit} chars]...\n{text[-keep:]}"


def _focused(ctx: tools.ToolContext, text: str, chk: verify.CheckResult) -> str:
    chunks: list[str] = []
    for rel_p, sha in sorted(ctx.originals.items()):
        orig = db.get_blob(ctx.conn, sha).decode("utf-8", errors="replace") if sha else ""
        cur_p = ctx.root / rel_p
        cur = cur_p.read_text(encoding="utf-8", errors="replace") if cur_p.is_file() else ""
        chunks.extend(difflib.unified_diff(orig.splitlines(True), cur.splitlines(True), f"a/{rel_p}", f"b/{rel_p}"))  # noqa: E501
    return f"{text}\n\nCheck output (last 40 lines):\n{chk.tail}\n\nDiff:\n{''.join(chunks)}"


def _run_attempt(
    ctx: tools.ToolContext, prov: Provider, prompt: str, check: str,
    before: dict[str, str], allow_test_edits: bool, attempt: int,
) -> tuple[verify.CheckResult, verify.Verdict]:
    client = ChatClient(prov)
    msgs: list[dict[str, Any]] = [{"role": "system", "content": _SYS}, {"role": "user", "content": prompt}]  # noqa: E501
    for _ in range(ctx.cfg.policy.max_turns):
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
            msgs.append({"role": "tool", "tool_call_id": tc.id, "content": clip_context(res)})
        if finished:
            break
    db.append(ctx.conn, ctx.task_id, "check_start", {"cmd": check, "attempt": attempt})
    chk = verify.run_check(ctx.root, check, timeout=ctx.cfg.policy.check_timeout_s)
    db.append(ctx.conn, ctx.task_id, "check_result", {
        "exit_code": chk.exit_code, "duration_ms": chk.duration_ms,
        "timed_out": chk.timed_out, "tail": chk.tail,
    })
    tamper = verify.diff_surface(before, verify.hash_test_surface(ctx.root, ctx.cfg.verify.test_globs))  # noqa: E501
    return chk, verify.verdict(chk, tamper, allow_test_edits)


def run_task(
    conn: Any, root: Path | str, text: str, check: str, cfg: Config,
    allow_test_edits: bool = False, approve: Callable[[str], bool] = policy.approve,
) -> verify.Verdict:
    """Run a task end-to-end with snapshot, tool loop, verification, retry, and escalation."""
    root_p = Path(root).resolve()
    task_id = f"{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    def end(st: str, reason: str, tst: str, att: int) -> None:
        db.append(conn, task_id, "task_end", {"status": st, "reason": reason, "tests_status": tst, "attempt": att})  # noqa: E501
    snapshot.acquire_lock(root_p)
    try:
        snapshot.take_snapshot(conn, root_p, task_id)
        before = verify.hash_test_surface(root_p, cfg.verify.test_globs)
        db.append(conn, task_id, "test_hash", {"files": before})
        db.append(conn, task_id, "task_start", {"goal": text, "check": check, "allow_test_edits": allow_test_edits})  # noqa: E501
        ctx, ladder = tools.ToolContext(conn, task_id, root_p, cfg, approve, set(before)), Ladder(cfg)  # noqa: E501
        prov = ladder.current()
        chk, v = _run_attempt(ctx, prov, text, check, before, allow_test_edits, 1)
        if v.passed or v.reason == "TESTS_MODIFIED":
            end("PASS" if v.passed else "FAIL", v.reason, v.tests_status, 1)
            return v
        db.append(conn, task_id, "retry", {"attempt": 2, "model": prov.model, "reason": v.reason})
        chk, v = _run_attempt(ctx, prov, _focused(ctx, text, chk), check, before, allow_test_edits, 2)  # noqa: E501
        if v.passed or v.reason == "TESTS_MODIFIED":
            end("PASS" if v.passed else "FAIL", v.reason, v.tests_status, 2)
            return v
        if (nxt := ladder.next()) is None:
            end("FAIL", v.reason, v.tests_status, 2)
            return v
        if Ladder.leaves_local(prov, nxt):
            ok = approve(f"Escalate to {nxt.name} ({nxt.model})? [{Ladder.privacy_tag(nxt)}]")
            db.append(conn, task_id, "approval", {"kind": "escalate", "from": prov.name, "to": nxt.name, "approved": ok})  # noqa: E501
            if not ok:
                end("FAIL", "ESCALATION_DECLINED", v.tests_status, 2)
                return v
        db.append(conn, task_id, "escalate", {"from": prov.name, "to": nxt.name, "model": nxt.model})  # noqa: E501
        _, v = _run_attempt(ctx, nxt, _focused(ctx, text, chk), check, before, allow_test_edits, 3)
        end("PASS" if v.passed else "FAIL", v.reason, v.tests_status, 3)
        return v
    except KeyboardInterrupt:
        db.append(conn, task_id, "task_end", {"status": "ABORTED", "reason": "INTERRUPTED"})
        raise
    except ProviderError as exc:
        db.append(conn, task_id, "task_end", {"status": "FAIL", "reason": f"PROVIDER_ERROR:{exc.kind}"})  # noqa: E501
        raise
    finally:
        snapshot.release_lock(root_p)
