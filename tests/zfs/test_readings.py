"""One ``pool_reading`` per pool per poll (CORE-013 d3, d4). Inputs are parsed
captures, changed with ``dataclasses.replace`` where a scenario is not captured."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from fitness.event_registry import check_event_registry
from stormpulse import events
from stormpulse.protocol import EventsBatchPayload, make
from stormpulse.zfs import readings
from stormpulse.zfs.config import ZfsConfig
from stormpulse.zfs.state import ZfsPool, ZfsState, parse_status
from stormpulse.zfs.state_reader import ZfsStateReader
from tests.zfs.test_captures import load_capture
from tests.zfs.test_state_reader import _Clock, _Zpool

_CONFIG = ZfsConfig(enabled=True)


def _state(scenario: str) -> ZfsState:
    return parse_status(json.dumps(load_capture(scenario)))


def _pool(scenario: str) -> ZfsPool:
    (pool,) = _state(scenario).pools
    return pool


def _readings() -> list[dict[str, Any]]:
    return [e for e in events.buffer().drain("t") if e["kind"] == "pool_reading"]


def _one(state: ZfsState) -> dict[str, Any]:
    readings.emit_readings(state)
    (reading,) = _readings()
    return reading


def test_a_poll_emits_one_reading_per_pool_and_a_served_tick_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zpool, clock = _Zpool(monkeypatch), _Clock()
    reader = ZfsStateReader(clock=clock)
    reader.collect(_CONFIG)
    assert [e["pool"] for e in _readings()] == ["backup", "tank"]
    clock.now += 299
    reader.collect(_CONFIG)
    assert _readings() == []
    reader.collect_fresh(_CONFIG)
    assert len(_readings()) == 2
    assert zpool.calls == 2


def test_a_failed_poll_emits_no_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    zpool = _Zpool(monkeypatch)
    zpool.rc = 1
    assert ZfsStateReader(clock=_Clock()).collect_fresh(_CONFIG) is None
    assert _readings() == []


def test_no_pools_emits_nothing() -> None:
    readings.emit_readings(_state("no_pools"))
    assert _readings() == []


def test_data_errors_on_an_online_pool_leave_as_a_count() -> None:
    reading = _one(_state("data_errors_online"))
    assert (reading["source"], reading["pool"], reading["state"]) == (
        "zfs",
        "tank",
        "ONLINE",
    )
    assert reading["data_errors"] == 1024
    assert (reading["scan_function"], reading["scan_state"]) == ("SCRUB", "FINISHED")
    assert len(reading["bad_devices"]) == 12
    assert reading["bad_devices_more"] == 0


def test_counts_sum_every_data_and_log_vdev() -> None:
    pool = _pool("data_errors_online")
    leaves = [leaf for top in pool.vdevs for leaf in top.children]
    reading = _one(_state("data_errors_online"))
    for field in ("read_errors", "write_errors", "checksum_errors"):
        assert reading[field] == sum(getattr(v, field) for v in leaves), field
    assert reading["checksum_errors"] > 0
    # A top-level vdev's own count and a log's count both join the sum.
    top = replace(pool.vdevs[0], read_errors=5)
    log = replace(_pool("spare_and_log").logs[0], write_errors=7)
    summed = _one(ZfsState(pools=(replace(pool, vdevs=(top,), logs=(log,)),)))
    assert summed["read_errors"] == reading["read_errors"] + 5
    assert summed["write_errors"] == reading["write_errors"] + 7


def test_a_healthy_pool_carries_an_empty_list_and_zero_counts() -> None:
    reading = _one(_state("healthy"))
    assert reading["bad_devices"] == []
    assert reading["bad_devices_more"] == 0
    assert (reading["read_errors"], reading["checksum_errors"]) == (0, 0)
    assert "scan_function" not in reading


def test_a_degraded_pool_lists_its_group_and_the_offline_disk() -> None:
    pool = _pool("degraded")
    (offline,) = [d for d in pool.vdevs[0].children if d.state != "ONLINE"]
    assert readings.bad_devices(pool) == [pool.vdevs[0].name, offline.name]


def test_an_idle_spare_is_healthy_and_a_failed_spare_is_listed() -> None:
    pool = _pool("spare_and_log")
    assert pool.spares[0].state == "AVAIL"
    assert readings.bad_devices(pool) == []
    for failed in ("FAULTED", "UNAVAIL", "REMOVED"):
        spare = replace(pool.spares[0], state=failed)
        assert readings.bad_devices(replace(pool, spares=(spare,))) == [spare.name]
    inuse = replace(pool.spares[0], state="INUSE")
    assert readings.bad_devices(replace(pool, spares=(inuse,))) == []


def test_an_in_use_spare_with_counts_is_not_summed_twice() -> None:
    """An in-use spare also sits in the data tree, so the spares list stays out of the sums."""
    pool = _pool("spare_and_log")
    spare = replace(
        pool.spares[0], state="INUSE", read_errors=0, write_errors=2, checksum_errors=4
    )
    reading = _one(ZfsState(pools=(replace(pool, spares=(spare,)),)))
    assert (reading["write_errors"], reading["checksum_errors"]) == (0, 0)
    assert reading["bad_devices"] == []


def test_a_log_device_with_errors_is_listed() -> None:
    pool = _pool("spare_and_log")
    log = replace(pool.logs[0], checksum_errors=1)
    assert readings.bad_devices(replace(pool, logs=(log,))) == [log.name]


def test_the_list_caps_at_16_names_and_counts_the_rest() -> None:
    pool = _pool("data_errors_online")
    wide = replace(pool, vdevs=pool.vdevs * 2)  # 12 bad devices each, 24 in all
    reading = _one(ZfsState(pools=(wide,)))
    assert reading["bad_devices"] == readings.bad_devices(wide)[:16]
    assert reading["bad_devices_more"] == 8


def test_a_reading_with_its_list_survives_the_wire_encoder() -> None:
    readings.emit_readings(_state("degraded"))
    batch = EventsBatchPayload(batch_id="b", events=events.buffer().drain("b"))
    sent = json.loads(make("agent", batch).to_json())
    (reading,) = sent["payload"]["events"]
    assert reading["bad_devices"] == readings.bad_devices(_pool("degraded"))
    assert isinstance(reading["data_errors"], int)


def test_an_undeclared_field_is_refused_and_function_16_is_clean() -> None:
    events.emit("pool_reading", source="zfs", pool="tank", path="/a/file")
    (dropped,) = events.buffer().drain("d")
    assert (dropped["kind"], dropped["undeclared"]) == ("dropped_events", 1)
    assert [v for v in check_event_registry() if "zfs" in v] == []
