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
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

_SKIP = frozenset({".git", ".floor", ".venv", "node_modules", "target", "__pycache__"})
_PY_WHOLE = frozenset({"pytest.ini", "tox.ini", "setup.cfg"})
_JS_WHOLE = frozenset({
    "jest.config.js", "jest.config.cjs", "jest.config.mjs", "jest.config.ts",
    "vitest.config.js", "vitest.config.ts", "vitest.config.mts", "karma.conf.js",
})
_JS_TEST_SUFFIXES = (
    ".test.js", ".test.ts", ".test.jsx", ".test.tsx", ".test.mjs", ".test.cjs",
    ".spec.js", ".spec.ts", ".spec.jsx", ".spec.tsx", ".spec.mjs", ".spec.cjs",
)
_ENV_KEEP = ("PATH", "HOME", "LANG", "TERM", "VIRTUAL_ENV")
@dataclass(frozen=True)
class TamperReport:
    added: list[str]; removed: list[str]; modified: list[str]  # noqa: E702
@dataclass(frozen=True)
class CheckResult:
    exit_code: int; duration_ms: int; tail: str; timed_out: bool  # noqa: E702
@dataclass(frozen=True)
class Verdict:
    passed: bool; reason: Literal["PASS", "CHECK_FAILED", "TIMEOUT", "TESTS_MODIFIED"]  # noqa: E702,E501
    tests_status: Literal["clean", "MODIFIED", "ALLOWED"]

def _detect_stacks(root_p: Path) -> set[str]:
    stacks: set[str] = set()
    if any((root_p / f).is_file() for f in ("pyproject.toml", *_PY_WHOLE)):
        stacks.add("python")
    if (root_p / "package.json").is_file() or any((root_p / f).is_file() for f in _JS_WHOLE):
        stacks.add("js")
    if (root_p / "go.mod").is_file():
        stacks.add("go")
    if (root_p / "Cargo.toml").is_file():
        stacks.add("rust")
    return stacks or {"python", "js"}


def _is_test_path(rel: Path, stacks: set[str] | None = None) -> bool:
    s = stacks if stacks is not None else {"python", "js"}
    n, p0 = rel.name, rel.parts[0] if rel.parts else ""
    if "python" in s and (
        p0 in {"tests", "test"} or rel.as_posix() in _PY_WHOLE or n == "conftest.py"
        or n.endswith("_test.py") or (n.startswith("test_") and n.endswith(".py"))
    ):
        return True
    if "js" in s and (p0 == "__tests__" or rel.as_posix() in _JS_WHOLE or n.endswith(_JS_TEST_SUFFIXES)):  # noqa: E501
        return True
    if "go" in s and n.endswith("_test.go"):
        return True
    return "rust" in s and p0 == "tests"

def _hash_pyproject(path: Path) -> str:
    raw = path.read_bytes()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return hashlib.sha256(raw).hexdigest()
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    sub = {k: v for k, v in tool.items() if k.startswith(("pytest", "coverage"))}
    return hashlib.sha256(json.dumps(sub, sort_keys=True, separators=(",", ":")).encode()).hexdigest()  # noqa: E501

def _hash_package_json(path: Path) -> str:
    """Hash only test-relevant package.json sections (scripts, jest/vitest/test)."""
    raw = path.read_bytes()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return hashlib.sha256(raw).hexdigest()
    sub = {k: v for k, v in data.items() if k in ("scripts", "jest", "vitest", "test")} if isinstance(data, dict) else {}  # noqa: E501
    return hashlib.sha256(json.dumps(sub, sort_keys=True, separators=(",", ":")).encode()).hexdigest()  # noqa: E501


def hash_test_surface(
    root: Path | str, test_globs: Sequence[str] | None = None,
) -> dict[str, str]:
    """Hash test files and test config under root."""
    root_p = Path(root).resolve()
    stacks, out = _detect_stacks(root_p), {}
    for cur, dirs, files in os.walk(root_p):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP)
        for fname in sorted(files):
            fpath = Path(cur) / fname
            if fpath.is_symlink():
                continue
            rel = fpath.relative_to(root_p)
            key = rel.as_posix()
            if test_globs is not None:
                if any(rel.match(g) for g in test_globs):
                    out[key] = hashlib.sha256(fpath.read_bytes()).hexdigest()
            elif key == "pyproject.toml":
                out[key] = _hash_pyproject(fpath)
            elif key == "package.json":
                out[key] = _hash_package_json(fpath)
            elif _is_test_path(rel, stacks):
                out[key] = hashlib.sha256(fpath.read_bytes()).hexdigest()
    return dict(sorted(out.items()))

def diff_surface(before: dict[str, str], after: dict[str, str]) -> TamperReport:
    """Compare two test-surface hash maps."""
    b, a = set(before), set(after)
    return TamperReport(sorted(a - b), sorted(b - a), sorted(k for k in a & b if before[k] != after[k]))  # noqa: E501

def run_check(root: Path | str, cmd: str, timeout: float = 300) -> CheckResult:
    """Run check command in a scrubbed env and fresh session; kill process group on timeout."""
    env, t0 = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}, time.monotonic()
    try:
        if not (argv := shlex.split(cmd)):
            return CheckResult(1, 0, "empty command", False)
        proc = subprocess.Popen(
            argv, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, start_new_session=True,
        )
    except (ValueError, OSError) as exc:
        return CheckResult(127, int((time.monotonic() - t0) * 1000), str(exc), False)
    try:
        out, _ = proc.communicate(timeout=timeout)
        rc, to = proc.returncode, False
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        rc, to = 124, True
    tail = "\n".join(out.splitlines()[-40:])
    return CheckResult(rc, int((time.monotonic() - t0) * 1000), tail, to)

def verdict(check: CheckResult, tamper: TamperReport, allow_test_edits: bool = False) -> Verdict:
    """Compute final pass/fail verdict enforcing tamper guard."""
    tampered = bool(tamper.added or tamper.removed or tamper.modified)
    if tampered and not allow_test_edits:
        return Verdict(False, "TESTS_MODIFIED", "MODIFIED")
    st: Literal["clean", "ALLOWED"] = "ALLOWED" if tampered else "clean"
    r: Literal["PASS", "CHECK_FAILED", "TIMEOUT"] = "TIMEOUT" if check.timed_out else ("CHECK_FAILED" if check.exit_code != 0 else "PASS")  # noqa: E501
    return Verdict(r == "PASS", r, st)
