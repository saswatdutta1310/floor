"""Tests for security policy."""

from __future__ import annotations

from pathlib import Path

import pytest

from floor.policy import PolicyError, canonical_path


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
