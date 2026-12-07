"""``stormpulse garage writes``: writes readings as a table, one row per reading.

Each row's rates are against the reading before it, over the real time between
them; the first row's pair is taken ``PAIR_GAP_SECONDS`` apart. Columns that do not
fit the terminal leave in ``DROP_ORDER``, unjudged numbers first.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TextIO

from stormpulse.garage.config import GarageConfig
from stormpulse.garage.writes import DeleteLoad, delete_load
from stormpulse.garage.writes_blocks import (
    GarageNodeStats,
    GarageStorage,
    GarageWrites,
    GarageWriteService,
)
from stormpulse.garage.writes_look import Look, Looker

PAIR_GAP_SECONDS = 1.0
HEADER_EVERY = 20
# gc and resync lengths are schedules, workers a hint; p95 and io10 have a sibling
# column; the insert queue goes last.
DROP_ORDER = ("gc", "rsync", "wrk", "p95", "io10", "insq")
# --storage: a device has no p95; reads leave before writes, data's before metadata's.
STORAGE_DROP_ORDER = ("dp95", "mp95", "io10", "drMB", "mrMB", "dr/s", "mr/s")
# --deletes: hints leave first, the delete rate and its cost never.
DELETES_DROP_ORDER = ("wrk", "io10", "insq", "rs/m", "rsync")

LEGEND = """\
columns, service first:
  s3ms p95  S3 write latency, mean and 95th percentile (PutObject, UploadPart, ...)
  MB/s      block bytes written per second
  mdms      metadata write latency (table puts), mean
  io10 io60 /proc/pressure/io full avg10 and avg60
  data d%   data storage write latency and busy percent
  meta m%   metadata storage write latency and busy percent
            (on ZFS: the pool's latency, the worst member disk's busy)
  merkle    Merkle queue: disabled, empty, draining, stalled or accumulating
  mklq insq Merkle and insert queue lengths
  gc rsync  GC todo and resync queue lengths (schedules, not backlog)
  errs wrk  blocks with resync errors, busy workers (named under the row
            when the set changes)
  -         that part could not be read

columns with --storage, d for the data storage and m for metadata:
  w/s wMB   writes completed and MB written per second
  wKB       mean size of a write in KiB (bytes written over writes completed,
            over 1024), to read against a record size
  r/s rMB   reads completed and MB read per second
  wms p95   write latency, mean and 95th percentile (p95 on ZFS only)
  %         busy percent
            (on ZFS: ops and bytes are summed over the pool's leaf devices, as
            zpool iostat's pool row is, so a mirror counts each copy; they come
            from /proc/diskstats, so block-layer merges and splits can differ
            from zpool's; latency is the pool's, busy the worst member's)

columns with --deletes, beside MB/s, mdms, io10, io60 and the queue lengths:
  del/m     delete requests answered per minute (DeleteObject and DeleteObjects;
            one DeleteObjects request can name many keys)
  gc/m rs/m GC todo and resync queue growth per minute, net of what the workers
            cleared; writes add to both too, and resync moves in steps of 1,024
  gc/del    GC todo growth per delete request: it rises with the number of
            blocks each deleted object was stored as"""


Store = Callable[[GarageWrites], GarageStorage | None]


@dataclass(frozen=True, slots=True)
class _Column:
    name: str
    width: int
    cell: Callable[[GarageWrites], str]
    # Set on a delete column: it reads the gap's delete load, not the reading.
    load: Callable[[DeleteLoad], str] | None = None


def _ms(v: float | None) -> str:
    if v is None:
        return "-"
    if v < 10:
        return f"{v:.1f}"
    return f"{v:.0f}" if v < 10_000 else f"{v / 1000:.0f}s"


def _rate(v: float | None, unit: float = 1.0) -> str:
    if v is None:
        return "-"
    v /= unit
    return f"{v:.1f}" if v < 10 else f"{v:.0f}"


def _count(n: int | None) -> str:
    if n is None:
        return "-"
    return str(n) if n < 1_000_000 else f"{n / 1e6:.1f}M"


def _pct(v: float | None) -> str:
    return "-" if v is None else f"{v:.0f}"


def _move(v: float | None) -> str:
    return "-" if v is None else f"{v:+.0f}"


def _psi(v: float | None) -> str:
    return "-" if v is None else f"{v:.1f}" if v < 99.95 else "100"


def _service[T](
    w: GarageWrites, pick: Callable[[GarageWriteService], T | None]
) -> T | None:
    return None if w.service is None else pick(w.service)


def _stats(w: GarageWrites, pick: Callable[[GarageNodeStats], int]) -> str:
    return _count(None if w.stats is None else pick(w.stats))


def _of[T](
    w: GarageWrites, store: Store, pick: Callable[[GarageStorage], T | None]
) -> T | None:
    s = store(w)
    return None if s is None else pick(s)


def _busy(s: GarageStorage) -> float | None:
    """A device's own busy; a pool has none, so its worst member's."""
    return s.worst_member.busy_percent if s.worst_member else s.busy_percent


def _write_kib(s: GarageStorage) -> float | None:
    """Mean write size over the gap in KiB; None with no writes or either rate unread."""
    if s.bytes_written_per_second is None or not s.writes_per_second:
        return None
    return s.bytes_written_per_second / s.writes_per_second / 1024


def _data(w: GarageWrites) -> GarageStorage | None:
    return w.data


def _metadata(w: GarageWrites) -> GarageStorage | None:
    return w.metadata


COLUMNS = (
    _Column("time", 8, lambda w: w.taken_at[11:19]),
    _Column("s3ms", 5, lambda w: _ms(_service(w, lambda g: g.s3_write_mean_ms))),
    _Column("p95", 5, lambda w: _ms(_service(w, lambda g: g.s3_write_high_ms))),
    _Column(
        "MB/s",
        5,
        lambda w: _rate(_service(w, lambda g: g.bytes_written_per_second), 1e6),
    ),
    _Column("mdms", 5, lambda w: _ms(_service(w, lambda g: g.metadata_write_mean_ms))),
    _Column("io10", 4, lambda w: _psi(w.io_full_avg10)),
    _Column("io60", 4, lambda w: _psi(w.io_full_avg60)),
    _Column("data", 5, lambda w: _ms(_of(w, _data, lambda s: s.write_mean_ms))),
    _Column("d%", 3, lambda w: _pct(_of(w, _data, _busy))),
    _Column("meta", 5, lambda w: _ms(_of(w, _metadata, lambda s: s.write_mean_ms))),
    _Column("m%", 3, lambda w: _pct(_of(w, _metadata, _busy))),
    _Column("merkle", 12, lambda w: w.merkle_state or "-"),
    _Column("mklq", 6, lambda w: _stats(w, lambda s: s.merkle_queue)),
    _Column("insq", 6, lambda w: _stats(w, lambda s: s.insert_queue)),
    _Column("gc", 6, lambda w: _stats(w, lambda s: s.gc_queue)),
    _Column("rsync", 6, lambda w: _stats(w, lambda s: s.resync_queue)),
    _Column("errs", 4, lambda w: _stats(w, lambda s: s.resync_errors)),
    _Column("wrk", 3, lambda w: _count(w.busy_workers)),
)


def _storage_columns(p: str, store: Store) -> tuple[_Column, ...]:
    def col[T](
        name: str,
        width: int,
        show: Callable[[T | None], str],
        pick: Callable[[GarageStorage], T | None],
    ) -> _Column:
        return _Column(f"{p}{name}", width, lambda w: show(_of(w, store, pick)))

    return (
        col("w/s", 5, _rate, lambda s: s.writes_per_second),
        col("wMB", 5, lambda v: _rate(v, 1e6), lambda s: s.bytes_written_per_second),
        col("wKB", 5, _rate, _write_kib),
        col("r/s", 5, _rate, lambda s: s.reads_per_second),
        col("rMB", 5, lambda v: _rate(v, 1e6), lambda s: s.bytes_read_per_second),
        col("wms", 5, _ms, lambda s: s.write_mean_ms),
        col("p95", 5, _ms, lambda s: s.write_high_ms),
        col("%", 3, _pct, _busy),
    )


STORAGE_COLUMNS = (
    *(c for c in COLUMNS if c.name in ("time", "io10", "io60")),
    *_storage_columns("d", _data),
    *_storage_columns("m", _metadata),
)


def _load_column(name: str, width: int, show: Callable[[DeleteLoad], str]) -> _Column:
    return _Column(name, width, lambda _w: "-", show)


DELETES_COLUMNS = (
    COLUMNS[0],
    _load_column("del/m", 5, lambda d: _rate(d.deletes_per_minute)),
    _load_column("gc/m", 6, lambda d: _move(d.gc_per_minute)),
    _load_column("gc/del", 6, lambda d: _rate(d.gc_per_delete)),
    _load_column("rs/m", 6, lambda d: _move(d.resync_per_minute)),
    *(
        c
        for c in COLUMNS
        if c.name in ("MB/s", "mdms", "io10", "io60", "insq", "gc", "rsync", "wrk")
    ),
)


def fit(
    width: int,
    columns: tuple[_Column, ...] = COLUMNS,
    drop_order: tuple[str, ...] = DROP_ORDER,
) -> tuple[_Column, ...]:
    """The *columns* that fit *width*, dropping in *drop_order*; never fewer than
    the rest, however narrow."""
    kept = list(columns)
    for name in drop_order:
        if sum(c.width + 1 for c in kept) - 1 <= width:
            break
        kept = [c for c in kept if c.name != name]
    return tuple(kept)


def _line(columns: tuple[_Column, ...], cells: list[str]) -> str:
    return " ".join(
        cell.ljust(c.width) if c.name in ("time", "merkle") else cell.rjust(c.width)
        for c, cell in zip(columns, cells, strict=True)
    ).rstrip()


def _where(role: str, s: GarageStorage) -> str:
    """The note naming what a storage column measures."""
    m = s.worst_member
    if s.kind == "device":
        return f"  {role}: device {s.name}"
    if m is None:
        return f"  {role}: pool {s.name}"
    return (
        f"  {role}: pool {s.name}, worst member {m.name}"
        f" ({_ms(m.write_mean_ms)} ms, {_pct(m.busy_percent)}% busy)"
    )


class Table:
    """Prints rows; repeats the header every ``HEADER_EVERY`` rows and names each
    storage's device, pool and worst member, and the busy workers, when they change."""

    def __init__(
        self, out: TextIO, width: int, *, storage: bool = False, deletes: bool = False
    ) -> None:
        self._out = out
        if deletes:
            self._columns = fit(width, DELETES_COLUMNS, DELETES_DROP_ORDER)
        elif storage:
            self._columns = fit(width, STORAGE_COLUMNS, STORAGE_DROP_ORDER)
        else:
            self._columns = fit(width)
        self._rows = 0
        self._named: dict[str, tuple[str, ...]] = {}
        self._busy: frozenset[str] = frozenset()

    def row(self, before: Look, after: Look) -> None:
        g = after.garage
        if self._rows % HEADER_EVERY == 0:
            self._print(_line(self._columns, [c.name for c in self._columns]))
        self._rows += 1
        if after.nothing_read():
            self._print(f"{g.taken_at[11:19]} no reading: {after.reasons()}")
            return
        w = after.since(before)
        load = delete_load(
            before.garage, g, after.host.monotonic - before.host.monotonic
        )
        cells = [c.load(load) if c.load else c.cell(w) for c in self._columns]
        self._print(_line(self._columns, cells))
        for label, s in (("data", w.data), ("meta", w.metadata)):
            if s is None:
                continue
            key = (s.kind, s.name, s.worst_member.name if s.worst_member else "")
            if self._named.get(label) != key:
                self._named[label] = key
                self._print(_where(label, s))
        busy = frozenset(g.busy_worker_names)
        note = g.busy_workers_note()
        if note is not None and busy != self._busy:
            self._busy = busy
            self._print(f"  {note}")

    def _print(self, text: str) -> None:
        self._out.write(text + "\n")
        self._out.flush()


def watch(
    config: GarageConfig,
    *,
    every: float | None,
    out: TextIO,
    width: int,
    sleep: Callable[[float], None] = time.sleep,
    looker: Looker | None = None,
    storage: bool = False,
    deletes: bool = False,
) -> None:
    """One row, or with *every* a row each *every* seconds until interrupted;
    *storage* swaps the queue columns for per-storage IO, *deletes* for the
    delete rate and what it costs."""
    looker = looker or Looker()
    table = Table(out, width, storage=storage, deletes=deletes)
    before = looker.look(config)
    sleep(PAIR_GAP_SECONDS)
    while True:
        after = looker.look(config)
        table.row(before, after)
        if every is None:
            return
        before = after
        sleep(every)
