"""Pure event-log reducer producing frozen TaskState."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from floor.db import Event


@dataclass(frozen=True)
class Attempt:
    """Aggregated model and check metrics for a single attempt."""

    model: str
    tokens_in: int | None
    tokens_out: int | None
    latency_ms: int
    exit_code: int | None


@dataclass(frozen=True)
class TaskState:
    """Immutable reduced state for a task's event stream."""

    task_id: str
    status: Literal["RUNNING", "PASS", "FAIL", "ABORTED"]
    phase: Literal["SNAP", "EDIT", "CHECK", "RETRY", "ESCALATE", "PROOF"]
    attempts: tuple[Attempt, ...]
    files_touched: tuple[str, ...]
    lines_touched: int
    max_files: int
    max_lines: int
    tests_status: Literal["clean", "MODIFIED", "ALLOWED"]
    tamper_paths: tuple[str, ...]
    privacy_tags: tuple[str, ...]
    cost: float | Literal["unverified"]
    blocks: tuple[dict[str, Any], ...]
    approvals: tuple[dict[str, Any], ...]
    check_cmd: str | None
    snapshot_backend: str | None
    chain_ok: bool
    chain_head: str | None = None
    goal: str = ""
    undone: bool = False
    reason: str | None = None
    event_count: int = 0


def _add_tok(cur: int | None, val: Any, first: bool) -> int | None:
    if not isinstance(val, int) or isinstance(val, bool):
        return None
    return val if first else (None if cur is None else cur + val)


def reduce(events: Iterable[Event], chain_ok: bool = True) -> TaskState:
    """Reduce an ordered event iterable into a frozen TaskState."""
    task_id, status, phase, goal, check_cmd, backend = "", "RUNNING", "SNAP", "", None, None
    allow_test_edits, max_files, max_lines, tests_status, undone, reason = False, 5, 200, "clean", False, None  # noqa: E501
    attempts: list[Attempt] = []
    cur: dict[str, Any] | None = None
    files: list[str] = []
    lines_touched, tamper, privacy, blocks, approvals = 0, [], [], [], []
    pending_edit: tuple[str, int] | None = None
    total_cost: float | None = None
    has_mc, chain_head, count = False, None, 0

    for ev in events:
        task_id, chain_head, count = ev.task_id, ev.hash, count + 1
        d: dict[str, Any] = ev.data if isinstance(ev.data, dict) else {}
        k = ev.kind
        if k == "snapshot":
            backend, phase = d.get("backend"), "SNAP"
        elif k == "test_hash":
            phase = "SNAP"
        elif k == "task_start":
            goal, check_cmd = str(d.get("goal", "")), d.get("check")
            allow_test_edits = bool(d.get("allow_test_edits", False))
            max_files, max_lines = int(d.get("max_files", 5)), int(d.get("max_lines", 200))
            phase = "SNAP"
        elif k == "model_call":
            phase, has_mc = "EDIT", True
            if (tag := d.get("privacy")) and tag not in privacy:
                privacy.append(tag)
            c = d.get("cost")
            if c is None:
                total_cost = -1.0
            elif total_cost != -1.0:
                total_cost = (total_cost or 0.0) + float(c)
            first = cur is None
            if cur is None:
                cur = {"model": str(d.get("model", "unverified")), "tin": None, "tout": None, "lat": 0}  # noqa: E501
            cur["model"] = str(d.get("model", cur["model"]))
            cur["tin"] = _add_tok(cur["tin"], d.get("tokens_in"), first)
            cur["tout"] = _add_tok(cur["tout"], d.get("tokens_out"), first)
            cur["lat"] += int(d.get("latency_ms") or 0)
        elif k == "tool_call":
            phase = "EDIT"
            if d.get("name") == "edit" and isinstance(args := d.get("args"), dict):
                pending_edit = (str(args.get("path", "")), len(str(args.get("old", "")).splitlines()) + len(str(args.get("new", "")).splitlines()))  # noqa: E501
        elif k == "tool_result":
            if d.get("name") == "edit" and pending_edit is not None:
                out = str(d.get("output", ""))
                if not out.startswith('{"error"'):
                    p, ln = pending_edit
                    if p and p not in files:
                        files.append(p)
                    lines_touched += ln
                pending_edit = None
        elif k == "policy_block":
            blocks.append(d)
            pending_edit = None
        elif k == "approval":
            approvals.append(d)
        elif k == "tamper":
            if (p := str(d.get("path", ""))) and p not in tamper:
                tamper.append(p)
            tests_status = "ALLOWED" if allow_test_edits else "MODIFIED"
        elif k == "check_start":
            check_cmd, phase = d.get("cmd", check_cmd), "CHECK"
        elif k == "check_result":
            phase = "CHECK"
            att = cur or {"model": "unverified", "tin": None, "tout": None, "lat": 0}
            attempts.append(Attempt(att["model"], att["tin"], att["tout"], att["lat"], d.get("exit_code")))  # noqa: E501
            cur = None
        elif k == "retry":
            phase = "RETRY"
        elif k == "escalate":
            phase = "ESCALATE"
        elif k == "task_end":
            status = d.get("status", status)
            reason = d.get("reason")
            tests_status = d.get("tests_status", tests_status)
            phase = "PROOF"
        elif k == "undo":
            undone, phase = True, "PROOF"

    if cur is not None:
        attempts.append(Attempt(cur["model"], cur["tin"], cur["tout"], cur["lat"], None))
    cost_out: float | Literal["unverified"] = "unverified" if (not has_mc or total_cost is None or total_cost < 0) else total_cost  # noqa: E501
    return TaskState(
        task_id=task_id, status=status, phase=phase, attempts=tuple(attempts),  # type: ignore[arg-type]
        files_touched=tuple(files), lines_touched=lines_touched, max_files=max_files,
        max_lines=max_lines, tests_status=tests_status, tamper_paths=tuple(tamper),  # type: ignore[arg-type]
        privacy_tags=tuple(privacy), cost=cost_out, blocks=tuple(blocks),
        approvals=tuple(approvals), check_cmd=check_cmd, snapshot_backend=backend,
        chain_ok=chain_ok, chain_head=chain_head, goal=goal, undone=undone,
        reason=reason, event_count=count,
    )


def reduce_until(events: Iterable[Event], seq: int, chain_ok: bool = True) -> TaskState:
    """Reduce events up to and including sequence number `seq`."""
    return reduce((e for e in events if e.seq <= seq), chain_ok=chain_ok)
