"""Tests for workspace snapshot and restore."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from floor.db import connect, iter_events
from floor.snapshot import (
    CopyBackend,
    RewindBackend,
    SnapshotError,
    acquire_lock,
    release_lock,
    select_backend,
    take_snapshot,
    undo,
)


def test_copy_backend_take_and_restore_byte_identical(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_bytes(b"hello\n")
    (root / "sub").mkdir()
    (root / "sub" / "script.sh").write_bytes(b"#!/bin/sh\necho hi\n")
    os.chmod(root / "sub" / "script.sh", 0o755)
    (root / "link.txt").symlink_to("a.txt")
    (root / ".env").write_text("SECRET=123\n")
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")

    backend = CopyBackend()
    snap_id = backend.take(root, "task-1")
    assert not (root / ".floor" / "snaps" / "task-1" / "files" / ".env").exists()

    (root / "a.txt").write_bytes(b"modified\n")
    (root / "sub" / "script.sh").unlink()
    (root / "link.txt").unlink()
    (root / "created.txt").write_text("new file\n")
    (root / ".env").write_text("SECRET=456\n")

    backend.restore(root, snap_id)

    assert (root / "a.txt").read_bytes() == b"hello\n"
    assert (root / "sub" / "script.sh").read_bytes() == b"#!/bin/sh\necho hi\n"
    assert ((root / "sub" / "script.sh").stat().st_mode & 0o777) == 0o755
    assert (root / "link.txt").is_symlink()
    assert os.readlink(root / "link.txt") == "a.txt"
    assert not (root / "created.txt").exists()
    assert (root / ".env").read_text() == "SECRET=456\n"
    assert (root / ".git" / "HEAD").read_text() == "ref: refs/heads/main\n"


def test_copy_backend_refuses_over_200mb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import floor.snapshot as snap_mod

    monkeypatch.setattr(snap_mod, "_MAX_BYTES", 10)
    (tmp_path / "big.bin").write_bytes(b"0" * 11)
    with pytest.raises(SnapshotError, match="200 MB"):
        CopyBackend().take(tmp_path, "task-big")


def test_copy_backend_binary_empty_dirs_and_idempotent_restore(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    raw = bytes(range(256))
    (root / "blob.bin").write_bytes(raw)
    (root / "run.sh").write_bytes(b"#!/bin/sh\n")
    os.chmod(root / "run.sh", 0o750)
    (root / "empty_dir").mkdir()
    (root / "sub").mkdir()
    (root / "sub" / "rel_link").symlink_to("../blob.bin")

    backend = CopyBackend()
    snap_id = backend.take(root, "task-edge")

    (root / "blob.bin").write_bytes(b"corrupted")
    (root / "run.sh").unlink()
    (root / "sub" / "rel_link").unlink()
    (root / "extra.bin").write_bytes(b"\x00\xff")

    backend.restore(root, snap_id)
    backend.restore(root, snap_id)

    assert (root / "blob.bin").read_bytes() == raw
    assert ((root / "run.sh").stat().st_mode & 0o777) == 0o750
    assert (root / "sub" / "rel_link").is_symlink()
    assert os.readlink(root / "sub" / "rel_link") == "../blob.bin"
    assert not (root / "extra.bin").exists()


def test_rewind_backend_with_fake_script_and_select_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    assert select_backend(root)[0] == "copy"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "rewind_calls.log"
    fake = bin_dir / "rewind"
    fake.write_text(
        f"#!/bin/sh\necho \"$*\" >> {log_file}\n"
        'if [ "$1" = "save" ]; then echo \'Saved #7 "floor:t1" (1 file changed: +1 ~0 -0)\'; fi\n'
    )
    os.chmod(fake, 0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

    (root / ".rewind").mkdir()
    name, backend = select_backend(root)
    assert name == "rewind"
    assert isinstance(backend, RewindBackend)

    snap_id = backend.take(root, "t1")
    assert snap_id == "7"
    backend.restore(root, snap_id)
    assert log_file.read_text().splitlines() == ["save floor:t1", "restore 7"]


def test_task_lock_stale_cleanup_and_contention(tmp_path: Path) -> None:
    acquire_lock(tmp_path)
    with pytest.raises(SnapshotError, match="task lock held"):
        acquire_lock(tmp_path)
    release_lock(tmp_path)

    lock = tmp_path / ".floor" / "lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("99999999")
    acquire_lock(tmp_path)
    assert int(lock.read_text()) == os.getpid()
    release_lock(tmp_path)


def test_take_snapshot_and_idempotent_undo(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "file.txt").write_text("v1")
    (root / ".env").write_text("KEEP=1")
    conn = connect(tmp_path / "events.db")

    ev = take_snapshot(conn, root, "t-undo")
    assert ev.kind == "snapshot"
    assert ev.data["backend"] == "copy"
    assert ev.data["files"] == 1

    (root / "file.txt").write_text("v2")
    (root / "extra.txt").write_text("junk")
    (root / ".env").write_text("KEEP=2")

    u1 = undo(conn, root, "t-undo")
    assert u1 is not None and u1.kind == "undo"
    assert (root / "file.txt").read_text() == "v1"
    assert not (root / "extra.txt").exists()
    assert (root / ".env").read_text() == "KEEP=2"

    assert undo(conn, root, "t-undo") is None
    assert [e.kind for e in iter_events(conn, "t-undo")] == ["snapshot", "undo"]
    conn.close()


def test_undo_fails_clearly_when_snapshot_dir_deleted(tmp_path: Path) -> None:
    import shutil

    root = tmp_path / "repo"
    root.mkdir()
    (root / "file.txt").write_text("v1")
    conn = connect(tmp_path / "events.db")

    take_snapshot(conn, root, "t-missing")
    shutil.rmtree(root / ".floor" / "snaps" / "t-missing")

    with pytest.raises(SnapshotError, match="snapshot.*missing|not found"):
        undo(conn, root, "t-missing")
    assert [e.kind for e in iter_events(conn, "t-missing")] == ["snapshot"]
    conn.close()


def test_partial_restore_failure_leaves_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("aaa")
    (root / "b.txt").write_text("bbb")
    conn = connect(tmp_path / "events.db")

    take_snapshot(conn, root, "t-partial")
    (root / ".floor" / "snaps" / "t-partial" / "files" / "b.txt").unlink()
    (root / "a.txt").write_text("modified-a")
    (root / "b.txt").write_text("modified-b")

    with pytest.raises(SnapshotError, match="partial restore failed.*b\\.txt"):
        undo(conn, root, "t-partial")

    # No undo event recorded when restore fails.
    assert [e.kind for e in iter_events(conn, "t-partial")] == ["snapshot"]
    # b.txt was not unlinked before reading its missing snapshot source.
    assert (root / "b.txt").read_text() == "modified-b"
    conn.close()
