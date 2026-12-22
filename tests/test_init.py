"""Tests for floor init, configurable [verify], and per-stack test surfaces."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from floor.cli import app
from floor.config import load_config
from floor.verify import hash_test_surface

runner = CliRunner()


def test_init_detects_stacks_and_refuses_overwrite(tmp_path: Path) -> None:
    cases = [
        ("package.json", json.dumps({"scripts": {"test": "jest"}}), "npm test"),
        ("pyproject.toml", "[project]\nname = 'x'\n", "pytest -q"),
        ("Cargo.toml", "[package]\nname = 'x'\n", "cargo test"),
        ("go.mod", "module example.com/x\n", "go test ./..."),
    ]
    for idx, (fname, body, expected_check) in enumerate(cases):
        d = tmp_path / f"case_{idx}"
        d.mkdir()
        (d / fname).write_text(body, encoding="utf-8")
        res = runner.invoke(app, ["init", "--root", str(d)])
        assert res.exit_code == 0, res.output
        cfg = load_config(d)
        assert cfg.verify.check == expected_check
        assert cfg.providers[0].local is True

    # Overwrite refusal
    d0 = tmp_path / "case_0"
    (d0 / "floor.toml").write_text("custom = true\n", encoding="utf-8")
    res2 = runner.invoke(app, ["init", "--root", str(d0)])
    assert res2.exit_code == 2
    assert (d0 / "floor.toml").read_text(encoding="utf-8") == "custom = true\n"


def test_surface_go_rust_and_test_globs_override(tmp_path: Path) -> None:
    go_dir = tmp_path / "go"
    go_dir.mkdir()
    (go_dir / "go.mod").write_text("module x\n", encoding="utf-8")
    (go_dir / "main.go").write_text("package main\n", encoding="utf-8")
    (go_dir / "main_test.go").write_text("package main\n", encoding="utf-8")
    assert list(hash_test_surface(go_dir)) == ["main_test.go"]

    rs_dir = tmp_path / "rs"
    rs_dir.mkdir()
    (rs_dir / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
    (rs_dir / "src").mkdir()
    (rs_dir / "src/lib.rs").write_text("// inline\n", encoding="utf-8")
    (rs_dir / "tests").mkdir()
    (rs_dir / "tests/int.rs").write_text("// int\n", encoding="utf-8")
    (rs_dir / "target").mkdir()
    (rs_dir / "target/foo.rs").write_text("// ignored\n", encoding="utf-8")
    assert list(hash_test_surface(rs_dir)) == ["tests/int.rs"]

    # test_globs replaces stack defaults
    assert list(hash_test_surface(rs_dir, test_globs=["src/*.rs"])) == ["src/lib.rs"]


def test_run_requires_check_when_unconfigured(tmp_path: Path) -> None:
    res = runner.invoke(app, ["init", "--root", str(tmp_path)])
    assert res.exit_code == 0
    res_run = runner.invoke(app, ["run", "do something", "--root", str(tmp_path)])
    assert res_run.exit_code == 2
    assert "no check command" in res_run.output
