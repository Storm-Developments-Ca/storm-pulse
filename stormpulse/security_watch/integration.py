"""security_watch as a built-in Integration (CORE-014): config, the boot gate and
the journal read. Off unless [security_watch] enables it and names a watcher; the
manifest import fires the registration."""

from __future__ import annotations

from stormpulse.integrations import Integration, register_integration
from stormpulse.security_watch.config import (
    SecurityWatchConfig,
    parse_security_watch_config,
)
from stormpulse.security_watch.preconditions import run_preconditions
from stormpulse.security_watch.state import SecurityWatchState
from stormpulse.security_watch.state_reader import SecurityWatchStateReader
from stormpulse.security_watch.wire_shape import security_watch_wire_shape


def _enabled(config: SecurityWatchConfig) -> bool:
    return config.enabled and config.ssh_logins


# One reader per process, so the open hour and cursor survive reconnects. Read
# as a module global at call time, so a test can swap it.
_state_reader = SecurityWatchStateReader()


def _collect_state(config: SecurityWatchConfig) -> SecurityWatchState:
    return _state_reader.collect(config)


def _collect_state_fresh(config: SecurityWatchConfig) -> SecurityWatchState | None:
    return _state_reader.collect_fresh(config)


SECURITY_WATCH_INTEGRATION = Integration(
    id="security_watch",
    parse_config=parse_security_watch_config,
    enabled=_enabled,
    preconditions=run_preconditions,
    collect_state=_collect_state,
    collect_state_fresh=_collect_state_fresh,
    wire_shape=security_watch_wire_shape,
    no_components_reason=(
        "reads sshd's journal, not a daemon it fronts; openssh arrives in "
        "the dpkg source package report"
    ),
    declared_config={"enabled": True, "ssh_logins": True},
)

register_integration(SECURITY_WATCH_INTEGRATION)
