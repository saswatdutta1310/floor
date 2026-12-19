"""Tests for configuration loading and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from floor.config import ConfigError, load_config


def test_load_config_precedence_and_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    with pytest.raises(ConfigError, match="Starter floor.toml"):
        load_config(tmp_path, env={})

    (tmp_path / "floor.toml").write_text(
        'ladder = ["local"]\n[[providers]]\nname = "local"\n'
        'base_url = "http://localhost:11434/v1"\nmodel = "m1"\nlocal = true\n'
    )
    cfg = load_config(tmp_path, env={})
    assert cfg.policy.max_files == 5
    assert cfg.language.explain == "en"

    custom = tmp_path / "custom.toml"
    custom.write_text(
        'ladder = ["remote"]\n[[providers]]\nname = "remote"\n'
        'base_url = "https://api.example.com/v1"\nmodel = "m2"\n'
        'local = false\napi_key_env = "OPENAI_API_KEY"\n'
    )
    cfg2 = load_config(tmp_path, env={"FLOOR_CONFIG": str(custom)})
    assert cfg2.ladder == ["remote"]


def test_config_rejects_extra_keys_and_pasted_secrets(tmp_path: Path) -> None:
    (tmp_path / "floor.toml").write_text(
        'extra_key = 1\nladder = ["p"]\n[[providers]]\nname = "p"\n'
        'base_url = "https://x"\nmodel = "m"\nlocal = false\napi_key_env = "sk-1234"\n'
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config(tmp_path, env={})
    msg = str(exc_info.value)
    assert "extra_key:" in msg
    assert "api_key_env" in msg
