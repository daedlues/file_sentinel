"""Continuous filesystem watcher with watchdog, coalescing queue, and worker thread."""

from __future__ import annotations

import logging
import os
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from .audit import AuditStore, backup_with_audit
from .backup import BackupResult, DestinationFatalError
from .config import SentinelConfig
from .filters import evaluate_candidate
from .scanner import scan_directory
from .stability import wait_until_stable

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WatchStats:
    """Snapshot of counts processed during a watch session."""

    startup_candidates: int = 0
    backed_up: int = 0
    dry_run: int = 0
    skipped_unchanged: int = 0
    skipped_filtered: int = 0
    failed: int = 0


class CoalescingPathQueue:
    """Thread-safe FIFO queue that collapses duplicate burst events per path.

    If a path is submitted while already queued, the duplicate is dropped.
    If a path is submitted while currently being processed by the worker, it is
    flagged as dirty and automatically re-queued once the current attempt ends.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._deque: deque[Path] = deque()
        self._queued: set[Path] = set()
        self._in_progress: set[Path] = set()
        self._dirty_while_active: set[Path] = set()
        self._closed = False

    def submit(self, path: Path) -> bool:
        """Enqueue path (or mark dirty if active). Returns True if newly scheduled."""
        with self._cond:
            if self._closed:
                return False
            if path in self._in_progress:
                self._dirty_while_active.add(path)
                return True
            if path in self._queued:
                return False
            self._deque.append(path)
            self._queued.add(path)
            self._cond.notify()
            return True

    def pop(self, timeout: float | None = None) -> Path | None:
        """Pop the next pending path, or return None on timeout or close."""
        with self._cond:
            if not self._deque and not self._closed:
                self._cond.wait(timeout=timeout)
            if self._closed or not self._deque:
                return None
            path = self._deque.popleft()
            self._queued.remove(path)
            self._in_progress.add(path)
            return path

    def mark_done(self, path: Path) -> None:
        """Mark a popped path complete and re-queue it if new events arrived."""
        with self._cond:
            self._in_progress.discard(path)
            if path in self._dirty_while_active:
                self._dirty_while_active.remove(path)
                if not self._closed and path not in self._queued:
                    self._deque.append(path)
                    self._queued.add(path)
            self._cond.notify_all()

    def close(self) -> None:
        """Close the queue and wake all waiting threads immediately."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def is_idle(self) -> bool:
        """Return True when no items are pending, active, or awaiting re-queue."""
        with self._cond:
            return (
                not self._deque
                and not self._in_progress
                and not self._dirty_while_active
            )

    def wait_until_idle(self, timeout: float = 5.0) -> bool:
        """Block until the queue becomes idle or timeout expires."""
        with self._cond:
            return self._cond.wait_for(
                lambda: (
                    (
                        not self._deque
                        and not self._in_progress
                        and not self._dirty_while_active
                    )
                    or self._closed
                ),
                timeout=timeout,
            )


class _SentinelEventHandler(FileSystemEventHandler):
    """Lightweight watchdog handler that only normalizes and enqueues paths."""

    def __init__(
        self,
        resolved_source: Path,
        queue: CoalescingPathQueue,
        *,
        recursive: bool,
    ) -> None:
        super().__init__()
        self._source = resolved_source
        self._queue = queue
        self._recursive = recursive

    def _enqueue_raw_path(self, raw_path: bytes | str) -> None:
        candidate = Path(os.fsdecode(raw_path))
        try:
            rel = candidate.relative_to(self._source)
        except ValueError:
            return
        if not rel.parts:
            return
        if not self._recursive and len(rel.parts) > 1:
            return
        self._queue.submit(candidate)

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue_raw_path(event.src_path)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue_raw_path(event.src_path)

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue_raw_path(event.dest_path)


class WatchSession:
    """Manages startup reconciliation, watchdog observer, and worker thread."""

    def __init__(
        self,
        resolved_source: Path,
        resolved_destination: Path,
        config: SentinelConfig,
        audit_store: AuditStore,
        *,
        on_result: Callable[[BackupResult], None] | None = None,
        on_scan_error: Callable[[Path, str], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self._source = resolved_source
        self._destination = resolved_destination
        self._config = config
        self._audit_store = audit_store
        self._on_result = on_result
        self._on_scan_error = on_scan_error
        self._stop_event = stop_event if stop_event is not None else threading.Event()
        self._queue = CoalescingPathQueue()
        self._observer = Observer()
        self._worker: threading.Thread | None = None
        self._stats_lock = threading.Lock()
        self._startup_candidates = 0
        self._backed_up = 0
        self._dry_run = 0
        self._skipped_unchanged = 0
        self._skipped_filtered = 0
        self._failed = 0
        self._fatal_error: BaseException | None = None
        self._started = False
        self._stopped = False

    @property
    def fatal_error(self) -> BaseException | None:
        with self._stats_lock:
            return self._fatal_error

    def stats(self) -> WatchStats:
        with self._stats_lock:
            return WatchStats(
                startup_candidates=self._startup_candidates,
                backed_up=self._backed_up,
                dry_run=self._dry_run,
                skipped_unchanged=self._skipped_unchanged,
                skipped_filtered=self._skipped_filtered,
                failed=self._failed,
            )

    def start(self) -> None:
        """Start watchdog first, enqueue startup scan, then start worker thread."""
        if self._started:
            return
        self._started = True

        handler = _SentinelEventHandler(
            self._source,
            self._queue,
            recursive=self._config.recursive,
        )
        # Start observer BEFORE startup scan so files arriving during the scan
        # are captured rather than missed in a gap between scan and watch.
        self._observer.schedule(
            handler,
            str(self._source),
            recursive=self._config.recursive,
        )
        self._observer.start()

        scan_result = scan_directory(self._source, self._config)
        with self._stats_lock:
            self._startup_candidates = len(scan_result.candidates)
            self._skipped_filtered += len(scan_result.skipped)

        for err_path, err_msg in scan_result.errors:
            logger.warning("Scan error at '%s': %s", err_path, err_msg)
            if self._on_scan_error is not None:
                self._on_scan_error(err_path, err_msg)

        for candidate in scan_result.candidates:
            self._queue.submit(candidate)

        self._worker = threading.Thread(
            target=self._worker_loop,
            name="file-sentinel-worker",
            daemon=True,
        )
        self._worker.start()

    def wait_until_idle(self, timeout: float = 5.0) -> bool:
        """Wait until all queued and active candidates finish processing."""
        return self._queue.wait_until_idle(timeout=timeout)

    def stop(self, *, join_timeout: float = 5.0) -> None:
        """Request shutdown and cleanly stop observer and worker thread."""
        if self._stopped:
            return
        self._stopped = True
        self._stop_event.set()
        self._queue.close()

        if self._observer.is_alive():
            self._observer.stop()
            self._observer.join(timeout=join_timeout)

        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=join_timeout)

    def run_until_stopped(self, *, poll_interval: float = 0.2) -> WatchStats:
        """Run the watch session until stop_event is set or a fatal error occurs."""
        self.start()
        try:
            while not self._stop_event.is_set():
                self._stop_event.wait(timeout=poll_interval)
        finally:
            self.stop()

        err = self.fatal_error
        if err is not None:
            raise err
        return self.stats()

    def _record_outcome(self, result: BackupResult) -> None:
        with self._stats_lock:
            if result.outcome == "backed_up":
                self._backed_up += 1
            elif result.outcome == "dry_run":
                self._dry_run += 1
            elif result.outcome == "skipped_unchanged":
                self._skipped_unchanged += 1
            elif result.outcome == "failed":
                self._failed += 1
        if self._on_result is not None:
            self._on_result(result)

    def _process_candidate(self, candidate: Path) -> None:
        decision = evaluate_candidate(self._source, candidate, self._config)
        if not decision.included:
            with self._stats_lock:
                self._skipped_filtered += 1
            return

        stability = wait_until_stable(
            candidate,
            poll_interval_seconds=self._config.poll_interval_seconds,
            stable_window_seconds=self._config.stable_window_seconds,
            timeout_seconds=self._config.stability_timeout_seconds,
            stop_event=self._stop_event,
        )

        if stability.status == "stopped":
            return
        if stability.status in ("missing", "not_regular_file"):
            with self._stats_lock:
                self._skipped_filtered += 1
            return
        if stability.status in ("timed_out", "unreadable"):
            try:
                rel_path = candidate.relative_to(self._source)
            except ValueError:
                rel_path = candidate
            failed_result = BackupResult(
                outcome="failed",
                relative_path=rel_path,
                backup_path=None,
                size_bytes=None,
                sha256=None,
                attempts=1,
                reason=stability.reason or stability.status,
            )
            self._audit_store.record_result(
                failed_result,
                execute=self._config.execute,
            )
            self._record_outcome(failed_result)
            return

        result, _ = backup_with_audit(
            self._source,
            candidate,
            self._destination,
            self._config,
            self._audit_store,
        )
        self._record_outcome(result)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            candidate = self._queue.pop(timeout=0.2)
            if candidate is None:
                continue
            try:
                self._process_candidate(candidate)
            except DestinationFatalError as exc:
                logger.error("Fatal destination error: %s", exc)
                with self._stats_lock:
                    self._fatal_error = exc
                self._stop_event.set()
                self._queue.close()
                return
            except Exception as exc:  # pragma: no cover - defensive fallback
                logger.exception("Unexpected worker error for '%s': %s", candidate, exc)
                with self._stats_lock:
                    self._fatal_error = exc
                self._stop_event.set()
                self._queue.close()
                return
            finally:
                self._queue.mark_done(candidate)
