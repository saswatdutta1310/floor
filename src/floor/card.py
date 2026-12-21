"""Pure event reducer, one-screen proof card, markdown receipt, and exports."""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from floor.db import Event


@dataclass(frozen=True)
class Attempt:
    model: str; tokens_in: int | None; tokens_out: int | None; latency_ms: int; exit_code: int | None  # noqa: E702,E501


@dataclass(frozen=True)
class TaskState:
    task_id: str; status: Literal["RUNNING", "PASS", "FAIL", "ABORTED"]; phase: Literal["SNAP", "EDIT", "CHECK", "RETRY", "ESCALATE", "PROOF"]  # noqa: E702,E501
    attempts: tuple[Attempt, ...]; files_touched: tuple[str, ...]; lines_touched: int; max_files: int; max_lines: int  # noqa: E702,E501
    tests_status: Literal["clean", "MODIFIED", "ALLOWED"]; tamper_paths: tuple[str, ...]; privacy_tags: tuple[str, ...]  # noqa: E702,E501
    cost: float | Literal["unverified"]; blocks: tuple[dict[str, Any], ...]; approvals: tuple[dict[str, Any], ...]  # noqa: E702,E501
    check_cmd: str | None; snapshot_backend: str | None; chain_ok: bool; chain_head: str | None = None  # noqa: E702,E501
    goal: str = ""; undone: bool = False; reason: str | None = None; event_count: int = 0  # noqa: E702,E501


def _tok(cur: int | None, val: Any, first: bool) -> int | None:
    ok = isinstance(val, int) and not isinstance(val, bool)
    return val if (ok and first) else (cur + val if ok and cur is not None else None)


def reduce(events: Iterable[Event], chain_ok: bool = True) -> TaskState:
    """Reduce an ordered event iterable into a frozen TaskState."""
    tid, st, ph, goal, cmd, bk, allow_te, mf, ml, ts, undone, rsn = "", "RUNNING", "SNAP", "", None, None, False, 5, 200, "clean", False, None  # noqa: E501
    atts: list[Attempt] = []
    cur: dict[str, Any] | None = None
    files, lines, tamper, priv, blks, apprs = [], 0, [], [], [], []
    pend: tuple[str, int] | None = None
    cost_sum, has_mc, head, cnt = None, False, None, 0
    for ev in events:
        tid, head, cnt = ev.task_id, ev.hash, cnt + 1
        d: dict[str, Any] = ev.data if isinstance(ev.data, dict) else {}
        k = ev.kind
        if k in ("snapshot", "test_hash"): bk, ph = d.get("backend", bk), "SNAP"  # noqa: E701
        elif k == "task_start": goal, cmd, allow_te, mf, ml, ph = str(d.get("goal", "")), d.get("check"), bool(d.get("allow_test_edits", False)), int(d.get("max_files", 5)), int(d.get("max_lines", 200)), "SNAP"  # noqa: E501,E701
        elif k == "model_call":
            has_mc = True
            if (tag := d.get("privacy")) and tag not in priv: priv.append(tag)  # noqa: E701
            c = d.get("cost")
            cost_sum = -1.0 if (c is None or cost_sum == -1.0) else (cost_sum or 0.0) + float(c)
            if d.get("role") != "coach":
                ph = "EDIT"
                first, cur = cur is None, cur or {"m": "unverified", "ti": None, "to": None, "lat": 0}  # noqa: E501
                cur["m"], cur["lat"] = str(d.get("model", cur["m"])), cur["lat"] + int(d.get("latency_ms") or 0)  # noqa: E501
                cur["ti"], cur["to"] = _tok(cur["ti"], d.get("tokens_in"), first), _tok(cur["to"], d.get("tokens_out"), first)  # noqa: E501
        elif k == "tool_call":
            ph = "EDIT"
            if d.get("name") == "edit" and isinstance(a := d.get("args"), dict):
                pend = (str(a.get("path", "")), len(str(a.get("old", "")).splitlines()) + len(str(a.get("new", "")).splitlines()))  # noqa: E501
        elif k == "tool_result" and d.get("name") == "edit" and pend is not None:
            if not str(d.get("output", "")).startswith('{"error"'):
                if pend[0] and pend[0] not in files: files.append(pend[0])  # noqa: E701
                lines += pend[1]
            pend = None
        elif k == "policy_block": blks.append(d); pend = None  # noqa: E701,E702
        elif k == "approval": apprs.append(d)  # noqa: E701
        elif k == "tamper":
            if (p := str(d.get("path", ""))) and p not in tamper: tamper.append(p)  # noqa: E701
            ts = "ALLOWED" if allow_te else "MODIFIED"
        elif k == "check_start": cmd, ph = d.get("cmd", cmd), "CHECK"  # noqa: E701
        elif k == "check_result":
            ph, a = "CHECK", cur or {"m": "unverified", "ti": None, "to": None, "lat": 0}
            atts.append(Attempt(a["m"], a["ti"], a["to"], a["lat"], d.get("exit_code"))); cur = None  # noqa: E501,E702
        elif k in ("retry", "escalate"): ph = "RETRY" if k == "retry" else "ESCALATE"  # noqa: E701
        elif k == "task_end": st, rsn, ts, ph = d.get("status", st), d.get("reason"), d.get("tests_status", ts), "PROOF"  # noqa: E501,E701
        elif k == "undo": undone, ph = True, "PROOF"  # noqa: E701
    if cur is not None: atts.append(Attempt(cur["m"], cur["ti"], cur["to"], cur["lat"], None))  # noqa: E501,E701
    cost: float | Literal["unverified"] = "unverified" if (not has_mc or cost_sum is None or cost_sum < 0) else cost_sum  # noqa: E501
    return TaskState(tid, st, ph, tuple(atts), tuple(files), lines, mf, ml, ts, tuple(tamper), tuple(priv), cost, tuple(blks), tuple(apprs), cmd, bk, chain_ok, head, goal, undone, rsn, cnt)  # type: ignore[arg-type]  # noqa: E501
def reduce_until(events: Iterable[Event], seq: int, chain_ok: bool = True) -> TaskState:
    """Reduce events up to and including sequence number `seq`."""
    return reduce((e for e in events if e.seq <= seq), chain_ok=chain_ok)
def _verdict(s: TaskState) -> str:
    tw = {"clean": "untouched", "MODIFIED": "MODIFIED", "ALLOWED": "edited (allowed)"}[s.tests_status]  # noqa: E501
    n, rc, cmd = len(s.attempts), s.attempts[-1].exit_code if s.attempts else None, s.check_cmd or "check"  # noqa: E501
    if s.status == "PASS": return f"PASS: your check `{cmd}` exited {rc if rc is not None else 0} on attempt {n}. Tests {tw}."[:80]  # noqa: E501,E701
    if s.status == "ABORTED": return f"ABORTED: task interrupted on attempt {n}. Tests {tw}."[:80]  # noqa: E501,E701
    if s.status == "RUNNING": return f"RUNNING: `{cmd}` in progress (attempt {n}). Tests {tw}."[:80]  # noqa: E501,E701
    return f"FAIL: your check `{cmd}` {f'exited {rc}' if rc is not None else (s.reason or 'failed')} on attempt {n}. Tests {tw}."[:80]  # noqa: E501
def render_card(s: TaskState) -> str:
    """Render a one-screen proof card (<=24 lines, <=80 cols)."""
    atts = s.attempts
    tin = sum(a.tokens_in for a in atts) if atts and all(a.tokens_in is not None for a in atts) else None  # type: ignore[misc]  # noqa: E501
    tout = sum(a.tokens_out for a in atts) if atts and all(a.tokens_out is not None for a in atts) else None  # type: ignore[misc]  # noqa: E501
    lines = [_verdict(s)] + (["LOG INVALID: hash chain verification failed!"] if not s.chain_ok else []) + [  # noqa: E501
        f"model:    {atts[-1].model if atts else 'unverified'} | attempts: {len(atts)}",
        f"tokens:   {f'{tin}/{tout}' if tin is not None and tout is not None else 'unverified'} | latency: {f'{sum(a.latency_ms for a in atts)}ms' if atts else 'unverified'} | cost: {'unverified' if s.cost == 'unverified' else f'${s.cost:.4f}'}",  # noqa: E501
        f"privacy:  {', '.join(s.privacy_tags) if s.privacy_tags else 'unverified'}",
        f"tests:    {s.tests_status}" + (f" ({', '.join(s.tamper_paths)})" if s.tamper_paths else ""),  # noqa: E501
        f"blast:    {len(s.files_touched)}/{s.max_files} files, {s.lines_touched}/{s.max_lines} lines",  # noqa: E501
        f"undo:     floor undo {s.task_id}" + (" [undone]" if s.undone else ""),
        "Not covered by undo: shell side effects outside the repo",
    ]
    return "\n".join(ln[:80] for ln in lines[:24])
def render_md(s: TaskState) -> str:
    """Render a markdown PR receipt; never claims verified when chain_ok is False."""
    atts, unk = s.attempts, ("unknown" if not s.chain_ok else "unverified")
    rc = atts[-1].exit_code if atts and atts[-1].exit_code is not None else unk
    return "\n".join([
        f"**{_verdict(s)}**", f"- **Check:** `{s.check_cmd or 'none'}` (exit {rc})",
        f"- **Attempts:** {len(atts)} | **Tests:** {s.tests_status}",
        f"- **Model:** {atts[-1].model if atts else unk} | **Privacy:** {', '.join(s.privacy_tags) or unk}",  # noqa: E501
        f"- **Undo:** `floor undo {s.task_id}`",
        f"- **Chain:** {'verified' if s.chain_ok else 'LOG INVALID'} (`{(s.chain_head or 'none')[:12]}`)",  # noqa: E501
    ])
def summary(s: TaskState) -> dict[str, Any]:
    """Build a machine-readable run summary for scripting and CI gates."""
    return {
        "task_id": s.task_id,
        "status": s.status,
        "passed": s.status == "PASS",
        "reason": s.reason,
        "check_cmd": s.check_cmd,
        "check_exit_code": s.attempts[-1].exit_code if s.attempts else None,
        "model": s.attempts[-1].model if s.attempts else None,
        "attempts": len(s.attempts),
        "files_touched": list(s.files_touched),
        "lines_touched": s.lines_touched,
        "tests_status": s.tests_status,
        "tamper_paths": list(s.tamper_paths),
        "privacy": list(s.privacy_tags),
        "cost": None if s.cost == "unverified" else s.cost,
        "chain_ok": s.chain_ok,
        "undone": s.undone,
        "event_count": s.event_count,
    }


def jsonl(events: Iterable[Event]) -> str:
    """Serialize events as JSON Lines."""
    return "\n".join(json.dumps({"task_id": e.task_id, "seq": e.seq, "ts_ms": e.ts_ms, "kind": e.kind, "data": e.data, "prev": e.prev, "hash": e.hash}, separators=(",", ":")) for e in events)  # noqa: E501
def plain_lines(events: Iterable[Event]) -> str:
    """Format events as plain-text timeline lines."""
    return "\n".join(f"[{e.seq}] {e.kind} {json.dumps(e.data, separators=(',', ':'))}" for e in events)  # noqa: E501
