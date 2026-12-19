"""Tests for security policy."""

from __future__ import annotations

import builtins
import io
import sys
from pathlib import Path

import pytest

from floor.policy import (
    BlastTracker,
    PolicyError,
    approve,
    canonical_path,
    classify_command,
    denied,
    redact,
    scan_text,
)


def test_canonical_path_allows_inside_and_rejects_escapes(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    inside = root / "a.txt"
    inside.write_text("ok")
    assert canonical_path(root, "a.txt") == inside.resolve()

    outside = tmp_path / "secret.txt"
    outside.write_text("nope")
    with pytest.raises(PolicyError, match="escapes root"):
        canonical_path(root, "../secret.txt")

    link = root / "escape_link"
    link.symlink_to(outside)
    with pytest.raises(PolicyError, match="escapes root"):
        canonical_path(root, "escape_link")


def test_denied_secret_paths() -> None:
    assert denied(".env") is not None
    assert denied(".env.local") is not None
    assert denied(".env.example") is None
    assert denied(".env.sample") is None
    assert denied("certs/server.pem") is not None
    assert denied("private.key") is not None
    assert denied("id_rsa") is not None
    assert denied("id_ed25519.pub") is not None
    assert denied(".netrc") is not None
    assert denied(".aws/credentials") is not None
    assert denied(".ssh/config") is not None
    assert denied("src/main.py") is None


def test_scan_text_and_redact() -> None:
    gh = "ghp_" + "a" * 36
    sk = "sk-" + "b" * 20
    aws = "AKIA" + "1234567890ABCDEF"
    pem = "-----BEGIN RSA PRIVATE KEY-----"
    text = f"aws={aws} gh={gh} sk={sk}\n{pem}"
    findings = scan_text(text)
    assert [f.kind for f in findings] == ["aws_key", "github_token", "api_key", "pem"]
    out = redact(text)
    assert "[REDACTED:aws_key]" in out
    assert "[REDACTED:github_token]" in out
    assert "[REDACTED:api_key]" in out
    assert "[REDACTED:pem]" in out
    assert aws not in out and gh not in out and sk not in out


def test_blast_tracker_pauses_on_file_or_line_limit() -> None:
    bt = BlastTracker(max_files=2, max_lines=10)
    assert bt.record("a.py", 3, 2) == "allow"
    assert bt.record("a.py", 2, 1) == "allow"
    assert bt.record("b.py", 1, 1) == "allow"
    assert bt.record("c.py", 0, 0) == "pause"

    bt2 = BlastTracker(max_files=5, max_lines=10)
    assert bt2.record("a.py", 6, 5) == "pause"


def test_classify_command_tokens_metachars_and_sudo() -> None:
    allow = ["pytest", "python -m pytest", "git status", "git diff"]
    assert classify_command("pytest -q tests/", allow) == "allow"
    assert classify_command(["python", "-m", "pytest"], allow) == "allow"
    assert classify_command("git status -s", allow) == "allow"
    assert classify_command("pytest_evil", allow) == "prompt"
    assert classify_command("git push", allow) == "prompt"
    assert classify_command("pytest -q && rm -rf /", allow) == "prompt"
    assert classify_command("git status | cat", allow) == "prompt"
    assert classify_command("sudo pytest", allow) == "deny"
    assert classify_command("su root", allow) == "deny"


def test_approve_tty_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeTty(io.StringIO):
        def __init__(self, reply: str) -> None:
            super().__init__(reply)
            self.written = ""

        def write(self, s: str) -> int:
            self.written += s
            return len(s)

    real_open = builtins.open

    def fake_yes(file: object, *a: object, **kw: object) -> object:
        return _FakeTty("y\n") if file == "/dev/tty" else real_open(file, *a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "open", fake_yes)
    assert approve("Run?") is True

    def fake_default(file: object, *a: object, **kw: object) -> object:
        return _FakeTty("\n") if file == "/dev/tty" else real_open(file, *a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "open", fake_default)
    assert approve("Run?") is False

    def fake_no_tty(file: object, *a: object, **kw: object) -> object:
        if file == "/dev/tty":
            raise OSError("no tty")
        return real_open(file, *a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "open", fake_no_tty)
    assert approve("Run?") is False

    monkeypatch.setattr(sys, "platform", "win32")
    assert approve("Run?") is False
