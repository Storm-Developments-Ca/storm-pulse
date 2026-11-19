"""rclone as a stateless Integration (CORE-005): config, preconditions, commands
and the version the precondition read. No state, no discovery, no detection, no
enrichers - it drives a binary, not a resident system; the manifest import fires it."""

from __future__ import annotations

from stormpulse.integrations import Integration, register_integration
from stormpulse.rclone.commands import build_rclone_specs
from stormpulse.rclone.config import RcloneConfig, parse_rclone_config
from stormpulse.rclone.preconditions import held_version, run_preconditions
from stormpulse.sdk import SdkComponent


def _enabled(config: RcloneConfig) -> bool:
    return config.enabled


def _preconditions(config: RcloneConfig) -> str | None:
    return run_preconditions(config)


def _components(_config: RcloneConfig, _state: object) -> tuple[SdkComponent, ...]:
    """The version ``check_rclone_binary`` held at its last run (agent start or
    doctor); nothing before a run or after a failed one. Reads, never probes."""
    version = held_version()
    return () if version is None else (SdkComponent("rclone", version, ""),)


RCLONE_INTEGRATION = Integration(
    id="rclone",
    parse_config=parse_rclone_config,
    enabled=_enabled,
    preconditions=_preconditions,
    specs=build_rclone_specs,
    declared_config={"enabled": True},
    components=_components,
)

register_integration(RCLONE_INTEGRATION)
