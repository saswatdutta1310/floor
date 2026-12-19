"""Security policy: path canonicalization, secret scanning, blast radius, and approvals."""

from __future__ import annotations

from pathlib import Path


class PolicyError(Exception):
    """Raised when a path or action violates security policy."""


def canonical_path(root: Path | str, p: Path | str) -> Path:
    """Resolve symlinks and reject paths outside root."""
    root_resolved = Path(root).resolve()
    target = (root_resolved / p).resolve()
    if not target.is_relative_to(root_resolved):
        raise PolicyError(f"path escapes root: {p}")
    return target
