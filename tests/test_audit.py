"""Tests for append-only JSONL audit logging and idempotent deduplication."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from file_sentinel.audit import (
    AUDIT_DIR_NAME,
    AuditRecord,
    AuditStore,
    backup_with_audit,
)
from file_sentinel.backup import DestinationFatalError
from file_sentinel.config import SentinelConfig
from tests.conftest import WorkspaceDirs

BASE_TIME = datetime(2026, 12, 16, 16, 0, 0, tzinfo=UTC)


class _StepClock:
    def __init__(self, start: datetime = BASE_TIME) -> None:
        self._current = start

    def __call__(self) -> datetime:
        value = self._current
        self._current = self._current + timedelta(seconds=1)
        return value


def test_audit_record_round_trip_and_validation() -> None:
    rec = AuditRecord(
        timestamp_utc="2026-12-16T16:00:00Z",
        event_type="backed_up",
        relative_path="invoices/inv.pdf",
        backup_relative_path="invoices/inv__20261216T160000Z.pdf",
        size_bytes=42,
        sha256="abc123",
        attempts=1,
        reason=None,
    )
    parsed = AuditRecord.from_json_line(rec.to_json_line())
    assert parsed == rec

    with pytest.raises(ValueError, match="Malformed JSON"):
        AuditRecord.from_json_line('{"truncated": ')

    with pytest.raises(ValueError, match="event_type"):
        AuditRecord.from_json_line(
            json.dumps(
                {
                    "timestamp_utc": "2026-12-16T16:00:00Z",
                    "event_type": "unknown",
                    "relative_path": "a.txt",
                    "attempts": 1,
                }
            )
        )


def test_dry_run_never_creates_audit_dir_or_writes(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    uncreated_dest = workspace.root / "dry_dest"
    cfg = replace(base_config, destination=uncreated_dest, execute=False)

    doc = src / "report.txt"
    doc.write_text("hello", encoding="utf-8")

    store = AuditStore(uncreated_dest)
    assert store.load() == ()

    result, record = backup_with_audit(
        src,
        doc,
        uncreated_dest,
        cfg,
        store,
        now_fn=_StepClock(),
    )
    assert result.outcome == "dry_run"
    assert record.event_type == "dry_run"
    assert not uncreated_dest.exists()
    assert not (uncreated_dest / AUDIT_DIR_NAME).exists()


def test_idempotent_dedup_across_restart_and_new_version_on_edit(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    exec_cfg = replace(base_config, execute=True)
    dry_cfg = replace(base_config, execute=False)
    clock = _StepClock()

    doc = src / "sub" / "ledger.csv"
    doc.parent.mkdir()
    doc.write_text("row1\n", encoding="utf-8")

    # Run 1: initial backup
    store1 = AuditStore(dst)
    assert store1.load() == ()
    r1, _ = backup_with_audit(src, doc, dst, exec_cfg, store1, now_fn=clock)
    assert r1.outcome == "backed_up"
    assert r1.backup_path is not None
    assert store1.audit_path.is_file()

    # Run 2 (simulated restart with fresh AuditStore): unchanged -> skipped!
    store2 = AuditStore(dst)
    assert store2.load() == ()
    r2_dry, _ = backup_with_audit(src, doc, dst, dry_cfg, store2, now_fn=clock)
    assert r2_dry.outcome == "skipped_unchanged"

    r2_exec, _ = backup_with_audit(src, doc, dst, exec_cfg, store2, now_fn=clock)
    assert r2_exec.outcome == "skipped_unchanged"

    # Edit source -> creates a second versioned backup without overwriting first.
    doc.write_text("row1\nrow2\n", encoding="utf-8")
    r3, _ = backup_with_audit(src, doc, dst, exec_cfg, store2, now_fn=clock)
    assert r3.outcome == "backed_up"
    assert r3.backup_path is not None
    assert r3.backup_path != r1.backup_path
    assert r1.backup_path.read_text(encoding="utf-8") == "row1\n"
    assert r3.backup_path.read_text(encoding="utf-8") == "row1\nrow2\n"

    # Audit log has 3 persisted records (r1, r2_exec, r3); r2_dry was NOT written.
    lines = store2.audit_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    events = [AuditRecord.from_json_line(line).event_type for line in lines]
    assert events == ["backed_up", "skipped_unchanged", "backed_up"]


def test_deleted_backup_file_triggers_rebackup_instead_of_stale_skip(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(base_config, execute=True)
    clock = _StepClock()

    doc = src / "important.txt"
    doc.write_text("keep me safe", encoding="utf-8")

    store = AuditStore(dst)
    r1, _ = backup_with_audit(src, doc, dst, cfg, store, now_fn=clock)
    assert r1.outcome == "backed_up"
    assert r1.backup_path is not None

    # Simulate someone accidentally deleting the backup file in destination.
    r1.backup_path.unlink()

    restarted_store = AuditStore(dst)
    restarted_store.load()
    r2, _ = backup_with_audit(src, doc, dst, cfg, restarted_store, now_fn=clock)
    assert r2.outcome == "backed_up"
    assert r2.backup_path is not None
    assert r2.backup_path.read_text(encoding="utf-8") == "keep me safe"


def test_corrupted_trailing_jsonl_line_warns_and_preserves_valid_entries(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(base_config, execute=True)
    clock = _StepClock()

    doc = src / "note.txt"
    doc.write_text("valid content", encoding="utf-8")

    store = AuditStore(dst)
    r1, _ = backup_with_audit(src, doc, dst, cfg, store, now_fn=clock)
    assert r1.outcome == "backed_up"

    # Append a simulated power-loss truncated JSON line.
    with store.audit_path.open("a", encoding="utf-8") as handle:
        handle.write('{"event_type": "backed_up", "relative_path": "half\n')

    recovered = AuditStore(dst)
    warnings = recovered.load()
    assert len(warnings) == 1
    assert "corrupted audit line 2" in warnings[0]
    assert recovered.get_valid_latest_sha256(Path("note.txt")) == r1.sha256


def test_record_result_raises_fatal_if_destination_vanished(
    workspace: WorkspaceDirs,
    base_config: SentinelConfig,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(base_config, execute=True)

    doc = src / "a.txt"
    doc.write_text("a", encoding="utf-8")

    store = AuditStore(dst)
    r1, _ = backup_with_audit(src, doc, dst, cfg, store, now_fn=_StepClock())
    assert r1.outcome == "backed_up"

    # Remove destination completely.
    for child in sorted(dst.rglob("*"), reverse=True):
        if child.is_file():
            child.unlink()
        elif child.is_dir():
            child.rmdir()
    dst.rmdir()

    with pytest.raises(DestinationFatalError, match="unavailable"):
        store.record_result(r1, execute=True)
