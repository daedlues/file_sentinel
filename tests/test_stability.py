"""Tests for the interruptible file stability heuristic."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from file_sentinel.stability import wait_until_stable


class _FakeClock:
    """Deterministic monotonic clock + wait simulator for fast unit tests."""

    def __init__(self, on_tick: list[tuple[float, Path, bytes]] | None = None) -> None:
        self.now = 0.0
        self._events = list(on_tick or [])

    def monotonic(self) -> float:
        return self.now

    def wait(self, seconds: float) -> bool:
        self.now += seconds
        remaining: list[tuple[float, Path, bytes]] = []
        for trigger_at, target, data in self._events:
            if self.now >= trigger_at:
                with target.open("ab") as handle:
                    handle.write(data)
            else:
                remaining.append((trigger_at, target, data))
        self._events = remaining
        return False


def test_stable_file_completes_after_window(tmp_path: Path) -> None:
    doc = tmp_path / "steady.txt"
    doc.write_text("complete", encoding="utf-8")

    clock = _FakeClock()
    result = wait_until_stable(
        doc,
        poll_interval_seconds=0.5,
        stable_window_seconds=1.5,
        timeout_seconds=10.0,
        monotonic_fn=clock.monotonic,
        wait_fn=clock.wait,
    )

    assert result.status == "stable"
    assert result.checks == 4
    assert result.elapsed_seconds == pytest.approx(1.5)
    assert result.fingerprint is not None
    assert result.fingerprint.size == len("complete")


def test_chunked_writes_reset_stability_window_then_succeed(
    tmp_path: Path,
) -> None:
    doc = tmp_path / "chunked.bin"
    doc.write_bytes(b"part1-")

    clock = _FakeClock(
        on_tick=[
            (0.5, doc, b"part2-"),
            (1.0, doc, b"part3"),
        ]
    )
    result = wait_until_stable(
        doc,
        poll_interval_seconds=0.5,
        stable_window_seconds=1.5,
        timeout_seconds=10.0,
        monotonic_fn=clock.monotonic,
        wait_fn=clock.wait,
    )

    assert result.status == "stable"
    # Last write happened at t=1.0, plus 1.5s stability window -> t=2.5.
    assert result.elapsed_seconds == pytest.approx(2.5)
    assert result.fingerprint is not None
    assert result.fingerprint.size == len(b"part1-part2-part3")


def test_continuously_changing_file_times_out(tmp_path: Path) -> None:
    doc = tmp_path / "busy.log"
    doc.write_bytes(b"0")

    now = 0.0
    counter = 0

    def monotonic() -> float:
        return now

    def wait_and_mutate(seconds: float) -> bool:
        nonlocal now, counter
        now += seconds
        counter += 1
        with doc.open("ab") as handle:
            handle.write(f"-{counter}".encode())
        return False

    result = wait_until_stable(
        doc,
        poll_interval_seconds=0.5,
        stable_window_seconds=1.5,
        timeout_seconds=2.0,
        monotonic_fn=monotonic,
        wait_fn=wait_and_mutate,
    )

    assert result.status == "timed_out"
    assert result.elapsed_seconds == pytest.approx(2.0)
    assert result.reason is not None and "2.00s" in result.reason


def test_vanishing_file_returns_missing(tmp_path: Path) -> None:
    doc = tmp_path / "ephemeral.txt"
    doc.write_text("bye", encoding="utf-8")

    now = 0.0

    def monotonic() -> float:
        return now

    def wait_and_delete(seconds: float) -> bool:
        nonlocal now
        now += seconds
        if doc.exists():
            doc.unlink()
        return False

    result = wait_until_stable(
        doc,
        poll_interval_seconds=0.5,
        stable_window_seconds=1.5,
        timeout_seconds=10.0,
        monotonic_fn=monotonic,
        wait_fn=wait_and_delete,
    )

    assert result.status == "missing"
    assert result.checks == 1


def test_symlink_rejected_as_not_regular_file(tmp_path: Path) -> None:
    real = tmp_path / "real.txt"
    real.write_text("hi", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(real)

    result = wait_until_stable(link, stable_window_seconds=0.0)
    assert result.status == "not_regular_file"


def test_stop_event_interrupts_wait_immediately(tmp_path: Path) -> None:
    doc = tmp_path / "slow.txt"
    doc.write_text("data", encoding="utf-8")

    stop_event = threading.Event()
    timer = threading.Timer(0.05, stop_event.set)
    timer.start()
    started = time.monotonic()
    try:
        result = wait_until_stable(
            doc,
            poll_interval_seconds=5.0,
            stable_window_seconds=10.0,
            timeout_seconds=30.0,
            stop_event=stop_event,
        )
    finally:
        timer.cancel()

    wall_elapsed = time.monotonic() - started
    assert result.status == "stopped"
    assert wall_elapsed < 1.0


def test_zero_stable_window_succeeds_immediately(tmp_path: Path) -> None:
    doc = tmp_path / "instant.txt"
    doc.write_text("ok", encoding="utf-8")

    result = wait_until_stable(doc, stable_window_seconds=0.0)
    assert result.status == "stable"
    assert result.checks == 1
