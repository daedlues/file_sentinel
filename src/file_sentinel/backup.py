"""Verified, append-only, no-overwrite backup engine."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import stat
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from .config import SentinelConfig
from .safety import inspect_candidate_safety

CHUNK_SIZE = 64 * 1024
TEMP_FILE_PREFIX = ".file_sentinel_tmp_"
TEMP_FILE_SUFFIX = ".part"
MAX_COLLISION_INDEX = 999

BackupOutcome = Literal["backed_up", "dry_run", "skipped_unchanged", "failed"]

_DESTINATION_FATAL_ERRNOS: frozenset[int] = frozenset(
    {
        errno.ENOSPC,
        errno.EROFS,
        errno.EACCES,
        errno.EPERM,
        errno.ENOENT,
        errno.ENOTDIR,
        errno.EIO,
        errno.EDQUOT,
    }
)

_LINK_UNSUPPORTED_ERRNOS: frozenset[int] = frozenset(
    {
        errno.EOPNOTSUPP,
        errno.EXDEV,
        errno.EPERM,
        errno.EMLINK,
    }
)


class DestinationFatalError(RuntimeError):
    """Raised on destination-wide errors that should halt backups immediately."""


class _SourceChangedError(RuntimeError):
    """Internal retryable error raised when a source file mutates mid-copy."""


class _RetryableSourceError(RuntimeError):
    """Internal retryable error for transient source read failures."""


@dataclass(frozen=True, slots=True)
class BackupResult:
    """Outcome of attempting to back up a single candidate file."""

    outcome: BackupOutcome
    relative_path: Path
    backup_path: Path | None
    size_bytes: int | None
    sha256: str | None
    attempts: int
    reason: str | None = None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def format_versioned_name(
    filename: str,
    timestamp_utc: datetime,
    collision_index: int = 0,
) -> str:
    """Build a deterministic UTC-timestamped versioned filename.

    Examples:
        report.pdf -> report__20261216T154012Z.pdf
        report.pdf (collision 1) -> report__20261216T154012Z_01.pdf
        README -> README__20261216T154012Z
    """
    utc_dt = timestamp_utc.astimezone(UTC)
    stamp = utc_dt.strftime("%Y%m%dT%H%M%SZ")
    parsed = Path(filename)
    stem = parsed.stem
    suffix = parsed.suffix
    if collision_index <= 0:
        return f"{stem}__{stamp}{suffix}"
    return f"{stem}__{stamp}_{collision_index:02d}{suffix}"


def _open_readonly_nofollow(path: Path) -> int:
    """Open a file read-only while refusing to follow a final-component symlink."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    return os.open(path, flags)


def compute_sha256(path: Path) -> tuple[str, int]:
    """Stream a file in 64 KiB chunks and return (hex_sha256, byte_count)."""
    hasher = hashlib.sha256()
    total_bytes = 0
    fd = _open_readonly_nofollow(path)
    with os.fdopen(fd, "rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            hasher.update(chunk)
            total_bytes += len(chunk)
    return (hasher.hexdigest(), total_bytes)


def ensure_destination_ready(resolved_destination: Path) -> None:
    """Create destination root if missing and verify it is a writable directory."""
    try:
        resolved_destination.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DestinationFatalError(
            f"Cannot create destination directory '{resolved_destination}': {exc}"
        ) from exc

    if not resolved_destination.is_dir():
        raise DestinationFatalError(
            f"Destination path '{resolved_destination}' is not a directory."
        )

    probe_path, probe_fd = _open_unique_temp_file(resolved_destination)
    try:
        os.close(probe_fd)
    finally:
        _safe_unlink(probe_path)


def _safe_unlink(path: Path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _open_unique_temp_file(dest_dir: Path) -> tuple[Path, int]:
    """Create a unique sibling temp file in dest_dir with O_CREAT | O_EXCL."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    for _ in range(16):
        temp_name = f"{TEMP_FILE_PREFIX}{uuid.uuid4().hex}{TEMP_FILE_SUFFIX}"
        temp_path = dest_dir / temp_name
        try:
            fd = os.open(temp_path, flags, 0o600)
            return (temp_path, fd)
        except FileExistsError:
            continue
        except OSError as exc:
            raise DestinationFatalError(
                f"Cannot create temporary file in '{dest_dir}': {exc}"
            ) from exc
    raise DestinationFatalError(
        f"Failed to allocate a unique temporary file in '{dest_dir}'."
    )


def _fsync_directory_best_effort(directory: Path) -> None:
    """Best-effort fsync on a directory to harden newly linked filenames."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(directory, dir_flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _publish_no_overwrite(
    temp_path: Path,
    dest_dir: Path,
    filename: str,
    timestamp_utc: datetime,
    *,
    max_collisions: int = MAX_COLLISION_INDEX,
) -> Path:
    """Publish temp_path to a versioned filename via os.link + os.unlink.

    Unlike os.replace(), os.link() fails atomically with FileExistsError if the
    target already exists, guaranteeing existing backups are never overwritten.
    """
    for collision_index in range(max_collisions + 1):
        candidate_name = format_versioned_name(
            filename,
            timestamp_utc,
            collision_index=collision_index,
        )
        final_path = dest_dir / candidate_name
        try:
            os.link(temp_path, final_path)
        except FileExistsError:
            continue
        except OSError as exc:
            if exc.errno in _LINK_UNSUPPORTED_ERRNOS:
                raise DestinationFatalError(
                    f"Destination filesystem at '{dest_dir}' does not support "
                    f"no-overwrite hard-link publishing (os.link): {exc}"
                ) from exc
            raise DestinationFatalError(
                f"Failed to publish backup '{final_path}': {exc}"
            ) from exc

        try:
            os.unlink(temp_path)
        except OSError as exc:
            # Final backup is safely published; log/ignore cleanup failure if minor.
            if exc.errno in _DESTINATION_FATAL_ERRNOS:
                raise DestinationFatalError(
                    f"Published '{final_path}' but failed to remove temp file "
                    f"'{temp_path}': {exc}"
                ) from exc

        _fsync_directory_best_effort(dest_dir)
        return final_path

    raise DestinationFatalError(
        f"Exceeded {max_collisions} same-second version collisions for "
        f"'{filename}' in '{dest_dir}'."
    )


def _stat_unchanged(before: os.stat_result, after: os.stat_result) -> bool:
    return (
        stat.S_ISREG(after.st_mode)
        and before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_ino == after.st_ino
    )


def _copy_and_verify_to_temp(
    source_file: Path,
    temp_path: Path,
    temp_fd: int,
    pre_stat: os.stat_result,
) -> tuple[str, int]:
    """Stream source_file to temp_fd, fsync, verify SHA-256, and re-lstat source."""
    hasher = hashlib.sha256()
    bytes_copied = 0

    try:
        src_fd = _open_readonly_nofollow(source_file)
    except FileNotFoundError as exc:
        os.close(temp_fd)
        raise exc
    except OSError as exc:
        os.close(temp_fd)
        raise _RetryableSourceError(
            f"Could not open source file '{source_file}': {exc}"
        ) from exc

    with os.fdopen(src_fd, "rb") as src_handle, os.fdopen(temp_fd, "wb") as dst_handle:
        while True:
            try:
                chunk = src_handle.read(CHUNK_SIZE)
            except OSError as exc:
                raise _RetryableSourceError(
                    f"Error reading source file '{source_file}': {exc}"
                ) from exc
            if not chunk:
                break
            try:
                dst_handle.write(chunk)
            except OSError as exc:
                raise DestinationFatalError(
                    f"Error writing temporary backup '{temp_path}': {exc}"
                ) from exc
            hasher.update(chunk)
            bytes_copied += len(chunk)

        try:
            dst_handle.flush()
            os.fsync(dst_handle.fileno())
        except OSError as exc:
            raise DestinationFatalError(
                f"Error syncing temporary backup '{temp_path}': {exc}"
            ) from exc

    copy_digest = hasher.hexdigest()

    # Re-read the written temp file to verify stored bytes match what we streamed.
    try:
        written_digest, written_size = compute_sha256(temp_path)
    except OSError as exc:
        raise DestinationFatalError(
            f"Error verifying temporary backup '{temp_path}': {exc}"
        ) from exc

    if written_digest != copy_digest or written_size != bytes_copied:
        raise DestinationFatalError(
            f"Verification mismatch for temporary backup '{temp_path}' "
            f"(expected {copy_digest}/{bytes_copied}B, "
            f"got {written_digest}/{written_size}B)."
        )

    # TOCTOU defense: verify source did not change while we were reading it.
    try:
        post_stat = os.lstat(source_file)
    except FileNotFoundError as exc:
        raise exc
    except OSError as exc:
        raise _RetryableSourceError(
            f"Could not re-stat source file '{source_file}': {exc}"
        ) from exc

    if not _stat_unchanged(pre_stat, post_stat) or bytes_copied != pre_stat.st_size:
        raise _SourceChangedError(f"Source file '{source_file}' changed while copying.")

    return (copy_digest, bytes_copied)


def backup_file(
    resolved_source_root: Path,
    source_file: Path,
    resolved_destination: Path,
    config: SentinelConfig,
    *,
    known_latest_sha256: str | None = None,
    now_fn: Callable[[], datetime] = _utc_now,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> BackupResult:
    """Safely inspect, verify, and back up a single regular file.

    - In dry-run mode (config.execute is False), performs zero filesystem writes
      to the destination while still hashing and checking deduplication.
    - In execute mode, streams to a sibling temp file, verifies SHA-256 and
      source immutability, preserves mtime best-effort, and publishes via
      os.link + os.unlink without ever overwriting an existing backup.
    - Destination-wide failures raise DestinationFatalError immediately.
    - Transient source errors retry up to config.max_retries times.
    """
    try:
        rel_path = source_file.relative_to(resolved_source_root)
    except ValueError:
        return BackupResult(
            outcome="failed",
            relative_path=source_file,
            backup_path=None,
            size_bytes=None,
            sha256=None,
            attempts=1,
            reason="outside_source",
        )

    max_attempts = config.max_retries + 1
    last_error_reason = "unknown_error"

    for attempt in range(1, max_attempts + 1):
        is_safe, reject_reason, pre_stat = inspect_candidate_safety(
            resolved_source_root, source_file
        )
        if not is_safe or pre_stat is None:
            return BackupResult(
                outcome="failed",
                relative_path=rel_path,
                backup_path=None,
                size_bytes=None,
                sha256=None,
                attempts=attempt,
                reason=reject_reason or "unsafe_candidate",
            )

        dest_dir = resolved_destination / rel_path.parent

        if not config.execute:
            try:
                digest, bytes_read = compute_sha256(source_file)
                post_stat = os.lstat(source_file)
                if not _stat_unchanged(pre_stat, post_stat) or (
                    bytes_read != pre_stat.st_size
                ):
                    raise _SourceChangedError(
                        f"Source file '{source_file}' changed during dry-run hash."
                    )
            except FileNotFoundError:
                return BackupResult(
                    outcome="failed",
                    relative_path=rel_path,
                    backup_path=None,
                    size_bytes=None,
                    sha256=None,
                    attempts=attempt,
                    reason="missing",
                )
            except (_SourceChangedError, OSError) as exc:
                last_error_reason = str(exc)
                if attempt < max_attempts:
                    sleep_fn(config.retry_backoff_seconds * attempt)
                    continue
                return BackupResult(
                    outcome="failed",
                    relative_path=rel_path,
                    backup_path=None,
                    size_bytes=None,
                    sha256=None,
                    attempts=attempt,
                    reason=last_error_reason,
                )

            if known_latest_sha256 is not None and digest == known_latest_sha256:
                return BackupResult(
                    outcome="skipped_unchanged",
                    relative_path=rel_path,
                    backup_path=None,
                    size_bytes=bytes_read,
                    sha256=digest,
                    attempts=attempt,
                    reason="unchanged_sha256",
                )

            planned_name = format_versioned_name(rel_path.name, now_fn())
            return BackupResult(
                outcome="dry_run",
                relative_path=rel_path,
                backup_path=dest_dir / planned_name,
                size_bytes=bytes_read,
                sha256=digest,
                attempts=attempt,
            )

        # Execute mode: destination root must exist and remain a directory.
        if not resolved_destination.is_dir():
            raise DestinationFatalError(
                f"Destination directory '{resolved_destination}' is unavailable."
            )

        # Skip unchanged files before writing anything to destination.
        if known_latest_sha256 is not None:
            try:
                pre_digest, pre_bytes = compute_sha256(source_file)
                mid_stat = os.lstat(source_file)
                if not _stat_unchanged(pre_stat, mid_stat) or (
                    pre_bytes != pre_stat.st_size
                ):
                    raise _SourceChangedError(
                        f"Source file '{source_file}' changed during hash check."
                    )
            except FileNotFoundError:
                return BackupResult(
                    outcome="failed",
                    relative_path=rel_path,
                    backup_path=None,
                    size_bytes=None,
                    sha256=None,
                    attempts=attempt,
                    reason="missing",
                )
            except (_SourceChangedError, OSError) as exc:
                last_error_reason = str(exc)
                if attempt < max_attempts:
                    sleep_fn(config.retry_backoff_seconds * attempt)
                    continue
                return BackupResult(
                    outcome="failed",
                    relative_path=rel_path,
                    backup_path=None,
                    size_bytes=None,
                    sha256=None,
                    attempts=attempt,
                    reason=last_error_reason,
                )

            if pre_digest == known_latest_sha256:
                return BackupResult(
                    outcome="skipped_unchanged",
                    relative_path=rel_path,
                    backup_path=None,
                    size_bytes=pre_bytes,
                    sha256=pre_digest,
                    attempts=attempt,
                    reason="unchanged_sha256",
                )

        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DestinationFatalError(
                f"Cannot create destination subdirectory '{dest_dir}': {exc}"
            ) from exc

        temp_path, temp_fd = _open_unique_temp_file(dest_dir)
        published = False
        try:
            digest, bytes_copied = _copy_and_verify_to_temp(
                source_file, temp_path, temp_fd, pre_stat
            )

            # Best-effort mtime preservation before publication.
            with contextlib.suppress(OSError):
                os.utime(
                    temp_path,
                    ns=(pre_stat.st_atime_ns, pre_stat.st_mtime_ns),
                )

            final_path = _publish_no_overwrite(
                temp_path,
                dest_dir,
                rel_path.name,
                now_fn(),
            )
            published = True
            return BackupResult(
                outcome="backed_up",
                relative_path=rel_path,
                backup_path=final_path,
                size_bytes=bytes_copied,
                sha256=digest,
                attempts=attempt,
            )
        except FileNotFoundError:
            return BackupResult(
                outcome="failed",
                relative_path=rel_path,
                backup_path=None,
                size_bytes=None,
                sha256=None,
                attempts=attempt,
                reason="missing",
            )
        except (_SourceChangedError, _RetryableSourceError) as exc:
            last_error_reason = str(exc)
            if attempt < max_attempts:
                sleep_fn(config.retry_backoff_seconds * attempt)
                continue
            return BackupResult(
                outcome="failed",
                relative_path=rel_path,
                backup_path=None,
                size_bytes=None,
                sha256=None,
                attempts=attempt,
                reason=last_error_reason,
            )
        finally:
            if not published:
                _safe_unlink(temp_path)

    return BackupResult(
        outcome="failed",
        relative_path=rel_path,
        backup_path=None,
        size_bytes=None,
        sha256=None,
        attempts=max_attempts,
        reason=last_error_reason,
    )
