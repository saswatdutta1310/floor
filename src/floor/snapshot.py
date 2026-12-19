"""Workspace snapshot and restore backends."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Protocol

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
        manifest = json.loads((snap_dir / "manifest.json").read_text())
        expected = {e["path"] for e in manifest}
        for rel, cur in _walk_files(root_p):
            if rel.as_posix() not in expected:
                cur.unlink()
        for entry in manifest:
            rel = Path(entry["path"])
            dst, src = root_p / rel, snap_dir / "files" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.is_symlink() or dst.exists():
                dst.unlink()
            if "link" in entry:
                os.symlink(entry["link"], dst)
            else:
                dst.write_bytes(src.read_bytes())
                os.chmod(dst, int(entry["mode"]))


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
