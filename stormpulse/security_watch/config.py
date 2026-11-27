"""security_watch Integration config. A ConfigError here soft-disables
security_watch alone (CORE-005 decision 5); it never aborts the agent."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import Any

from stormpulse.config import ConfigError, optional_key, require_key

_SECTION = "security_watch"

Address = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True, slots=True)
class SecurityWatchConfig:
    """Typed [security_watch] section: the switch, its one watcher (CORE-014 d3),
    and the addresses whose accepted logins rate 1 instead of 10 (d4)."""

    enabled: bool
    ssh_logins: bool
    known_ips: frozenset[Address] = frozenset()


def _parse_address(item: object, index: int) -> Address:
    """One address, never a network or a name. IPv4-mapped IPv6 folds to IPv4."""
    where = f"'known_ips[{index}]' in [{_SECTION}]"
    if not isinstance(item, str):
        raise ConfigError(f"{where} must be a string, got {type(item).__name__}")
    try:
        address = ipaddress.ip_address(item)
    except ValueError:
        raise ConfigError(
            f"{where} must be one IP address (not a network or hostname), got {item!r}"
        ) from None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def parse_security_watch_config(section: dict[str, Any]) -> SecurityWatchConfig:
    """Parse the raw [security_watch] table. Every watcher is named explicitly:
    enabling the Integration never turns one on by default."""
    enabled = require_key(section, "enabled", bool, _SECTION)
    ssh_logins = require_key(section, "ssh_logins", bool, _SECTION)
    raw_ips = optional_key(section, "known_ips", list, [], _SECTION)
    known_ips = frozenset(_parse_address(item, i) for i, item in enumerate(raw_ips))
    return SecurityWatchConfig(
        enabled=enabled, ssh_logins=ssh_logins, known_ips=known_ips
    )
