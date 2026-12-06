"""The host half's pure pieces: garage.toml's dirs, docker's mounts, ``/proc`` text,
the device under a directory, and one disk's rates between two readings.

Nothing here reads a file or runs a command; ``host_disks`` does, and passes the text in.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from stormpulse.garage.writes_blocks import GarageDiskMember

# /proc/diskstats counts 512-byte sectors whatever the device's own sector size.
SECTOR_BYTES = 512

Role = Literal["data", "metadata"]
Reason = Literal[
    "not_set",
    "multiple_data_dirs",
    "unreadable",
    "bad_body",
    "docker_failed",
    "timeout",
    "not_mounted",
    "unknown_filesystem",
    "unsupported",
    "zpool_missing",
    "zpool_failed",
]


@dataclass(frozen=True, slots=True)
class DiskCounters:
    """One ``/proc/diskstats`` row, raw and cumulative."""

    name: str
    major: int
    minor: int
    writes: int
    write_ms: int
    sectors_written: int
    io_ticks_ms: int
    reads: int
    sectors_read: int


@dataclass(frozen=True, slots=True)
class ZfsDataset:
    """A directory on ZFS: the pool is what the numbers are read for."""

    pool: str


def parse_storage_dirs(raw: Mapping[str, object]) -> dict[Role, PurePosixPath | Reason]:
    """garage.toml's ``data_dir`` and ``metadata_dir``, container paths (garage
    src/util/config.rs:14-17, :162-180). A list ``data_dir`` keeps its writable
    entries; more than one is reported as ``multiple_data_dirs``, never picked."""
    data = raw.get("data_dir")
    found: PurePosixPath | Reason
    if isinstance(data, list):
        writable = [
            d.get("path")
            for d in data
            if isinstance(d, dict) and d.get("read_only") is not True
        ]
        found = (
            _dir_or_reason(writable[0])
            if len(writable) == 1
            else ("multiple_data_dirs" if writable else "not_set")
        )
    else:
        found = _dir_or_reason(data)
    return {"data": found, "metadata": _dir_or_reason(raw.get("metadata_dir"))}


def _dir_or_reason(value: object) -> PurePosixPath | Reason:
    if value is None:
        return "not_set"
    if isinstance(value, str) and value.startswith("/"):
        return PurePosixPath(value)
    return "bad_body"


def parse_docker_mounts(text: str) -> list[tuple[str, str]] | Reason:
    """``docker inspect --format '{{json .Mounts}}'``: (destination, source) pairs."""
    try:
        mounts = json.loads(text)
    except json.JSONDecodeError:
        return "bad_body"
    if not isinstance(mounts, list):
        return "bad_body"
    return [
        (m["Destination"], m["Source"])
        for m in mounts
        if isinstance(m, dict)
        and isinstance(m.get("Destination"), str)
        and isinstance(m.get("Source"), str)
        and m["Source"]
    ]


def host_path(
    mounts: Iterable[tuple[str, str]], inside: PurePosixPath
) -> Path | Reason:
    """The host path behind container path *inside*: the deepest mount holding it."""
    best: tuple[PurePosixPath, str] | None = None
    for dest, source in mounts:
        d = PurePosixPath(dest)
        deeper = best is None or len(d.parts) > len(best[0].parts)
        if inside.is_relative_to(d) and deeper:
            best = (d, source)
    if best is None:
        return "not_mounted"
    return Path(best[1]) / inside.relative_to(best[0])


def parse_pressure(text: str) -> tuple[float, float] | Reason:
    """``/proc/pressure/io``'s ``full`` line: (avg10, avg60)."""
    for line in text.splitlines():
        fields = line.split()
        if fields[:1] != ["full"]:
            continue
        values = dict(f.split("=", 1) for f in fields[1:] if "=" in f)
        try:
            return float(values["avg10"]), float(values["avg60"])
        except (KeyError, ValueError):
            return "bad_body"
    return "bad_body"


def parse_diskstats(text: str) -> dict[str, DiskCounters]:
    """Rows by device name. Fields per the kernel's Documentation/admin-guide/iostats.rst:
    after major, minor and name, field 1 reads completed, 3 sectors read, 5 writes
    completed, 7 sectors written, 8 ms writing, 10 ms doing IO."""
    rows: dict[str, DiskCounters] = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) < 14:
            continue
        try:
            rows[f[2]] = DiskCounters(
                name=f[2],
                major=int(f[0]),
                minor=int(f[1]),
                writes=int(f[7]),
                write_ms=int(f[10]),
                sectors_written=int(f[9]),
                io_ticks_ms=int(f[12]),
                reads=int(f[3]),
                sectors_read=int(f[5]),
            )
        except ValueError:
            continue
    return rows


def whole_disk(rows: Mapping[str, DiskCounters], name: str) -> DiskCounters | None:
    """The whole disk a partition sits on (sda1 to sda, nvme0n1p2 to nvme0n1); any
    other device, dm-N and md included, is its own row."""
    row = rows.get(name)
    if row is None:
        return None
    stem = name.rstrip("0123456789")
    if stem != name:
        if stem.endswith("p") and stem[-2:-1].isdigit():
            stem = stem[:-1]
        if stem in rows:
            return rows[stem]
    return row


def resolve_storage(
    mountinfo: str, diskstats: str, stat: os.stat_result
) -> DiskCounters | ZfsDataset | Reason:
    """The device or pool behind a directory, from its ``st_dev``: mountinfo names the
    filesystem, diskstats the row. A partition reports its whole disk."""
    major, minor = os.major(stat.st_dev), os.minor(stat.st_dev)
    mount = next((m for m in _mounts(mountinfo) if m[0] == (major, minor)), None)
    if mount is not None and mount[1] == "zfs":
        return ZfsDataset(pool=mount[2].split("/", 1)[0])
    rows = parse_diskstats(diskstats)
    own = next(
        (r.name for r in rows.values() if (r.major, r.minor) == (major, minor)), None
    )
    disk = whole_disk(rows, own) if own else None
    return disk if disk is not None else "unknown_filesystem"


def _mounts(mountinfo: str) -> Iterable[tuple[tuple[int, int], str, str]]:
    """((major, minor), fstype, source) per line of proc_pid_mountinfo(5)."""
    for line in mountinfo.splitlines():
        head, sep, tail = line.partition(" - ")
        fields, rest = head.split(), tail.split()
        if not sep or len(fields) < 3 or len(rest) < 2:
            continue
        maj, _, mnr = fields[2].partition(":")
        if maj.isdigit() and mnr.isdigit():
            yield (int(maj), int(mnr)), rest[0], rest[1]


def disk_rates(a: DiskCounters, b: DiskCounters, elapsed: float) -> GarageDiskMember:
    """Mean write latency and busy percent over *elapsed* real seconds."""
    writes = b.writes - a.writes
    waited = b.write_ms - a.write_ms
    ticks = b.io_ticks_ms - a.io_ticks_ms
    return GarageDiskMember(
        name=b.name,
        write_mean_ms=waited / writes if writes > 0 and waited >= 0 else None,
        busy_percent=min(100.0, ticks / (elapsed * 10.0)) if ticks >= 0 else None,
    )


def per_second(x: int, y: int, elapsed: float, unit: float) -> float | None:
    """A cumulative counter's rate; None when it went back."""
    return (y - x) * unit / elapsed if y >= x else None
