"""Safe directory traversal for one-shot scans and startup reconciliation."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .config import SentinelConfig
from .filters import evaluate_candidate, should_descend_directory


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Deterministic inventory produced by scanning a source directory."""

    candidates: tuple[Path, ...]
    skipped: tuple[tuple[Path, str], ...]
    errors: tuple[tuple[Path, str], ...]


def scan_directory(
    resolved_source_root: Path,
    config: SentinelConfig,
) -> ScanResult:
    """Safely scan resolved_source_root without ever following symlinks.

    Directories are traversed in sorted order by entry name so scan output and
    tests are deterministic. Permission errors on subdirectories are collected
    in ScanResult.errors rather than aborting the entire walk.
    """
    candidates: list[Path] = []
    skipped: list[tuple[Path, str]] = []
    errors: list[tuple[Path, str]] = []

    def _walk(current_dir: Path) -> None:
        try:
            with os.scandir(current_dir) as it:
                entries = sorted(it, key=lambda entry: entry.name)
        except OSError as exc:
            errors.append((current_dir, str(exc)))
            return

        for entry in entries:
            entry_path = Path(entry.path)
            try:
                if entry.is_symlink():
                    skipped.append((entry_path, "symlink"))
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError as exc:
                errors.append((entry_path, str(exc)))
                continue

            if is_dir:
                if not config.recursive:
                    skipped.append((entry_path, "non_recursive_directory"))
                    continue
                rel_dir = entry_path.relative_to(resolved_source_root)
                dir_decision = should_descend_directory(
                    rel_dir,
                    include_hidden=config.include_hidden,
                )
                if not dir_decision.included:
                    skipped.append(
                        (entry_path, dir_decision.reason or "skipped_directory")
                    )
                    continue
                _walk(entry_path)
                continue

            decision = evaluate_candidate(resolved_source_root, entry_path, config)
            if decision.included:
                candidates.append(entry_path)
            else:
                skipped.append((entry_path, decision.reason or "filtered"))

    _walk(resolved_source_root)
    return ScanResult(
        candidates=tuple(candidates),
        skipped=tuple(skipped),
        errors=tuple(errors),
    )
