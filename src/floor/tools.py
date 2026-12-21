"""Confined workspace tools with policy enforcement, secret redaction, and ledger logging."""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from floor import db, policy
from floor.config import Config
from floor.verify import _ENV_KEEP, _is_test_path

_EXCLUDES = frozenset({".git", ".floor", "node_modules", ".venv", "__pycache__"})
_SEARCH_TIMEOUT_S = 2.0
_SEARCH_WORKER = (
    "import json,re,sys;from pathlib import Path;"
    "rx=re.compile(sys.argv[1]);n=0\n"
    "for rel,fp in json.loads(sys.stdin.read()):\n"
    " for ln,line in enumerate(Path(fp).read_bytes().decode('utf-8',errors='replace').splitlines(),1):\n"  # noqa: E501
    "  if rx.search(line):\n"
    "   print(json.dumps([rel,ln,line]));n+=1\n"
    "   if n>=50:sys.exit(0)\n"
)
FINISH = object()
_S, _I = {"type": "string"}, {"type": "integer"}
_SPEC = (
    ("read", "Read file (max 400 lines/20KB).", {"path": _S, "start": _I, "end": _I}, ["path"]),
    ("search", "Regex search (max 50 matches).", {"pattern": _S, "path": _S}, ["pattern"]),
    ("edit", "Exact replace (old='' creates file).", {"path": _S, "old": _S, "new": _S}, ["path", "old", "new"]),  # noqa: E501
    ("run", "Run command in workspace.", {"argv": {"anyOf": [{"type": "array", "items": _S}, _S]}}, ["argv"]),  # noqa: E501
    ("finish", "Signal ready for verification.", {"summary": _S}, ["summary"]),
)
SCHEMAS: list[dict[str, Any]] = [
    {"type": "function", "function": {"name": n, "description": d,
     "parameters": {"type": "object", "properties": p, "required": r}}} for n, d, p, r in _SPEC
]
_err = lambda msg, **kw: json.dumps({"error": msg, **kw})  # noqa: E731

@dataclass
class ToolContext:
    conn: Any; task_id: str; root: Path; cfg: Config; approve: Callable[[str], bool]  # noqa: E702
    test_surface: set[str] = field(default_factory=set)
    tracker: policy.BlastTracker = field(init=False)
    originals: dict[str, str | None] = field(default_factory=dict)
    def __post_init__(self) -> None:
        self.root = self.root.resolve()
        self.tracker = policy.BlastTracker(self.cfg.policy.max_files, self.cfg.policy.max_lines)
def _safe_path(ctx: ToolContext, path: str) -> tuple[Path, Path]:
    target = policy.canonical_path(ctx.root, path)
    if reason := (policy.denied(path) or policy.denied(rel := target.relative_to(ctx.root))):
        raise policy.PolicyError(reason)
    return target, rel
def _approve(ctx: ToolContext, kind: str, detail: dict[str, Any], prompt: str) -> None:
    ok = ctx.approve(prompt)
    db.append(ctx.conn, ctx.task_id, "approval", {"kind": kind, **detail, "approved": ok})
    if not ok:
        raise policy.PolicyError(f"{kind} approval denied")
def _read(ctx: ToolContext, path: str, start: int = 1, end: int | None = None) -> str:
    target, _ = _safe_path(ctx, path)
    if not target.is_file():
        return _err(f"file not found: {path}")
    with target.open("rb") as fh:
        if b"\x00" in fh.read(8192):
            return _err(f"binary file: {path}")
    s = max(1, int(start)) - 1
    e = min(s + 400, int(end) if end is not None else s + 400)
    text = "\n".join(target.read_text(encoding="utf-8", errors="replace").splitlines()[s:e])
    return policy.redact(text.encode("utf-8")[:20480].decode("utf-8", errors="ignore"))
def _search(ctx: ToolContext, pattern: str, path: str = ".") -> str:
    try:
        re.compile(pattern)
    except re.error as exc:
        return _err(f"invalid regex: {exc}")
    target, _ = _safe_path(ctx, path)
    files = [target] if target.is_file() else []
    for cur, dirs, names in (os.walk(target, followlinks=False) if target.is_dir() else ()):
        dirs[:] = sorted(d for d in dirs if d not in _EXCLUDES and policy.denied(d) is None)
        files.extend(Path(cur) / n for n in sorted(names))
    items: list[list[str]] = []
    for fp in files:
        if fp.is_symlink() or policy.denied(fp.relative_to(ctx.root)) is not None or b"\x00" in fp.read_bytes()[:8192]:  # noqa: E501
            continue
        items.append([fp.relative_to(ctx.root).as_posix(), str(fp)])
    if not items:
        return ""
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _SEARCH_WORKER, pattern],
            input=json.dumps(items), capture_output=True, text=True,
            timeout=_SEARCH_TIMEOUT_S, check=False,
        )
    except subprocess.TimeoutExpired:
        return _err("search timed out")
    matches = [
        f"{rel}:{ln}:{policy.redact(line)}"
        for row in proc.stdout.splitlines()
        for rel, ln, line in [json.loads(row)]
    ]
    return "\n".join(matches)
def _writable(ctx: ToolContext, rel_p: str) -> None:
    """Enforce [policy] allow_write prefixes; an empty list allows any in-jail path."""
    if allow := ctx.cfg.policy.allow_write:
        ok = any(rel_p == p.rstrip("/") or rel_p.startswith(p if p.endswith("/") else f"{p}/") for p in allow)  # noqa: E501
        if not ok: raise policy.PolicyError(f"write outside allow_write: {rel_p}")  # noqa: E701


def _edit(ctx: ToolContext, path: str, old: str, new: str) -> str:
    target, rel = _safe_path(ctx, path)
    rel_p = rel.as_posix()
    _writable(ctx, rel_p)
    if findings := policy.scan_text(new):
        raise policy.PolicyError(f"secret detected in edit: {findings[0].kind}")
    if old == "":
        if target.exists():
            return _err("old='' is only allowed to create a new file")
        updated, added, removed = new, len(new.splitlines()), 0
    else:
        if old == new:
            return _err("old and new are identical")
        if not target.is_file():
            return _err(f"file not found: {path}")
        content = target.read_bytes().decode("utf-8")
        if old not in content and "\r\n" in content and "\r\n" not in old:
            old_eff = old.replace("\n", "\r\n")
            new_eff = new.replace("\n", "\r\n") if "\r\n" not in new else new
        else:
            old_eff, new_eff = old, new
        locs, pos = [], 0
        while (idx := content.find(old_eff, pos)) != -1:
            locs.append(content.count("\n", 0, idx) + 1); pos = idx + max(1, len(old_eff))  # noqa: E702
        if not locs or len(locs) > 1:
            return _err("no_match") if not locs else _err("ambiguous", lines=locs)
        updated = content.replace(old_eff, new_eff, 1)
        added, removed = len(new_eff.splitlines()), len(old_eff.splitlines())
    if ctx.tracker.record(rel_p, added, removed) == "pause":
        _approve(ctx, "blast_radius", {"path": rel_p}, f"Allow edit to {rel_p}?")
    if rel_p not in ctx.originals:
        ctx.originals[rel_p] = db.put_blob(ctx.conn, target.read_bytes()) if target.is_file() else None  # noqa: E501
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(updated.encode("utf-8"))
    if rel_p in ctx.test_surface or _is_test_path(rel) or rel_p in ("pyproject.toml", "package.json"):  # noqa: E501
        db.append(ctx.conn, ctx.task_id, "tamper", {"path": rel_p})
    return json.dumps({"ok": True, "path": rel_p})
def _run(ctx: ToolContext, argv: str | list[str]) -> str:
    cls = policy.classify_command(argv, ctx.cfg.policy.allow_commands)
    if cls == "deny":
        raise policy.PolicyError("command denied by policy")
    if cls == "prompt":
        _approve(ctx, "command", {"argv": argv}, f"Allow command: {argv}?")
    if not (cmd := shlex.split(argv) if isinstance(argv, str) else list(argv)):
        return _err("empty command")
    env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    try:
        proc = subprocess.Popen(cmd, cwd=ctx.root, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, start_new_session=True)
        out, _ = proc.communicate(timeout=ctx.cfg.policy.run_timeout_s); rc, timed_out = proc.returncode, False  # noqa: E501,E702
    except OSError as exc:
        return json.dumps({"exit_code": 127, "output": str(exc)})
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL) if proc.poll() is None else None
        out, _ = proc.communicate(); rc, timed_out = 124, True  # noqa: E702
    return json.dumps({"exit_code": rc, "timed_out": timed_out,
                       "output": policy.redact("\n".join(out.splitlines()[-200:]))})
_HANDLERS: dict[str, Callable[..., Any]] = {
    "read": _read, "search": _search, "edit": _edit, "run": _run,
    "finish": lambda ctx, summary: (db.append(ctx.conn, ctx.task_id, "finish_request", {"summary": summary}), FINISH)[1],  # noqa: E501
}
def dispatch(ctx: ToolContext, name: str, args: dict[str, Any]) -> Any:
    """Validate policy, execute a tool call, and append ledger events."""
    db.append(ctx.conn, ctx.task_id, "tool_call", {"name": name, "args": args})
    try:
        res = _HANDLERS[name](ctx, **args) if name in _HANDLERS else _err(f"unknown tool: {name}")
    except policy.PolicyError as exc:
        db.append(ctx.conn, ctx.task_id, "policy_block", {"name": name, "reason": str(exc)})
        return _err(f"policy_block: {exc}")
    except TypeError as exc:
        res = _err(f"invalid arguments: {exc}")
    if res is FINISH:
        db.append(ctx.conn, ctx.task_id, "tool_result", {"name": name, "ok": True})
        return FINISH
    is_big = len(raw := res.encode("utf-8")) > 4096
    data = {"name": name, "bytes": len(raw),
            "blob" if is_big else "output": db.put_blob(ctx.conn, raw) if is_big else res}
    db.append(ctx.conn, ctx.task_id, "tool_result", data)
    return res
