"""ZFS for the host half: one ``zpool iostat`` for every pool Garage sits on, read as
pool-level write latency and throughput, beside the pool's worst member disk.

Pure: ``host_disks`` runs the command and passes its text in.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

from stormpulse.garage import histograms
from stormpulse.garage.host_disks_parse import (
    SECTOR_BYTES,
    DiskCounters,
    disk_rates,
    per_second,
    whole_disk,
)
from stormpulse.garage.writes_blocks import GarageDiskMember, GarageStorage


@dataclass(frozen=True, slots=True)
class PoolHistogram:
    write_buckets: tuple[tuple[int, int], ...]
    leaves: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PoolCounters:
    """One ZFS pool: its write latency histogram, what its leaf devices read and
    wrote (each mirror copy counted, as zpool iostat's pool row counts them), and
    the whole disks under them."""

    name: str
    # (bucket upper bound in ns, count in that bucket), ascending: total_wait write.
    write_buckets: tuple[tuple[int, int], ...]
    sectors_written: int
    members: tuple[DiskCounters, ...]
    writes: int
    reads: int
    sectors_read: int


def zpool_argv(binary: str, pools: Iterable[str]) -> list[str]:
    """Raw cumulative histograms since import, scripted, leaves as real /dev paths."""
    return [binary, "iostat", "-w", "-H", "-p", "-v", "-L", "-P", *pools]


def parse_zpool_histograms(text: str, pools: Iterable[str]) -> dict[str, PoolHistogram]:
    """``zpool_argv``'s output, run once with no interval.

    Each vdev prints its name alone on a line, then one row per latency bucket: the
    bucket's upper bound in ns, then counts since import, total_wait write third
    (OpenZFS cmd/zpool/zpool_main.c print_iostat_histo). Leaves print as real
    /dev paths, partition kept; interior vdevs (mirror-0) carry no slash."""
    wanted = set(pools)
    found: dict[str, tuple[list[tuple[int, int]], list[str]]] = {}
    pool: str | None = None
    vdev: str | None = None
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) == 1 and fields[0].strip():
            vdev = fields[0].strip()
            pool = vdev if vdev in wanted else pool
            _start_vdev(found, pool, vdev)
        elif pool is not None and vdev == pool:
            row = _bucket(fields)
            if row is not None:
                found[pool][0].append(row)
    return {
        name: PoolHistogram(tuple(buckets), tuple(leaves))
        for name, (buckets, leaves) in found.items()
    }


def _start_vdev(
    found: dict[str, tuple[list[tuple[int, int]], list[str]]],
    pool: str | None,
    vdev: str,
) -> None:
    """A pool's own name opens its entry; a /dev leaf under it joins its leaves."""
    if vdev == pool:
        found[pool] = ([], [])
    elif pool is not None and vdev.startswith("/"):
        found[pool][1].append(PurePosixPath(vdev).name)


def _bucket(fields: list[str]) -> tuple[int, int] | None:
    """(upper bound in ns, total_wait write count), or None for a row that is not one."""
    try:
        return int(fields[0]), int(fields[2])
    except (IndexError, ValueError):
        return None


def pool_counters(
    name: str, histogram: PoolHistogram, rows: Mapping[str, DiskCounters]
) -> PoolCounters:
    """A pool's counters: ops and sectors from its leaves' own rows (so two pools on
    one drive stay apart), members as whole disks."""
    leaves = [rows[leaf] for leaf in histogram.leaves if leaf in rows]
    members: dict[str, DiskCounters] = {}
    for leaf in leaves:
        disk = whole_disk(rows, leaf.name)
        if disk is not None:
            members.setdefault(disk.name, disk)
    return PoolCounters(
        name=name,
        write_buckets=histogram.write_buckets,
        sectors_written=sum(leaf.sectors_written for leaf in leaves),
        members=tuple(members.values()),
        writes=sum(leaf.writes for leaf in leaves),
        reads=sum(leaf.reads for leaf in leaves),
        sectors_read=sum(leaf.sectors_read for leaf in leaves),
    )


def pool_rates(a: PoolCounters, b: PoolCounters, elapsed: float) -> GarageStorage:
    """The pool's own latency and throughput; busy is its worst member's to carry."""
    gap = histograms.gap(a.write_buckets, b.write_buckets)
    high = histograms.quantile(gap)

    def per(x: int, y: int, unit: float = 1) -> float | None:
        # No leaf row found on either side: nothing was counted, so no rate.
        if not (a.members and b.members):
            return None
        return per_second(x, y, elapsed, unit)

    return GarageStorage(
        name=b.name,
        kind="zfs",
        write_mean_ms=_midpoint_mean_ms(gap),
        write_high_ms=None if high is None else (high + 1) / 1e6,
        busy_percent=None,
        bytes_written_per_second=per(
            a.sectors_written, b.sectors_written, SECTOR_BYTES
        ),
        writes_per_second=per(a.writes, b.writes),
        reads_per_second=per(a.reads, b.reads),
        bytes_read_per_second=per(a.sectors_read, b.sectors_read, SECTOR_BYTES),
        worst_member=_worst_member(a.members, b.members, elapsed),
    )


def _midpoint_mean_ms(gap: histograms.Buckets | None) -> float | None:
    """Each power-of-two bucket at its midpoint, as zpool iostat -l averages
    (single_histo_average); the printed bound is one below the power of two."""
    total = sum(n for _, n in gap or ())
    if not gap or total == 0:
        return None
    return sum(n * (le + 1) * 0.75 for le, n in gap) / total / 1e6


def _worst_member(
    a: tuple[DiskCounters, ...], b: tuple[DiskCounters, ...], elapsed: float
) -> GarageDiskMember | None:
    """The member disk with the slowest writes, busiest first on a tie."""
    before = {d.name: d for d in a}
    members = [disk_rates(before[d.name], d, elapsed) for d in b if d.name in before]
    if not members:
        return None

    def slowness(m: GarageDiskMember) -> tuple[float, float]:
        mean, busy = m.write_mean_ms, m.busy_percent
        return (-1.0 if mean is None else mean, -1.0 if busy is None else busy)

    return max(members, key=slowness)
