"""The blocks of a writes reading (CORE-016): what both halves of the reader produce
and the wire carries as ``GarageState.writes``, one class each, no copies.

Every attribute is wire interface (``wire_shape.py``). Closed words travel as plain
strings; device and pool names only, never a path.
"""

from __future__ import annotations

from dataclasses import dataclass

# Per call a reading makes: an admin request, docker inspect, zpool iostat.
TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class GarageWritesFailure:
    """A part of the reading that came back empty, and the closed word for why."""

    part: str
    reason: str


@dataclass(frozen=True, slots=True)
class GarageNodeStats:
    """``GetNodeStatistics`` for the local node, table counts summed over every table."""

    items: int
    merkle_queue: int
    insert_queue: int
    gc_queue: int
    resync_queue: int
    resync_errors: int


@dataclass(frozen=True, slots=True)
class GarageWriteService:
    """S3 and storage-engine service between two readings, over the real time between
    them. A latency is None when no request finished in the gap, never 0 ms; any
    number is None when its counter went backwards (Garage restarted)."""

    elapsed_seconds: float
    s3_writes_per_minute: float | None
    s3_write_errors_per_minute: float | None
    s3_write_mean_ms: float | None
    s3_write_high_ms: float | None
    bytes_written_per_second: float | None
    block_write_mean_ms: float | None
    block_write_high_ms: float | None
    metadata_write_mean_ms: float | None
    metadata_write_high_ms: float | None


@dataclass(frozen=True, slots=True)
class GarageDiskMember:
    """One whole disk's writes over the gap: a device, or the slowest under a pool."""

    name: str
    write_mean_ms: float | None
    busy_percent: float | None


@dataclass(frozen=True, slots=True)
class GarageStorage:
    """Where data or metadata lives, by device or pool name, and its IO over the
    gap. ``kind`` is ``device`` or ``zfs``; a pool's busy is its worst member's, its
    ops and bytes its leaf devices' (each mirror copy counted, as zpool iostat does)."""

    name: str
    kind: str
    write_mean_ms: float | None
    write_high_ms: float | None
    busy_percent: float | None
    bytes_written_per_second: float | None
    writes_per_second: float | None
    reads_per_second: float | None
    bytes_read_per_second: float | None
    worst_member: GarageDiskMember | None


@dataclass(frozen=True, slots=True)
class GarageWrites:
    """The latest writes reading: service first, then queue levels, then the host.
    Rates are against the previous reading and None on the first; numbers, never a
    verdict. ``merkle_state`` is ``disabled``, ``empty``, ``draining``, ``stalled`` or ``accumulating``.
    ``busy_worker_names`` are Garage's own worker titles, at most 8, empty when unread."""

    taken_at: str
    took_ms: int
    service: GarageWriteService | None
    stats: GarageNodeStats | None
    merkle_state: str | None
    merkle_disabled: bool | None
    busy_workers: int | None
    busy_worker_names: tuple[str, ...]
    io_full_avg10: float | None
    io_full_avg60: float | None
    data: GarageStorage | None
    metadata: GarageStorage | None
    failed: tuple[GarageWritesFailure, ...] = ()
