"""Filesystem path validation and symlink/containment safety guards."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path


class PathSafetyError(ValueError):
    """Raised when source/destination paths violate safety invariants."""


@dataclass(frozen=True, slots=True)
class SafetyValidationResult:
    """Validated canonical source/destination paths and any non-fatal warnings."""

    source: Path
    destination: Path
    warnings: tuple[str, ...] = ()


def _nearest_existing_ancestor(path: Path) -> Path | None:
    """Return path itself if it exists, otherwise the closest existing parent."""
    current = path
    while True:
        if current.exists():
            return current
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _check_destination_entry(destination: Path) -> None:
    """Ensure destination is not an existing non-directory or broken symlink."""
    try:
        dest_lstat = os.lstat(destination)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PathSafetyError(
            f"Cannot inspect destination path '{destination}': {exc}"
        ) from exc

    if stat.S_ISLNK(dest_lstat.st_mode):
        try:
            dest_stat = os.stat(destination)
        except OSError as exc:
            raise PathSafetyError(
                f"Destination symlink '{destination}' is broken or unreadable: {exc}"
            ) from exc
        if not stat.S_ISDIR(dest_stat.st_mode):
            raise PathSafetyError(
                f"Destination '{destination}' points to a non-directory."
            )
    elif not stat.S_ISDIR(dest_lstat.st_mode):
        raise PathSafetyError(
            f"Destination '{destination}' already exists and is not a directory."
        )


def validate_paths(source: Path, destination: Path) -> SafetyValidationResult:
    """Validate source and destination directories before scanning or watching.

    Hard-blocks:
    - Non-existent or non-directory source.
    - Existing non-directory or broken-symlink destination.
    - Overlapping paths (identical, destination inside source, or source inside
      destination), checked after resolving symlinks to prevent backup loops.

    Warns (does not block):
    - Source and destination residing on the same physical filesystem (st_dev).
    """
    expanded_source = source.expanduser()
    expanded_dest = destination.expanduser()

    try:
        resolved_source = expanded_source.resolve(strict=True)
    except OSError as exc:
        raise PathSafetyError(
            f"Source directory '{expanded_source}' does not exist or is "
            f"unreadable: {exc}"
        ) from exc

    if not resolved_source.is_dir():
        raise PathSafetyError(f"Source path '{resolved_source}' is not a directory.")

    _check_destination_entry(expanded_dest)

    try:
        resolved_dest = expanded_dest.resolve(strict=False)
    except OSError as exc:
        raise PathSafetyError(
            f"Could not resolve destination path '{expanded_dest}': {exc}"
        ) from exc

    if resolved_dest == resolved_source:
        raise PathSafetyError(
            "Destination directory cannot be the same as the source directory."
        )
    if resolved_dest.is_relative_to(resolved_source):
        raise PathSafetyError(
            "Destination directory cannot be inside the watched source directory "
            "(this would cause an infinite backup loop)."
        )
    if resolved_source.is_relative_to(resolved_dest):
        raise PathSafetyError(
            "Source directory cannot be inside the destination directory."
        )

    warnings: list[str] = []
    dest_ancestor = _nearest_existing_ancestor(resolved_dest)
    if dest_ancestor is not None:
        try:
            src_dev = os.stat(resolved_source).st_dev
            dest_dev = os.stat(dest_ancestor).st_dev
            if src_dev == dest_dev:
                warnings.append(
                    "Source and destination are on the same filesystem/device. "
                    "Backups will protect against accidental edits or deletions, "
                    "not drive failure."
                )
        except OSError:
            pass

    return SafetyValidationResult(
        source=resolved_source,
        destination=resolved_dest,
        warnings=tuple(warnings),
    )


def inspect_candidate_safety(
    resolved_source_root: Path,
    candidate: Path,
) -> tuple[bool, str | None, os.stat_result | None]:
    """Verify a candidate is a regular file safely contained inside source_root.

    Checks every intermediate path segment from resolved_source_root to candidate
    with os.lstat() so symlinks anywhere along the path can never escape the
    watched tree or trigger symlink loops.

    Returns:
        (is_safe, reject_reason, lstat_result)
    """
    try:
        rel_path = candidate.relative_to(resolved_source_root)
    except ValueError:
        return (False, "outside_source", None)

    if not rel_path.parts:
        return (False, "not_regular_file", None)

    current = resolved_source_root
    last_stat: os.stat_result | None = None
    for index, part in enumerate(rel_path.parts):
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return (False, "missing", None)
        except OSError:
            return (False, "unreadable", None)

        if stat.S_ISLNK(st.st_mode):
            return (False, "symlink", None)

        is_final = index == len(rel_path.parts) - 1
        if not is_final and not stat.S_ISDIR(st.st_mode):
            return (False, "not_directory_component", None)
        last_stat = st

    if last_stat is None or not stat.S_ISREG(last_stat.st_mode):
        return (False, "not_regular_file", None)

    return (True, None, last_stat)
