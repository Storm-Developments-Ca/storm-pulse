"""The parser and the state blob, read from the captures alone (CORE-013 d5)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from stormpulse.zfs.state import (
    ZfsState,
    ZfsStatusUnparseable,
    ZfsVdev,
    parse_status,
)
from stormpulse.zfs.wire_shape import zfs_wire_shape
from tests.zfs.test_captures import SCENARIOS, load_capture


def _parse(scenario: str) -> ZfsState:
    return parse_status(json.dumps(load_capture(scenario)))


def _leaves(vdev: ZfsVdev) -> Iterator[ZfsVdev]:
    if not vdev.children:
        yield vdev
    for child in vdev.children:
        yield from _leaves(child)


def _keys(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _keys(value)
    elif isinstance(node, list | tuple):
        for item in node:
            yield from _keys(item)


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_every_capture_parses_to_the_facts_it_pins(scenario: str) -> None:
    """Pool name, state, data errors, scan and not-ONLINE data leaves, as test_captures pins them."""
    facts = {
        p.name: (
            p.state,
            p.error_count,
            p.scan.function if p.scan else None,
            p.scan.state if p.scan else None,
            [
                leaf.state
                for v in p.vdevs
                for leaf in _leaves(v)
                if leaf.state != "ONLINE"
            ],
        )
        for p in _parse(scenario).pools
    }
    assert facts == SCENARIOS[scenario]


def test_pools_keep_the_order_zpool_prints_and_none_is_empty() -> None:
    assert [p.name for p in _parse("two_pools").pools] == ["backup", "tank"]
    assert _parse("no_pools").pools == ()


def test_every_device_reaches_the_blob_with_its_counts() -> None:
    (pool,) = _parse("scrub_repaired").pools
    (raidz,) = pool.vdevs
    assert (raidz.name, raidz.vdev_type, len(raidz.children)) == (
        "raidz2-0",
        "raidz",
        12,
    )
    counts = [
        (d.read_errors, d.write_errors, d.checksum_errors) for d in raidz.children
    ]
    assert sorted(counts) == [(0, 0, 0)] * 11 + [(0, 0, 1049)]


def test_spares_and_logs_reach_the_blob_beside_the_data_vdevs() -> None:
    """An idle spare carries no counters, so its counts read None, not 0."""
    (pool,) = _parse("spare_and_log").pools
    (spare,) = pool.spares
    (log,) = pool.logs
    assert (spare.state, spare.read_errors, spare.checksum_errors) == (
        "AVAIL",
        None,
        None,
    )
    assert (log.state, log.vdev_type, log.write_errors) == ("ONLINE", "file", 0)
    assert sum(1 for v in pool.vdevs for _ in _leaves(v)) == 6
    blob = _parse("spare_and_log").to_dict()["pools"][0]
    assert [len(blob["spares"]), len(blob["logs"])] == [1, 1]


def test_a_replacement_nests_old_and_new_disk_under_replacing() -> None:
    (pool,) = _parse("resilvering").pools
    replacing = pool.vdevs[0].children[0]
    assert replacing.vdev_type == "replacing"
    assert [d.state for d in replacing.children] == ["OFFLINE", "ONLINE"]


def test_the_blob_is_json_with_no_guid_and_no_read_stamp() -> None:
    """A guid past 2^63 breaks a JavaScript reader; the stamp rides the envelope."""
    blob = _parse("spare_and_log").to_dict()
    keys = set(_keys(json.loads(json.dumps(blob))))
    assert not {k for k in keys if "guid" in k}
    assert "read" not in keys
    assert keys <= {f for c in zfs_wire_shape()["classes"].values() for f in c}


def _broken(mutate: Any) -> str:
    doc = load_capture("spare_and_log")
    mutate(doc["pools"]["tank"])
    return json.dumps(doc)


@pytest.mark.parametrize(
    "stdout",
    [
        pytest.param(json.dumps(load_capture("healthy"))[:-3], id="truncated"),
        pytest.param(json.dumps([]), id="not-an-object"),
        pytest.param(json.dumps({"output_version": {}}), id="no-pools"),
        pytest.param(_broken(lambda p: p.pop("state")), id="pool-state-missing"),
        pytest.param(_broken(lambda p: p.update(error_count="1K")), id="count-string"),
        pytest.param(_broken(lambda p: p.update(error_count=True)), id="count-bool"),
        pytest.param(
            _broken(lambda p: p["vdevs"].update(extra=p["vdevs"]["tank"])),
            id="two-roots",
        ),
        pytest.param(
            _broken(lambda p: p["logs"]["/srv/zfs/tank/log.img"].pop("name")),
            id="log-name-missing",
        ),
    ],
)
def test_output_it_cannot_type_is_refused_not_guessed(stdout: str) -> None:
    with pytest.raises(ZfsStatusUnparseable):
        parse_status(stdout)


@pytest.mark.parametrize(
    "key",
    ["function", "state", "start_time", "end_time", "to_examine", "examined", "errors"],
)
def test_a_scan_missing_any_figure_it_reports_is_refused(key: str) -> None:
    doc = load_capture("data_errors_online")
    doc["pools"]["tank"]["scan_stats"].pop(key)
    with pytest.raises(ZfsStatusUnparseable):
        parse_status(json.dumps(doc))
