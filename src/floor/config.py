"""Configuration models, TOML loader, and environment doctor."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

_ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
STARTER_TOML = (
    'ladder = ["local"]\n\n[[providers]]\nname = "local"\n'
    'base_url = "http://localhost:11434/v1"\nmodel = "qwen2.5-coder:7b"\nlocal = true\n'
)


class ConfigError(Exception):
    """Raised when configuration is missing or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Provider(_Strict):
    """Model provider configuration."""

    name: str
    base_url: str
    model: str
    local: bool = False
    api_key_env: str | None = None
    cost_in_per_mtok: float | None = None
    cost_out_per_mtok: float | None = None

    @field_validator("api_key_env")
    @classmethod
    def _check_env_name(cls, v: str | None) -> str | None:
        if v is not None and not _ENV_RE.match(v):
            raise ValueError("must be an env var name matching ^[A-Z_][A-Z0-9_]*$")
        return v

    @model_validator(mode="after")
    def _require_key_for_remote(self) -> Provider:
        if not self.local and not self.api_key_env:
            raise ValueError("api_key_env is required when local is false")
        return self


class Policy(_Strict):
    """Execution guardrails."""

    max_files: int = 5
    max_lines: int = 200
    allow_commands: list[str] = Field(
        default_factory=lambda: ["pytest", "python -m pytest", "git status", "git diff"]
    )
    check_timeout_s: int = 300


class Language(_Strict):
    """Output explanation language."""

    explain: Literal["en", "hi", "bn"] = "en"


class Config(_Strict):
    """Top-level floor configuration."""

    providers: list[Provider]
    ladder: list[str] = Field(min_length=1, max_length=2)
    policy: Policy = Field(default_factory=Policy)
    language: Language = Field(default_factory=Language)

    @model_validator(mode="after")
    def _check_ladder(self) -> Config:
        names = [p.name for p in self.providers]
        if len(names) != len(set(names)):
            raise ValueError("provider names must be unique")
        missing = [n for n in self.ladder if n not in set(names)]
        if missing:
            raise ValueError(f"unknown ladder provider(s): {', '.join(missing)}")
        return self


def _format_errors(exc: ValidationError) -> str:
    return "\n".join(
        f"{'.'.join(str(x) for x in e['loc']) or 'config'}: {e['msg']}" for e in exc.errors()
    )


def load_config(root: Path | str, env: Mapping[str, str] | None = None) -> Config:
    """Load config from FLOOR_CONFIG, <root>/floor.toml, or ~/.config/floor/config.toml."""
    env_map = os.environ if env is None else env
    candidates = [
        Path(env_map["FLOOR_CONFIG"]) if env_map.get("FLOOR_CONFIG") else None,
        Path(root) / "floor.toml",
        Path.home() / ".config" / "floor" / "config.toml",
    ]
    path = next((p for p in candidates if p is not None and p.is_file()), None)
    if path is None:
        raise ConfigError(f"no config found\n\nStarter floor.toml:\n{STARTER_TOML}")
    try:
        with path.open("rb") as f:
            raw = tomllib.load(f)
        return Config.model_validate(raw)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    except ValidationError as exc:
        raise ConfigError(_format_errors(exc)) from exc
