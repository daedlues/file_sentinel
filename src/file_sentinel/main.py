"""Command-line interface for file_sentinel (scan and watch subcommands)."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import __version__
from .audit import AuditStore, backup_with_audit
from .backup import (
    BackupResult,
    DestinationFatalError,
    ensure_destination_ready,
)
from .config import ConfigError, SentinelConfig, build_config
from .safety import PathSafetyError, validate_paths
from .scanner import scan_directory
from .watcher import WatchSession

EXIT_OK = 0
EXIT_FATAL = 1
EXIT_PARTIAL_FAILURE = 3


def _add_shared_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "source",
        nargs="?",
        default=None,
        help="Source directory to scan or watch (can also be set via --config).",
    )
    parser.add_argument(
        "destination",
        nargs="?",
        default=None,
        help=(
            "Destination directory for versioned backups "
            "(can also be set via --config)."
        ),
    )
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=None,
        help="Path to an optional TOML configuration file.",
    )
    parser.add_argument(
        "--execute",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Perform real backups and write audit logs (default: dry-run).",
    )
    parser.add_argument(
        "--recursive",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include subdirectories recursively (default: true).",
    )
    parser.add_argument(
        "--include-hidden",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include dotfiles and dot-directories (default: false).",
    )
    parser.add_argument(
        "--ignore-temp-files",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Ignore common temporary/partial file patterns (default: true).",
    )
    parser.add_argument(
        "--include",
        dest="include_patterns",
        action="append",
        default=None,
        metavar="GLOB",
        help="Only include files matching GLOB (may be repeated).",
    )
    parser.add_argument(
        "--exclude",
        dest="exclude_patterns",
        action="append",
        default=None,
        metavar="GLOB",
        help="Exclude files matching GLOB (may be repeated; overrides --include).",
    )
    parser.add_argument(
        "--poll-interval",
        dest="poll_interval_seconds",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Seconds between stability lstat checks (default: 0.5).",
    )
    parser.add_argument(
        "--stable-window",
        dest="stable_window_seconds",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Unchanged duration required before copying (default: 1.5).",
    )
    parser.add_argument(
        "--stability-timeout",
        dest="stability_timeout_seconds",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Maximum seconds to wait for a file to stabilize (default: 30.0).",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=None,
        metavar="N",
        help="Maximum retries for transient source errors (default: 3).",
    )
    parser.add_argument(
        "--retry-backoff",
        dest="retry_backoff_seconds",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Base backoff delay between retries in seconds (default: 0.5).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=False,
        help="Enable verbose debug logging.",
    )


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level argparse CLI parser."""
    parser = argparse.ArgumentParser(
        prog="file_sentinel",
        description=(
            "Local-first folder watcher and verified, append-only backup CLI "
            "(dry-run by default; pass --execute to write backups)."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    scan_parser = subparsers.add_parser(
        "scan",
        help="Perform a one-time reconciliation scan of source into destination.",
    )
    _add_shared_arguments(scan_parser)

    watch_parser = subparsers.add_parser(
        "watch",
        help="Run a startup scan and continuously monitor source until Ctrl+C.",
    )
    _add_shared_arguments(watch_parser)

    return parser


def _configure_logging(*, verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(levelname)s: %(message)s",
        force=True,
    )


def _format_result_line(result: BackupResult) -> str:
    rel = result.relative_path.as_posix()
    if result.outcome == "backed_up":
        target = result.backup_path.name if result.backup_path else ""
        return f"[BACKUP] {rel} -> {target} ({result.size_bytes} bytes)"
    if result.outcome == "dry_run":
        target = result.backup_path.name if result.backup_path else ""
        return f"[DRY-RUN] {rel} -> {target} ({result.size_bytes} bytes)"
    if result.outcome == "skipped_unchanged":
        return f"[SKIP] {rel} (unchanged)"
    return f"[FAILED] {rel} ({result.reason or 'unknown error'})"


def _cli_overrides_from_namespace(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "source": args.source,
        "destination": args.destination,
        "execute": args.execute,
        "recursive": args.recursive,
        "include_hidden": args.include_hidden,
        "ignore_temp_files": args.ignore_temp_files,
        "include_patterns": args.include_patterns,
        "exclude_patterns": args.exclude_patterns,
        "poll_interval_seconds": args.poll_interval_seconds,
        "stable_window_seconds": args.stable_window_seconds,
        "stability_timeout_seconds": args.stability_timeout_seconds,
        "max_retries": args.max_retries,
        "retry_backoff_seconds": args.retry_backoff_seconds,
    }


def _prepare_session(
    config: SentinelConfig,
) -> tuple[Path, Path, AuditStore]:
    safety_result = validate_paths(config.source, config.destination)
    for warning in safety_result.warnings:
        print(f"Warning: {warning}", file=sys.stderr)

    if config.execute:
        ensure_destination_ready(safety_result.destination)

    audit_store = AuditStore(safety_result.destination)
    for warning in audit_store.load():
        print(f"Warning: {warning}", file=sys.stderr)

    return (safety_result.source, safety_result.destination, audit_store)


def run_scan(config: SentinelConfig) -> int:
    """Execute a one-shot reconciliation scan and return an exit code."""
    resolved_source, resolved_dest, audit_store = _prepare_session(config)
    mode_label = "execute" if config.execute else "dry-run"
    print(f"Scanning '{resolved_source}' -> '{resolved_dest}' ({mode_label})")

    scan_result = scan_directory(resolved_source, config)

    backed_up = 0
    dry_run = 0
    skipped_unchanged = 0
    failed = len(scan_result.errors)

    for err_path, err_msg in scan_result.errors:
        print(f"[ERROR] Could not read '{err_path}': {err_msg}", file=sys.stderr)

    for candidate in scan_result.candidates:
        result, _ = backup_with_audit(
            resolved_source,
            candidate,
            resolved_dest,
            config,
            audit_store,
        )
        print(_format_result_line(result))
        if result.outcome == "backed_up":
            backed_up += 1
        elif result.outcome == "dry_run":
            dry_run += 1
        elif result.outcome == "skipped_unchanged":
            skipped_unchanged += 1
        elif result.outcome == "failed":
            failed += 1

    print(
        f"Summary ({mode_label}): backed_up={backed_up}, dry_run={dry_run}, "
        f"skipped_unchanged={skipped_unchanged}, "
        f"skipped_filtered={len(scan_result.skipped)}, failed={failed}"
    )
    return EXIT_PARTIAL_FAILURE if failed > 0 else EXIT_OK


def run_watch(
    config: SentinelConfig,
    *,
    stop_event: threading.Event | None = None,
) -> int:
    """Run startup reconciliation plus continuous watchdog monitoring."""
    resolved_source, resolved_dest, audit_store = _prepare_session(config)
    mode_label = "execute" if config.execute else "dry-run"
    print(
        f"Watching '{resolved_source}' -> '{resolved_dest}' ({mode_label}). "
        "Press Ctrl+C to stop."
    )

    active_stop = stop_event if stop_event is not None else threading.Event()
    is_main_thread = threading.current_thread() is threading.main_thread()
    previous_handlers: dict[int, Any] = {}

    def _handle_signal(_signum: int, _frame: Any) -> None:
        active_stop.set()

    if is_main_thread:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_signal)

    def _on_result(result: BackupResult) -> None:
        print(_format_result_line(result), flush=True)

    def _on_scan_error(err_path: Path, err_msg: str) -> None:
        print(f"[ERROR] Could not read '{err_path}': {err_msg}", file=sys.stderr)

    session = WatchSession(
        resolved_source,
        resolved_dest,
        config,
        audit_store,
        on_result=_on_result,
        on_scan_error=_on_scan_error,
        stop_event=active_stop,
    )
    try:
        stats = session.run_until_stopped()
    finally:
        if is_main_thread:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)

    print(
        f"Stopped ({mode_label}): startup_candidates={stats.startup_candidates}, "
        f"backed_up={stats.backed_up}, dry_run={stats.dry_run}, "
        f"skipped_unchanged={stats.skipped_unchanged}, "
        f"skipped_filtered={stats.skipped_filtered}, failed={stats.failed}"
    )
    return EXIT_OK


def run_cli(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments, build config, dispatch command, and return exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(verbose=bool(args.verbose))

    try:
        config = build_config(
            config_path=args.config,
            cli_overrides=_cli_overrides_from_namespace(args),
        )
        if args.command == "scan":
            return run_scan(config)
        if args.command == "watch":
            return run_watch(config)
        parser.error(f"Unknown command: {args.command}")
    except (ConfigError, PathSafetyError, DestinationFatalError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_FATAL


def main() -> None:
    """Console script entry point."""
    raise SystemExit(run_cli())
