"""Tests for candidate filtering and safe recursive directory scanning."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from file_sentinel.config import SentinelConfig
from file_sentinel.scanner import scan_directory
from tests.conftest import WorkspaceDirs


def _rel_set(source: Path, paths: tuple[Path, ...]) -> list[str]:
    return [p.relative_to(source).as_posix() for p in paths]


def test_scan_recursive_deterministic_and_skips_noise(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()

    (src / "b.txt").write_text("b", encoding="utf-8")
    (src / "a.txt").write_text("a", encoding="utf-8")
    sub = src / "invoices" / "2026"
    sub.mkdir(parents=True)
    (sub / "inv001.pdf").write_bytes(b"pdf")

    # Noise that must be skipped by default:
    (src / ".hidden_file").write_text("secret", encoding="utf-8")
    hidden_dir = src / ".git"
    hidden_dir.mkdir()
    (hidden_dir / "config").write_text("git", encoding="utf-8")

    (src / "download.part").write_text("partial", encoding="utf-8")
    (src / "draft.tmp").write_text("tmp", encoding="utf-8")
    (src / "notes.swp").write_text("swap", encoding="utf-8")
    (src / ".~lock.sheet.ods#").write_text("lock", encoding="utf-8")
    (src / "~$report.docx").write_text("office-lock", encoding="utf-8")
    (src / "backup~").write_text("tilde", encoding="utf-8")

    # Symlinks (including cyclic directory symlink loop -> parent):
    (src / "file_link.txt").symlink_to(src / "a.txt")
    (sub / "loop_dir").symlink_to(src)

    result = scan_directory(src, base_config)

    assert _rel_set(src, result.candidates) == [
        "a.txt",
        "b.txt",
        "invoices/2026/inv001.pdf",
    ]
    assert result.errors == ()

    skipped_map = {
        path.relative_to(src).as_posix(): reason for path, reason in result.skipped
    }
    assert skipped_map[".hidden_file"] == "hidden"
    assert skipped_map[".git"] == "hidden_directory"
    assert skipped_map["download.part"] == "temp_file"
    assert skipped_map["draft.tmp"] == "temp_file"
    assert skipped_map["notes.swp"] == "temp_file"
    assert skipped_map["~$report.docx"] == "temp_file"
    assert skipped_map["backup~"] == "temp_file"
    assert skipped_map["file_link.txt"] == "symlink"
    assert skipped_map["invoices/2026/loop_dir"] == "symlink"


def test_scan_non_recursive_skips_subdirectories(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    (src / "top.txt").write_text("top", encoding="utf-8")
    nested = src / "sub"
    nested.mkdir()
    (nested / "deep.txt").write_text("deep", encoding="utf-8")

    cfg = replace(base_config, recursive=False)
    result = scan_directory(src, cfg)

    assert _rel_set(src, result.candidates) == ["top.txt"]
    assert any(
        path == nested and reason == "non_recursive_directory"
        for path, reason in result.skipped
    )


def test_scan_include_hidden_and_disable_temp_ignore(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    (src / ".env").write_text("KEY=1", encoding="utf-8")
    hidden_sub = src / ".config"
    hidden_sub.mkdir()
    (hidden_sub / "app.toml").write_text("a = 1", encoding="utf-8")
    (src / "keep.tmp").write_text("tmp", encoding="utf-8")

    cfg = replace(base_config, include_hidden=True, ignore_temp_files=False)
    result = scan_directory(src, cfg)

    assert _rel_set(src, result.candidates) == [
        ".config/app.toml",
        ".env",
        "keep.tmp",
    ]


def test_scan_include_and_exclude_globs_exclude_wins(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    (src / "invoice.pdf").write_bytes(b"1")
    (src / "notes.txt").write_text("hi", encoding="utf-8")
    drafts = src / "drafts"
    drafts.mkdir()
    (drafts / "wip.pdf").write_bytes(b"2")
    final = src / "final"
    final.mkdir()
    (final / "signed.pdf").write_bytes(b"3")

    cfg = replace(
        base_config,
        include_patterns=("*.pdf",),
        exclude_patterns=("drafts/*",),
    )
    result = scan_directory(src, cfg)

    assert _rel_set(src, result.candidates) == [
        "final/signed.pdf",
        "invoice.pdf",
    ]


def test_scan_records_unreadable_subdirectory_without_crashing(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("Root ignores directory chmod 0o000 permissions.")

    src = workspace.source.resolve()
    (src / "ok.txt").write_text("ok", encoding="utf-8")
    locked = src / "locked"
    locked.mkdir()
    (locked / "inside.txt").write_text("secret", encoding="utf-8")
    locked.chmod(0o000)

    try:
        result = scan_directory(src, base_config)
        assert _rel_set(src, result.candidates) == ["ok.txt"]
        assert len(result.errors) == 1
        assert result.errors[0][0] == locked
    finally:
        locked.chmod(0o700)
