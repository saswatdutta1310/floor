"""Tests for test-surface hashing, isolated check runner, and verdict."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from floor.verify import (
    CheckResult,
    TamperReport,
    diff_surface,
    hash_test_surface,
    run_check,
    verdict,
)


def test_hash_test_surface_ignores_deps_and_skips_excluded_dirs(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("assert True\n")
    (tmp_path / "tests" / "conftest.py").write_text("# conf\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n")
    (tmp_path / "src" / "helper_test.py").write_text("assert 1\n")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -q\n")
    (tmp_path / ".venv" / "tests").mkdir(parents=True)
    (tmp_path / ".venv" / "tests" / "test_ignored.py").write_text("ignored\n")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["httpx>=0.29"]\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
        '[tool.coverage.run]\nsource = ["src"]\n'
    )

    before = hash_test_surface(tmp_path)
    assert set(before) == {
        "pyproject.toml",
        "pytest.ini",
        "src/helper_test.py",
        "tests/conftest.py",
        "tests/test_a.py",
    }

    # Editing [project].dependencies must NOT change pyproject.toml hash.
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["httpx>=0.29", "rich>=15"]\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
        '[tool.coverage.run]\nsource = ["src"]\n'
    )
    after_deps = hash_test_surface(tmp_path)
    assert diff_surface(before, after_deps) == diff_surface(before, before)

    # Editing tool.pytest.ini_options or conftest.py MUST trip tamper detection.
    (tmp_path / "tests" / "conftest.py").write_text("# tampered\n")
    (tmp_path / "tests" / "test_new.py").write_text("assert 2\n")
    after_tamper = hash_test_surface(tmp_path)
    rep = diff_surface(before, after_tamper)
    assert rep.added == ["tests/test_new.py"]
    assert rep.modified == ["tests/conftest.py"]
    assert rep.removed == []


def test_hash_test_surface_edge_cases(tmp_path: Path) -> None:
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "test_keep.py").write_text("assert True\n")
    (tmp_path / "tests" / "test_del.py").write_text("assert True\n")
    (tmp_path / "tests" / "unit" / "conftest.py").write_text("# sub conftest\n")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -q\n")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["httpx>=0.29"]\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
    )
    outside = tmp_path / "outside.py"
    outside.write_text("assert 1\n")
    # Symlinked test file is ignored by hash_test_surface.
    (tmp_path / "tests" / "test_link.py").symlink_to(outside)

    before = hash_test_surface(tmp_path)
    assert "tests/unit/conftest.py" in before
    assert "tests/test_link.py" not in before

    # Deleting a test file, editing subdir conftest, editing [tool.pytest.ini_options],
    # and whitespace-only edit of pytest.ini (hashed as raw bytes) all trip tamper detection.
    (tmp_path / "tests" / "test_del.py").unlink()
    (tmp_path / "tests" / "unit" / "conftest.py").write_text("# changed\n")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -q\n\n")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["httpx>=0.29"]\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests", "other"]\n'
    )

    rep = diff_surface(before, hash_test_surface(tmp_path))
    assert rep.removed == ["tests/test_del.py"]
    assert rep.modified == ["pyproject.toml", "pytest.ini", "tests/unit/conftest.py"]
    assert rep.added == []


def test_hash_test_surface_detects_js_surfaces(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "__tests__").mkdir()
    (tmp_path / "src" / "app.js").write_text("export const x = 1;\n")
    (tmp_path / "src" / "app.test.js").write_text("import { x } from './app.js'\n")
    (tmp_path / "__tests__" / "util.spec.ts").write_text("it('works', () => {})\n")
    (tmp_path / "vitest.config.ts").write_text("export default {}\n")
    (tmp_path / "package.json").write_text(
        '{"name": "app", "scripts": {"test": "vitest run"},'
        ' "vitest": {"include": ["**/*.test.js"]}}\n'
    )

    before = hash_test_surface(tmp_path)
    assert set(before) == {
        "package.json",
        "vitest.config.ts",
        "src/app.test.js",
        "__tests__/util.spec.ts",
    }
    assert diff_surface(before, before) == TamperReport([], [], [])

    # A dependency-only package.json edit must NOT trip tamper detection.
    (tmp_path / "package.json").write_text(
        '{"name": "app", "version": "2.0.0", "scripts": {"test": "vitest run"},'
        ' "vitest": {"include": ["**/*.test.js"]}}\n'
    )
    assert diff_surface(before, hash_test_surface(tmp_path)) == TamperReport([], [], [])

    # Editing the test script, a JS test file, and the runner config MUST trip it.
    (tmp_path / "package.json").write_text(
        '{"name": "app", "scripts": {"test": "vitest run --silent"},'
        ' "vitest": {"include": ["**/*.test.js"]}}\n'
    )
    (tmp_path / "src" / "app.test.js").write_text("import { x } from './app.js'; tampered\n")
    (tmp_path / "vitest.config.ts").write_text("export default { include: ['other'] }\n")

    rep = diff_surface(before, hash_test_surface(tmp_path))
    assert rep.added == []
    assert rep.removed == []
    assert sorted(rep.modified) == ["package.json", "src/app.test.js", "vitest.config.ts"]


def test_run_check_scrubs_env_handles_bad_cmd_and_kills_pg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-sentinel-secret")
    res = run_check(
        tmp_path,
        f'{sys.executable} -c "import os; print(os.environ.get(\'OPENAI_API_KEY\', \'MISSING\'))"',
        timeout=5,
    )
    assert res.exit_code == 0
    assert not res.timed_out
    assert res.tail.strip() == "MISSING"

    empty = run_check(tmp_path, "   ", timeout=5)
    assert empty.exit_code != 0 and not empty.timed_out
    unknown = run_check(tmp_path, "definitely_nonexistent_floor_cmd_xyz", timeout=5)
    assert unknown.exit_code != 0 and not unknown.timed_out

    to = run_check(tmp_path, f'{sys.executable} -c "import time; time.sleep(5)"', timeout=0.1)
    assert to.timed_out is True and to.exit_code != 0

    many = run_check(
        tmp_path, f'{sys.executable} -c "for i in range(60): print(i)"', timeout=5
    )
    assert len(many.tail.splitlines()) == 40
    assert many.tail.splitlines()[0] == "20"


def test_verdict_enforces_tamper_guard_and_allow_override(tmp_path: Path) -> None:
    clean = TamperReport([], [], [])
    modified = TamperReport([], [], ["tests/conftest.py"])
    ok_chk = CheckResult(0, 10, "", False)
    fail_chk = CheckResult(1, 10, "err", False)
    to_chk = CheckResult(124, 100, "", True)

    v_pass = verdict(ok_chk, clean, allow_test_edits=False)
    assert (v_pass.passed, v_pass.reason, v_pass.tests_status) == (True, "PASS", "clean")

    v_tamper = verdict(ok_chk, modified, allow_test_edits=False)
    assert (v_tamper.passed, v_tamper.reason, v_tamper.tests_status) == (
        False,
        "TESTS_MODIFIED",
        "MODIFIED",
    )

    v_allowed = verdict(ok_chk, modified, allow_test_edits=True)
    assert (v_allowed.passed, v_allowed.reason, v_allowed.tests_status) == (
        True,
        "PASS",
        "ALLOWED",
    )

    v_fail = verdict(fail_chk, clean, allow_test_edits=False)
    assert (v_fail.passed, v_fail.reason, v_fail.tests_status) == (False, "CHECK_FAILED", "clean")

    v_to = verdict(to_chk, clean, allow_test_edits=False)
    assert (v_to.passed, v_to.reason, v_to.tests_status) == (False, "TIMEOUT", "clean")


def test_run_check_kills_grandchildren_handles_crlf_and_pytest_exit5(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    script = tmp_path / "spawn_grandchild.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"p = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(30)'])\n"
        f"Path({str(pid_file)!r}).write_text(str(p.pid))\n"
        "time.sleep(30)\n"
    )
    res_to = run_check(tmp_path, f"{sys.executable} {script}", timeout=0.25)
    assert res_to.timed_out is True
    assert res_to.exit_code == 124
    gc_pid = int(pid_file.read_text())

    def _is_dead(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            return True  # reaped between the signal probe and the stat read
        return stat.split()[2] == "Z"

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not _is_dead(gc_pid):
        time.sleep(0.02)
    assert _is_dead(gc_pid)

    crlf = run_check(
        tmp_path,
        f'{sys.executable} -c "import sys; sys.stdout.write(\'a\\r\\nb\\r\\nc\\r\\n\')"',
        timeout=5,
    )
    assert crlf.exit_code == 0
    assert crlf.tail.splitlines() == ["a", "b", "c"]

    empty_pytest = run_check(tmp_path, f"{sys.executable} -m pytest -q", timeout=5)
    assert empty_pytest.exit_code == 5
    v5 = verdict(empty_pytest, TamperReport([], [], []))
    assert (v5.passed, v5.reason, v5.tests_status) == (False, "CHECK_FAILED", "clean")


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize("timed_out", [False, True])
@pytest.mark.parametrize("tampered", [False, True])
@pytest.mark.parametrize("allow_test_edits", [False, True])
def test_verdict_all_combinations(
    exit_code: int, timed_out: bool, tampered: bool, allow_test_edits: bool
) -> None:
    chk = CheckResult(exit_code, 10, "", timed_out)
    tamper = TamperReport([], [], ["tests/test_a.py"]) if tampered else TamperReport([], [], [])
    v = verdict(chk, tamper, allow_test_edits=allow_test_edits)

    if tampered and not allow_test_edits:
        assert (v.passed, v.reason, v.tests_status) == (False, "TESTS_MODIFIED", "MODIFIED")
    else:
        expected_status = "ALLOWED" if tampered else "clean"
        if timed_out:
            expected_reason = "TIMEOUT"
        elif exit_code != 0:
            expected_reason = "CHECK_FAILED"
        else:
            expected_reason = "PASS"
        assert (v.passed, v.reason, v.tests_status) == (
            expected_reason == "PASS",
            expected_reason,
            expected_status,
        )
