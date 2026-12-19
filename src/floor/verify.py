"""Test-surface hashing, isolated check runner, and tamper-guarded verdict."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import signal
import subprocess
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

_SKIP = frozenset({".git", ".floor", ".venv", "node_modules", "__pycache__"})
_WHOLE_CONFIGS = frozenset({"pytest.ini", "tox.ini", "setup.cfg"})
_ENV_KEEP = ("PATH", "HOME", "LANG", "TERM", "VIRTUAL_ENV")


@dataclass(frozen=True)
class TamperReport:
    added: list[str]
    removed: list[str]
    modified: list[str]


@dataclass(frozen=True)
class CheckResult:
    exit_code: int
    duration_ms: int
    tail: str
    timed_out: bool


def _is_test_path(rel: Path) -> bool:
    name = rel.name
    if rel.parts and rel.parts[0] in {"tests", "test"}:
        return True
    if name == "conftest.py" or name.endswith("_test.py"):
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return True
    return rel.as_posix() in _WHOLE_CONFIGS


def _hash_pyproject(path: Path) -> str:
    raw = path.read_bytes()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return hashlib.sha256(raw).hexdigest()
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    subset = {k: v for k, v in tool.items() if k.startswith(("pytest", "coverage"))}
    canon = json.dumps(subset, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def hash_test_surface(root: Path | str) -> dict[str, str]:
    """Hash test files and pytest/coverage config under root."""
    root_p = Path(root).resolve()
    out: dict[str, str] = {}
    for cur, dirs, files in os.walk(root_p):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP)
        cur_p = Path(cur)
        for fname in sorted(files):
            fpath = cur_p / fname
            if fpath.is_symlink():
                continue
            rel = fpath.relative_to(root_p)
            key = rel.as_posix()
            if key == "pyproject.toml":
                out[key] = _hash_pyproject(fpath)
            elif _is_test_path(rel):
                out[key] = hashlib.sha256(fpath.read_bytes()).hexdigest()
    return dict(sorted(out.items()))


def diff_surface(before: dict[str, str], after: dict[str, str]) -> TamperReport:
    """Compare two test-surface hash maps."""
    b_keys, a_keys = set(before), set(after)
    return TamperReport(
        added=sorted(a_keys - b_keys),
        removed=sorted(b_keys - a_keys),
        modified=sorted(k for k in (a_keys & b_keys) if before[k] != after[k]),
    )


def _tail(text: str, lines: int = 40) -> str:
    return "\n".join(text.splitlines()[-lines:])


def run_check(root: Path | str, cmd: str, timeout: float = 300) -> CheckResult:
    """Run check command in a scrubbed env and fresh session; kill process group on timeout."""
    try:
        argv = shlex.split(cmd)
    except ValueError as exc:
        return CheckResult(1, 0, f"invalid command: {exc}", False)
    if not argv:
        return CheckResult(1, 0, "empty command", False)
    env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, start_new_session=True,
        )
    except OSError as exc:
        return CheckResult(127, int((time.monotonic() - t0) * 1000), str(exc), False)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return CheckResult(proc.returncode, int((time.monotonic() - t0) * 1000), _tail(out), False)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = proc.communicate()
        return CheckResult(124, int((time.monotonic() - t0) * 1000), _tail(out), True)
