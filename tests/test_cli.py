"""End-to-end CLI tests for scan, watch, TOML precedence, and exit codes."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import pytest

from file_sentinel.audit import AUDIT_DIR_NAME
from file_sentinel.config import SentinelConfig
from file_sentinel.main import (
    EXIT_FATAL,
    EXIT_OK,
    EXIT_PARTIAL_FAILURE,
    run_cli,
    run_watch,
)
from tests.conftest import WorkspaceDirs


def test_cli_scan_dry_run_default_makes_no_writes(
    workspace: WorkspaceDirs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src = workspace.source
    uncreated_dest = workspace.root / "new_backups"
    (src / "invoice.pdf").write_bytes(b"%PDF-1.4")

    code = run_cli(["scan", str(src), str(uncreated_dest)])
    captured = capsys.readouterr()

    assert code == EXIT_OK
    assert "[DRY-RUN] invoice.pdf" in captured.out
    assert "Summary (dry-run): backed_up=0, dry_run=1" in captured.out
    assert not uncreated_dest.exists()


def test_cli_scan_execute_and_idempotent_rerun(
    workspace: WorkspaceDirs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src = workspace.source
    dst = workspace.root / "backups"
    sub = src / "2026"
    sub.mkdir()
    (sub / "receipt.txt").write_text("paid", encoding="utf-8")

    code1 = run_cli(["scan", str(src), str(dst), "--execute"])
    out1 = capsys.readouterr().out
    assert code1 == EXIT_OK
    assert "[BACKUP] 2026/receipt.txt" in out1
    assert "backed_up=1" in out1
    assert (dst / AUDIT_DIR_NAME / "audit.jsonl").is_file()

    # Second run skips unchanged file.
    code2 = run_cli(["scan", str(src), str(dst), "--execute"])
    out2 = capsys.readouterr().out
    assert code2 == EXIT_OK
    assert "[SKIP] 2026/receipt.txt (unchanged)" in out2
    assert "backed_up=0, dry_run=0, skipped_unchanged=1" in out2


def test_cli_toml_config_and_flag_override_precedence(
    workspace: WorkspaceDirs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src = workspace.source
    dst = workspace.root / "toml_dest"
    (src / "keep.pdf").write_bytes(b"pdf")
    (src / "ignore.txt").write_text("txt", encoding="utf-8")

    toml_path = workspace.root / "sentinel.toml"
    toml_path.write_text(
        f"""
[file_sentinel]
source = "{src.as_posix()}"
destination = "{dst.as_posix()}"
execute = true
include_patterns = ["*.pdf"]
""".strip(),
        encoding="utf-8",
    )

    # CLI --no-execute overrides execute = true from TOML.
    code = run_cli(["scan", "--config", str(toml_path), "--no-execute"])
    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "[DRY-RUN] keep.pdf" in out
    assert "ignore.txt" not in out
    assert not dst.exists()

    # Without --no-execute, TOML execute = true takes effect.
    code2 = run_cli(["scan", "--config", str(toml_path)])
    out2 = capsys.readouterr().out
    assert code2 == EXIT_OK
    assert "[BACKUP] keep.pdf" in out2
    assert len(list(dst.glob("keep__*.pdf"))) == 1


def test_cli_rejects_overlapping_paths_and_bad_config(
    workspace: WorkspaceDirs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inside_dest = workspace.source / "nested_backup"
    code = run_cli(["scan", str(workspace.source), str(inside_dest)])
    err = capsys.readouterr().err
    assert code == EXIT_FATAL
    assert "infinite backup loop" in err

    bad_toml = workspace.root / "bad.toml"
    bad_toml.write_text("invalid = [", encoding="utf-8")
    code2 = run_cli(["scan", "--config", str(bad_toml)])
    err2 = capsys.readouterr().err
    assert code2 == EXIT_FATAL
    assert "Invalid TOML" in err2


def test_cli_scan_returns_partial_failure_on_unreadable_file(
    workspace: WorkspaceDirs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if os.geteuid() == 0:
        pytest.skip("Root ignores chmod 0o000 permissions.")

    src = workspace.source
    dst = workspace.destination
    (src / "good.txt").write_text("ok", encoding="utf-8")
    locked = src / "locked.txt"
    locked.write_text("no-read", encoding="utf-8")
    locked.chmod(0o000)

    try:
        code = run_cli(
            [
                "scan",
                str(src),
                str(dst),
                "--execute",
                "--max-retries",
                "0",
            ]
        )
        out = capsys.readouterr().out
        assert code == EXIT_PARTIAL_FAILURE
        assert "[BACKUP] good.txt" in out
        assert "[FAILED] locked.txt" in out
        assert "failed=1" in out
    finally:
        locked.chmod(0o600)


def test_run_watch_execute_and_clean_stop(
    workspace: WorkspaceDirs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src = workspace.source
    dst = workspace.root / "watch_dest"
    cfg = SentinelConfig(
        source=src,
        destination=dst,
        execute=True,
        poll_interval_seconds=0.05,
        stable_window_seconds=0.15,
        stability_timeout_seconds=3.0,
    )
    stop_event = threading.Event()

    def producer() -> None:
        time.sleep(0.15)
        (src / "arrived.txt").write_text("live-file", encoding="utf-8")
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if list(dst.glob("arrived__*.txt")):
                break
            time.sleep(0.05)
        stop_event.set()

    thread = threading.Thread(target=producer, daemon=True)
    thread.start()
    code = run_watch(cfg, stop_event=stop_event)
    thread.join(timeout=2.0)

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "[BACKUP] arrived.txt" in out
    assert "Stopped (execute):" in out
    backups = list(dst.glob("arrived__*.txt"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "live-file"


def test_module_entrypoint_subprocess_smoke(workspace: WorkspaceDirs) -> None:
    version_proc = subprocess.run(
        [sys.executable, "-m", "file_sentinel", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert version_proc.returncode == 0
    assert "0.1.0" in version_proc.stdout

    (workspace.source / "hello.txt").write_text("world", encoding="utf-8")
    scan_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "file_sentinel",
            "scan",
            str(workspace.source),
            str(workspace.destination),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert scan_proc.returncode == 0
    assert "[DRY-RUN] hello.txt" in scan_proc.stdout
