"""Configuration models, TOML loader, and environment doctor."""

from __future__ import annotations

import os
import re
import shutil
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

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
    name: str
    kind: Literal["openai-compat"] = "openai-compat"
    base_url: str
    model: str
    local: bool = False
    api_key_env: str | None = None
    cost_in_per_mtok: float | None = None
    cost_out_per_mtok: float | None = None

    @field_validator("api_key_env")
    @classmethod
    def _check_env(cls, v: str | None) -> str | None:
        if v is not None and not _ENV_RE.match(v):
            raise ValueError("must match ^[A-Z_][A-Z0-9_]*$")
        return v

    @model_validator(mode="after")
    def _require_key(self) -> Provider:
        if not self.local and not self.api_key_env:
            raise ValueError("api_key_env is required when local is false")
        return self


class Policy(_Strict):
    max_files: int = 5
    max_lines: int = 200
    max_turns: int = 25
    run_timeout_s: int = 60
    allow_write: list[str] = Field(default_factory=list)
    allow_commands: list[str] = Field(
        default_factory=lambda: ["pytest", "python -m pytest", "git status", "git diff"]
    )
    check_timeout_s: int = 300


class Language(_Strict):
    explain: Literal["en", "hi", "bn"] = "en"


class Project(_Strict):
    check: str | None = None


class Verify(_Strict):
    check: str | None = None
    test_globs: list[str] | None = None


class Config(_Strict):
    providers: list[Provider]
    ladder: list[str] = Field(min_length=1, max_length=2)
    policy: Policy = Field(default_factory=Policy)
    project: Project = Field(default_factory=Project)
    verify: Verify = Field(default_factory=Verify)
    language: Language = Field(default_factory=Language)

    @model_validator(mode="before")
    @classmethod
    def _ladder_default(cls, data: Any) -> Any:
        """Default ladder to all providers in file order (max 2 rungs) when omitted."""
        if isinstance(data, dict) and not data.get("ladder") and isinstance(data.get("providers"), list):  # noqa: E501
            data["ladder"] = [p["name"] for p in data["providers"] if isinstance(p, dict) and "name" in p][:2]  # noqa: E501
        return data

    @model_validator(mode="after")
    def _check_ladder(self) -> Config:
        names = [p.name for p in self.providers]
        if len(names) != len(set(names)):
            raise ValueError("provider names must be unique")
        missing = [n for n in self.ladder if n not in set(names)]
        if missing:
            raise ValueError(f"unknown ladder provider(s): {', '.join(missing)}")
        return self


@dataclass(frozen=True)
class Check:
    name: str
    status: Literal["ok", "warn", "fail"]
    detail: str


def load_config(root: Path | str, env: Mapping[str, str] | None = None) -> Config:
    """Load config from FLOOR_CONFIG, <root>/floor.toml, or ~/.config/floor/config.toml."""
    env_map = os.environ if env is None else env
    if floor_cfg := env_map.get("FLOOR_CONFIG"):
        path: Path | None = Path(floor_cfg)
        if not path.is_file():
            raise ConfigError(f"FLOOR_CONFIG not found: {path}")
    else:
        candidates = [
            Path(root) / "floor.toml",
            Path.home() / ".config" / "floor" / "config.toml",
        ]
        path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        raise ConfigError(f"no config found\n\nStarter floor.toml:\n{STARTER_TOML}")
    try:
        with path.open("rb") as f:
            return Config.model_validate(tomllib.load(f))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    except ValidationError as exc:
        msg = "\n".join(
            f"{'.'.join(str(x) for x in e['loc']) or 'config'}: {e['msg']}" for e in exc.errors()
        )
        raise ConfigError(msg) from exc


def doctor(root: Path | str, env: Mapping[str, str] | None = None) -> list[Check]:
    """Run zero-network environment checks and return Check results."""
    env_map, root_p, cfg = os.environ if env is None else env, Path(root), None
    py_ok = sys.version_info >= (3, 12)
    checks = [Check("python>=3.12", "ok" if py_ok else "fail", sys.version.split()[0])]
    try:
        cfg = load_config(root_p, env_map)
        checks.append(Check("config", "ok", f"ladder={','.join(cfg.ladder)}"))
    except ConfigError as exc:
        s = str(exc)
        detail = s if STARTER_TOML in s else f"{s}\n\nStarter floor.toml:\n{STARTER_TOML}"
        checks.append(Check("config", "fail", detail))
    fdir = root_p / ".floor"
    w_ok = (fdir.is_dir() and os.access(fdir, os.W_OK | os.X_OK)) or (
        not fdir.exists() and os.access(root_p, os.W_OK | os.X_OK)
    )
    checks.append(Check(".floor/", "ok" if w_ok else "fail", "writable" if w_ok else "read-only"))
    has_bin, has_dir = shutil.which("rewind") is not None, (root_p / ".rewind").is_dir()
    rw_status = "ok" if has_bin == has_dir else "warn"
    checks.append(Check("rewind", rw_status, f"bin={has_bin} dir={has_dir}"))
    if cfg is not None:
        remotes = [p for p in cfg.providers if not p.local]
        if not remotes:
            checks.append(Check("api_keys", "ok", "all providers local"))
        for p in remotes:
            is_set = bool(env_map.get(p.api_key_env or ""))
            st, word = ("ok", "set") if is_set else ("fail", "missing")
            checks.append(Check(f"api_key:{p.name}", st, f"{p.api_key_env} {word}"))
    try:
        with open("/dev/tty", "rb"):
            checks.append(Check("tty", "ok", "/dev/tty openable"))
    except OSError:
        checks.append(Check("tty", "warn", "approvals will fail closed"))
    checks.append(Check("platform", "warn" if sys.platform == "win32" else "ok", sys.platform))
    return checks
