"""Append-only JSONL audit trail and restart-safe deduplication index."""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .backup import (
    BackupOutcome,
    BackupResult,
    DestinationFatalError,
    backup_file,
)
from .config import SentinelConfig

AUDIT_DIR_NAME = ".file_sentinel"
AUDIT_FILE_NAME = "audit.jsonl"

_VALID_OUTCOMES: frozenset[str] = frozenset(
    {"backed_up", "dry_run", "skipped_unchanged", "failed"}
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """One append-only JSONL audit entry describing a backup decision."""

    timestamp_utc: str
    event_type: BackupOutcome
    relative_path: str
    backup_relative_path: str | None
    size_bytes: int | None
    sha256: str | None
    attempts: int
    reason: str | None = None

    def to_json_line(self) -> str:
        payload = {
            "attempts": self.attempts,
            "backup_relative_path": self.backup_relative_path,
            "event_type": self.event_type,
            "reason": self.reason,
            "relative_path": self.relative_path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "timestamp_utc": self.timestamp_utc,
        }
        return json.dumps(payload, sort_keys=True)

    @classmethod
    def from_json_line(cls, raw_line: str) -> AuditRecord:
        try:
            data = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Malformed JSON: {exc}") from exc

        if not isinstance(data, dict):
            raise ValueError("Audit entry must be a JSON object.")

        timestamp_utc = data.get("timestamp_utc")
        event_type = data.get("event_type")
        relative_path = data.get("relative_path")
        backup_relative_path = data.get("backup_relative_path")
        size_bytes = data.get("size_bytes")
        sha256 = data.get("sha256")
        attempts = data.get("attempts")
        reason = data.get("reason")

        if not isinstance(timestamp_utc, str) or not timestamp_utc:
            raise ValueError("Missing or invalid 'timestamp_utc'.")
        if not isinstance(event_type, str) or event_type not in _VALID_OUTCOMES:
            raise ValueError("Missing or invalid 'event_type'.")
        if not isinstance(relative_path, str) or not relative_path:
            raise ValueError("Missing or invalid 'relative_path'.")
        if backup_relative_path is not None and not isinstance(
            backup_relative_path, str
        ):
            raise ValueError("Invalid 'backup_relative_path'.")
        if size_bytes is not None and (
            isinstance(size_bytes, bool) or not isinstance(size_bytes, int)
        ):
            raise ValueError("Invalid 'size_bytes'.")
        if sha256 is not None and not isinstance(sha256, str):
            raise ValueError("Invalid 'sha256'.")
        if isinstance(attempts, bool) or not isinstance(attempts, int):
            raise ValueError("Missing or invalid 'attempts'.")
        if reason is not None and not isinstance(reason, str):
            raise ValueError("Invalid 'reason'.")

        outcome: BackupOutcome = event_type  # type: ignore[assignment]
        return cls(
            timestamp_utc=timestamp_utc,
            event_type=outcome,
            relative_path=relative_path,
            backup_relative_path=backup_relative_path,
            size_bytes=size_bytes,
            sha256=sha256,
            attempts=attempts,
            reason=reason,
        )


@dataclass(frozen=True, slots=True)
class _LatestBackupEntry:
    sha256: str
    backup_relative_path: str


class AuditStore:
    """Thread-safe JSONL audit log reader/writer and latest-hash index."""

    def __init__(self, resolved_destination: Path) -> None:
        self._destination = resolved_destination
        self._audit_dir = resolved_destination / AUDIT_DIR_NAME
        self._audit_path = self._audit_dir / AUDIT_FILE_NAME
        self._lock = threading.Lock()
        self._latest_index: dict[str, _LatestBackupEntry] = {}
        self._load_warnings: list[str] = []

    @property
    def audit_path(self) -> Path:
        return self._audit_path

    @property
    def load_warnings(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._load_warnings)

    def load(self) -> tuple[str, ...]:
        """Rebuild the latest-hash index from an existing audit.jsonl file.

        Never creates files or directories. Corrupted or truncated lines are
        recorded as warnings and skipped rather than crashing startup.
        """
        with self._lock:
            self._latest_index.clear()
            self._load_warnings.clear()

            if not self._audit_path.exists():
                return ()

            try:
                raw_text = self._audit_path.read_text(encoding="utf-8")
            except OSError as exc:
                raise DestinationFatalError(
                    f"Cannot read audit log '{self._audit_path}': {exc}"
                ) from exc

            for line_number, line in enumerate(raw_text.splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = AuditRecord.from_json_line(stripped)
                except ValueError as exc:
                    self._load_warnings.append(
                        f"Skipped corrupted audit line {line_number} in "
                        f"'{self._audit_path}': {exc}"
                    )
                    continue

                if (
                    record.event_type == "backed_up"
                    and record.sha256 is not None
                    and record.backup_relative_path is not None
                ):
                    self._latest_index[record.relative_path] = _LatestBackupEntry(
                        sha256=record.sha256,
                        backup_relative_path=record.backup_relative_path,
                    )

            return tuple(self._load_warnings)

    def get_valid_latest_sha256(self, relative_path: Path) -> str | None:
        """Return the latest backed-up SHA-256 if that backup still exists on disk.

        If a user manually deleted or moved the referenced backup file from the
        destination, the stale entry is evicted and None is returned so the
        source file will be backed up again.
        """
        rel_key = relative_path.as_posix()
        with self._lock:
            entry = self._latest_index.get(rel_key)
            if entry is None:
                return None

            backup_file_path = self._destination / entry.backup_relative_path
            try:
                st = os.lstat(backup_file_path)
                is_valid = stat.S_ISREG(st.st_mode)
            except OSError:
                is_valid = False

            if not is_valid:
                del self._latest_index[rel_key]
                return None

            return entry.sha256

    def record_result(
        self,
        result: BackupResult,
        *,
        execute: bool,
        now_fn: Callable[[], datetime] = _utc_now,
    ) -> AuditRecord:
        """Convert a BackupResult to an AuditRecord and persist if execute=True.

        In dry-run mode (execute=False), returns the record in memory without
        creating directories, appending to disk, or mutating the index.
        """
        backup_rel: str | None = None
        if result.backup_path is not None:
            try:
                backup_rel = result.backup_path.relative_to(
                    self._destination
                ).as_posix()
            except ValueError:
                backup_rel = result.backup_path.as_posix()

        record = AuditRecord(
            timestamp_utc=_format_iso_utc(now_fn()),
            event_type=result.outcome,
            relative_path=result.relative_path.as_posix(),
            backup_relative_path=backup_rel,
            size_bytes=result.size_bytes,
            sha256=result.sha256,
            attempts=result.attempts,
            reason=result.reason,
        )

        if not execute:
            return record

        with self._lock:
            if not self._destination.is_dir():
                raise DestinationFatalError(
                    f"Destination directory '{self._destination}' is unavailable."
                )

            try:
                self._audit_dir.mkdir(parents=True, exist_ok=True)
                with self._audit_path.open("a", encoding="utf-8") as handle:
                    handle.write(record.to_json_line() + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                raise DestinationFatalError(
                    f"Failed to append to audit log '{self._audit_path}': {exc}"
                ) from exc

            if (
                record.event_type == "backed_up"
                and record.sha256 is not None
                and record.backup_relative_path is not None
            ):
                self._latest_index[record.relative_path] = _LatestBackupEntry(
                    sha256=record.sha256,
                    backup_relative_path=record.backup_relative_path,
                )

        return record


def backup_with_audit(
    resolved_source_root: Path,
    source_file: Path,
    resolved_destination: Path,
    config: SentinelConfig,
    audit_store: AuditStore,
    *,
    now_fn: Callable[[], datetime] = _utc_now,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[BackupResult, AuditRecord]:
    """Run backup_file with audit-based deduplication and record the outcome."""
    known_sha256: str | None = None
    try:
        rel_path = source_file.relative_to(resolved_source_root)
    except ValueError:
        rel_path = None

    if rel_path is not None:
        known_sha256 = audit_store.get_valid_latest_sha256(rel_path)

    result = backup_file(
        resolved_source_root,
        source_file,
        resolved_destination,
        config,
        known_latest_sha256=known_sha256,
        now_fn=now_fn,
        sleep_fn=sleep_fn,
    )
    record = audit_store.record_result(
        result,
        execute=config.execute,
        now_fn=now_fn,
    )
    return (result, record)
