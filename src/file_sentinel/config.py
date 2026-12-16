"""Configuration model, TOML loading, and validation for file_sentinel."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_IGNORE_PATTERNS: tuple[str, ...] = (
    "*.tmp",
    "*.part",
    "*.crdownload",
    "*.swp",
    "*.swx",
    "*~",
    "~$*",
    ".~lock.*",
)

_ALLOWED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "source",
        "destination",
        "execute",
        "recursive",
        "include_hidden",
        "include_patterns",
        "exclude_patterns",
        "ignore_temp_files",
        "poll_interval_seconds",
        "stable_window_seconds",
        "stability_timeout_seconds",
        "max_retries",
        "retry_backoff_seconds",
    }
)


class ConfigError(ValueError):
    """Raised when configuration loading or validation fails."""


@dataclass(frozen=True, slots=True)
class SentinelConfig:
    """Validated runtime configuration for a scan or watch session."""

    source: Path
    destination: Path
    execute: bool = False
    recursive: bool = True
    include_hidden: bool = False
    include_patterns: tuple[str, ...] = ()
    exclude_patterns: tuple[str, ...] = ()
    ignore_temp_files: bool = True
    poll_interval_seconds: float = 0.5
    stable_window_seconds: float = 1.5
    stability_timeout_seconds: float = 30.0
    max_retries: int = 3
    retry_backoff_seconds: float = 0.5

    def __post_init__(self) -> None:
        if self.poll_interval_seconds <= 0:
            raise ConfigError("poll_interval_seconds must be greater than 0.")
        if self.stable_window_seconds < 0:
            raise ConfigError("stable_window_seconds must be >= 0.")
        if self.stability_timeout_seconds < self.stable_window_seconds:
            raise ConfigError(
                "stability_timeout_seconds must be >= stable_window_seconds."
            )
        if self.max_retries < 0:
            raise ConfigError("max_retries must be >= 0.")
        if self.retry_backoff_seconds < 0:
            raise ConfigError("retry_backoff_seconds must be >= 0.")


def load_toml_config(config_path: Path) -> dict[str, Any]:
    """Load and validate top-level keys from a TOML configuration file."""
    path = config_path.expanduser()
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"Could not read config file '{path}': {exc}") from exc

    try:
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Invalid TOML in config file '{path}': {exc}") from exc

    # Support either top-level keys or a [file_sentinel] table.
    if (
        "file_sentinel" in parsed
        and len(parsed) == 1
        and isinstance(parsed["file_sentinel"], dict)
    ):
        data = dict(parsed["file_sentinel"])
    else:
        data = dict(parsed)

    unknown_keys = sorted(set(data) - _ALLOWED_CONFIG_KEYS)
    if unknown_keys:
        joined = ", ".join(unknown_keys)
        raise ConfigError(f"Unknown configuration key(s) in '{path}': {joined}")

    return data


def _parse_path(value: Any, field_name: str) -> Path:
    if isinstance(value, Path):
        return value.expanduser()
    if isinstance(value, str) and value.strip():
        return Path(value).expanduser()
    raise ConfigError(f"'{field_name}' must be a non-empty path string.")


def _parse_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ConfigError(f"'{field_name}' must be a boolean.")


def _parse_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"'{field_name}' must be a number.")
    return float(value)


def _parse_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"'{field_name}' must be an integer.")
    return value


def _parse_patterns(value: Any, field_name: str) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        patterns: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ConfigError(
                    f"Every entry in '{field_name}' must be a non-empty string."
                )
            patterns.append(item)
        return tuple(patterns)
    raise ConfigError(f"'{field_name}' must be a list of glob pattern strings.")


def build_config(
    *,
    config_path: Path | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
) -> SentinelConfig:
    """Merge defaults, optional TOML config, and CLI overrides into SentinelConfig.

    Precedence: built-in defaults < TOML config < non-None CLI overrides.
    """
    merged: dict[str, Any] = {}
    if config_path is not None:
        merged.update(load_toml_config(config_path))

    if cli_overrides is not None:
        unknown_overrides = sorted(set(cli_overrides) - _ALLOWED_CONFIG_KEYS)
        if unknown_overrides:
            joined = ", ".join(unknown_overrides)
            raise ConfigError(f"Unknown override key(s): {joined}")
        for key, value in cli_overrides.items():
            if value is not None:
                merged[key] = value

    if "source" not in merged:
        raise ConfigError("Missing required 'source' directory.")
    if "destination" not in merged:
        raise ConfigError("Missing required 'destination' directory.")

    return SentinelConfig(
        source=_parse_path(merged["source"], "source"),
        destination=_parse_path(merged["destination"], "destination"),
        execute=_parse_bool(merged.get("execute", False), "execute"),
        recursive=_parse_bool(merged.get("recursive", True), "recursive"),
        include_hidden=_parse_bool(
            merged.get("include_hidden", False), "include_hidden"
        ),
        include_patterns=_parse_patterns(
            merged.get("include_patterns", ()), "include_patterns"
        ),
        exclude_patterns=_parse_patterns(
            merged.get("exclude_patterns", ()), "exclude_patterns"
        ),
        ignore_temp_files=_parse_bool(
            merged.get("ignore_temp_files", True), "ignore_temp_files"
        ),
        poll_interval_seconds=_parse_float(
            merged.get("poll_interval_seconds", 0.5), "poll_interval_seconds"
        ),
        stable_window_seconds=_parse_float(
            merged.get("stable_window_seconds", 1.5), "stable_window_seconds"
        ),
        stability_timeout_seconds=_parse_float(
            merged.get("stability_timeout_seconds", 30.0),
            "stability_timeout_seconds",
        ),
        max_retries=_parse_int(merged.get("max_retries", 3), "max_retries"),
        retry_backoff_seconds=_parse_float(
            merged.get("retry_backoff_seconds", 0.5), "retry_backoff_seconds"
        ),
    )
