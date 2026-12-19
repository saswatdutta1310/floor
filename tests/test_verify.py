"""Tests for test-surface hashing, isolated check runner, and verdict."""

from __future__ import annotations

from pathlib import Path

from floor.verify import diff_surface, hash_test_surface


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
