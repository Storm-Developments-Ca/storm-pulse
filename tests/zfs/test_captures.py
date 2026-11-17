"""The ZFS fixtures are captures: ``zpool status -j --json-int`` from OpenZFS on
file vdevs, one per scenario, unedited. A parser test reads these and nothing
typed by hand; this pins that each file still shows the scenario its name claims."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

CAPTURES = Path(__file__).parent / "captures"

# One pool's facts: state, data error count, scan function, scan state, and the
# states of its data leaves that are not ONLINE.
Pool = tuple[str, int, str | None, str | None, list[str]]
_FINE: Pool = ("ONLINE", 0, None, None, [])

SCENARIOS: dict[str, dict[str, Pool]] = {
    "no_pools": {},
    "healthy": {"tank": _FINE},
    "degraded": {"tank": ("DEGRADED", 0, None, None, ["OFFLINE"])},
    "resilvering": {"tank": ("DEGRADED", 0, "RESILVER", "SCANNING", ["OFFLINE"])},
    "after_resilver": {"tank": ("ONLINE", 0, "RESILVER", "FINISHED", [])},
    "scrub_repaired": {"tank": ("ONLINE", 0, "SCRUB", "FINISHED", [])},
    "data_errors_online": {"tank": ("ONLINE", 1024, "SCRUB", "FINISHED", [])},
    "two_pools": {"backup": _FINE, "tank": _FINE},
    "spare_and_log": {"tank": _FINE},
}
_COUNTS = ("read_errors", "write_errors", "checksum_errors")


def load_capture(scenario: str) -> dict[str, Any]:
    """One scenario's whole ``zpool status -j --json-int`` document."""
    parsed: dict[str, Any] = json.loads(
        (CAPTURES / f"{scenario}.json").read_text(encoding="utf-8")
    )
    return parsed


def _leaves(vdev: dict[str, Any]) -> Iterator[dict[str, Any]]:
    children = vdev.get("vdevs")
    if not children:
        yield vdev
        return
    for child in children.values():
        yield from _leaves(child)


def _data_leaves(pool: dict[str, Any]) -> list[dict[str, Any]]:
    return [leaf for root in pool["vdevs"].values() for leaf in _leaves(root)]


def _facts(pool: dict[str, Any]) -> Pool:
    scan = pool.get("scan_stats", {})
    return (
        pool["state"],
        pool["error_count"],
        scan.get("function"),
        scan.get("state"),
        [leaf["state"] for leaf in _data_leaves(pool) if leaf["state"] != "ONLINE"],
    )


def test_every_capture_is_a_named_scenario_and_every_scenario_has_one() -> None:
    assert sorted(p.stem for p in CAPTURES.glob("*.json")) == sorted(SCENARIOS)


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_a_capture_shows_the_scenario_its_name_claims(scenario: str) -> None:
    doc = load_capture(scenario)
    assert doc["output_version"]["command"] == "zpool status"
    assert {name: _facts(pool) for name, pool in doc["pools"].items()} == SCENARIOS[
        scenario
    ]


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_every_count_is_an_exact_integer(scenario: str) -> None:
    """The argv's point: no ``"1K"``. A string here means a capture taken without it."""
    for pool in load_capture(scenario)["pools"].values():
        counts = [pool["error_count"]]
        counts += [leaf[key] for leaf in _data_leaves(pool) for key in _COUNTS]
        assert [c for c in counts if type(c) is not int] == []


def test_scrub_repaired_differs_from_healthy_only_below_the_pool() -> None:
    """Pool state and data errors read the same; one leaf's checksum count does not."""

    def checksums(scenario: str) -> list[int]:
        (pool,) = load_capture(scenario)["pools"].values()
        return sorted(leaf["checksum_errors"] for leaf in _data_leaves(pool))

    assert checksums("healthy") == [0] * 12
    assert checksums("scrub_repaired") == [0] * 11 + [1049]


def test_spares_and_logs_sit_beside_the_data_vdevs_not_under_them() -> None:
    """An idle spare reads ``AVAIL`` and carries no counters: not a bad device."""
    (pool,) = load_capture("spare_and_log")["pools"].values()
    (spare,) = pool["spares"].values()
    (log,) = pool["logs"].values()
    assert (spare["state"], log["state"], log["class"]) == ("AVAIL", "ONLINE", "log")
    assert not set(_COUNTS) & set(spare)
    assert len(_data_leaves(pool)) == 6
