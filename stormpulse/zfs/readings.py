"""One ``pool_reading`` per pool per poll (CORE-013 d3, d4). Names pools and
devices only: the files ZFS lists under permanent errors leave as a count."""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from stormpulse import events
from stormpulse.zfs.state import ZfsPool, ZfsState, ZfsVdev

_SOURCE = "zfs"
_KIND = "pool_reading"
BAD_DEVICE_CAP = 16
# A spare in these states has failed; AVAIL and INUSE are healthy (CORE-013 d4).
_FAILED_SPARE_STATES = frozenset({"FAULTED", "UNAVAIL", "REMOVED"})

events.declare_event(
    _SOURCE,
    _KIND,
    {
        "pool",
        "state",
        "data_errors",
        "read_errors",
        "write_errors",
        "checksum_errors",
        "scan_function",
        "scan_state",
        "bad_devices",
        "bad_devices_more",
    },
)


def _tree(vdevs: Iterable[ZfsVdev]) -> Iterator[ZfsVdev]:
    for vdev in vdevs:
        yield vdev
        yield from _tree(vdev.children)


def _counts(vdev: ZfsVdev) -> tuple[int, int, int]:
    return (
        vdev.read_errors or 0,
        vdev.write_errors or 0,
        vdev.checksum_errors or 0,
    )


def bad_devices(pool: ZfsPool) -> list[str]:
    """Every data or log vdev not ``ONLINE`` or with a count, then every failed
    spare, as ZFS names them, uncapped."""
    data = [
        v.name
        for v in _tree((*pool.vdevs, *pool.logs))
        if v.state != "ONLINE" or any(_counts(v))
    ]
    spares = [v.name for v in pool.spares if v.state in _FAILED_SPARE_STATES]
    return data + spares


def _sums(pool: ZfsPool) -> tuple[int, int, int]:
    read = write = checksum = 0
    for vdev in _tree((*pool.vdevs, *pool.logs)):
        r, w, c = _counts(vdev)
        read, write, checksum = read + r, write + w, checksum + c
    return read, write, checksum


def emit_readings(state: ZfsState) -> None:
    """Emit one reading per pool. Sums cover data and log vdevs: an in-use
    spare already sits in that tree, so the spares list would count it twice."""
    for pool in state.pools:
        read, write, checksum = _sums(pool)
        bad = bad_devices(pool)
        events.emit(
            _KIND,
            source=_SOURCE,
            pool=pool.name,
            state=pool.state,
            data_errors=pool.error_count,
            read_errors=read,
            write_errors=write,
            checksum_errors=checksum,
            scan_function=pool.scan.function if pool.scan else None,
            scan_state=pool.scan.state if pool.scan else None,
            bad_devices=bad[:BAD_DEVICE_CAP],
            bad_devices_more=max(len(bad) - BAD_DEVICE_CAP, 0),
        )
