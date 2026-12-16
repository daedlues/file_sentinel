"""Candidate eligibility filtering (symlinks, hidden entries, temp files, globs)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from .config import DEFAULT_IGNORE_PATTERNS, SentinelConfig
from .safety import inspect_candidate_safety


@dataclass(frozen=True, slots=True)
class FilterDecision:
    """Result of evaluating whether a directory or file should be included."""

    included: bool
    reason: str | None = None


def is_hidden_relative_path(rel_path: Path) -> bool:
    """Return True if any segment of a relative path starts with a dot."""
    return any(part.startswith(".") for part in rel_path.parts)


def matches_any_glob(rel_path: Path, patterns: Iterable[str]) -> bool:
    """Match glob patterns against both the filename and relative POSIX path."""
    name = rel_path.name
    posix_path = rel_path.as_posix()
    return any(
        fnmatchcase(name, pattern) or fnmatchcase(posix_path, pattern)
        for pattern in patterns
    )


def should_descend_directory(
    rel_dir: Path,
    *,
    include_hidden: bool,
) -> FilterDecision:
    """Decide whether a scanner should descend into a subdirectory."""
    if not include_hidden and is_hidden_relative_path(rel_dir):
        return FilterDecision(included=False, reason="hidden_directory")
    return FilterDecision(included=True)


def evaluate_candidate(
    resolved_source_root: Path,
    candidate: Path,
    config: SentinelConfig,
) -> FilterDecision:
    """Evaluate safety and filtering rules for a candidate file path.

    Rule order:
    1. Containment, no-symlink path check, and regular-file check (via lstat).
    2. Hidden file/directory check (unless include_hidden is True).
    3. Built-in temporary/partial file patterns (unless ignore_temp_files is False).
    4. User exclude_patterns (takes precedence over include_patterns).
    5. User include_patterns (when non-empty, candidate must match at least one).
    """
    is_safe, reject_reason, _ = inspect_candidate_safety(
        resolved_source_root, candidate
    )
    if not is_safe:
        return FilterDecision(included=False, reason=reject_reason)

    rel_path = candidate.relative_to(resolved_source_root)

    if not config.include_hidden and is_hidden_relative_path(rel_path):
        return FilterDecision(included=False, reason="hidden")

    if config.ignore_temp_files and matches_any_glob(rel_path, DEFAULT_IGNORE_PATTERNS):
        return FilterDecision(included=False, reason="temp_file")

    if config.exclude_patterns and matches_any_glob(rel_path, config.exclude_patterns):
        return FilterDecision(included=False, reason="excluded")

    if config.include_patterns and not matches_any_glob(
        rel_path, config.include_patterns
    ):
        return FilterDecision(included=False, reason="not_included")

    return FilterDecision(included=True)
