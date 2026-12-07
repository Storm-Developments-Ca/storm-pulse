"""The five-minute writes reading on the wire: kicked off the collect path, one at a
time, cached between, rates against the last good reading, names never paths."""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from stormpulse.garage.config import GarageConfig
from stormpulse.garage.host_disks import HostReading, StoragePaths
from stormpulse.garage.host_disks_parse import DiskCounters
from stormpulse.garage.host_disks_zfs import PoolCounters
from stormpulse.garage.state_reader import GarageStateReader
from stormpulse.garage.writes import Counters, Histogram, WritesReading
from stormpulse.garage.writes_blocks import GarageNodeStats, GarageWritesFailure
from stormpulse.garage.writes_look import Look, Looker
from stormpulse.garage.writes_sampler import PERIOD_SECONDS, WritesSampler
from tests.garage.state_reader_support import Clock, patched, reader_config

_PATHS = StoragePaths(Path("/srv/garage/data"), Path("/srv/garage/meta"))
_WAIT = 5.0


def _garage(
    n: int, monotonic: float, s3: int = 1000, merkle: int = 500
) -> WritesReading:
    """Reading *n*: *s3* writes so far at 20 ms each, 4 KiB written per write."""
    return WritesReading(
        taken_at=f"2026-12-05T18:{n:02d}:00Z",
        stats=GarageNodeStats(7000, merkle, 3, 940, 1200, 2),
        busy_workers=1,
        counters=Counters(
            monotonic=monotonic,
            s3_write=Histogram(s3, s3 * 0.02, ((0.025, s3),)),
            s3_write_errors=0,
            bytes_written=s3 * 4096,
            block_write=Histogram(0, 0.0, ()),
            metadata_put=Histogram(0, 0.0, ()),
            s3_deletes=0,
        ),
        merkle_disabled=False,
    )


def _nothing(n: int) -> Look:
    garage = WritesReading(
        taken_at=f"2026-12-05T18:{n:02d}:00Z",
        stats=None,
        busy_workers=None,
        counters=None,
        merkle_disabled=None,
        failed=(GarageWritesFailure("garage_toml", "unreadable"),),
    )
    host = HostReading(
        monotonic=0.0,
        io_full_avg10=None,
        io_full_avg60=None,
        data=None,
        metadata=None,
        failed=(GarageWritesFailure("pressure", "unsupported"),),
    )
    return Look(garage, host, 0)


def _pool(monotonic: float, fast: int, slow: int) -> HostReading:
    """Data on pool ``tank`` over sda1 and sdb1; metadata on whole disk nvme0n1."""
    members = (
        DiskCounters("sda", 8, 0, 100 + fast, 100 + fast, 0, 0, 0, 0),
        DiskCounters("sdb", 8, 16, 100 + slow, 100 + slow * 9, 0, 0, 0, 0),
    )
    return HostReading(
        monotonic=monotonic,
        io_full_avg10=3.0,
        io_full_avg60=12.0,
        data=PoolCounters("tank", ((1_048_575, fast + slow),), 0, members, 0, 0, 0),
        metadata=DiskCounters("nvme0n1", 259, 0, fast, fast * 2, 0, 0, 0, 0),
    )


def _wait(done: Callable[[], bool]) -> None:
    deadline = threading.Event()
    for _ in range(int(_WAIT / 0.01)):
        if done():
            return
        deadline.wait(0.01)
    raise AssertionError("timed out waiting")


def test_a_blocked_reading_holds_no_collect_or_refresh_and_starts_no_second() -> None:
    # Mutations: _on_a_thread runs work inline (collect hangs, the join times
    # out); poll drops ``not self._running`` (a second reading starts).
    release = threading.Event()
    calls: list[float] = []
    clock = Clock()

    def blocked(config: GarageConfig) -> WritesReading:
        calls.append(clock.now)
        release.wait(_WAIT)
        return _garage(1, 0.0)

    sampler = WritesSampler(
        looker=Looker(
            take_garage=blocked,
            take_host=lambda p, _z: _pool(0.0, 0, 0),
            find=lambda c: _PATHS,
        ),
        clock=clock,
    )
    reader = GarageStateReader(clock=clock, writes=sampler.poll)
    got: list[object] = []

    def collect(fresh: bool) -> None:
        got.append(reader.collect(reader_config(), fresh=fresh))

    try:
        with patched():
            for fresh in (False, True):  # the periodic loop, then garage_refresh
                worker = threading.Thread(target=collect, args=(fresh,))
                worker.start()
                worker.join(_WAIT / 2)
                assert not worker.is_alive(), "collect waited on the reading"
                clock.now += PERIOD_SECONDS + 1
        assert len(got) == 2 and all(s is not None for s in got)
        assert calls == [0.0]
    finally:
        release.set()
    _wait(lambda: sampler.poll(reader_config()) is not None)


def test_six_pushes_inside_five_minutes_carry_the_same_reading() -> None:
    # Mutations: the period check reads ``>= 0`` (every poll starts a reading);
    # GarageStateReader.collect returns the state without ``writes``.
    clock = Clock()
    taken: Iterator[int] = iter(range(1, 10))

    sampler = WritesSampler(
        looker=Looker(
            take_garage=lambda c: _garage(next(taken), clock.now),
            take_host=lambda p, _z: _pool(clock.now, 0, 0),
            find=lambda c: _PATHS,
        ),
        clock=clock,
        start=lambda work: work(),
    )
    reader = GarageStateReader(clock=clock, writes=sampler.poll)
    with patched():
        first = reader.collect(reader_config())
        stamps = []
        for t in (40, 90, 140, 190, 240, 290):
            clock.now = t
            state = reader.collect(reader_config())
            assert state is not None and state.writes is not None
            stamps.append(state.writes.taken_at)
        clock.now = PERIOD_SECONDS
        reader.collect(reader_config())
        clock.now = PERIOD_SECONDS + 10
        later = reader.collect(reader_config())
    assert first is not None and first.writes is None  # none has succeeded yet
    assert stamps == ["2026-12-05T18:01:00Z"] * 6
    assert later is not None and later.writes is not None
    assert later.writes.taken_at == "2026-12-05T18:02:00Z"


def test_rates_against_the_previous_reading_storage_named_not_pathed() -> None:
    # Mutations: since's service rates *look* against itself (elapsed 0, None);
    # the first reading gets merkle_state(look.garage, ...) ("stalled"); a pool's
    # rates put a host path in ``name``; busy_worker_names left empty.
    first = Look(_garage(1, 0.0, s3=1000, merkle=500), _pool(0.0, 0, 0), 42)
    named = dataclasses.replace(
        _garage(6, 300.0, s3=1600, merkle=400),
        busy_worker_names=("Block resync worker #1",),
    )
    second = Look(named, _pool(300.0, 100, 100), 42)

    alone = first.since(None)
    assert alone.service is None and alone.stats is not None
    assert (alone.merkle_state, alone.data) == (None, None)
    assert alone.stats.merkle_queue == 500

    wire = second.since(first)
    assert wire.service is not None
    assert wire.service.elapsed_seconds == 300.0
    assert wire.service.s3_writes_per_minute == 120.0
    assert wire.service.bytes_written_per_second == 600 * 4096 / 300
    assert wire.merkle_state == "draining"
    assert (wire.busy_workers, wire.busy_worker_names) == (
        1,
        ("Block resync worker #1",),
    )
    assert wire.data is not None and wire.metadata is not None
    assert (wire.data.kind, wire.data.name) == ("zfs", "tank")
    assert wire.data.worst_member is not None
    assert wire.data.worst_member.name == "sdb"
    assert (wire.metadata.kind, wire.metadata.name) == ("device", "nvme0n1")
    assert "/srv/garage" not in repr(wire)


def test_an_empty_reading_keeps_the_last_good_one_and_rates_skip_it() -> None:
    # Mutation: _sample drops the nothing_read check (the empty look replaces the cache).
    clock = Clock()
    looks = iter(
        [
            Look(_garage(1, 0.0, s3=1000), _pool(0.0, 0, 0), 0),
            _nothing(6),
            Look(_garage(11, 600.0, s3=2200), _pool(600.0, 10, 10), 0),
        ]
    )
    pending: list[HostReading] = []

    def take_garage(config: GarageConfig) -> WritesReading:
        look = next(looks)
        pending.append(look.host)
        return look.garage

    sampler = WritesSampler(
        looker=Looker(
            take_garage=take_garage,
            take_host=lambda p, _z: pending.pop(),
            find=lambda c: _PATHS,
        ),
        clock=clock,
        start=lambda work: work(),
    )
    seen = []
    for t in (0.0, PERIOD_SECONDS, 2 * PERIOD_SECONDS, 2 * PERIOD_SECONDS + 1):
        clock.now = t
        seen.append(sampler.poll(reader_config()))
    assert seen[0] is None
    assert seen[1] is not None and seen[2] is not None
    assert seen[2].taken_at == "2026-12-05T18:01:00Z"  # the empty one never landed
    latest = seen[3]
    assert latest is not None and latest.taken_at == "2026-12-05T18:11:00Z"
    assert latest.service is not None
    assert latest.service.elapsed_seconds == 600.0
    assert latest.service.s3_writes_per_minute == 120.0


def test_a_docker_failure_is_looked_up_again_and_a_settled_answer_is_not() -> None:
    # Mutation: _RETRY_FIND is empty (a failed docker lookup sticks for the process).
    clock = Clock()
    answers = iter(
        [
            StoragePaths(None, None, (GarageWritesFailure("data", "docker_failed"),)),
            StoragePaths(
                None, Path("/srv/meta"), (GarageWritesFailure("data", "not_set"),)
            ),
        ]
    )
    finds: list[int] = []

    def find(config: GarageConfig) -> StoragePaths:
        finds.append(1)
        return next(answers)

    sampler = WritesSampler(
        looker=Looker(
            take_garage=lambda c: _garage(1, clock.now),
            take_host=lambda p, _z: _pool(clock.now, 0, 0),
            find=find,
        ),
        clock=clock,
        start=lambda work: work(),
    )
    for t in (0.0, PERIOD_SECONDS, 2 * PERIOD_SECONDS):
        clock.now = t
        sampler.poll(reader_config())
    assert len(finds) == 2


def test_a_thread_that_would_not_start_leaves_the_next_poll_free_to_try() -> None:
    # Mutation: poll's except clause no longer calls _finish (running sticks True).
    clock = Clock()
    attempts: list[int] = []

    def start(work: Callable[[], None]) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("can't start new thread")
        work()

    sampler = WritesSampler(
        looker=Looker(
            take_garage=lambda c: _garage(1, clock.now),
            take_host=lambda p, _z: _pool(clock.now, 0, 0),
            find=lambda c: _PATHS,
        ),
        clock=clock,
        start=start,
    )
    with pytest.raises(RuntimeError):
        sampler.poll(reader_config())
    clock.now = PERIOD_SECONDS
    sampler.poll(reader_config())
    assert len(attempts) == 2


# ---- test-hunt round: what "nothing read" means, and what the wire keeps ----


def _one_part(part: str) -> Look:
    """``_nothing`` with exactly one part read."""
    empty = _nothing(1)
    g, h = empty.garage, empty.host
    stats = GarageNodeStats(0, 0, 0, 0, 0, 0)
    disk = DiskCounters("sda", 8, 0, 0, 0, 0, 0, 0, 0)
    garage_parts: dict[str, dict[str, Any]] = {
        "stats": {"stats": stats},
        "busy_workers": {"busy_workers": 0},
        "merkle_disabled": {"merkle_disabled": False},
    }
    host_parts: dict[str, dict[str, Any]] = {
        "data": {"data": disk},
        "metadata": {"metadata": disk},
        "pressure": {"io_full_avg10": 0.0, "io_full_avg60": 0.0},
    }
    if part in garage_parts:
        g = dataclasses.replace(g, **garage_parts[part])
    else:
        h = dataclasses.replace(h, **host_parts[part])
    return Look(g, h, 0)


@pytest.mark.parametrize(
    "part", ["stats", "busy_workers", "merkle_disabled", "data", "metadata", "pressure"]
)
def test_one_part_read_is_a_reading_not_nothing(part: str) -> None:
    # Mutations: nothing_read skips g.stats / g.merkle_disabled / h.data: killed
    # (a look holding only that part is thrown away as empty).
    assert _nothing(1).nothing_read()
    assert not _one_part(part).nothing_read()


def test_the_wire_carries_the_failed_parts_and_the_whole_looks_time() -> None:
    # Mutation: since drops ``failed``: killed. Mutation: took_ms not the Looker's
    # own timing of the whole look: killed (0, not 4200).
    clock = Clock()
    gone = (GarageWritesFailure("workers", "timeout"),)

    def slow(config: GarageConfig) -> WritesReading:
        clock.now += 4.2
        return dataclasses.replace(_garage(1, 0.0), busy_workers=None, failed=gone)

    sampler = WritesSampler(
        looker=Looker(
            take_garage=slow,
            take_host=lambda p, _z: _pool(0.0, 0, 0),
            find=lambda c: _PATHS,
            clock=clock,
        ),
        clock=clock,
        start=lambda work: work(),
    )
    sampler.poll(reader_config())
    wire = sampler.poll(reader_config())
    assert wire is not None
    assert wire.failed == gone
    assert wire.took_ms == 4200


def test_a_docker_timeout_is_looked_up_again() -> None:
    # Mutation: _RETRY_FIND without "timeout": killed (a slow docker at boot sticks).
    answers = iter(
        [
            StoragePaths(None, None, (GarageWritesFailure("data", "timeout"),)),
            _PATHS,
        ]
    )
    finds: list[int] = []

    def find(config: GarageConfig) -> StoragePaths:
        finds.append(1)
        return next(answers)

    looker = Looker(
        take_garage=lambda c: _garage(1, 0.0),
        take_host=lambda p, _z: _pool(0.0, 0, 0),
        find=find,
    )
    for _ in range(3):
        looker.look(reader_config())
    assert len(finds) == 2


def test_pressure_is_the_later_looks() -> None:
    # The kernel already averages PSI. Mutation: since reads pressure from *previous*:
    # killed (1.0 and 2.0).
    def at(avg10: float, avg60: float) -> Look:
        host = dataclasses.replace(
            _pool(0.0, 0, 0), io_full_avg10=avg10, io_full_avg60=avg60
        )
        return Look(_garage(1, 0.0), host, 0)

    wire = at(30.0, 40.0).since(at(1.0, 2.0))
    assert (wire.io_full_avg10, wire.io_full_avg60) == (30.0, 40.0)


def test_the_host_read_gets_the_configured_zpool_path() -> None:
    # Mutation: Looker passes a fixed path, not ``config.zpool_binary``: killed.
    seen: list[str] = []

    def take_host(_paths: StoragePaths, zpool: str) -> HostReading:
        seen.append(zpool)
        return _pool(0.0, 0, 0)

    looker = Looker(
        take_garage=lambda c: _garage(1, 0.0),
        take_host=take_host,
        find=lambda c: _PATHS,
    )
    looker.look(dataclasses.replace(reader_config(), zpool_binary="/opt/zfs/zpool"))
    assert seen == ["/opt/zfs/zpool"]
