"""Shared pytest fixtures for file_sentinel tests."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from file_sentinel.config import SentinelConfig


@dataclass(frozen=True, slots=True)
class WorkspaceDirs:
    """Disposable source and destination directories for tests."""

    root: Path
    source: Path
    destination: Path


@pytest.fixture
def workspace(tmp_path: Path) -> WorkspaceDirs:
    """Create isolated source and destination directories under tmp_path."""
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    return WorkspaceDirs(root=tmp_path, source=source, destination=destination)


@pytest.fixture
def base_config(workspace: WorkspaceDirs) -> SentinelConfig:
    """Default dry-run SentinelConfig pointing at the disposable workspace."""
    return SentinelConfig(
        source=workspace.source,
        destination=workspace.destination,
    )
