"""Tests for the verified, no-overwrite backup engine."""

from __future__ import annotations

import errno
import hashlib
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from file_sentinel import backup
from file_sentinel.backup import (
    TEMP_FILE_PREFIX,
    DestinationFatalError,
    backup_file,
    compute_sha256,
    ensure_destination_ready,
    format_versioned_name,
)
from file_sentinel.config import SentinelConfig
from tests.conftest import WorkspaceDirs

FIXED_TIME = datetime(2026, 12, 16, 15, 40, 12, tzinfo=UTC)


def _fixed_clock() -> datetime:
    return FIXED_TIME


def _no_sleep(_seconds: float) -> None:
    return None


def _leftover_temps(directory: Path) -> list[Path]:
    return [p for p in directory.rglob("*") if p.name.startswith(TEMP_FILE_PREFIX)]


def test_format_versioned_name_variants() -> None:
    assert (
        format_versioned_name("report.pdf", FIXED_TIME)
        == "report__20261216T154012Z.pdf"
    )
    assert (
        format_versioned_name("report.pdf", FIXED_TIME, collision_index=1)
        == "report__20261216T154012Z_01.pdf"
    )
    assert format_versioned_name("README", FIXED_TIME) == "README__20261216T154012Z"
    assert (
        format_versioned_name("archive.tar.gz", FIXED_TIME, collision_index=2)
        == "archive.tar__20261216T154012Z_02.gz"
    )


def test_dry_run_makes_zero_destination_writes(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    uncreated_dest = workspace.root / "dry_run_dest"
    cfg = replace(base_config, destination=uncreated_dest, execute=False)

    doc = src / "invoices" / "2026" / "inv.txt"
    doc.parent.mkdir(parents=True)
    payload = b"invoice-data"
    doc.write_bytes(payload)

    result = backup_file(
        src,
        doc,
        uncreated_dest,
        cfg,
        now_fn=_fixed_clock,
        sleep_fn=_no_sleep,
    )

    assert result.outcome == "dry_run"
    assert result.relative_path == Path("invoices/2026/inv.txt")
    assert result.backup_path == (
        uncreated_dest / "invoices/2026/inv__20261216T154012Z.txt"
    )
    assert result.size_bytes == len(payload)
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert not uncreated_dest.exists()


def test_execute_mirrors_subfolders_preserves_mtime_and_original(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(base_config, execute=True)

    file_a = src / "dept_a" / "report.pdf"
    file_b = src / "dept_b" / "report.pdf"
    file_a.parent.mkdir(parents=True)
    file_b.parent.mkdir(parents=True)
    file_a.write_bytes(b"department A content")
    file_b.write_bytes(b"department B content")

    fixed_ns = 1_700_000_000_000_000_000
    os.utime(file_a, ns=(fixed_ns, fixed_ns))
    orig_stat = os.lstat(file_a)

    res_a = backup_file(src, file_a, dst, cfg, now_fn=_fixed_clock)
    res_b = backup_file(src, file_b, dst, cfg, now_fn=_fixed_clock)

    assert res_a.outcome == "backed_up"
    assert res_b.outcome == "backed_up"
    assert res_a.backup_path is not None
    assert res_b.backup_path is not None
    assert res_a.backup_path == dst / "dept_a" / "report__20261216T154012Z.pdf"
    assert res_b.backup_path == dst / "dept_b" / "report__20261216T154012Z.pdf"
    assert res_a.backup_path.read_bytes() == b"department A content"
    assert res_b.backup_path.read_bytes() == b"department B content"
    assert os.lstat(res_a.backup_path).st_mtime_ns == fixed_ns

    # Original file must remain completely untouched.
    after_stat = os.lstat(file_a)
    assert after_stat.st_size == orig_stat.st_size
    assert after_stat.st_mtime_ns == orig_stat.st_mtime_ns
    assert after_stat.st_ino == orig_stat.st_ino
    assert _leftover_temps(dst) == []


def test_execute_handles_empty_and_multichunk_binary_files(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(base_config, execute=True)

    empty_file = src / "empty.dat"
    empty_file.write_bytes(b"")

    large_file = src / "large.bin"
    large_payload = os.urandom(200_000)
    large_file.write_bytes(large_payload)

    res_empty = backup_file(src, empty_file, dst, cfg, now_fn=_fixed_clock)
    res_large = backup_file(src, large_file, dst, cfg, now_fn=_fixed_clock)

    assert res_empty.outcome == "backed_up"
    assert res_empty.size_bytes == 0
    assert res_empty.sha256 == hashlib.sha256(b"").hexdigest()
    assert res_empty.backup_path is not None
    assert res_empty.backup_path.read_bytes() == b""

    assert res_large.outcome == "backed_up"
    assert res_large.size_bytes == len(large_payload)
    assert res_large.sha256 == hashlib.sha256(large_payload).hexdigest()
    assert res_large.backup_path is not None
    assert compute_sha256(res_large.backup_path) == (
        res_large.sha256,
        len(large_payload),
    )


def test_same_second_collisions_never_overwrite(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(base_config, execute=True)

    doc = src / "ledger.csv"

    doc.write_text("v1", encoding="utf-8")
    r1 = backup_file(src, doc, dst, cfg, now_fn=_fixed_clock)

    doc.write_text("v2", encoding="utf-8")
    r2 = backup_file(src, doc, dst, cfg, now_fn=_fixed_clock)

    doc.write_text("v3", encoding="utf-8")
    r3 = backup_file(src, doc, dst, cfg, now_fn=_fixed_clock)

    assert r1.backup_path is not None
    assert r2.backup_path is not None
    assert r3.backup_path is not None
    assert r1.backup_path == dst / "ledger__20261216T154012Z.csv"
    assert r2.backup_path == dst / "ledger__20261216T154012Z_01.csv"
    assert r3.backup_path == dst / "ledger__20261216T154012Z_02.csv"
    assert r1.backup_path.read_text(encoding="utf-8") == "v1"
    assert r2.backup_path.read_text(encoding="utf-8") == "v2"
    assert r3.backup_path.read_text(encoding="utf-8") == "v3"


def test_known_latest_sha256_skips_unchanged_in_dry_run_and_execute(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    doc = src / "same.txt"
    doc.write_text("unchanged", encoding="utf-8")
    digest, _ = compute_sha256(doc)

    dry_res = backup_file(
        src,
        doc,
        dst,
        replace(base_config, execute=False),
        known_latest_sha256=digest,
        now_fn=_fixed_clock,
    )
    assert dry_res.outcome == "skipped_unchanged"
    assert dry_res.backup_path is None

    exec_res = backup_file(
        src,
        doc,
        dst,
        replace(base_config, execute=True),
        known_latest_sha256=digest,
        now_fn=_fixed_clock,
    )
    assert exec_res.outcome == "skipped_unchanged"
    assert exec_res.backup_path is None
    assert list(dst.iterdir()) == []


def test_mid_copy_source_change_retries_and_cleans_up_temp(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(base_config, execute=True, max_retries=2)

    doc = src / "mutating.txt"
    doc.write_text("initial", encoding="utf-8")

    original_copy = backup._copy_and_verify_to_temp
    call_count = 0

    def mutate_once(
        source_file: Path,
        temp_path: Path,
        temp_fd: int,
        pre_stat: os.stat_result,
    ) -> tuple[str, int]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Simulate another process modifying the source while copying.
            source_file.write_text("updated-during-copy", encoding="utf-8")
        return original_copy(source_file, temp_path, temp_fd, pre_stat)

    monkeypatch.setattr(backup, "_copy_and_verify_to_temp", mutate_once)

    sleep_calls: list[float] = []
    result = backup_file(
        src,
        doc,
        dst,
        cfg,
        now_fn=_fixed_clock,
        sleep_fn=sleep_calls.append,
    )

    assert result.outcome == "backed_up"
    assert result.attempts == 2
    assert len(sleep_calls) == 1
    assert result.backup_path is not None
    assert result.backup_path.read_text(encoding="utf-8") == "updated-during-copy"
    assert _leftover_temps(dst) == []


def test_persistent_mid_copy_mutation_fails_after_max_retries(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(base_config, execute=True, max_retries=2)

    doc = src / "always_busy.txt"
    doc.write_text("v0", encoding="utf-8")

    original_copy = backup._copy_and_verify_to_temp
    counter = 0

    def always_mutate(
        source_file: Path,
        temp_path: Path,
        temp_fd: int,
        pre_stat: os.stat_result,
    ) -> tuple[str, int]:
        nonlocal counter
        counter += 1
        source_file.write_text(f"mutated-{counter}", encoding="utf-8")
        return original_copy(source_file, temp_path, temp_fd, pre_stat)

    monkeypatch.setattr(backup, "_copy_and_verify_to_temp", always_mutate)

    result = backup_file(
        src,
        doc,
        dst,
        cfg,
        now_fn=_fixed_clock,
        sleep_fn=_no_sleep,
    )

    assert result.outcome == "failed"
    assert result.attempts == 3
    assert result.backup_path is None
    assert result.reason is not None and "changed" in result.reason
    assert list(dst.iterdir()) == []


def test_enospc_raises_destination_fatal_and_cleans_up_temp(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(base_config, execute=True)

    doc = src / "big.txt"
    doc.write_text("some data", encoding="utf-8")

    def fake_fsync(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", fake_fsync)

    with pytest.raises(DestinationFatalError, match="No space left on device"):
        backup_file(src, doc, dst, cfg, now_fn=_fixed_clock, sleep_fn=_no_sleep)

    assert _leftover_temps(dst) == []


def test_missing_destination_root_raises_destination_fatal(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    vanished_dest = workspace.root / "unmounted_drive"
    cfg = replace(base_config, destination=vanished_dest, execute=True)

    doc = src / "doc.txt"
    doc.write_text("hello", encoding="utf-8")

    with pytest.raises(DestinationFatalError, match="unavailable"):
        backup_file(src, doc, vanished_dest, cfg, now_fn=_fixed_clock)


def test_os_link_unsupported_raises_destination_fatal_and_cleans_temp(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(base_config, execute=True)

    doc = src / "fat32_test.txt"
    doc.write_text("hello", encoding="utf-8")

    def unsupported_link(_src: Any, _dst: Any) -> None:
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(os, "link", unsupported_link)

    with pytest.raises(DestinationFatalError, match="hard-link publishing"):
        backup_file(src, doc, dst, cfg, now_fn=_fixed_clock)

    assert _leftover_temps(dst) == []


def test_unreadable_source_retries_and_returns_failed_not_fatal(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("Root ignores chmod 0o000 read permissions.")

    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(base_config, execute=True, max_retries=1)

    locked = src / "locked.txt"
    locked.write_text("secret", encoding="utf-8")
    locked.chmod(0o000)

    try:
        result = backup_file(
            src,
            locked,
            dst,
            cfg,
            now_fn=_fixed_clock,
            sleep_fn=_no_sleep,
        )
        assert result.outcome == "failed"
        assert result.attempts == 2
        assert _leftover_temps(dst) == []
    finally:
        locked.chmod(0o600)


def test_ensure_destination_ready_creates_directory(
    workspace: WorkspaceDirs,
) -> None:
    new_dest = workspace.root / "fresh_dest"
    assert not new_dest.exists()
    ensure_destination_ready(new_dest)
    assert new_dest.is_dir()
    assert _leftover_temps(new_dest) == []
