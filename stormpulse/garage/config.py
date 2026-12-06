"""Garage Integration config: its own typed dataclass and parser.

CORE-005 decision 4: each Integration owns its typed config, so ``GarageConfig``
lives here, not in Foundation. ``parse_garage_config`` is called by the bootstrap
loop with the raw ``[garage]`` table; a ConfigError it raises soft-disables the
Garage Integration (CORE-005 decision 5), it does not abort the agent.
"""

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from stormpulse.config import ConfigError, optional_key, require_key

logger = logging.getLogger(__name__)

DEFAULT_ZPOOL_BINARY = "/usr/sbin/zpool"


@dataclass(frozen=True, slots=True)
class GarageConfig:
    """Typed [garage] section - Garage S3 node management."""

    enabled: bool
    container_name: str
    garage_binary: str
    docker_binary: str
    config_path: Path
    # Garage admin HTTP API (port 3903). Empty means admin-API commands fail
    # loudly. admin_token is the resolved Bearer token (node secret, never sent
    # over the wire), read inline or from admin_token_file.
    admin_url: str = ""
    admin_token: str = ""
    # Absolute path of a file where another process on this box names bucket
    # ids worth re-reading each push (``hint.py``). Empty: hints off.
    hint_file: str = ""
    # Run for a writes reading when Garage's dirs sit on ZFS (CORE-016).
    zpool_binary: str = DEFAULT_ZPOOL_BINARY


def parse_garage_config(section: dict[str, Any]) -> GarageConfig:
    """Parse the raw [garage] table into a typed GarageConfig.

    Raises ConfigError on any invalid value; the bootstrap loop turns that into
    a soft-disable for Garage alone (CORE-005 decision 5).
    """
    enabled = require_key(section, "enabled", bool, "garage")
    container_name = require_key(section, "container_name", str, "garage")
    if not container_name:
        raise ConfigError("'container_name' in [garage] must not be empty")
    garage_binary = require_key(section, "garage_binary", str, "garage")
    if not garage_binary:
        raise ConfigError("'garage_binary' in [garage] must not be empty")
    docker_binary = require_key(section, "docker_binary", str, "garage")
    if not docker_binary.startswith("/"):
        raise ConfigError(
            f"'docker_binary' in [garage] must be an absolute path, got {docker_binary!r}"
        )
    zpool_binary = optional_key(
        section, "zpool_binary", str, DEFAULT_ZPOOL_BINARY, "garage"
    )
    if not zpool_binary.startswith("/"):
        raise ConfigError(
            f"'zpool_binary' in [garage] must be an absolute path, got {zpool_binary!r}"
        )
    config_path = Path(require_key(section, "config_path", str, "garage"))
    # Legacy ``state_push_interval_seconds`` and ``detector_interval_seconds`` keys
    # may linger in a deployed TOML. Both are ignored, never rejected, so updating a
    # live box is a clean restart, never a soft-disable.

    # Optional admin HTTP API wiring. admin_token may be given inline or, like
    # Garage's own garage.toml, via a file path; the file is read once at
    # startup. Both absent means the admin API is simply not configured.
    admin_url = optional_key(section, "admin_url", str, "", "garage")
    if admin_url and not admin_url.startswith(("http://", "https://")):
        raise ConfigError(
            f"'admin_url' in [garage] must start with http:// or https://, got {admin_url!r}"
        )
    admin_token = optional_key(section, "admin_token", str, "", "garage")
    admin_token_file = optional_key(section, "admin_token_file", str, "", "garage")
    if admin_token_file and not admin_token:
        try:
            admin_token = Path(admin_token_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            # The admin API is optional; a bad token path must NOT crash the whole
            # agent into a restart loop. Degrade: disable the admin API (quota
            # writes then fail loudly per-command) and keep everything else running.
            logger.warning(
                "[garage] admin_token_file %r could not be read (%s); disabling the "
                "Garage admin API. Quota writes will fail until this is fixed; the "
                "rest of the agent runs normally.",
                admin_token_file,
                exc,
            )
            admin_token = ""

    return GarageConfig(
        enabled=enabled,
        container_name=container_name,
        garage_binary=garage_binary,
        docker_binary=docker_binary,
        config_path=config_path,
        admin_url=admin_url,
        admin_token=admin_token,
        hint_file=_parse_hint_file(section.get("hint_file", "")),
        zpool_binary=zpool_binary,
    )


def _parse_hint_file(value: object) -> str:
    """An absolute path, else "" with a warning: a bad value turns hints off,
    never Garage (the periodic sweep still runs)."""
    if isinstance(value, str) and (value == "" or Path(value).is_absolute()):
        return value
    logger.warning(
        "[garage] hint_file %r is not an absolute path; hints are off, the "
        "periodic sweep still runs.",
        value,
    )
    return ""


def resolve_host_token_path(garage_config_path: Path, token_file_raw: str) -> str:
    """A *host-readable* path to a token file garage.toml names, or "".

    ``*_token_file`` is a path inside Garage's container, which the host agent
    usually cannot read: try it raw (host-native installs), then a ``secrets/`` dir
    beside garage.toml (rootless). "" keeps init from writing a crash-looping path.
    """
    if not token_file_raw:
        return ""
    candidates = [
        Path(token_file_raw),
        garage_config_path.parent / "secrets" / Path(token_file_raw).name,
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.R_OK):
            return str(candidate)
    return ""


def read_garage_toml(path: Path) -> dict[str, Any] | Literal["unreadable", "bad_body"]:
    """garage.toml parsed, or the closed word for why not. Never raises."""
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except OSError:
        return "unreadable"
    except tomllib.TOMLDecodeError:
        return "bad_body"
