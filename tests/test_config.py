"""Tests for configuration loading and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from floor.config import ConfigError, load_config


def test_load_config_precedence_and_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    with pytest.raises(ConfigError, match="Starter floor.toml"):
        load_config(tmp_path, env={})

    user_cfg = home / ".config" / "floor" / "config.toml"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text(
        'ladder = ["u"]\n[[providers]]\nname = "u"\n'
        'base_url = "http://localhost:11434/v1"\nmodel = "m0"\nlocal = true\n'
    )
    assert load_config(tmp_path, env={}).ladder == ["u"]

    (tmp_path / "floor.toml").write_text(
        'ladder = ["local"]\n[[providers]]\nname = "local"\n'
        'base_url = "http://localhost:11434/v1"\nmodel = "m1"\nlocal = true\n'
    )
    cfg = load_config(tmp_path, env={})
    assert cfg.policy.max_files == 5
    assert cfg.language.explain == "en"
    assert cfg.ladder == ["local"]

    custom = tmp_path / "custom.toml"
    custom.write_text(
        'ladder = ["remote"]\n[[providers]]\nname = "remote"\n'
        'base_url = "https://api.example.com/v1"\nmodel = "m2"\n'
        'local = false\napi_key_env = "OPENAI_API_KEY"\n'
    )
    assert load_config(tmp_path, env={"FLOOR_CONFIG": str(custom)}).ladder == ["remote"]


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


def test_config_ladder_language_and_remote_key_validation(tmp_path: Path) -> None:
    (tmp_path / "floor.toml").write_text(
        'ladder = ["a", "b", "c"]\n[language]\nexplain = "fr"\n'
        '[[providers]]\nname = "a"\nbase_url = "https://x"\nmodel = "m"\nlocal = false\n'
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config(tmp_path, env={})
    msg = str(exc_info.value)
    assert "ladder:" in msg
    assert "language.explain:" in msg
    assert "api_key_env is required" in msg

    (tmp_path / "floor.toml").write_text(
        'ladder = ["a"]\n'
        '[[providers]]\nname = "a"\nbase_url = "https://x"\nmodel = "m"\nlocal = true\n'
        '[[providers]]\nname = "a"\nbase_url = "https://y"\nmodel = "m"\nlocal = true\n'
    )
    with pytest.raises(ConfigError, match="provider names must be unique"):
        load_config(tmp_path, env={})

    (tmp_path / "floor.toml").write_text(
        'ladder = ["missing"]\n[language]\nexplain = "bn"\n'
        '[[providers]]\nname = "a"\nbase_url = "http://localhost:11434/v1"\nmodel = "m"\n'
        "local = true\n"
    )
    with pytest.raises(ConfigError, match="unknown ladder provider"):
        load_config(tmp_path, env={})


@pytest.mark.parametrize(
    "bad_env",
    [
        "sk-1234567890abcdef",
        "OPENAI_API_KEY=sk-1234",
        "lowercase_env",
        "9STARTS_WITH_DIGIT",
        "",
    ],
)
def test_config_rejects_hostile_api_key_env(tmp_path: Path, bad_env: str) -> None:
    (tmp_path / "floor.toml").write_text(
        'ladder = ["p"]\n[[providers]]\nname = "p"\n'
        f'base_url = "https://x"\nmodel = "m"\nlocal = false\napi_key_env = "{bad_env}"\n'
    )
    with pytest.raises(ConfigError, match="api_key_env"):
        load_config(tmp_path, env={})


def test_config_rejects_nested_unknown_keys(tmp_path: Path) -> None:
    (tmp_path / "floor.toml").write_text(
        'ladder = ["p"]\n'
        '[policy]\nmax_files = 3\nbogus_policy = true\n'
        '[language]\nexplain = "hi"\nbogus_lang = 1\n'
        '[[providers]]\nname = "p"\nbase_url = "http://localhost:11434/v1"\nmodel = "m"\n'
        "local = true\nbogus_provider = 2\n"
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config(tmp_path, env={})
    msg = str(exc_info.value)
    assert "policy.bogus_policy:" in msg
    assert "language.bogus_lang:" in msg
    assert "providers.0.bogus_provider:" in msg


def test_config_toml_syntax_error_includes_line_and_missing_floor_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    (tmp_path / "floor.toml").write_text('ladder = ["a"]\nbad = [1, 2\nname = "x"\n')
    with pytest.raises(ConfigError) as exc_info:
        load_config(tmp_path, env={})
    msg = str(exc_info.value)
    assert "invalid TOML" in msg
    assert "line 3" in msg or "line 2" in msg

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    missing_cfg = tmp_path / "does_not_exist.toml"
    with pytest.raises(ConfigError, match="no config found|not found"):
        load_config(empty_dir, env={"FLOOR_CONFIG": str(missing_cfg)})


def test_missing_floor_config_does_not_fall_back_to_local_file(tmp_path: Path) -> None:
    (tmp_path / "floor.toml").write_text(
        'ladder = ["local"]\n[[providers]]\nname = "local"\n'
        'base_url = "http://localhost:11434/v1"\nmodel = "m1"\nlocal = true\n'
    )
    missing_cfg = tmp_path / "missing.toml"
    with pytest.raises(ConfigError, match="FLOOR_CONFIG"):
        load_config(tmp_path, env={"FLOOR_CONFIG": str(missing_cfg)})
