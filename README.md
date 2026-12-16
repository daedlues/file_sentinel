# file_sentinel

`file_sentinel` is a local-first Python CLI utility for Linux that scans or continuously monitors a folder and creates verified, append-only backup copies in a separate destination directory. It never modifies, moves, or deletes your original files, and it never silently overwrites an existing backup.

## Features

- **Safe by default:** Runs in dry-run mode unless `--execute` is explicitly passed.
- **Two modes:** One-shot directory reconciliation (`scan`) and continuous live monitoring (`watch`) with an automatic startup scan.
- **Append-only versioned backups:** Mirrors your source folder structure and writes UTC-timestamped copies (for example, `invoice__20261216T154012Z.pdf`), adding `_01`, `_02`, and so on for same-second versions.
- **Integrity & deduplication:** Waits for writes to settle before copying, verifies every copy with SHA-256 and pre/post source checks, skips unchanged content across restarts, and records history in `<destination>/.file_sentinel/audit.jsonl`.
- **Safety guards:** Blocks overlapping source and destination paths (including through symlinks), skips symlinks and common temporary/hidden files by default, warns if both folders share the same drive, and stops immediately if the destination becomes unavailable or full.
- **Flexible configuration:** Configure options through CLI flags, an optional TOML file, or both (CLI flags override config values).

## Requirements

- Linux on a local filesystem supporting hard links (such as `ext4`, `xfs`, `btrfs`, or `tmpfs`)
- Python 3.12+
- [uv](https://docs.astral.sh/uv/)

## Installation

```bash
git clone https://github.com/daedlues/file_sentinel.git
cd file_sentinel
uv sync
```

## Quick Start

Preview what `file_sentinel` would back up (dry-run default—no files are written):

```bash
uv run file_sentinel scan ./inbox ./backups
```

Run a one-time backup:

```bash
uv run file_sentinel scan ./inbox ./backups --execute
```

Continuously monitor a folder until you press `Ctrl+C`:

```bash
uv run file_sentinel watch ./inbox ./backups --execute
```

Filter by glob pattern (exclude patterns take precedence over include patterns):

```bash
uv run file_sentinel watch ./inbox ./backups --execute \
  --include "*.pdf" \
  --include "*.csv" \
  --exclude "drafts/*"
```

## Configuration File

Save repeatable settings in a TOML file such as `sentinel.toml`:

```toml
[file_sentinel]
source = "./inbox"
destination = "./backups"
execute = false
recursive = true
include_hidden = false
ignore_temp_files = true
include_patterns = ["*.pdf", "*.csv"]
exclude_patterns = ["drafts/*"]
poll_interval_seconds = 0.5
stable_window_seconds = 1.5
stability_timeout_seconds = 30.0
max_retries = 3
```

Run with `--config` (pass `--execute` on the command line to override `execute = false`):

```bash
uv run file_sentinel watch --config sentinel.toml --execute
```

## Known Limitations

- **Linux local folders only:** Network shares (SMB/NFS/NAS) and filesystems without hard-link support (such as FAT32/exFAT) are not supported.
- **Stability checks are a heuristic:** Waiting for a file's size and modification time to stop changing reduces partial copies, but cannot guarantee another program has finished using the file.
- **Offline changes:** Restarting `watch` backs up the latest version of files currently on disk; intermediate versions created and deleted while `file_sentinel` was not running cannot be recovered.
- **Not a complete production backup suite:** Backups are strictly append-only with no automatic cleanup, encryption, or off-site replication. Protect irreplaceable business data with separate drives and off-site backups.

## License

[MIT](LICENSE)
