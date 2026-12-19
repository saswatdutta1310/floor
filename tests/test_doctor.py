"""Tests for environment doctor checks."""

from __future__ import annotations

import builtins
import shutil
import sys
from pathlib import Path

import pytest

from floor.config import doctor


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
