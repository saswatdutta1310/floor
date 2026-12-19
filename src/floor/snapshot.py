"""Workspace snapshot and restore backends."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

from floor.db import Event, append, iter_events
from floor.policy import denied

_EXCLUDES = frozenset({".git", ".floor", "node_modules", ".venv", "__pycache__"})
_MAX_BYTES = 200 * 1024 * 1024


class SnapshotError(Exception):
    """Raised when taking or restoring a snapshot fails."""


class SnapshotBackend(Protocol):
    """Protocol for workspace snapshot backends."""

    def take(self, root: Path, task_id: str) -> str: ...
    def restore(self, root: Path, snap_id: str) -> None: ...


def _is_excluded(rel: Path) -> bool:
    return any(part in _EXCLUDES for part in rel.parts) or denied(rel) is not None


def _walk_files(root: Path) -> list[tuple[Path, Path]]:
    items: list[tuple[Path, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root)
        dirnames[:] = sorted(d for d in dirnames if not _is_excluded(rel_dir / d))
        for name in sorted(filenames):
            rel = (rel_dir / name) if rel_dir != Path(".") else Path(name)
            if not _is_excluded(rel):
                items.append((rel, Path(dirpath) / name))
    return items


class CopyBackend:
    """Copy non-excluded workspace files to .floor/snaps/<task_id>/."""

    def take(self, root: Path, task_id: str) -> str:
        root_p = Path(root).resolve()
        snap_dir = root_p / ".floor" / "snaps" / task_id
        if snap_dir.exists():
            shutil.rmtree(snap_dir)
        files_dir = snap_dir / "files"
        entries: list[dict[str, object]] = []
        total = 0
        for rel, src in _walk_files(root_p):
            dst = files_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                target = os.readlink(src)
                os.symlink(target, dst)
                digest = hashlib.sha256(target.encode()).hexdigest()
                entries.append(
                    {"path": rel.as_posix(), "sha256": digest, "mode": 0, "link": target}
                )
            else:
                data = src.read_bytes()
                total += len(data)
                if total > _MAX_BYTES:
                    shutil.rmtree(snap_dir, ignore_errors=True)
                    raise SnapshotError(f"workspace exceeds 200 MB limit ({total} bytes)")
                dst.write_bytes(data)
                mode = src.stat().st_mode & 0o777
                os.chmod(dst, mode)
                digest = hashlib.sha256(data).hexdigest()
                entries.append({"path": rel.as_posix(), "sha256": digest, "mode": mode})
        snap_dir.mkdir(parents=True, exist_ok=True)
        (snap_dir / "manifest.json").write_text(json.dumps(entries))
        self.last_stats = (len(entries), total)
        return task_id

    def restore(self, root: Path, snap_id: str) -> None:
        root_p = Path(root).resolve()
        snap_dir = root_p / ".floor" / "snaps" / snap_id
        manifest_path = snap_dir / "manifest.json"
        if not manifest_path.is_file():
            raise SnapshotError(f"snapshot {snap_id!r} missing or corrupt: {manifest_path}")
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise SnapshotError(f"snapshot {snap_id!r} manifest unreadable: {exc}") from exc
        expected = {e["path"] for e in manifest}
        for rel, cur in _walk_files(root_p):
            if rel.as_posix() not in expected:
                cur.unlink()
        for entry in manifest:
            rel = Path(entry["path"])
            dst, src = root_p / rel, snap_dir / "files" / rel
            try:
                if "link" in entry:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.is_symlink() or dst.exists():
                        dst.unlink()
                    os.symlink(entry["link"], dst)
                else:
                    data = src.read_bytes()
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.is_symlink() or dst.exists():
                        dst.unlink()
                    dst.write_bytes(data)
                    os.chmod(dst, int(entry["mode"]))
            except OSError as exc:
                raise SnapshotError(f"partial restore failed at {rel}: {exc}") from exc


class RewindBackend:
    """Snapshot backend delegating to the `rewind` CLI."""

    def take(self, root: Path, task_id: str) -> str:
        try:
            res = subprocess.run(
                ["rewind", "save", f"floor:{task_id}"],
                cwd=root, capture_output=True, text=True, check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise SnapshotError(f"rewind save failed: {exc}") from exc
        m = re.search(r"#(\d+)", res.stdout)
        if not m:
            raise SnapshotError(f"could not parse rewind snapshot id from: {res.stdout!r}")
        return m.group(1)

    def restore(self, root: Path, snap_id: str) -> None:
        try:
            subprocess.run(
                ["rewind", "restore", snap_id],
                cwd=root, capture_output=True, text=True, check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise SnapshotError(f"rewind restore failed: {exc}") from exc


def select_backend(root: Path | str) -> tuple[str, SnapshotBackend]:
    """Select RewindBackend when .rewind/ and `rewind` on PATH exist, else CopyBackend."""
    if (Path(root) / ".rewind").is_dir() and shutil.which("rewind") is not None:
        return "rewind", RewindBackend()
    return "copy", CopyBackend()


def acquire_lock(root: Path | str) -> Path:
    """Acquire .floor/lock with O_EXCL, cleaning up stale pids."""
    lock = Path(root).resolve() / ".floor" / "lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, str(os.getpid()).encode())
            finally:
                os.close(fd)
            return lock
        except FileExistsError:
            try:
                pid = int(lock.read_text().strip())
                os.kill(pid, 0)
            except (ValueError, ProcessLookupError, OSError):
                lock.unlink(missing_ok=True)
                continue
            raise SnapshotError(f"task lock held by pid {pid}") from None
    raise SnapshotError("could not acquire task lock")


def release_lock(root: Path | str) -> None:
    """Release .floor/lock if present."""
    (Path(root).resolve() / ".floor" / "lock").unlink(missing_ok=True)


@contextmanager
def task_lock(root: Path | str) -> Iterator[Path]:
    """Context manager for exclusive .floor/lock."""
    lock = acquire_lock(root)
    try:
        yield lock
    finally:
        release_lock(root)


def take_snapshot(conn: sqlite3.Connection, root: Path | str, task_id: str) -> Event:
    """Take a workspace snapshot and record the snapshot event."""
    name, backend = select_backend(root)
    snap_id = backend.take(Path(root), task_id)
    files, total = getattr(backend, "last_stats", (0, 0))
    data = {"backend": name, "snap_id": snap_id, "files": files, "bytes": total}
    return append(conn, task_id, "snapshot", data)


def undo(conn: sqlite3.Connection, root: Path | str, task_id: str) -> Event | None:
    """Restore the task's snapshot and append an undo event; second undo is a no-op."""
    events = list(iter_events(conn, task_id))
    if any(e.kind == "undo" for e in events):
        return None
    snap_ev = next((e for e in events if e.kind == "snapshot"), None)
    if snap_ev is None:
        raise SnapshotError(f"no snapshot found for task {task_id}")
    bname, snap_id = snap_ev.data["backend"], snap_ev.data["snap_id"]
    backend: SnapshotBackend = RewindBackend() if bname == "rewind" else CopyBackend()
    backend.restore(Path(root), snap_id)
    return append(conn, task_id, "undo", {"backend": bname, "snap_id": snap_id})
