"""Tests for environment doctor checks."""

from __future__ import annotations

import builtins
import shutil
import socket
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from floor.cli import app
from floor.config import doctor, load_config
from floor.db import append, connect


def test_config_accepts_readme_quickstart_schema(tmp_path: Path) -> None:
    (tmp_path / "floor.toml").write_text(
        '[project]\ncheck = "pytest -q"\n\n'
        '[policy]\nallow_write = ["src/", "tests/"]\n\n'
        '[[providers]]\nname = "local"\nkind = "openai-compat"\n'
        'base_url = "http://127.0.0.1:11434/v1"\nmodel = "qwen2.5-coder:7b"\nlocal = true\n'
    )
    cfg = load_config(tmp_path, env={})
    assert cfg.project.check == "pytest -q"
    assert cfg.policy.allow_write == ["src/", "tests/"]
    assert cfg.providers[0].kind == "openai-compat"
    assert cfg.providers[0].name == "local"


def _write_remote_config(root: Path) -> None:
    (root / "floor.toml").write_text(
        'ladder = ["remote"]\n[[providers]]\nname = "remote"\n'
        'base_url = "https://api.example.com/v1"\nmodel = "m"\n'
        'local = false\napi_key_env = "FLOOR_TEST_KEY"\n'
    )


def test_doctor_empty_dir_fails_with_starter_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    checks = {c.name: c for c in doctor(tmp_path, env={})}
    assert checks["python>=3.12"].status == "ok"
    assert checks["config"].status == "fail"
    assert "Starter floor.toml:" in checks["config"].detail
    assert checks[".floor/"].status == "ok"


def test_doctor_secret_never_printed_and_rewind_mismatch_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_remote_config(tmp_path)
    (tmp_path / ".rewind").mkdir()
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    missing = {c.name: c for c in doctor(tmp_path, env={})}
    assert missing["api_key:remote"].status == "fail"
    assert missing["rewind"].status == "warn"

    secret = "sk-super-secret-value-999"
    present = {c.name: c for c in doctor(tmp_path, env={"FLOOR_TEST_KEY": secret})}
    assert present["api_key:remote"].status == "ok"
    assert secret not in present["api_key:remote"].detail


def test_doctor_tty_and_windows_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_remote_config(tmp_path)
    real_open = builtins.open

    def fake_open(file: object, *args: object, **kwargs: object) -> object:
        if file == "/dev/tty":
            raise OSError("no tty")
        return real_open(file, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(sys, "platform", "win32")

    checks = {c.name: c for c in doctor(tmp_path, env={"FLOOR_TEST_KEY": "x"})}
    assert checks["tty"].status == "warn"
    assert "fail closed" in checks["tty"].detail
    assert checks["platform"].status == "warn"


def test_cli_doctor_empty_dir_and_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    runner = CliRunner()

    ver = runner.invoke(app, ["--version"])
    assert ver.exit_code == 0
    assert "0.1.0" in ver.output

    res = runner.invoke(app, ["doctor", "--root", str(tmp_path)])
    assert res.exit_code == 1
    assert "Starter floor.toml:" in res.output


def test_cli_verify_log_ok_and_tampered(tmp_path: Path) -> None:
    db_path = tmp_path / "events.db"
    conn = connect(db_path)
    append(conn, "t1", "task_start", {"goal": "x"}, ts_ms=1)
    conn.close()

    runner = CliRunner()
    ok_res = runner.invoke(app, ["verify-log", "t1", "--db", str(db_path)])
    assert ok_res.exit_code == 0
    assert "ok count=1" in ok_res.output

    conn = connect(db_path)
    conn.execute("DROP TRIGGER events_no_update")
    conn.execute("UPDATE events SET data = '{\"goal\":\"y\"}' WHERE task_id = 't1' AND seq = 0")
    conn.close()

    bad_res = runner.invoke(app, ["verify-log", "t1", "--db", str(db_path)])
    assert bad_res.exit_code == 1
    assert "bad seq=0" in bad_res.output


def test_doctor_no_network_and_cli_never_leaks_sentinel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_remote_config(tmp_path)
    sentinel = "SENTINEL_SECRET_DO_NOT_LEAK_42"
    monkeypatch.setenv("FLOOR_TEST_KEY", sentinel)

    def _deny_network(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("network access is forbidden in doctor")

    monkeypatch.setattr(socket, "socket", _deny_network)
    monkeypatch.setattr(socket, "create_connection", _deny_network)
    monkeypatch.setattr(socket, "getaddrinfo", _deny_network)

    checks = doctor(tmp_path)
    for c in checks:
        assert sentinel not in c.name
        assert sentinel not in c.status
        assert sentinel not in c.detail

    runner = CliRunner()
    res = runner.invoke(app, ["doctor", "--root", str(tmp_path)])
    assert sentinel not in res.output
    assert "FLOOR_TEST_KEY" in res.output
