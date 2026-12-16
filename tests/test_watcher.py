"""Unit and integration tests for CoalescingPathQueue and WatchSession."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from file_sentinel.audit import AuditStore
from file_sentinel.backup import (
    TEMP_FILE_PREFIX,
    BackupResult,
    DestinationFatalError,
)
from file_sentinel.config import SentinelConfig
from file_sentinel.watcher import CoalescingPathQueue, WatchSession
from tests.conftest import WorkspaceDirs


def _wait_for(
    predicate: Callable[[], bool],
    *,
    timeout: float = 5.0,
    interval: float = 0.02,
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _fast_watch_config(
    workspace: WorkspaceDirs, *, execute: bool = True
) -> SentinelConfig:
    return SentinelConfig(
        source=workspace.source.resolve(),
        destination=workspace.destination.resolve(),
        execute=execute,
        poll_interval_seconds=0.05,
        stable_window_seconds=0.15,
        stability_timeout_seconds=3.0,
        max_retries=2,
        retry_backoff_seconds=0.05,
    )


def test_coalescing_queue_deduplicates_pending_and_requeues_dirty(
    tmp_path: Path,
) -> None:
    q = CoalescingPathQueue()
    p1 = tmp_path / "a.txt"
    p2 = tmp_path / "b.txt"

    assert q.submit(p1) is True
    assert q.submit(p1) is False  # Coalesced while pending.
    assert q.submit(p2) is True

    popped = q.pop(timeout=0.5)
    assert popped == p1

    # Submitting p1 while in-progress marks it dirty for re-queue on mark_done.
    assert q.submit(p1) is True
    q.mark_done(p1)

    assert q.pop(timeout=0.5) == p2
    q.mark_done(p2)

    assert q.pop(timeout=0.5) == p1
    q.mark_done(p1)

    assert q.is_idle() is True
    q.close()
    assert q.pop(timeout=0.1) is None


def test_watch_startup_reconciliation_and_restart_dedup(
    workspace: WorkspaceDirs,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = _fast_watch_config(workspace, execute=True)

    preexisting = src / "docs" / "existing.txt"
    preexisting.parent.mkdir()
    preexisting.write_text("already-here", encoding="utf-8")

    # Session 1 reconciles pre-existing file.
    store1 = AuditStore(dst)
    store1.load()
    session1 = WatchSession(src, dst, cfg, store1)
    session1.start()
    try:
        assert _wait_for(lambda: session1.stats().backed_up == 1)
        assert session1.wait_until_idle(timeout=3.0)
    finally:
        session1.stop()

    assert session1.stats().startup_candidates == 1
    backups = list((dst / "docs").glob("existing__*.txt"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "already-here"

    # Session 2 restarts with fresh AuditStore and skips unchanged file.
    store2 = AuditStore(dst)
    store2.load()
    session2 = WatchSession(src, dst, cfg, store2)
    session2.start()
    try:
        assert _wait_for(lambda: session2.stats().skipped_unchanged == 1)
        assert session2.wait_until_idle(timeout=3.0)
    finally:
        session2.stop()

    assert session2.stats().backed_up == 0
    assert len(list((dst / "docs").glob("existing__*.txt"))) == 1


def test_watch_chunked_write_temp_rename_and_inplace_edit(
    workspace: WorkspaceDirs,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = _fast_watch_config(workspace, execute=True)

    results: list[BackupResult] = []
    results_lock = threading.Lock()

    def on_result(res: BackupResult) -> None:
        with results_lock:
            results.append(res)

    store = AuditStore(dst)
    store.load()
    session = WatchSession(src, dst, cfg, store, on_result=on_result)
    session.start()
    try:
        # 1. Slow chunked write from a background thread.
        chunked = src / "export.csv"
        chunks = [f"row-{i}\n".encode() for i in range(5)]

        def slow_writer() -> None:
            with chunked.open("wb") as handle:
                for chunk in chunks:
                    handle.write(chunk)
                    handle.flush()
                    time.sleep(0.04)

        writer_thread = threading.Thread(target=slow_writer)
        writer_thread.start()
        writer_thread.join()

        assert _wait_for(
            lambda: len(list(dst.glob("export__*.csv"))) == 1,
            timeout=5.0,
        )
        export_backup = next(dst.glob("export__*.csv"))
        assert export_backup.read_bytes() == b"".join(chunks)

        # 2. Editor/browser temp-file-then-rename pattern (.part -> .pdf).
        temp_part = src / "invoice.pdf.part"
        final_pdf = src / "invoice.pdf"
        temp_part.write_bytes(b"%PDF-1.7-invoice")
        os.replace(temp_part, final_pdf)

        assert _wait_for(
            lambda: len(list(dst.glob("invoice__*.pdf"))) == 1,
            timeout=5.0,
        )
        assert list(dst.glob("*.part")) == []
        pdf_backup = next(dst.glob("invoice__*.pdf"))
        assert pdf_backup.read_bytes() == b"%PDF-1.7-invoice"

        # 3. In-place edit creates a second version without overwriting first.
        final_pdf.write_bytes(b"%PDF-1.7-invoice-revised")
        assert _wait_for(
            lambda: len(list(dst.glob("invoice__*.pdf"))) == 2,
            timeout=5.0,
        )
        pdf_contents = sorted(p.read_bytes() for p in dst.glob("invoice__*.pdf"))
        assert pdf_contents == [
            b"%PDF-1.7-invoice",
            b"%PDF-1.7-invoice-revised",
        ]
    finally:
        session.stop()

    leftover_temps = [p for p in dst.rglob("*") if p.name.startswith(TEMP_FILE_PREFIX)]
    assert leftover_temps == []


def test_watch_coalesces_rapid_burst_without_duplicate_identical_backups(
    workspace: WorkspaceDirs,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = _fast_watch_config(workspace, execute=True)

    store = AuditStore(dst)
    store.load()
    session = WatchSession(src, dst, cfg, store)
    session.start()
    try:
        burst_file = src / "burst.txt"
        for i in range(20):
            burst_file.write_text(f"payload-{i}", encoding="utf-8")

        assert _wait_for(
            lambda: any(
                p.read_text(encoding="utf-8") == "payload-19"
                for p in dst.glob("burst__*.txt")
            ),
            timeout=5.0,
        )
        assert session.wait_until_idle(timeout=3.0)

        # Wait briefly and verify no extra duplicate copies appear.
        time.sleep(0.25)
        backups = list(dst.glob("burst__*.txt"))
        hashes = [p.read_bytes() for p in backups]
        assert len(hashes) == len(set(hashes))
        assert b"payload-19" in hashes
    finally:
        session.stop()


def test_watch_propagates_destination_fatal_error(
    workspace: WorkspaceDirs,
) -> None:
    src = workspace.source.resolve()
    dst = workspace.destination.resolve()
    cfg = replace(_fast_watch_config(workspace, execute=True))

    store = AuditStore(dst)
    store.load()
    stop_event = threading.Event()
    session = WatchSession(src, dst, cfg, store, stop_event=stop_event)

    # Remove destination right after starting, then drop a file to trigger fatal error.
    def trigger_fatal() -> None:
        time.sleep(0.15)
        dst.rmdir()
        (src / "trigger.txt").write_text("boom", encoding="utf-8")

    trigger = threading.Thread(target=trigger_fatal, daemon=True)
    trigger.start()

    with pytest.raises(DestinationFatalError, match="unavailable"):
        session.run_until_stopped(poll_interval=0.05)

    trigger.join(timeout=2.0)
