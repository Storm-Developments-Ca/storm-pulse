"""The writes reading's host half: container paths to host paths, a directory to
the device or pool under it, and disk rates over the real time between readings.
No test patches os.stat (fitness function 17): stat results are built or real."""

from __future__ import annotations

import os
import stat
from pathlib import Path, PurePosixPath

import pytest

from stormpulse.garage import host_disks
from stormpulse.garage import host_disks_parse as parse
from stormpulse.garage import host_disks_zfs as zfs
from stormpulse.garage.config import GarageConfig
from stormpulse.garage.host_disks import HostReading, StoragePaths
from stormpulse.garage.host_disks_parse import DiskCounters, ZfsDataset
from stormpulse.garage.host_disks_zfs import PoolCounters
from stormpulse.garage.writes_blocks import GarageDiskMember, GarageWritesFailure

# Field layout per the kernel's Documentation/admin-guide/iostats.rst (20 fields).
_DISKSTATS = """\
   8       0 sda 900 0 7200 300 5000 10 80000 2500 0 4000 2800 0 0 0 0 40 9
   8       1 sda1 10 0 80 3 4 0 32 2 0 5 5 0 0 0 0 0 0
   8       2 sda2 800 0 6400 280 3000 10 50000 1500 0 2500 1780 0 0 0 0 0 0
   8       3 sda3 90 0 720 17 1996 0 29968 998 0 1495 1015 0 0 0 0 0 0
   8      16 sdb 700 0 5600 250 4000 0 64000 8000 0 6000 8250 0 0 0 0 30 7
   8      18 sdb2 600 0 4800 220 2500 0 40000 5000 0 3800 5220 0 0 0 0 0 0
   8      19 sdb3 100 0 800 30 1500 0 24000 3000 0 2200 3030 0 0 0 0 0 0
 259       0 nvme0n1 50 0 400 10 70 0 560 21 0 30 31 0 0 0 0 0 0
 259       1 nvme0n1p1 50 0 400 10 70 0 560 21 0 30 31 0 0 0 0 0 0
 253       0 dm-0 400 0 3200 120 2000 0 16000 900 0 1200 1020 0 0 0 0 0 0
"""

# proc_pid_mountinfo(5): optional fields before " - ", then fstype and source.
_MOUNTINFO = """\
22 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw
40 22 253:0 / /srv/garage-meta rw,relatime shared:9 - xfs /dev/mapper/vg-meta rw
41 22 259:1 / /srv/nvme rw,relatime - ext4 /dev/nvme0n1p1 rw
50 22 0:51 / /tank/garage/data rw,noatime shared:20 - zfs datapool/garage/data rw,xattr
51 22 0:52 / /tank/garage/meta rw,noatime shared:21 - zfs metapool/garage rw,xattr
60 22 0:33 / /srv/btr rw,relatime shared:30 - btrfs /dev/sdc1 rw
"""


def _stat(major: int, minor: int) -> os.stat_result:
    """A stat result carrying only the st_dev the resolver reads."""
    return os.stat_result(
        (stat.S_IFDIR, 0, os.makedev(major, minor), 0, 0, 0, 0, 0, 0, 0)
    )


@pytest.mark.parametrize(
    ("dev", "row"),
    [
        # Mutation: whole_disk returns the partition's own row -> sda2 / nvme0n1p1.
        ((8, 2), "sda"),
        ((259, 1), "nvme0n1"),
        # Mutation: strip trailing digits without checking the stem exists -> "dm-".
        ((253, 0), "dm-0"),
    ],
)
def test_a_partition_reports_its_disk_and_a_mapper_its_own_row(
    dev: tuple[int, int], row: str
) -> None:
    got = parse.resolve_storage(_MOUNTINFO, _DISKSTATS, _stat(*dev))
    assert isinstance(got, DiskCounters)
    assert got.name == row


def test_diskstats_reads_and_writes_come_from_their_own_fields() -> None:
    # iostats.rst: field 1 reads completed, 3 sectors read, 5 writes completed,
    # 7 sectors written. Mutation: reads from field 2 (merged): 0.
    # Mutation: sectors read from field 4 (ms reading): 300.
    sda = parse.parse_diskstats(_DISKSTATS)["sda"]
    assert (sda.reads, sda.sectors_read) == (900, 7200)
    assert (sda.writes, sda.sectors_written) == (5000, 80000)


def test_a_zfs_dataset_names_its_pool() -> None:
    # Mutation: return the whole source (datapool/garage/data) -> fails.
    got = parse.resolve_storage(_MOUNTINFO, _DISKSTATS, _stat(0, 51))
    assert got == ZfsDataset(pool="datapool")


def test_a_filesystem_with_no_device_row_says_so() -> None:
    # btrfs's anonymous 0:33 has no diskstats row. Mutation: fall back to the
    # first row instead of the reason -> a disk that is not Garage's.
    got = parse.resolve_storage(_MOUNTINFO, _DISKSTATS, _stat(0, 33))
    assert got == "unknown_filesystem"


def test_data_dir_lists_resolve_one_writable_entry_and_refuse_to_pick_from_two() -> (
    None
):
    one = parse.parse_storage_dirs(
        {
            "metadata_dir": "/var/lib/garage/meta",
            "data_dir": [
                {"path": "/old", "read_only": True},
                {"path": "/var/lib/garage/data", "capacity": "2T"},
            ],
        }
    )
    assert one == {
        "data": PurePosixPath("/var/lib/garage/data"),
        "metadata": PurePosixPath("/var/lib/garage/meta"),
    }
    two = parse.parse_storage_dirs(
        {
            "data_dir": [
                {"path": "/d1", "capacity": "1T"},
                {"path": "/d2", "capacity": "1T"},
            ]
        }
    )
    # Mutation: take writable[0] whenever the list is non-empty -> /d1.
    assert two == {"data": "multiple_data_dirs", "metadata": "not_set"}


def test_the_deepest_mount_holding_a_container_path_wins() -> None:
    mounts = parse.parse_docker_mounts(
        '[{"Type":"bind","Source":"/srv/garage","Destination":"/var/lib/garage"},'
        '{"Type":"bind","Source":"/tank/garage/meta","Destination":"/var/lib/garage/meta"},'
        '{"Type":"tmpfs","Source":"","Destination":"/tmp"}]'
    )
    assert isinstance(mounts, list)
    # Mutation: keep the first matching mount instead of the deepest -> /srv/garage/meta/db.
    assert parse.host_path(mounts, PurePosixPath("/var/lib/garage/meta/db")) == Path(
        "/tank/garage/meta/db"
    )
    assert parse.host_path(mounts, PurePosixPath("/var/lib/garage/data")) == Path(
        "/srv/garage/data"
    )
    # /tmp is a tmpfs with no host source: nothing on the host holds it.
    assert parse.host_path(mounts, PurePosixPath("/tmp/x")) == "not_mounted"


def test_pressure_reads_the_full_line_not_some() -> None:
    text = (
        "some avg10=55.00 avg60=50.00 avg300=40.00 total=1\n"
        "full avg10=12.50 avg60=10.25 avg300=8.00 total=2\n"
    )
    # Mutation: match "some" -> (55.0, 50.0).
    assert parse.parse_pressure(text) == (12.5, 10.25)


def _reading(data: object, monotonic: float, metadata: object = None) -> HostReading:
    return HostReading(
        monotonic=monotonic,
        io_full_avg10=1.0,
        io_full_avg60=2.0,
        data=data,  # type: ignore[arg-type]
        metadata=metadata,  # type: ignore[arg-type]
    )


def _disk(
    writes: int, write_ms: int, sectors: int, ticks: int, name: str = "sda"
) -> DiskCounters:
    return DiskCounters(name, 8, 0, writes, write_ms, sectors, ticks, 0, 0)


def test_device_rates_divide_by_the_real_elapsed_time() -> None:
    before = _reading(_disk(1000, 4000, 80_000, 10_000), monotonic=100.0)
    after = _reading(_disk(1200, 5000, 120_000, 13_900), monotonic=139.0)
    data, metadata = host_disks.host_rates(before, after)
    assert data is not None and metadata is None
    # 1000 ms over 200 writes. Mutation: divide by elapsed instead -> 25.6.
    assert data.write_mean_ms == pytest.approx(5.0)
    # 3900 ms of 39000 ms busy. Mutation: an asked 10 s interval -> 39 %.
    assert data.busy_percent == pytest.approx(10.0)
    assert data.bytes_written_per_second == pytest.approx(40_000 * 512 / 39.0)
    assert data.worst_member is None
    # Mutation: host_rates without the elapsed guard: killed (ZeroDivisionError).
    assert host_disks.host_rates(after, after) == (None, None)


def test_device_ops_and_reads_are_rates_and_a_counter_that_went_back_is_none() -> None:
    # Mutation: writes_per_second not divided by the elapsed time: 200.
    # Mutation: bytes_read_per_second from sectors written: 40_000 sectors' worth.
    a = DiskCounters("sda", 8, 0, 1000, 4000, 80_000, 0, reads=500, sectors_read=8000)
    b = DiskCounters("sda", 8, 0, 1200, 5000, 120_000, 0, reads=890, sectors_read=9560)
    rates = host_disks.storage_rates(a, b, elapsed=39.0)
    assert rates is not None
    assert rates.writes_per_second == pytest.approx(200 / 39.0)
    assert rates.reads_per_second == pytest.approx(10.0)
    assert rates.bytes_read_per_second == pytest.approx(1560 * 512 / 39.0)
    # The device was swapped or its counters wrapped. Mutation: no y >= x guard: negative.
    back = host_disks.storage_rates(b, a, elapsed=39.0)
    assert back is not None
    assert (back.writes_per_second, back.reads_per_second) == (None, None)
    assert back.bytes_read_per_second is None


def test_a_gap_with_no_writes_has_no_latency_and_a_restart_has_no_rate() -> None:
    idle, _ = host_disks.host_rates(
        _reading(_disk(10, 40, 80, 5), 0.0), _reading(_disk(10, 40, 80, 5), 10.0)
    )
    # Mutation: report 0 ms when nothing was written -> 0.0.
    assert idle is not None and idle.write_mean_ms is None
    back, _ = host_disks.host_rates(
        _reading(_disk(10, 40, 800, 5), 0.0), _reading(_disk(12, 50, 80, 9), 10.0)
    )
    # Mutation: drop the y >= x guard -> a negative throughput.
    assert back is not None and back.bytes_written_per_second is None


# zpool iostat -w -H -p -v -L -P datapool metapool, shape from OpenZFS zpool_main.c: per
# vdev a blank line, its name alone, then a label and 11 tab-separated counts per bucket.
# Values synthetic; rows trimmed to four buckets. Both pools share sda and sdb.
def _zpool(pool_w: tuple[int, int, int, int], meta_w: tuple[int, int, int, int]) -> str:
    def block(name: str, writes: tuple[int, ...]) -> str:
        rows = [
            f"{le}\t0\t{w}\t0\t{w}\t0\t0\t0\t{w}\t0\t0\t0"
            for le, w in zip((1048575, 2097151, 4194303, 8388607), writes, strict=True)
        ]
        return "\n" + name + "\n" + "\n".join(rows) + "\n"

    leaf = (1, 1, 1, 1)
    return (
        block("datapool", pool_w)
        + block("mirror-0", pool_w)
        + block("/dev/sda2", leaf)
        + block("/dev/sdb2", leaf)
        + block("metapool", meta_w)
        + block("mirror-0", meta_w)
        + block("/dev/sda3", leaf)
        + block("/dev/sdb3", leaf)
    )


def test_zpool_histograms_take_the_pool_row_and_its_leaves() -> None:
    got = zfs.parse_zpool_histograms(
        _zpool((5, 6, 7, 8), (1, 2, 3, 4)), ["datapool", "metapool"]
    )
    # Mutation: read column 1 (total_wait read) -> all zeros.
    assert got["datapool"].write_buckets == (
        (1048575, 5),
        (2097151, 6),
        (4194303, 7),
        (8388607, 8),
    )
    # Mutation: append every vdev's rows to the pool -> mirror-0's and the leaves' added.
    assert got["metapool"].write_buckets == (
        (1048575, 1),
        (2097151, 2),
        (4194303, 3),
        (8388607, 4),
    )
    # Mutation: keep interior vdevs as leaves -> "mirror-0" listed.
    assert got["datapool"].leaves == ("sda2", "sdb2")
    assert got["metapool"].leaves == ("sda3", "sdb3")


def _pool(zpool_text: str, name: str, rows: str) -> PoolCounters:
    hist = zfs.parse_zpool_histograms(zpool_text, [name])[name]
    return zfs.pool_counters(name, hist, parse.parse_diskstats(rows))


def _row(
    major: int,
    minor: int,
    name: str,
    writes: int,
    write_ms: int,
    sectors: int,
    ticks: int,
) -> str:
    return f"{major} {minor} {name} 0 0 0 0 {writes} 0 {sectors} {write_ms} 0 {ticks} 0 0 0 0 0 0 0"


def test_a_pool_reports_its_own_numbers_and_one_worst_member() -> None:
    before = "\n".join(
        [
            _row(8, 0, "sda", 5000, 2500, 80000, 4000),
            _row(8, 2, "sda2", 3000, 1500, 50000, 2500),
            _row(8, 3, "sda3", 2000, 1000, 30000, 1500),
            _row(8, 16, "sdb", 4000, 8000, 64000, 6000),
            _row(8, 18, "sdb2", 2500, 5000, 40000, 3800),
            _row(8, 19, "sdb3", 1500, 3000, 24000, 2200),
        ]
    )
    # metapool's partitions (sda3, sdb3) wrote 4000 sectors each, datapool's sda2 2000.
    # sda: 100 writes in 200 ms (2 ms); sdb: 100 in 2000 ms (20 ms), the slowest.
    after = "\n".join(
        [
            _row(8, 0, "sda", 5100, 2700, 86000, 5000),
            _row(8, 2, "sda2", 3000, 1500, 52000, 2500),
            _row(8, 3, "sda3", 2050, 1100, 34000, 2000),
            _row(8, 16, "sdb", 4100, 10000, 68000, 9000),
            _row(8, 18, "sdb2", 2500, 5000, 40000, 3800),
            _row(8, 19, "sdb3", 1550, 4000, 28000, 3000),
        ]
    )
    a = _pool(_zpool((5, 6, 7, 8), (10, 0, 0, 0)), "metapool", before)
    b = _pool(_zpool((5, 6, 7, 8), (10, 0, 0, 100)), "metapool", after)
    rates = host_disks.storage_rates(a, b, elapsed=10.0)
    assert rates is not None
    assert (rates.name, rates.kind, rates.busy_percent) == ("metapool", "zfs", None)
    # 100 writes, all in the 4.19-8.39 ms bucket: midpoint 6.29 ms, upper 8.39 ms.
    # Mutation: each bucket at its upper bound, not its midpoint -> 8.39.
    assert rates.write_mean_ms == pytest.approx(8388608 * 0.75 / 1e6)
    # Mutation: no percentile (0.0 * total) -> the first bucket, 1.05 ms.
    assert rates.write_high_ms == pytest.approx(8388608 / 1e6)
    # Its leaves' own rows: 4000 + 4000 sectors. Mutation: sum the whole disks'
    # rows instead -> 6000 + 4000, datapool's writes counted as metapool's.
    assert rates.bytes_written_per_second == pytest.approx(8000 * 512 / 10.0)
    # Mutation: min instead of max -> sda.
    assert rates.worst_member == GarageDiskMember("sdb", 20.0, 30.0)


def _io_row(name: str, reads: int, sectors_read: int, writes: int, sectors: int) -> str:
    return f"8 0 {name} {reads} 0 {sectors_read} 0 {writes} 0 {sectors} 0 0 0 0 0 0 0 0 0 0"


def test_two_pools_sharing_one_drive_keep_their_ops_and_bytes_apart() -> None:
    # Mutation: pool_counters sums the whole disks' rows, not the leaves': both pools
    # read sda's and sdb's totals, 750 writes/s each.
    # Mutation: pool writes summed from the leaves' reads: metapool 40/s.
    before = "\n".join(
        _io_row(n, 0, 0, 0, 0) for n in ("sda", "sda2", "sda3", "sdb", "sdb2", "sdb3")
    )
    # 10 s on: datapool's partitions did 500 writes of 128 KiB each and no reads;
    # metapool's did 7000 writes of 4 KiB each and 400 reads of 16 KiB each.
    after = "\n".join(
        [
            _io_row("sda", 200, 6400, 3750, 92_000),
            _io_row("sda2", 0, 0, 250, 64_000),
            _io_row("sda3", 200, 6400, 3500, 28_000),
            _io_row("sdb", 200, 6400, 3750, 92_000),
            _io_row("sdb2", 0, 0, 250, 64_000),
            _io_row("sdb3", 200, 6400, 3500, 28_000),
        ]
    )
    pools = ["datapool", "metapool"]
    hist = zfs.parse_zpool_histograms(_zpool((0, 0, 0, 0), (0, 0, 0, 0)), pools)
    rates = {
        name: host_disks.storage_rates(
            zfs.pool_counters(name, hist[name], parse.parse_diskstats(before)),
            zfs.pool_counters(name, hist[name], parse.parse_diskstats(after)),
            elapsed=10.0,
        )
        for name in pools
    }
    data, meta = rates["datapool"], rates["metapool"]
    assert data is not None and meta is not None
    assert (data.writes_per_second, meta.writes_per_second) == (50.0, 700.0)
    assert (data.reads_per_second, meta.reads_per_second) == (0.0, 40.0)
    assert data.bytes_written_per_second == pytest.approx(128_000 * 512 / 10.0)
    assert meta.bytes_written_per_second == pytest.approx(56_000 * 512 / 10.0)
    assert meta.bytes_read_per_second == pytest.approx(12_800 * 512 / 10.0)
    # Mutation: sectors read summed from the whole disks: datapool reads metapool's.
    assert data.bytes_read_per_second == 0.0


def test_a_pool_whose_leaves_have_no_diskstats_row_has_no_rates_not_zero() -> None:
    # A leaf diskstats does not name (a mapper alias, say). Mutation: the members
    # guard dropped from pool_rates: 0.0 writes/s and 0.0 bytes, a lie.
    text = _zpool((0, 0, 0, 0), (0, 0, 0, 5))
    other = _io_row("nvme0n1", 9, 9, 9, 9)
    rates = host_disks.storage_rates(
        _pool(text, "metapool", other), _pool(text, "metapool", other), elapsed=10.0
    )
    assert rates is not None
    assert (rates.writes_per_second, rates.reads_per_second) == (None, None)
    assert (rates.bytes_written_per_second, rates.bytes_read_per_second) == (None, None)


def test_a_pool_whose_counts_went_backwards_has_no_latency() -> None:
    a = _pool(_zpool((5, 6, 7, 8), (10, 5, 0, 0)), "metapool", _DISKSTATS)
    b = _pool(_zpool((5, 6, 7, 8), (1, 0, 0, 0)), "metapool", _DISKSTATS)
    rates = host_disks.storage_rates(a, b, elapsed=10.0)
    assert rates is not None
    # Mutation: keep negative bucket deltas -> a mean from minus counts.
    assert (rates.write_mean_ms, rates.write_high_ms) == (None, None)


# ---- fetch: real files and real subprocesses, nothing patched ----


def _proc(tmp_path: Path, mountinfo: str, diskstats: str, pressure: str | None) -> Path:
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "mountinfo").write_text(mountinfo)
    (proc / "diskstats").write_text(diskstats)
    if pressure is not None:
        (proc / "pressure").mkdir()
        (proc / "pressure" / "io").write_text(pressure)
    return proc


def _script(tmp_path: Path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


def test_a_reading_resolves_a_real_directory_and_a_pool_with_one_zpool_call(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    dev = os.stat(data).st_dev
    maj, mnr = os.major(dev), os.minor(dev)
    mountinfo = f"30 1 {maj}:{mnr} / {data} rw - zfs datapool/garage rw\n"
    zpool_out = tmp_path / "zpool.out"
    zpool_out.write_text(_zpool((5, 6, 7, 8), (0, 0, 0, 0)))
    calls = tmp_path / "calls"
    zpool = _script(tmp_path, "zpool", f'echo "$@" >> {calls}\ncat {zpool_out}\n')
    reading = host_disks.take_host_reading(
        StoragePaths(data=data, metadata=data),
        zpool,
        proc=_proc(tmp_path, mountinfo, _DISKSTATS, None),
        clock=iter([10.0, 10.2]).__next__,
    )
    assert isinstance(reading.data, PoolCounters)
    assert reading.data.name == "datapool"
    assert [m.name for m in reading.data.members] == ["sda", "sdb"]
    assert reading.metadata == reading.data
    # Midpoint of the diskstats read. Mutation: take the first clock -> 10.0.
    assert reading.monotonic == pytest.approx(10.1)
    # One call for every pool, with the flags that print raw cumulative histograms.
    assert calls.read_text().splitlines() == ["iostat -w -H -p -v -L -P datapool"]
    # A kernel without PSI. Mutation: report unreadable -> fails.
    assert reading.reason("pressure") == "unsupported"
    assert reading.io_full_avg60 is None


def test_a_reading_without_zpool_keeps_the_rest(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    dev = os.stat(data).st_dev
    mountinfo = f"30 1 {os.major(dev)}:{os.minor(dev)} / {data} rw - zfs datapool rw\n"
    reading = host_disks.take_host_reading(
        StoragePaths(
            data=data,
            metadata=None,
            failed=(GarageWritesFailure("metadata", "not_mounted"),),
        ),
        "/nonexistent/zpool",
        proc=_proc(
            tmp_path,
            mountinfo,
            _DISKSTATS,
            "full avg10=1.00 avg60=12.00 avg300=0 total=0\n",
        ),
    )
    assert reading.data is None
    assert reading.reason("data") == "zpool_missing"
    assert reading.reason("metadata") == "not_mounted"
    assert (reading.io_full_avg10, reading.io_full_avg60) == (1.0, 12.0)


def _config(tmp_path: Path, docker: str, toml: str) -> GarageConfig:
    config_path = tmp_path / "garage.toml"
    config_path.write_text(toml)
    return GarageConfig(
        enabled=True,
        container_name="garage",
        garage_binary="/garage",
        docker_binary=docker,
        config_path=config_path,
    )


_TOML = 'metadata_dir = "/var/lib/garage/meta"\ndata_dir = "/var/lib/garage/data"\n'


def test_find_storage_maps_both_dirs_with_one_docker_inspect(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    docker = _script(
        tmp_path,
        "docker",
        f'echo "$@" >> {calls}\n'
        "echo '[{\"Source\":\"/srv/meta\",\"Destination\":\"/var/lib/garage/meta\"},"
        "{\"Source\":\"/srv/data\",\"Destination\":\"/var/lib/garage/data\"}]'\n",
    )
    paths = host_disks.find_storage(_config(tmp_path, docker, _TOML))
    assert paths == StoragePaths(data=Path("/srv/data"), metadata=Path("/srv/meta"))
    # Mutation: drop --type container -> an image of the same name could answer.
    assert calls.read_text().splitlines() == [
        "inspect --type container --format {{json .Mounts}} garage"
    ]


def test_find_storage_names_a_docker_failure_and_a_timeout(tmp_path: Path) -> None:
    failing = _script(tmp_path, "docker-fails", "exit 1\n")
    paths = host_disks.find_storage(_config(tmp_path, failing, _TOML))
    assert (paths.data, paths.metadata) == (None, None)
    assert {f.reason for f in paths.failed} == {"docker_failed"}
    slow = _script(tmp_path, "docker-slow", "exec sleep 5\n")
    # Mutation: drop the timeout from subprocess.run -> the test takes 5 s and maps nothing.
    paths = host_disks.find_storage(_config(tmp_path, slow, _TOML), timeout=0.2)
    assert {f.reason for f in paths.failed} == {"timeout"}


# ---- test-hunt round: mount order, odd device names, renames and missing pools ----


def test_the_deepest_mount_wins_whatever_order_docker_lists_them() -> None:
    # docker inspect does not sort .Mounts. Mutation: the last match wins: killed
    # (the shallower /var/lib/garage, listed second, takes the meta path).
    mounts = [
        ("/var/lib/garage/meta", "/tank/garage/meta"),
        ("/var/lib/garage", "/srv/garage"),
    ]
    got = parse.host_path(mounts, PurePosixPath("/var/lib/garage/meta/db"))
    assert got == Path("/tank/garage/meta/db")


def test_a_disk_whose_name_ends_in_p_keeps_it() -> None:
    # The sixteenth SCSI disk is sdp; its partition sdp1. Mutation: drop the digit
    # check before the nvme-style "p": killed (sdp1 strips to "sd", no row, sdp1 itself).
    rows = parse.parse_diskstats(
        "   8     240 sdp 0 0 0 0 9 0 72 5 0 3 5 0 0 0 0 0 0\n"
        "   8     241 sdp1 0 0 0 0 9 0 72 5 0 3 5 0 0 0 0 0 0\n"
    )
    got = parse.whole_disk(rows, "sdp1")
    assert got is not None and got.name == "sdp"


def test_busy_is_capped_at_100_percent() -> None:
    # io_ticks can run past the wall clock between two reads. Mutation: no cap: killed (102.5).
    data, _ = host_disks.host_rates(
        _reading(_disk(10, 40, 80, 0), 0.0), _reading(_disk(20, 80, 160, 10_250), 10.0)
    )
    assert data is not None and data.busy_percent == 100.0


def test_a_write_time_that_went_back_has_no_latency() -> None:
    # A wrapped or reset write_ms. Mutation: drop ``waited >= 0``: killed (-3.0 ms).
    data, _ = host_disks.host_rates(
        _reading(_disk(10, 400, 80, 5), 0.0), _reading(_disk(20, 370, 160, 9), 10.0)
    )
    assert data is not None and data.write_mean_ms is None


def test_a_relative_dir_in_garage_toml_is_bad_body() -> None:
    # Mutation: accept any string: killed (a relative path joined under a mount).
    got = parse.parse_storage_dirs({"data_dir": "data", "metadata_dir": "/m"})
    assert got == {"data": "bad_body", "metadata": PurePosixPath("/m")}


def test_a_renamed_device_or_pool_between_readings_gives_no_rates() -> None:
    # The dir moved to another device mid-gap. Mutation: drop the name check: killed
    # (sdb's counters minus sda's read as one disk's writes).
    disk = host_disks.storage_rates(
        _disk(10, 40, 80, 5, "sda"), _disk(900, 9000, 8000, 900, "sdb"), 10.0
    )
    assert disk is None
    # Mutation: drop the pool name check: killed (two pools' histograms subtracted).
    a = PoolCounters("datapool", ((1048575, 5),), 0, (), 0, 0, 0)
    b = PoolCounters("metapool", ((1048575, 9),), 0, (), 0, 0, 0)
    assert host_disks.storage_rates(a, b, 10.0) is None


def test_a_pool_zpool_did_not_print_is_zpool_failed(tmp_path: Path) -> None:
    # Mutation: a missing pool is skipped silently: killed (data None with no reason).
    data = tmp_path / "data"
    data.mkdir()
    dev = os.stat(data).st_dev
    mountinfo = f"30 1 {os.major(dev)}:{os.minor(dev)} / {data} rw - zfs otherpool rw\n"
    zpool = _script(tmp_path, "zpool", "printf 'datapool\\n1048575\\t0\\t1\\n'\n")
    reading = host_disks.take_host_reading(
        StoragePaths(data=data, metadata=None),
        zpool,
        proc=_proc(tmp_path, mountinfo, _DISKSTATS, None),
    )
    assert reading.data is None
    assert reading.reason("data") == "zpool_failed"


def test_a_directory_that_vanished_is_unreadable_and_nothing_raises(
    tmp_path: Path,
) -> None:
    # A real os.stat on a missing path (fitness function 17: nothing patched).
    # Mutation: OSError from os.stat not caught: killed (take_host_reading raises).
    reading = host_disks.take_host_reading(
        StoragePaths(data=tmp_path / "gone", metadata=None),
        "/nonexistent/zpool",
        proc=_proc(tmp_path, _MOUNTINFO, _DISKSTATS, None),
    )
    assert reading.data is None
    assert reading.reason("data") == "unreadable"


def test_no_container_dirs_means_no_docker_call(tmp_path: Path) -> None:
    # garage.toml sets neither dir. Mutation: inspect docker anyway: killed (a call
    # recorded, and a docker hiccup would mask the real reason).
    calls = tmp_path / "calls"
    docker = _script(tmp_path, "docker", f'echo "$@" >> {calls}\necho "[]"\n')
    paths = host_disks.find_storage(
        _config(tmp_path, docker, "replication_factor = 3\n")
    )
    assert not calls.exists()
    assert {(f.part, f.reason) for f in paths.failed} == {
        ("data", "not_set"),
        ("metadata", "not_set"),
    }


def test_the_pool_high_percentile_is_the_power_of_two_bound() -> None:
    # zpool prints 2^n - 1 ns; the bucket is up to 2^n. Mutation: drop the +1: killed.
    a = PoolCounters("tank", ((1048575, 0),), 0, (), 0, 0, 0)
    b = PoolCounters("tank", ((1048575, 10),), 0, (), 0, 0, 0)
    rates = host_disks.storage_rates(a, b, 10.0)
    assert rates is not None
    assert rates.write_high_ms == 1048576 / 1e6


def test_two_members_equally_slow_name_the_busier() -> None:
    # Mutation: busy ignored on a tie: killed (max keeps the first, sda).
    a = (_disk(0, 0, 0, 0, "sda"), _disk(0, 0, 0, 0, "sdb"))
    b = (_disk(10, 50, 0, 1000, "sda"), _disk(10, 50, 0, 6000, "sdb"))
    pa = PoolCounters("tank", (), 0, a, 0, 0, 0)
    pb = PoolCounters("tank", (), 0, b, 0, 0, 0)
    rates = host_disks.storage_rates(pa, pb, 10.0)
    assert rates is not None and rates.worst_member is not None
    assert rates.worst_member.name == "sdb"
