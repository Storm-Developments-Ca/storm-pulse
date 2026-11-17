"""zfs Integration config. A ConfigError here soft-disables zfs alone
(CORE-005 decision 5); it never aborts the agent."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from stormpulse.config import ConfigError, optional_key, require_key

_DEFAULT_BINARY = "/usr/sbin/zpool"


@dataclass(frozen=True, slots=True)
class ZfsConfig:
    """Typed [zfs] section: whether to report pool health, and which zpool."""

    enabled: bool
    zpool_binary: str = _DEFAULT_BINARY


def parse_zfs_config(section: dict[str, Any]) -> ZfsConfig:
    """Parse the raw [zfs] table. Two keys; the cadence is a constant, not a knob."""
    enabled = require_key(section, "enabled", bool, "zfs")
    zpool_binary = optional_key(section, "zpool_binary", str, _DEFAULT_BINARY, "zfs")
    if not zpool_binary.startswith("/"):
        raise ConfigError(
            f"'zpool_binary' in [zfs] must be an absolute path, got {zpool_binary!r}"
        )
    return ZfsConfig(enabled=enabled, zpool_binary=zpool_binary)
