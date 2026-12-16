"""Tests for configuration loading, merging, and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from file_sentinel.config import ConfigError, SentinelConfig, build_config


def test_build_config_defaults(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    cfg = build_config(cli_overrides={"source": src, "destination": dst})

    assert cfg.source == src
    assert cfg.destination == dst
    assert cfg.execute is False
    assert cfg.recursive is True
    assert cfg.include_hidden is False
    assert cfg.ignore_temp_files is True
    assert cfg.include_patterns == ()
    assert cfg.exclude_patterns == ()
    assert cfg.poll_interval_seconds == 0.5
    assert cfg.stable_window_seconds == 1.5
    assert cfg.stability_timeout_seconds == 30.0
    assert cfg.max_retries == 3


def test_build_config_toml_and_cli_override_precedence(tmp_path: Path) -> None:
    toml_file = tmp_path / "sentinel.toml"
    toml_file.write_text(
        """
[file_sentinel]
source = "/tmp/from_toml_src"
destination = "/tmp/from_toml_dst"
execute = true
recursive = false
include_patterns = ["*.pdf", "*.csv"]
exclude_patterns = ["drafts/*"]
max_retries = 5
""".strip(),
        encoding="utf-8",
    )

    override_src = tmp_path / "cli_src"
    cfg = build_config(
        config_path=toml_file,
        cli_overrides={
            "source": override_src,
            "execute": False,
            "destination": None,
        },
    )

    assert cfg.source == override_src
    assert cfg.destination == Path("/tmp/from_toml_dst")
    assert cfg.execute is False
    assert cfg.recursive is False
    assert cfg.include_patterns == ("*.pdf", "*.csv")
    assert cfg.exclude_patterns == ("drafts/*",)
    assert cfg.max_retries == 5


def test_load_toml_top_level_keys(tmp_path: Path) -> None:
    toml_file = tmp_path / "plain.toml"
    toml_file.write_text(
        'source = "/tmp/a"\ndestination = "/tmp/b"\ninclude_hidden = true\n',
        encoding="utf-8",
    )
    cfg = build_config(config_path=toml_file)
    assert cfg.include_hidden is True


def test_unknown_toml_key_raises_config_error(tmp_path: Path) -> None:
    toml_file = tmp_path / "bad.toml"
    toml_file.write_text(
        'source = "/tmp/a"\ndestination = "/tmp/b"\ntypo_key = 123\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="Unknown configuration key"):
        build_config(config_path=toml_file)


def test_malformed_toml_raises_config_error(tmp_path: Path) -> None:
    toml_file = tmp_path / "broken.toml"
    toml_file.write_text("source = [unterminated\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid TOML"):
        build_config(config_path=toml_file)


def test_missing_config_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Could not read config file"):
        build_config(config_path=tmp_path / "missing.toml")


def test_missing_required_paths_raise_config_error() -> None:
    with pytest.raises(ConfigError, match="source"):
        build_config(cli_overrides={"destination": "/tmp/dst"})
    with pytest.raises(ConfigError, match="destination"):
        build_config(cli_overrides={"source": "/tmp/src"})


@pytest.mark.parametrize(
    ("kwargs", "expected_message"),
    [
        ({"poll_interval_seconds": 0.0}, "poll_interval_seconds"),
        ({"stable_window_seconds": -1.0}, "stable_window_seconds"),
        (
            {"stable_window_seconds": 5.0, "stability_timeout_seconds": 2.0},
            "stability_timeout_seconds",
        ),
        ({"max_retries": -1}, "max_retries"),
        ({"retry_backoff_seconds": -0.5}, "retry_backoff_seconds"),
    ],
)
def test_sentinel_config_numeric_validation(
    tmp_path: Path,
    kwargs: dict[str, float | int],
    expected_message: str,
) -> None:
    with pytest.raises(ConfigError, match=expected_message):
        SentinelConfig(
            source=tmp_path / "src",
            destination=tmp_path / "dst",
            **kwargs,  # type: ignore[arg-type]
        )


def test_invalid_types_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="boolean"):
        build_config(
            cli_overrides={
                "source": tmp_path / "a",
                "destination": tmp_path / "b",
                "execute": "yes",
            }
        )
    with pytest.raises(ConfigError, match="integer"):
        build_config(
            cli_overrides={
                "source": tmp_path / "a",
                "destination": tmp_path / "b",
                "max_retries": True,
            }
        )
    with pytest.raises(ConfigError, match="glob pattern"):
        build_config(
            cli_overrides={
                "source": tmp_path / "a",
                "destination": tmp_path / "b",
                "include_patterns": "*.pdf",
            }
        )
