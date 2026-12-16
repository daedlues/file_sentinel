"""Tests for filesystem path safety guards and symlink containment checks."""

from __future__ import annotations

import os

import pytest

from file_sentinel.safety import (
    PathSafetyError,
    inspect_candidate_safety,
    validate_paths,
)
from tests.conftest import WorkspaceDirs


def test_validate_paths_accepts_separate_dirs_and_warns_same_device(
    workspace: WorkspaceDirs,
) -> None:
    result = validate_paths(workspace.source, workspace.destination)
    assert result.source == workspace.source.resolve()
    assert result.destination == workspace.destination.resolve()
    # Both temp dirs live under pytest's tmp_path on the same filesystem.
    assert any("same filesystem" in warning for warning in result.warnings)


def test_validate_paths_allows_not_yet_created_destination(
    workspace: WorkspaceDirs,
) -> None:
    future_dest = workspace.root / "new_backups" / "nested"
    result = validate_paths(workspace.source, future_dest)
    assert result.destination == future_dest.resolve(strict=False)
    assert not future_dest.exists()


def test_validate_paths_rejects_missing_or_file_source(
    workspace: WorkspaceDirs,
) -> None:
    with pytest.raises(PathSafetyError, match="does not exist"):
        validate_paths(workspace.root / "no_such_dir", workspace.destination)

    file_as_source = workspace.root / "plain.txt"
    file_as_source.write_text("hi", encoding="utf-8")
    with pytest.raises(PathSafetyError, match="not a directory"):
        validate_paths(file_as_source, workspace.destination)


def test_validate_paths_rejects_file_or_broken_symlink_destination(
    workspace: WorkspaceDirs,
) -> None:
    file_dest = workspace.root / "dest_file.txt"
    file_dest.write_text("nope", encoding="utf-8")
    with pytest.raises(PathSafetyError, match="not a directory"):
        validate_paths(workspace.source, file_dest)

    broken_link = workspace.root / "broken_dest"
    broken_link.symlink_to(workspace.root / "missing_target")
    with pytest.raises(PathSafetyError, match="broken"):
        validate_paths(workspace.source, broken_link)


def test_validate_paths_rejects_same_and_nested_paths(
    workspace: WorkspaceDirs,
) -> None:
    with pytest.raises(PathSafetyError, match="same"):
        validate_paths(workspace.source, workspace.source)

    inside_dest = workspace.source / "backups"
    with pytest.raises(PathSafetyError, match="inside the watched source"):
        validate_paths(workspace.source, inside_dest)

    nested_source = workspace.destination / "inbox"
    nested_source.mkdir()
    with pytest.raises(PathSafetyError, match="inside the destination"):
        validate_paths(nested_source, workspace.destination)


def test_validate_paths_rejects_symlink_induced_overlap(
    workspace: WorkspaceDirs,
) -> None:
    inner = workspace.source / "inner"
    inner.mkdir()
    link_dest = workspace.root / "sneaky_dest"
    link_dest.symlink_to(inner)

    with pytest.raises(PathSafetyError, match="inside the watched source"):
        validate_paths(workspace.source, link_dest)

    link_source = workspace.root / "sneaky_src"
    nested_in_dest = workspace.destination / "sub"
    nested_in_dest.mkdir()
    link_source.symlink_to(nested_in_dest)

    with pytest.raises(PathSafetyError, match="inside the destination"):
        validate_paths(link_source, workspace.destination)


def test_inspect_candidate_safety_blocks_symlinks_and_special_files(
    workspace: WorkspaceDirs,
) -> None:
    src = workspace.source.resolve()

    regular = src / "invoice.pdf"
    regular.write_bytes(b"%PDF-1.4")
    is_safe, reason, st = inspect_candidate_safety(src, regular)
    assert is_safe is True
    assert reason is None
    assert st is not None

    # Direct file symlink pointing outside the watched folder.
    outside = workspace.root / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    file_link = src / "escape.txt"
    file_link.symlink_to(outside)
    assert inspect_candidate_safety(src, file_link)[:2] == (False, "symlink")

    # Intermediate directory symlink pointing outside the watched folder.
    outside_dir = workspace.root / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    dir_link = src / "linked_dir"
    dir_link.symlink_to(outside_dir)
    assert inspect_candidate_safety(src, dir_link / "data.csv")[:2] == (
        False,
        "symlink",
    )

    # Path outside source root entirely.
    assert inspect_candidate_safety(src, outside)[:2] == (
        False,
        "outside_source",
    )

    # Named pipe (FIFO) is not a regular file.
    fifo = src / "pipe.fifo"
    os.mkfifo(fifo)
    assert inspect_candidate_safety(src, fifo)[:2] == (
        False,
        "not_regular_file",
    )
