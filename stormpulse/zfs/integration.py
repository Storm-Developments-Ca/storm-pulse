"""zfs as a built-in Integration (CORE-013): config, the boot gate and the pool read.
Off unless [zfs] enables it; the manifest import fires the registration."""

from __future__ import annotations

from stormpulse.integrations import Integration, register_integration
from stormpulse.zfs.config import ZfsConfig, parse_zfs_config
from stormpulse.zfs.preconditions import run_preconditions
from stormpulse.zfs.state import ZfsState
from stormpulse.zfs.state_reader import ZfsStateReader
from stormpulse.zfs.wire_shape import zfs_wire_shape


def _enabled(config: ZfsConfig) -> bool:
    return config.enabled


# One reader per process, so its 300 s clock survives reconnects. Read as a
# module global at call time, so a test can swap it.
_state_reader = ZfsStateReader()


def _collect_state(config: ZfsConfig) -> ZfsState | None:
    return _state_reader.collect(config)


def _collect_state_fresh(config: ZfsConfig) -> ZfsState | None:
    return _state_reader.collect_fresh(config)


ZFS_INTEGRATION = Integration(
    id="zfs",
    parse_config=parse_zfs_config,
    enabled=_enabled,
    preconditions=run_preconditions,
    collect_state=_collect_state,
    collect_state_fresh=_collect_state_fresh,
    wire_shape=zfs_wire_shape,
    no_components_reason=(
        "reads pool state, not a daemon it fronts; the zfs userland arrives "
        "in the dpkg source package report"
    ),
    declared_config={"enabled": True},
)

register_integration(ZFS_INTEGRATION)
