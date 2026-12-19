"""Tests for security policy."""

from __future__ import annotations

import base64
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


def test_canonical_path_escapes_and_inside_absolute(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    sub = root / "sub"
    sub.mkdir()
    inside = sub / "ok.txt"
    inside.write_text("ok")

    # Absolute path inside root is allowed; outside root is rejected.
    assert canonical_path(root, inside) == inside.resolve()
    with pytest.raises(PolicyError, match="escapes root"):
        canonical_path(root, "/etc/passwd")

    # Symlinked directory escaping root is rejected even when accessed via child path.
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("secret")
    (root / "dir_link").symlink_to(outside_dir)
    with pytest.raises(PolicyError, match="escapes root"):
        canonical_path(root, "dir_link/secret.txt")

    # Symlink file pointing to /etc/passwd is rejected.
    (root / "passwd_link").symlink_to("/etc/passwd")
    with pytest.raises(PolicyError, match="escapes root"):
        canonical_path(root, "passwd_link")


def test_denied_subpath_env_example_and_id_rsa_pub() -> None:
    assert denied("./sub/../.env") is not None
    assert denied(".env.example") is None
    # Conservative choice: id_rsa.pub is denied along with id_rsa to avoid leaking SSH metadata.
    assert denied("id_rsa.pub") is not None


def test_denied_normalizes_case_trailing_dots_spaces_and_unicode() -> None:
    assert denied(".ENV") is not None
    assert denied(".Env.Local") is not None
    assert denied(".env ") is not None
    assert denied(".env.") is not None
    assert denied("secret.key.") is not None
    assert denied("cert.PEM ") is not None
    assert denied("\uff0eenv") is not None
    assert denied(".AWS/credentials") is not None
    assert denied(".env.EXAMPLE") is None


def test_scan_text_false_positives_and_known_limitations() -> None:
    normal_code = (
        'url = "https://api.example.com/v1/sk-short"\n'
        'sha = "d43e9ca8f9210a3e9ca8f9210a3e9ca8f9210a3e"\n'
        'header = "-----BEGIN PUBLIC KEY-----"\n'
        'prefix = "AKIA12345"\n'
        'gh_short = "ghp_tooshort"\n'
    )
    assert scan_text(normal_code) == []

    # Known limitation: secrets split across lines are not matched.
    split_secret = "AKIA12345678\n90ABCDEF"
    assert scan_text(split_secret) == []

    # Known limitation: base64-encoded secrets are not decoded or matched.
    encoded = base64.b64encode(b"AKIA1234567890ABCDEF").decode()
    assert scan_text(encoded) == []


def test_blast_tracker_same_file_and_deletes() -> None:
    bt = BlastTracker(max_files=1, max_lines=30)
    for _ in range(10):
        assert bt.record("same.py", 1, 1) == "allow"
    assert len(bt.files) == 1
    assert bt.lines == 20

    # Deletions count toward the line budget.
    assert bt.record("same.py", 0, 11) == "pause"
    assert bt.lines == 31


def test_classify_command_edge_cases_and_quoting() -> None:
    allow = ["pytest", "python -m pytest", "git status", "git diff"]
    # Note: an allowed `pytest` runs repo code (tests/conftest.py) by design.
    assert classify_command("pytest; rm -rf ~", allow) == "prompt"
    assert classify_command("FOO=1 pytest", allow) == "prompt"
    assert classify_command("pytestx", allow) == "prompt"
    assert classify_command("pytest-evil", allow) == "prompt"
    assert classify_command('python -c "import os"', allow) == "prompt"
    assert classify_command("git -c core.sshCommand=evil diff", allow) == "prompt"

    # Quoting tricks: shlex tokenizes quotes before allow-list comparison.
    assert classify_command("'pytest' -q", allow) == "allow"
    assert classify_command('"py""test" -q', allow) == "allow"
    assert classify_command('"pytest; rm -rf ~"', allow) == "prompt"
    assert classify_command("pytest 'unclosed", allow) == "prompt"
    assert classify_command("", allow) == "deny"

    # Shell operators/subshells attached to args must still trigger prompt.
    assert classify_command("pytest -q; rm -rf ~", allow) == "prompt"
    assert classify_command("pytest -q&&rm -rf /", allow) == "prompt"
    assert classify_command("pytest >> out.txt", allow) == "prompt"
    assert classify_command("pytest << EOF", allow) == "prompt"
    assert classify_command("pytest <<< hi", allow) == "prompt"
    assert classify_command("pytest |& cat", allow) == "prompt"
    assert classify_command("pytest &> out.txt", allow) == "prompt"
    assert classify_command("pytest ;; rm -rf /", allow) == "prompt"
    assert classify_command("pytest $(whoami)", allow) == "prompt"
    assert classify_command('pytest "$(whoami)"', allow) == "prompt"
    assert classify_command("pytest `id`", allow) == "prompt"
    assert classify_command("pytest\nrm -rf ~", allow) == "prompt"


def test_approve_edge_cases_and_no_env_or_stdin_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeTty(io.StringIO):
        def write(self, s: str) -> int:
            return len(s)

    real_open = builtins.open

    def _with_tty(reply: str) -> None:
        monkeypatch.setattr(
            builtins,
            "open",
            lambda file, *a, **kw: _FakeTty(reply)
            if file == "/dev/tty"
            else real_open(file, *a, **kw),  # type: ignore[arg-type]
        )

    _with_tty("Y\n")
    assert approve("Proceed?") is True
    _with_tty("yes\n")
    assert approve("Proceed?") is True
    _with_tty("YES\n")
    assert approve("Proceed?") is True
    _with_tty("")  # EOF
    assert approve("Proceed?") is False
    _with_tty("   \n")  # empty answer
    assert approve("Proceed?") is False
    _with_tty("n\n")
    assert approve("Proceed?") is False

    # Closed tty fails closed instead of raising ValueError.
    closed_tty = io.StringIO("y\n")
    closed_tty.close()
    monkeypatch.setattr(
        builtins,
        "open",
        lambda file, *a, **kw: closed_tty if file == "/dev/tty" else real_open(file, *a, **kw),  # type: ignore[arg-type]
    )
    assert approve("Proceed?") is False

    # Model cannot approve via env vars or stdin when /dev/tty is unavailable.
    monkeypatch.setenv("FLOOR_APPROVE", "yes")
    monkeypatch.setattr(sys, "stdin", io.StringIO("yes\ny\n"))
    monkeypatch.setattr(
        builtins,
        "open",
        lambda file, *a, **kw: (_ for _ in ()).throw(OSError("no tty"))
        if file == "/dev/tty"
        else real_open(file, *a, **kw),
    )
    assert approve("Proceed?") is False
