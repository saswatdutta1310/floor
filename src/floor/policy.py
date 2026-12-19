"""Security policy: path canonicalization, secret scanning, blast radius, and approvals."""

from __future__ import annotations

import re
import shlex
import sys
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal


class PolicyError(Exception):
    """Raised when a path or action violates security policy."""


def canonical_path(root: Path | str, p: Path | str) -> Path:
    """Resolve symlinks and reject paths outside root."""
    root_resolved = Path(root).resolve()
    target = (root_resolved / p).resolve()
    if not target.is_relative_to(root_resolved):
        raise PolicyError(f"path escapes root: {p}")
    return target


_ALLOW_ENV = frozenset({".env.example", ".env.sample"})
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{36,}\b")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
)


@dataclass(frozen=True)
class Finding:
    """Detected secret match in text."""

    kind: str
    match: str
    start: int
    end: int


def _norm_segment(segment: str) -> str:
    return unicodedata.normalize("NFKC", segment).rstrip(". ").lower()


def denied(path: Path | str) -> str | None:
    """Return a denial reason if path is a protected secret path, else None."""
    p = Path(path)
    parts = [_norm_segment(part) for part in p.parts]
    name = _norm_segment(p.name)
    if any(part in {".aws", ".ssh"} for part in parts):
        return f"denied secret directory: {path}"
    if (
        name == ".netrc"
        or name.endswith((".pem", ".key"))
        or name.startswith(("id_rsa", "id_ed25519"))
    ):
        return f"denied secret file: {p.name}"
    if (name == ".env" or name.startswith(".env.")) and name not in _ALLOW_ENV:
        return f"denied env file: {p.name}"
    return None


def scan_text(text: str) -> list[Finding]:
    """Scan text for secret patterns and return findings."""
    findings = [
        Finding(kind, m.group(0), m.start(), m.end())
        for kind, rx in _PATTERNS
        for m in rx.finditer(text)
    ]
    return sorted(findings, key=lambda f: f.start)


def redact(text: str) -> str:
    """Replace detected secret patterns with [REDACTED:<kind>]."""
    for kind, rx in _PATTERNS:
        text = rx.sub(f"[REDACTED:{kind}]", text)
    return text


@dataclass
class BlastTracker:
    """Track distinct touched files and cumulative changed lines."""

    max_files: int
    max_lines: int
    files: set[str] = field(default_factory=set)
    lines: int = 0

    def record(self, path: Path | str, added: int, removed: int) -> Literal["allow", "pause"]:
        """Record a file edit and return 'pause' if limits are exceeded."""
        self.files.add(str(path))
        self.lines += added + removed
        if len(self.files) > self.max_files or self.lines > self.max_lines:
            return "pause"
        return "allow"


_META = frozenset({";", "&&", "||", "|", ">", "<", "&", "(", ")"})
_DENY_CMDS = frozenset({"sudo", "su"})


def _split_shell(cmd: str) -> list[str]:
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    return list(lex)


def classify_command(
    argv: str | Sequence[str], allow: Sequence[str]
) -> Literal["allow", "prompt", "deny"]:
    """Classify a command as allow, prompt, or deny using whole-token matching."""
    is_str = isinstance(argv, str)
    if is_str and ("\n" in argv or "\r" in argv):
        return "prompt"
    try:
        tokens = _split_shell(argv) if is_str else list(argv)
    except ValueError:
        return "prompt"
    if not tokens or any(tok in _DENY_CMDS for tok in tokens):
        return "deny"
    if any(tok in _META for tok in tokens):
        return "prompt"
    if is_str and any("$(" in tok or "`" in tok for tok in tokens):
        return "prompt"
    for entry in allow:
        prefix = shlex.split(entry)
        if len(tokens) >= len(prefix) and tokens[: len(prefix)] == prefix:
            return "allow"
    return "prompt"


def approve(question: str) -> bool:
    """Prompt the controlling tty for [y/N] approval; fail closed if unavailable."""
    if sys.platform == "win32":
        return False
    try:
        with open("/dev/tty", "r+", encoding="utf-8", errors="replace") as tty:
            tty.write(f"{question} [y/N] ")
            tty.flush()
            return tty.readline().strip().lower() in {"y", "yes"}
    except (OSError, ValueError):
        return False
