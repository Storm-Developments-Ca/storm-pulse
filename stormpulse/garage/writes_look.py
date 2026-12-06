"""One look: a writes reading's Garage half and host half, taken together (CORE-016).

``Looker`` takes looks for the table, ``health`` and the sampler alike. ``Look.since``
is the one place two looks become a ``GarageWrites``: what the table prints, ``health``
judges and the wire carries.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from stormpulse.garage.config import GarageConfig
from stormpulse.garage.host_disks import (
    HostReading,
    StoragePaths,
    find_storage,
    host_rates,
    take_host_reading,
)
from stormpulse.garage.writes import WritesReading, merkle_state, rates, take_reading
from stormpulse.garage.writes_blocks import GarageWrites, GarageWritesFailure

# docker may answer next time; a garage.toml answer will not change by asking again.
_RETRY_FIND = frozenset({"docker_failed", "timeout"})

_REMEDIES: dict[str, str] = {
    "not_configured": "set [garage] admin_url and admin_token_file (stormpulse garage init)",
    "forbidden": "check the admin token; /metrics wants garage.toml's metrics_token if set",
    "unreadable": "make garage.toml at [garage] config_path, and the data and metadata dirs, readable by the agent",
    "docker_failed": "check [garage] docker_binary and container_name, and that the agent can reach docker",
    "zpool_missing": "install the ZFS utilities, or set [garage] zpool_binary to where zpool is",
}


def remedy(reason: str) -> str:
    """What fixes *reason*, from either half, or "" when nothing the operator sets does."""
    return _REMEDIES.get(reason, "")


@dataclass(frozen=True, slots=True)
class Look:
    garage: WritesReading
    host: HostReading
    took_ms: int

    @property
    def failed(self) -> tuple[GarageWritesFailure, ...]:
        """Every part that came back empty, Garage's first."""
        return (*self.garage.failed, *self.host.failed)

    def nothing_read(self) -> bool:
        """True when every part of both halves came back empty: no reading at all."""
        g, h = self.garage, self.host
        return (
            g.stats is None
            and g.busy_workers is None
            and g.counters is None
            and g.merkle_disabled is None
            and h.io_full_avg10 is None
            and h.data is None
            and h.metadata is None
        )

    def reasons(self) -> str:
        """The failed parts' reason words, once each, sorted."""
        return ", ".join(sorted({f.reason for f in self.failed}))

    def since(self, previous: Look | None) -> GarageWrites:
        """This look as a reading, its rates against *previous* (None on the first).
        Device and pool names only: the host paths stay in ``StoragePaths``."""
        g, h = self.garage, self.host
        data, metadata = host_rates(previous.host, h) if previous else (None, None)
        return GarageWrites(
            taken_at=g.taken_at,
            took_ms=self.took_ms,
            service=rates(previous.garage, g) if previous else None,
            stats=g.stats,
            merkle_state=merkle_state(previous.garage if previous else None, g),
            merkle_disabled=g.merkle_disabled,
            busy_workers=g.busy_workers,
            busy_worker_names=g.busy_worker_names,
            io_full_avg10=h.io_full_avg10,
            io_full_avg60=h.io_full_avg60,
            data=data,
            metadata=metadata,
            failed=self.failed,
        )


class Looker:
    """Takes looks, finding the host paths once and again only while docker may answer."""

    def __init__(
        self,
        *,
        take_garage: Callable[[GarageConfig], WritesReading] = take_reading,
        take_host: Callable[[StoragePaths, str], HostReading] = take_host_reading,
        find: Callable[[GarageConfig], StoragePaths] = find_storage,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._take_garage = take_garage
        self._take_host = take_host
        self._find = find
        self._clock = clock
        self._paths: StoragePaths | None = None

    def look(self, config: GarageConfig) -> Look:
        start = self._clock()
        if self._paths is None or any(
            f.reason in _RETRY_FIND for f in self._paths.failed
        ):
            self._paths = self._find(config)
        garage = self._take_garage(config)
        host = self._take_host(self._paths, config.zpool_binary)
        return Look(garage, host, int((self._clock() - start) * 1000))
