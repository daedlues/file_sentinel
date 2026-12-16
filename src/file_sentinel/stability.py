"""Interruptible file stability heuristic using (size, mtime_ns, ino) polling."""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

StabilityStatus = Literal[
    "stable",
    "timed_out",
    "missing",
    "unreadable",
    "not_regular_file",
    "stopped",
]

_FLOAT_EPSILON = 1e-9


@dataclass(frozen=True, slots=True)
class FileFingerprint:
    """Observable file metadata sampled during stability checks."""

    size: int
    mtime_ns: int
    ino: int


@dataclass(frozen=True, slots=True)
class StabilityResult:
    """Outcome of waiting for a file to stop changing."""

    status: StabilityStatus
    checks: int
    elapsed_seconds: float
    fingerprint: FileFingerprint | None = None
    reason: str | None = None


def wait_until_stable(
    path: Path,
    *,
    poll_interval_seconds: float = 0.5,
    stable_window_seconds: float = 1.5,
    timeout_seconds: float = 30.0,
    stop_event: threading.Event | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    wait_fn: Callable[[float], bool] | None = None,
) -> StabilityResult:
    """Poll os.lstat(path) until (size, mtime_ns, ino) holds steady or times out.

    Note:
        File metadata stability is a practical heuristic, not a guarantee that
        another process has closed the file. Always pair it with pre/post copy
        stat checks (see backup.py).

    Args:
        path: Candidate file path to monitor (symlinks are never followed).
        poll_interval_seconds: Delay between consecutive lstat samples.
        stable_window_seconds: Continuous unchanged duration required.
        timeout_seconds: Maximum total time to wait before returning timed_out.
        stop_event: Optional shutdown signal that interrupts waiting promptly.
        monotonic_fn: Injectable monotonic clock for deterministic tests.
        wait_fn: Optional injectable sleep returning True if interrupted.
    """
    if poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be > 0.")
    if stable_window_seconds < 0:
        raise ValueError("stable_window_seconds must be >= 0.")
    if timeout_seconds < stable_window_seconds:
        raise ValueError("timeout_seconds must be >= stable_window_seconds.")

    def _default_wait(seconds: float) -> bool:
        if stop_event is not None:
            return stop_event.wait(seconds)
        time.sleep(seconds)
        return False

    do_wait = wait_fn if wait_fn is not None else _default_wait

    start_time = monotonic_fn()
    checks = 0
    last_fp: FileFingerprint | None = None
    stable_since: float | None = None

    while True:
        if stop_event is not None and stop_event.is_set():
            return StabilityResult(
                status="stopped",
                checks=checks,
                elapsed_seconds=max(0.0, monotonic_fn() - start_time),
                fingerprint=last_fp,
                reason="shutdown_requested",
            )

        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return StabilityResult(
                status="missing",
                checks=checks,
                elapsed_seconds=max(0.0, monotonic_fn() - start_time),
                fingerprint=last_fp,
                reason="file_missing",
            )
        except OSError as exc:
            return StabilityResult(
                status="unreadable",
                checks=checks,
                elapsed_seconds=max(0.0, monotonic_fn() - start_time),
                fingerprint=last_fp,
                reason=str(exc),
            )

        if not stat.S_ISREG(st.st_mode):
            return StabilityResult(
                status="not_regular_file",
                checks=checks,
                elapsed_seconds=max(0.0, monotonic_fn() - start_time),
                fingerprint=last_fp,
                reason="not_regular_file",
            )

        checks += 1
        now = monotonic_fn()
        elapsed = max(0.0, now - start_time)
        current_fp = FileFingerprint(
            size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            ino=st.st_ino,
        )

        if stable_window_seconds == 0:
            return StabilityResult(
                status="stable",
                checks=checks,
                elapsed_seconds=elapsed,
                fingerprint=current_fp,
            )

        if current_fp == last_fp:
            if (
                stable_since is not None
                and (now - stable_since) + _FLOAT_EPSILON >= stable_window_seconds
            ):
                return StabilityResult(
                    status="stable",
                    checks=checks,
                    elapsed_seconds=elapsed,
                    fingerprint=current_fp,
                )
        else:
            last_fp = current_fp
            stable_since = now

        if elapsed + _FLOAT_EPSILON >= timeout_seconds:
            return StabilityResult(
                status="timed_out",
                checks=checks,
                elapsed_seconds=elapsed,
                fingerprint=current_fp,
                reason=f"File did not stabilize within {timeout_seconds:.2f}s.",
            )

        remaining = max(0.0, timeout_seconds - elapsed)
        sleep_for = min(poll_interval_seconds, remaining)
        if do_wait(sleep_for):
            return StabilityResult(
                status="stopped",
                checks=checks,
                elapsed_seconds=max(0.0, monotonic_fn() - start_time),
                fingerprint=current_fp,
                reason="shutdown_requested",
            )
