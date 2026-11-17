"""The ZFS fixtures are captures: ``zpool status -j`` from OpenZFS 2.4.1 on file
vdevs, one per scenario, unedited. A parser test reads these and nothing typed
by hand; this pins that each file still shows the scenario its name claims."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

CAPTURES = Path(__file__).parent / "captures"

# scenario -> (pool state, raw data-error count, scan function, scan state,
# leaf states that are not ONLINE). Counts are the strings ZFS printed.
SCENARIOS: dict[str, tuple[str, str, str | None, str | None, list[str]]] = {
    "healthy": ("ONLINE", "0", None, None, []),
    "degraded": ("DEGRADED", "0", None, None, ["OFFLINE"]),
    "resilvering": ("DEGRADED", "0", "RESILVER", "SCANNING", ["OFFLINE"]),
    "after_resilver": ("ONLINE", "0", "RESILVER", "FINISHED", []),
    "scrub_repaired": ("ONLINE", "0", "SCRUB", "FINISHED", []),
    "data_errors_online": ("ONLINE", "1K", "SCRUB", "FINISHED", []),
}


def load_capture(scenario: str) -> dict[str, Any]:
    """One scenario's whole ``zpool status -j`` document."""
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


def test_every_capture_is_a_named_scenario_and_every_scenario_has_one() -> None:
    assert sorted(p.stem for p in CAPTURES.glob("*.json")) == sorted(SCENARIOS)


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_a_capture_shows_the_scenario_its_name_claims(scenario: str) -> None:
    doc = load_capture(scenario)
    assert doc["output_version"]["command"] == "zpool status"
    (pool,) = doc["pools"].values()
    scan = pool.get("scan_stats", {})
    leaves = [leaf for root in pool["vdevs"].values() for leaf in _leaves(root)]
    assert (
        pool["state"],
        pool["error_count"],
        scan.get("function"),
        scan.get("state"),
        [leaf["state"] for leaf in leaves if leaf["state"] != "ONLINE"],
    ) == SCENARIOS[scenario]


def test_scrub_repaired_differs_from_healthy_only_below_the_pool() -> None:
    """Pool state and data errors read the same; the checksum counts do not."""

    def checksums(scenario: str) -> set[str]:
        (pool,) = load_capture(scenario)["pools"].values()
        roots = pool["vdevs"].values()
        return {leaf["checksum_errors"] for r in roots for leaf in _leaves(r)}

    assert checksums("healthy") == {"0"}
    assert checksums("scrub_repaired") == {"0", "1.03K"}
