"""``stormpulse garage writes``: rows from pairs of readings, over their real elapsed
time, with a failed part as ``-`` and a failed reading as one line the loop survives."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from stormpulse.garage import writes_table
from stormpulse.garage.config import GarageConfig
from stormpulse.garage.host_disks import HostReading, StoragePaths
from stormpulse.garage.host_disks_parse import DiskCounters, parse_diskstats
from stormpulse.garage.host_disks_zfs import (
    PoolCounters,
    PoolHistogram,
    pool_counters,
)
from stormpulse.garage.writes import Counters, Histogram, WritesReading
from stormpulse.garage.writes_blocks import GarageNodeStats, GarageWritesFailure
from stormpulse.garage.writes_look import Looker

_CONFIG = GarageConfig(
    enabled=True,
    container_name="garage",
    garage_binary="/garage",
    docker_binary="/usr/bin/docker",
    config_path=Path("/nonexistent/garage.toml"),
)
_PATHS = StoragePaths(Path("/srv/data"), Path("/srv/meta"))


def _counters(
    monotonic: float, s3: int, bytes_written: int, deletes: int = 0
) -> Counters:
    """*s3* write requests so far: the first 1000 at 50 ms each, the rest at 12 ms."""
    extra = s3 - 1000
    return Counters(
        monotonic=monotonic,
        s3_write=Histogram(
            s3, 50.0 + extra * 0.012, ((0.01, 900), (0.025, 100 + extra))
        ),
        s3_write_errors=0,
        bytes_written=bytes_written,
        block_write=Histogram(0, 0.0, ()),
        metadata_put=Histogram(500 + extra, 1.0 + extra * 0.003, ()),
        s3_deletes=deletes,
    )


def _garage(
    clock: str,
    counters: Counters | None,
    merkle: int = 26_056,
    disabled: bool | None = False,
    gc: int = 940,
    resync: int = 1200,
) -> WritesReading:
    return WritesReading(
        taken_at=f"2026-12-05T{clock}Z",
        stats=GarageNodeStats(7000, merkle, 3, gc, resync, 0),
        busy_workers=2,
        counters=counters,
        merkle_disabled=disabled,
    )


def _no_garage(clock: str) -> WritesReading:
    return WritesReading(
        taken_at=f"2026-12-05T{clock}Z",
        stats=None,
        busy_workers=None,
        counters=None,
        merkle_disabled=None,
        failed=tuple(
            GarageWritesFailure(p, "timeout")
            for p in ("node_stats", "workers", "metrics")
        )
        + (GarageWritesFailure("garage_toml", "unreadable"),),
    )


def _disk(
    writes: int, write_ms: int, sectors: int, ticks: int, name: str = "sda"
) -> DiskCounters:
    return DiskCounters(name, 8, 0, writes, write_ms, sectors, ticks, 0, 0)


def _host(monotonic: float, data: object, metadata: object = None) -> HostReading:
    return HostReading(
        monotonic=monotonic,
        io_full_avg10=41.0,
        io_full_avg60=12.5,
        data=data,  # type: ignore[arg-type]
        metadata=metadata,  # type: ignore[arg-type]
    )


def _run(
    readings: list[tuple[WritesReading, HostReading]],
    every: float | None = None,
    width: int = 120,
    storage: bool = False,
    deletes: bool = False,
) -> list[str]:
    """``watch`` over canned readings; the loop stops when they run out."""
    queue = list(readings)
    out = io.StringIO()
    pending: list[HostReading] = []

    def take_garage(_config: GarageConfig) -> WritesReading:
        if not queue:
            raise KeyboardInterrupt
        g, h = queue.pop(0)
        pending.append(h)
        return g

    def take_host(_paths: StoragePaths, _zpool: str) -> HostReading:
        return pending.pop(0)

    with pytest.raises(KeyboardInterrupt) if every else _nothing():
        writes_table.watch(
            _CONFIG,
            every=every,
            out=out,
            width=width,
            sleep=lambda _s: None,
            looker=Looker(
                take_garage=take_garage, take_host=take_host, find=lambda _c: _PATHS
            ),
            storage=storage,
            deletes=deletes,
        )
    return out.getvalue().splitlines()


class _nothing:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_exc: object) -> None:
        return None


def _cells(lines: list[str], row: int = 1) -> dict[str, str]:
    header, line = lines[0].split(), lines[row].split()
    assert len(header) == len(line), lines
    return dict(zip(header, line, strict=True))


def test_rates_come_from_the_readings_real_elapsed_time_not_the_pair_gap() -> None:
    # Mutation: Table.row computes rates(g, before.garage) (pair reversed): every rate is "-".
    # Mutation: Table.row computes host_rates(after.host, before.host): the disk columns read "-".
    before = (
        _garage("18:20:00", _counters(100.0, 1000, 0)),
        _host(100.0, _disk(1000, 4000, 0, 10_000)),
    )
    after = (
        _garage("18:20:39", _counters(139.0, 1217, 97_500_000), merkle=26_004),
        _host(139.0, _disk(1200, 5000, 0, 13_900)),
    )
    lines = _run([before, after])
    cells = _cells(lines)
    assert cells["time"] == "18:20:39"
    assert (cells["s3ms"], cells["p95"], cells["mdms"]) == ("12", "25", "3.0")
    assert cells["MB/s"] == "2.5"
    assert (cells["data"], cells["d%"]) == ("5.0", "10")
    assert (cells["merkle"], cells["mklq"]) == ("draining", "26004")
    assert lines[2] == "  data: device sda"


def test_the_updater_off_prints_disabled_and_a_full_row() -> None:
    # Mutation: merkle_state skips garage.toml's word: the still queue reads "stalled".
    pair = [
        (
            _garage("18:20:00", _counters(100.0, 1000, 0), disabled=True),
            _host(100.0, _disk(1, 1, 0, 0), _disk(1, 1, 0, 0, "sdb")),
        ),
        (
            _garage("18:20:01", _counters(101.0, 1010, 1_000_000), disabled=True),
            _host(101.0, _disk(3, 5, 8, 100), _disk(2, 2, 8, 50, "sdb")),
        ),
    ]
    cells = _cells(_run(pair))
    assert cells["merkle"] == "disabled"
    assert "-" not in cells.values()
    assert len(cells) == len(writes_table.COLUMNS)


def test_with_every_garage_part_none_the_host_columns_still_print() -> None:
    # Mutation: Look.nothing_read ignores the host half (returns True on Garage alone): "no reading".
    pair = [
        (_no_garage("18:20:00"), _host(100.0, _disk(1000, 4000, 0, 10_000))),
        (_no_garage("18:20:01"), _host(101.0, _disk(1010, 4100, 0, 10_500))),
    ]
    cells = _cells(_run(pair))
    assert (cells["io10"], cells["io60"]) == ("41.0", "12.5")
    assert (cells["data"], cells["d%"]) == ("10", "50")
    garage_cols = [
        "s3ms",
        "p95",
        "MB/s",
        "mdms",
        "merkle",
        "mklq",
        "insq",
        "gc",
        "rsync",
        "errs",
        "wrk",
    ]
    assert [cells[c] for c in garage_cols] == ["-"] * len(garage_cols)


def test_a_failed_reading_prints_its_reasons_and_the_loop_goes_on() -> None:
    # Mutation: drop the empty-reading branch in Table.row: a row of "-" prints instead.
    nothing = HostReading(
        monotonic=101.0,
        io_full_avg10=None,
        io_full_avg60=None,
        data=None,
        metadata=None,
        failed=(GarageWritesFailure("pressure", "unsupported"),),
    )
    good = _host(100.0, _disk(1000, 4000, 0, 10_000))
    lines = _run(
        [
            (_garage("18:20:00", _counters(100.0, 1000, 0)), good),
            (_no_garage("18:20:01"), nothing),
            (
                _garage("18:20:06", _counters(106.0, 1000, 0)),
                _host(106.0, _disk(1000, 4000, 0, 10_000)),
            ),
        ],
        every=5.0,
    )
    assert lines[1] == "18:20:01 no reading: timeout, unreadable, unsupported"
    assert lines[2].startswith("18:20:06 ")


def test_columns_leave_in_drop_order_to_fit_80_to_120() -> None:
    # Mutation: fit compares the width without the separating spaces: 80 keeps insq and overflows.
    names = lambda w: [c.name for c in writes_table.fit(w)]  # noqa: E731
    everything = [c.name for c in writes_table.COLUMNS]
    assert names(120) == everything
    assert names(100) == [n for n in everything if n not in ("gc", "rsync")]
    eighty = names(80)
    assert eighty == [n for n in everything if n not in writes_table.DROP_ORDER]
    pair = [
        (
            _garage("18:20:00", _counters(100.0, 1000, 0)),
            _host(100.0, _disk(1000, 4000, 0, 10_000)),
        ),
        (
            _garage("18:20:01", _counters(101.0, 1100, 10**9)),
            _host(101.0, _disk(1100, 4100, 8, 11_000)),
        ),
    ]
    for line in _run(pair, width=80):
        assert len(line) <= 80, line


def _pool(
    name: str, buckets: tuple[tuple[int, int], ...], *members: DiskCounters
) -> PoolCounters:
    return PoolCounters(
        name, buckets, sum(m.sectors_written for m in members), members, 0, 0, 0
    )


def test_a_pool_prints_its_latency_and_names_its_worst_member_only_when_it_changes() -> (
    None
):
    # Mutation: the note prints whenever the key is set, not when it changes: three notes, not two.
    # Mutation: _busy reads the pool's own busy (None) on ZFS: m% reads "-".
    ms4 = 4_194_303  # bucket upper bound in ns, ~4.2 ms; the mean puts a write at 3/4 of it
    slow = _disk(0, 0, 0, 0, "sdb")
    readings = []
    for t, (b_ms, c_ms) in enumerate([(0, 0), (900, 100), (1800, 200), (1900, 2200)]):
        sdb = _disk(t * 100, b_ms, 0, t * 800, "sdb")
        sdc = _disk(t * 100, c_ms, 0, t * 200, "sdc")
        pool = _pool("tank", ((ms4, t * 100),), sdb, sdc)
        readings.append((_garage(f"18:20:0{t}", None), _host(100.0 + t, slow, pool)))
    lines = _run(readings, every=1.0)
    notes = [line for line in lines if line.startswith("  meta:")]
    assert notes == [
        "  meta: pool tank, worst member sdb (9.0 ms, 80% busy)",
        "  meta: pool tank, worst member sdc (20 ms, 20% busy)",
    ]
    cells = _cells(lines, row=1)
    assert (cells["meta"], cells["m%"]) == ("3.1", "80")


def test_the_cli_wires_writes_with_a_positive_loop() -> None:
    # Mutation: _seconds accepts 0: "--loop 0" parses and would spin without sleeping.
    import argparse

    from stormpulse.cli.garage import add_garage_subparser, cmd_garage_writes

    parser = argparse.ArgumentParser()
    add_garage_subparser(parser.add_subparsers())
    args = parser.parse_args(["garage", "writes", "--loop", "5"])
    assert (args.func, args.loop) == (cmd_garage_writes, 5.0)
    assert parser.parse_args(["garage", "writes"]).loop is None
    with pytest.raises(SystemExit):
        parser.parse_args(["garage", "writes", "--loop", "0"])


@pytest.mark.parametrize(
    ("a", "b", "state"),
    [
        (26_056, 26_004, "draining"),
        (26_056, 26_056, "stalled"),
        (80, 81, "accumulating"),
        (0, 0, "empty"),
        (0, 3, "accumulating"),
        (3, 0, "draining"),
    ],
)
def test_the_merkle_state_reads_the_queue_between_two_readings(
    a: int, b: int, state: str
) -> None:
    # Mutation: the "empty" branch removed: a queue at 0 twice reads "stalled".
    # Mutation: "a == 0 and b == 0" becomes "b == 0": a queue that just drained reads "empty".
    # Mutation: "b < a" becomes "b <= a": a stalled queue reads "draining".
    from stormpulse.garage.writes import merkle_state

    assert (
        merkle_state(_garage("18:20:00", None, a), _garage("18:20:01", None, b))
        == state
    )


# ---- test-hunt round: the exact fit, the repeating header, pacing, big numbers ----


def test_a_terminal_exactly_as_wide_as_every_column_keeps_them_all() -> None:
    # 95 characters of cells and 17 separators: 112. Mutation: ``<= width`` ->
    # ``< width``: killed (gc dropped at exactly 112).
    everything = [c.name for c in writes_table.COLUMNS]
    assert sum(c.width for c in writes_table.COLUMNS) + len(everything) - 1 == 112
    assert [c.name for c in writes_table.fit(112)] == everything
    assert "gc" not in [c.name for c in writes_table.fit(111)]


def test_the_header_repeats_every_20_rows() -> None:
    # Mutation: the header prints once: killed (one header over 21 rows).
    readings = [
        (
            _garage(
                f"18:{t // 60:02d}:{t % 60:02d}", _counters(100.0 + t, 1000 + t, t)
            ),
            _host(100.0 + t, _disk(1000 + t, 4000 + t, 0, 10_000)),
        )
        for t in range(22)
    ]
    lines = _run(readings, every=1.0)
    headers = [i for i, line in enumerate(lines) if line.startswith("time ")]
    # header, row 1, the device note, rows 2-20, header, row 21.
    assert headers == [0, 22]


def test_the_first_pair_is_one_second_apart_then_every_n() -> None:
    # Mutation: no sleep between the first pair: killed (rates over ~0 s).
    # Mutation: the loop sleeps the pair gap, not --loop N: killed.
    pairs = iter(
        [
            (_garage("18:20:00", None), _host(100.0, None)),
            (_garage("18:20:01", None), _host(101.0, None)),
            (_garage("18:20:06", None), _host(106.0, None)),
        ]
    )
    pending: list[HostReading] = []

    def take_garage(_c: GarageConfig) -> WritesReading:
        try:
            g, h = next(pairs)
        except StopIteration:
            raise KeyboardInterrupt from None
        pending.append(h)
        return g

    slept: list[float] = []
    with pytest.raises(KeyboardInterrupt):
        writes_table.watch(
            _CONFIG,
            every=5.0,
            out=io.StringIO(),
            width=120,
            sleep=slept.append,
            looker=Looker(
                take_garage=take_garage,
                take_host=lambda _p, _z: pending.pop(0),
                find=lambda _c: _PATHS,
            ),
        )
    assert slept == [writes_table.PAIR_GAP_SECONDS, 5.0, 5.0]


def test_seconds_long_writes_full_pressure_and_millions_queued_still_fit() -> None:
    # Mutations, each killed: 12000 ms printed raw ("12000", wider than its column);
    # 100.0 pressure as "100.0"; 26,100,000 queued printed raw ("26100000").
    slow_a = Histogram(1000, 50.0, ())
    slow_b = Histogram(1010, 170.0, ())
    quiet = Histogram(0, 0.0, ())

    def counters(at: float, h: Histogram) -> Counters:
        return Counters(at, h, 0, 0, quiet, quiet, 0)

    def full(at: float) -> HostReading:
        return HostReading(at, 100.0, 100.0, None, None)

    pair = [
        (_garage("18:20:00", counters(100.0, slow_a), merkle=26_100_000), full(100.0)),
        (_garage("18:20:10", counters(110.0, slow_b), merkle=26_100_000), full(110.0)),
    ]
    cells = _cells(_run(pair))
    assert (cells["s3ms"], cells["io60"], cells["mklq"]) == ("12s", "100", "26.1M")


# ---- busy worker names, and the --storage view ----


def test_the_busy_workers_are_named_under_the_row_only_when_the_set_changes() -> None:
    # Mutation: the note prints on every row it was read, changed or not.
    # Mutation: the set compared in order: a reshuffled list prints a fourth note.
    import dataclasses

    resync, merkle = "Block resync worker #1", "object Merkle"
    busy: list[tuple[int | None, tuple[str, ...]]] = [
        (0, ()),
        (1, (resync,)),
        (1, (resync,)),
        (2, (resync, merkle)),
        (2, (merkle, resync)),
        (None, ()),
        (0, ()),
    ]
    readings = [
        (
            dataclasses.replace(
                _garage(f"18:20:0{t}", None), busy_workers=n, busy_worker_names=names
            ),
            _host(100.0 + t, None),
        )
        for t, (n, names) in enumerate(busy)
    ]
    lines = _run(readings, every=1.0)
    notes = [(i, line) for i, line in enumerate(lines) if "busy workers" in line]
    # Header, then rows 18:20:01 to :06; the unread row keeps the last set.
    assert notes == [
        (2, f"  busy workers: {resync}"),
        (5, f"  busy workers: {resync}, {merkle}"),
        (9, "  busy workers: none"),
    ]
    assert lines[1].split()[-1] == "1"


_STORAGE_HEADER = (
    "time     io10 io60  dw/s  dwMB  dwKB  dr/s  drMB  dwms  dp95  d%"
    "  mw/s  mwMB  mwKB  mr/s  mrMB  mwms  mp95  m%"
)


def _stats_row(
    name: str, reads: int, sectors_read: int, writes: int, sectors: int
) -> str:
    """One /proc/diskstats row; write time 2 ms a write, busy 1 ms a write."""
    return (
        f"8 0 {name} {reads} 0 {sectors_read} 0 {writes} 0 {sectors} {writes * 2}"
        f" 0 {writes} 0 0 0 0 0 0 0"
    )


def _shared_pools(at: float, scale: int) -> HostReading:
    """Two pools on partitions of one mirror pair, *scale* gaps of work done."""
    text = "\n".join(
        row
        for disk in ("sda", "sdb")
        for row in (
            _stats_row(disk, 5000 * scale, 160_000 * scale, 80_000 * scale, 0),
            # data: 250 writes of 128 KiB, no reads; meta: 35000 writes of 4 KiB
            # and 5000 reads of 16 KiB, per member per gap.
            _stats_row(f"{disk}2", 0, 0, 250 * scale, 64_000 * scale),
            _stats_row(
                f"{disk}3",
                5000 * scale,
                160_000 * scale,
                35_000 * scale,
                280_000 * scale,
            ),
        )
    )
    rows = parse_diskstats(text)
    ms8 = 8_388_607
    return _host(
        at,
        pool_counters(
            "datapool", PoolHistogram(((ms8, 500 * scale),), ("sda2", "sdb2")), rows
        ),
        pool_counters(
            "metapool", PoolHistogram(((ms8, 70_000 * scale),), ("sda3", "sdb3")), rows
        ),
    )


def test_the_storage_view_prints_each_pools_ops_and_bytes_over_the_real_gap() -> None:
    # A 10 s gap. Mutation: Table ignores storage=True: the queue header prints.
    # Mutation: _io drops its unit: mwMB reads bytes ("28672000" overflows the column).
    # Mutation: the meta columns built on the data role: both halves read alike.
    lines = _run(
        [
            (_garage("18:20:00", None), _shared_pools(100.0, 1)),
            (_garage("18:20:10", None), _shared_pools(110.0, 2)),
        ],
        storage=True,
    )
    assert lines[0] == _STORAGE_HEADER
    cells = _cells(lines)
    assert (cells["time"], cells["io10"], cells["io60"]) == ("18:20:10", "41.0", "12.5")
    # datapool: 500 writes and 128,000 sectors in 10 s; no reads.
    assert (cells["dw/s"], cells["dwMB"]) == ("50", "6.6")
    assert (cells["dr/s"], cells["drMB"]) == ("0.0", "0.0")
    # metapool: 70,000 writes, 560,000 sectors written, 10,000 reads, 320,000 read.
    assert (cells["mw/s"], cells["mwMB"]) == ("7000", "29")
    assert (cells["mr/s"], cells["mrMB"]) == ("1000", "16")
    # The pool's histogram: every write in the 4.2-8.4 ms bucket; busy the member's.
    assert (cells["mwms"], cells["mp95"], cells["m%"]) == ("6.3", "8.4", "100")
    assert lines[2] == "  data: pool datapool, worst member sda (2.0 ms, 100% busy)"


def test_the_storage_view_prints_the_mean_write_size_in_kb() -> None:
    # 128 KiB data writes, 4 KiB metadata writes. Mutation: bytes over elapsed
    # seconds, not over writes: dwKB reads 6400. Mutation: decimal KB (over 1000):
    # "131" and "4.1", which do not read against a record size.
    lines = _run(
        [
            (_garage("18:20:00", None), _shared_pools(100.0, 1)),
            (_garage("18:20:10", None), _shared_pools(110.0, 2)),
            # Nothing written in the third gap. Mutation: 0 writes divides: a crash.
            (_garage("18:20:20", None), _shared_pools(120.0, 2)),
        ],
        every=10.0,
        storage=True,
    )
    cells = _cells(lines)
    assert (cells["dwKB"], cells["mwKB"]) == ("128", "4.0")
    idle = _cells(lines, row=4)
    assert (idle["dw/s"], idle["dwKB"], idle["mwKB"]) == ("0.0", "-", "-")


def test_the_storage_view_on_a_plain_device_has_no_p95_and_dashes_a_missing_storage() -> (
    None
):
    # Mutation: a device's ops left unset (None) in storage_rates: dw/s reads "-".
    a = DiskCounters("sda", 8, 0, 1000, 4000, 0, 10_000, reads=0, sectors_read=0)
    b = DiskCounters(
        "sda", 8, 0, 1200, 5000, 16_000, 13_900, reads=39, sectors_read=7800
    )
    lines = _run(
        [
            (_garage("18:20:00", None), _host(100.0, a)),
            (_garage("18:20:39", None), _host(139.0, b)),
        ],
        storage=True,
    )
    cells = _cells(lines)
    assert (cells["dw/s"], cells["dwMB"], cells["dwKB"]) == ("5.1", "0.2", "40")
    assert (cells["dr/s"], cells["drMB"]) == ("1.0", "0.1")
    assert (cells["dwms"], cells["dp95"], cells["d%"]) == ("5.0", "-", "10")
    meta = [v for k, v in cells.items() if k.startswith("m")]
    assert meta == ["-"] * 8


def test_the_storage_view_fits_80_columns_by_its_own_drop_order() -> None:
    # Mutation: Table fits the storage columns with the queue view's DROP_ORDER:
    # only io10 leaves and the header overflows an 80 column terminal.
    def names(w: int) -> list[str]:
        cols, drop = writes_table.STORAGE_COLUMNS, writes_table.STORAGE_DROP_ORDER
        return [c.name for c in writes_table.fit(w, cols, drop)]

    everything = [c.name for c in writes_table.STORAGE_COLUMNS]
    assert names(110) == everything
    assert names(109) == [n for n in everything if n != "dp95"]
    lines = _run(
        [
            (_garage("18:20:00", None), _shared_pools(100.0, 1)),
            (_garage("18:20:10", None), _shared_pools(110.0, 2)),
        ],
        width=80,
        storage=True,
    )
    assert lines[0].split() == [
        n
        for n in everything
        if n not in ("dp95", "mp95", "io10", "drMB", "mrMB", "dr/s")
    ]
    assert all(len(line) <= 80 for line in lines[:2]), lines


def test_storage_parses_and_the_command_hands_it_to_the_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Mutation: cmd_garage_writes does not pass storage to watch: False both times.
    # Mutation: --storage declared store_false: the bare command selects the view.
    import argparse
    from types import SimpleNamespace

    import stormpulse.config
    import stormpulse.garage.config
    from stormpulse.cli.garage import add_garage_subparser

    parser = argparse.ArgumentParser()
    add_garage_subparser(parser.add_subparsers())
    seen: list[tuple[bool, float | None]] = []
    monkeypatch.setattr(
        stormpulse.config,
        "load_config",
        lambda _p: SimpleNamespace(integrations={"garage": {}}),
    )
    monkeypatch.setattr(
        stormpulse.garage.config, "parse_garage_config", lambda _raw: _CONFIG
    )
    monkeypatch.setattr(
        writes_table,
        "watch",
        lambda _config, *, every, storage, **_kw: seen.append((storage, every)),
    )
    for argv in (["--storage", "--loop", "10"], []):
        args = parser.parse_args(["garage", "writes", *argv])
        args.func(args)
    assert seen == [(True, 10.0), (False, None)]


_DELETES_HEADER = (
    "time     del/m   gc/m gc/del   rs/m  MB/s  mdms io10 io60   insq     gc  rsync wrk"
)


def _deleting(width: int = 120) -> list[str]:
    """Five deletes in a 10 s gap; GC todo up 93, resync down 1,024."""
    return _run(
        [
            (
                _garage("18:20:00", _counters(100.0, 1000, 0, deletes=40)),
                _host(100.0, None),
            ),
            (
                _garage(
                    "18:20:10",
                    _counters(110.0, 1000, 0, deletes=45),
                    gc=1033,
                    resync=176,
                ),
                _host(110.0, None),
            ),
        ],
        width=width,
        deletes=True,
    )


def test_the_deletes_view_prints_the_rate_and_the_queue_growth_per_delete() -> None:
    # Mutation: Table ignores deletes=True: the queue header prints.
    # Mutation: delete_load drops the ``* 60``: del/m reads 0.5.
    # Mutation: gc_per_delete divides the other way: gc/del reads 0.1.
    lines = _deleting()
    assert lines[0] == _DELETES_HEADER
    cells = _cells(lines)
    assert (cells["time"], cells["del/m"]) == ("18:20:10", "30")
    assert (cells["gc/m"], cells["gc/del"], cells["rs/m"]) == ("+558", "19", "-6144")
    assert (cells["gc"], cells["rsync"]) == ("1033", "176")


def test_the_deletes_view_dashes_a_ratio_with_no_deletes_and_a_rate_with_no_counters() -> (
    None
):
    # Mutation: gc_per_delete drops its ``d > 0`` guard: ZeroDivisionError.
    # Mutation: delete_load reads a missing counter as 0: del/m prints 0.0.
    quiet = _run(
        [
            (_garage("18:20:00", _counters(100.0, 1000, 0)), _host(100.0, None)),
            (
                _garage("18:20:10", _counters(110.0, 1000, 0), gc=1033),
                _host(110.0, None),
            ),
        ],
        deletes=True,
    )
    assert (_cells(quiet)["del/m"], _cells(quiet)["gc/del"]) == ("0.0", "-")
    unread = _run(
        [
            (_garage("18:20:00", None), _host(100.0, None)),
            (_garage("18:20:10", None, gc=1033), _host(110.0, None)),
        ],
        deletes=True,
    )
    assert (_cells(unread)["del/m"], _cells(unread)["gc/m"]) == ("-", "+558")


def test_a_delete_counter_that_went_back_is_a_dash_not_a_negative_rate() -> None:
    # Mutation: drop ``b.s3_deletes >= a.s3_deletes``: del/m prints -240.
    lines = _run(
        [
            (
                _garage("18:20:00", _counters(100.0, 1000, 0, deletes=40)),
                _host(100.0, None),
            ),
            (
                _garage("18:20:10", _counters(110.0, 1000, 0, deletes=0)),
                _host(110.0, None),
            ),
        ],
        deletes=True,
    )
    assert _cells(lines)["del/m"] == "-"


def test_the_deletes_view_drops_the_worker_count_first_at_80_columns() -> None:
    # Mutation: Table fits the deletes view by the queue view's drop order: gc leaves.
    header = _deleting(width=80)[0].split()
    assert "wrk" not in header
    assert header[:5] == ["time", "del/m", "gc/m", "gc/del", "rs/m"]
    assert "gc" in header and "rsync" in header


def test_deletes_parses_and_cannot_be_asked_with_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Mutation: cmd_garage_writes does not pass deletes to watch: False both times.
    # Mutation: the two flags not in one exclusive group: no SystemExit.
    import argparse
    from types import SimpleNamespace

    import stormpulse.config
    import stormpulse.garage.config
    from stormpulse.cli.garage import add_garage_subparser

    parser = argparse.ArgumentParser()
    add_garage_subparser(parser.add_subparsers())
    seen: list[tuple[bool, bool]] = []
    monkeypatch.setattr(
        stormpulse.config,
        "load_config",
        lambda _p: SimpleNamespace(integrations={"garage": {}}),
    )
    monkeypatch.setattr(
        stormpulse.garage.config, "parse_garage_config", lambda _raw: _CONFIG
    )
    monkeypatch.setattr(
        writes_table,
        "watch",
        lambda _config, *, storage, deletes, **_kw: seen.append((storage, deletes)),
    )
    for argv in (["--deletes"], []):
        args = parser.parse_args(["garage", "writes", *argv])
        args.func(args)
    assert seen == [(False, True), (False, False)]
    with pytest.raises(SystemExit):
        parser.parse_args(["garage", "writes", "--storage", "--deletes"])
