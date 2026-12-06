"""The host half of a writes reading: where Garage's data and metadata live, and how
those disks are doing. ``find_storage`` maps garage.toml's container paths to host
paths with one ``docker inspect``; ``take_host_reading`` reads ``/proc`` and, on ZFS,
one ``zpool iostat``. Counters stay raw; ``host_rates`` turns two readings into rates.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from stormpulse.garage.config import GarageConfig, read_garage_toml
from stormpulse.garage.host_disks_parse import (
    SECTOR_BYTES,
    DiskCounters,
    Reason,
    Role,
    ZfsDataset,
    disk_rates,
    host_path,
    parse_diskstats,
    parse_docker_mounts,
    parse_pressure,
    parse_storage_dirs,
    per_second,
    resolve_storage,
)
from stormpulse.garage.host_disks_zfs import (
    PoolCounters,
    PoolHistogram,
    parse_zpool_histograms,
    pool_counters,
    pool_rates,
    zpool_argv,
)
from stormpulse.garage.writes_blocks import (
    TIMEOUT_SECONDS,
    GarageStorage,
    GarageWritesFailure,
)

Storage = DiskCounters | PoolCounters
_ROLES: tuple[Role, ...] = ("data", "metadata")


@dataclass(frozen=True, slots=True)
class StoragePaths:
    """Garage's data and metadata dirs as host paths; None names its reason in ``failed``."""

    data: Path | None
    metadata: Path | None
    failed: tuple[GarageWritesFailure, ...] = ()

    def where(self, role: Role) -> Path | None:
        return self.data if role == "data" else self.metadata


@dataclass(frozen=True, slots=True)
class HostReading:
    """One look at the host. A part that failed is None and named in ``failed``."""

    monotonic: float
    io_full_avg10: float | None
    io_full_avg60: float | None
    data: Storage | None
    metadata: Storage | None
    failed: tuple[GarageWritesFailure, ...] = ()

    def reason(self, part: str) -> str | None:
        """Why *part* is None, or None when it was read."""
        return next((f.reason for f in self.failed if f.part == part), None)


# ---- rates: between two readings, never inside one ----


def host_rates(
    before: HostReading, after: HostReading
) -> tuple[GarageStorage | None, GarageStorage | None]:
    """(data, metadata) rates over the real time between the two readings'
    diskstats; both None when no time passed."""
    elapsed = after.monotonic - before.monotonic
    if elapsed <= 0:
        return None, None
    return (
        storage_rates(before.data, after.data, elapsed),
        storage_rates(before.metadata, after.metadata, elapsed),
    )


def storage_rates(
    a: Storage | None, b: Storage | None, elapsed: float
) -> GarageStorage | None:
    """None when either side is missing or the device or pool changed between them."""
    if isinstance(a, PoolCounters) and isinstance(b, PoolCounters) and a.name == b.name:
        return pool_rates(a, b, elapsed)
    if not (
        isinstance(a, DiskCounters) and isinstance(b, DiskCounters) and a.name == b.name
    ):
        return None
    disk = disk_rates(a, b, elapsed)
    return GarageStorage(
        name=b.name,
        kind="device",
        write_mean_ms=disk.write_mean_ms,
        write_high_ms=None,
        busy_percent=disk.busy_percent,
        bytes_written_per_second=per_second(
            a.sectors_written, b.sectors_written, elapsed, SECTOR_BYTES
        ),
        writes_per_second=per_second(a.writes, b.writes, elapsed, 1),
        reads_per_second=per_second(a.reads, b.reads, elapsed, 1),
        bytes_read_per_second=per_second(
            a.sectors_read, b.sectors_read, elapsed, SECTOR_BYTES
        ),
        worst_member=None,
    )


# ---- fetch: every part returns its value or its closed reason word ----


def find_storage(
    config: GarageConfig, *, timeout: float = TIMEOUT_SECONDS
) -> StoragePaths:
    """Garage's data and metadata dirs on the host: garage.toml for the container
    paths, one ``docker inspect`` for the mounts. Never raises."""
    toml = read_garage_toml(config.config_path)
    if isinstance(toml, str):
        both = tuple(GarageWritesFailure(role, toml) for role in _ROLES)
        return StoragePaths(None, None, both)
    dirs = parse_storage_dirs(toml)
    mounts: list[tuple[str, str]] | Reason = []
    if any(isinstance(d, PurePosixPath) for d in dirs.values()):
        mounts = _run(
            _docker_argv(config), timeout, "docker_failed", parse_docker_mounts
        )
    found: dict[Role, Path | None] = {"data": None, "metadata": None}
    failed: list[GarageWritesFailure] = []
    for role, where in dirs.items():
        got = _host_dir(where, mounts)
        if isinstance(got, Path):
            found[role] = got
        else:
            failed.append(GarageWritesFailure(role, got))
    return StoragePaths(found["data"], found["metadata"], tuple(failed))


def _host_dir(
    where: PurePosixPath | Reason, mounts: list[tuple[str, str]] | Reason
) -> Path | Reason:
    if not isinstance(where, PurePosixPath):
        return where
    return mounts if isinstance(mounts, str) else host_path(mounts, where)


def _docker_argv(config: GarageConfig) -> list[str]:
    return [
        config.docker_binary,
        "inspect",
        "--type",
        "container",
        "--format",
        "{{json .Mounts}}",
        config.container_name,
    ]


def take_host_reading(
    paths: StoragePaths,
    zpool_binary: str,
    *,
    timeout: float = TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    proc: Path = Path("/proc"),
) -> HostReading:
    """Read pressure, diskstats and, for a dir on ZFS, one ``zpool iostat`` for every
    pool at once. Each part that fails is None with its reason. Never raises."""
    failed = list(paths.failed)
    pressure = _pressure(proc)
    if isinstance(pressure, str):
        failed.append(GarageWritesFailure("pressure", pressure))
    before = clock()
    diskstats = _read_or_none(proc / "diskstats")
    monotonic = (before + clock()) / 2
    mountinfo = _read_or_none(proc / "self" / "mountinfo")
    located = {
        role: _locate(where, mountinfo, diskstats)
        for role in _ROLES
        if (where := paths.where(role)) is not None
    }
    pools = sorted({z.pool for z in located.values() if isinstance(z, ZfsDataset)})
    histograms = _zpool_histograms(zpool_binary, pools, timeout) if pools else {}
    rows = parse_diskstats(diskstats or "")
    storage: dict[Role, Storage] = {}
    for role, got in located.items():
        counters = _counters(got, histograms, rows)
        if isinstance(counters, str):
            failed.append(GarageWritesFailure(role, counters))
        else:
            storage[role] = counters
    avg10, avg60 = (None, None) if isinstance(pressure, str) else pressure
    return HostReading(
        monotonic=monotonic,
        io_full_avg10=avg10,
        io_full_avg60=avg60,
        data=storage.get("data"),
        metadata=storage.get("metadata"),
        failed=tuple(failed),
    )


def _pressure(proc: Path) -> tuple[float, float] | Reason:
    """``unsupported`` when the kernel has no pressure file, else ``unreadable``."""
    try:
        return parse_pressure((proc / "pressure" / "io").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "unsupported"
    except OSError:
        return "unreadable"


def _locate(
    where: Path, mountinfo: str | None, diskstats: str | None
) -> DiskCounters | ZfsDataset | Reason:
    """The device or dataset under *where*."""
    if mountinfo is None or diskstats is None:
        return "unreadable"
    try:
        return resolve_storage(mountinfo, diskstats, os.stat(where))
    except OSError:
        return "unreadable"


def _counters(
    got: DiskCounters | ZfsDataset | Reason,
    histograms: dict[str, PoolHistogram] | Reason,
    rows: dict[str, DiskCounters],
) -> Storage | Reason:
    """A device as it is; a dataset swapped for its pool's counters."""
    if not isinstance(got, ZfsDataset):
        return got
    if isinstance(histograms, str):
        return histograms
    if got.pool not in histograms:
        return "zpool_failed"
    return pool_counters(got.pool, histograms[got.pool], rows)


def _zpool_histograms(
    binary: str, pools: list[str], timeout: float
) -> dict[str, PoolHistogram] | Reason:
    if not Path(binary).is_file():
        return "zpool_missing"
    return _run(
        zpool_argv(binary, pools),
        timeout,
        "zpool_failed",
        lambda out: parse_zpool_histograms(out, pools),
    )


def _run[T](
    argv: list[str],
    timeout: float,
    on_error: Reason,
    parse: Callable[[str], T | Reason],
) -> T | Reason:
    """*parse* over the stdout of a zero exit. No shell; ``timeout`` or *on_error*."""
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return on_error
    return parse(proc.stdout) if proc.returncode == 0 else on_error


def _read_or_none(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None
