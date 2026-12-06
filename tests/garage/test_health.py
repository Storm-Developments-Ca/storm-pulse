"""``stormpulse garage investigate health``: verdicts from two readings and the log.

Judges run on canned readings and log lines; ``run_health`` runs on stand-in
takers, so nothing reaches Garage, docker or /proc.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import NoReturn

import pytest

from stormpulse.garage.config import GarageConfig
from stormpulse.garage.host_disks import HostReading, StoragePaths
from stormpulse.garage.host_disks_parse import DiskCounters
from stormpulse.garage.investigate import Readings, judge_health, run_health
from stormpulse.garage.writes import Counters, Histogram, WritesReading
from stormpulse.garage.writes_blocks import GarageNodeStats, GarageWritesFailure
from stormpulse.garage.writes_look import Look, Looker
from stormpulse.sdk.investigate import CaseFile, SuspectReport, Verdict, Window

_CONFIG = GarageConfig(
    enabled=True,
    container_name="garage",
    garage_binary="/garage",
    docker_binary="/usr/bin/docker",
    config_path=Path("/etc/garage/garage.toml"),
)
_LIVE = Window(since=datetime(2026, 12, 5, 9, 0))
_PAST = Window(since=datetime(2026, 12, 4, 9, 0), until=datetime(2026, 12, 4, 10, 0))
_QUIET_LOG: list[str] = ["2026-12-05T09:01:00.1Z  INFO garage_api: request"]


def _counters(monotonic: float, s3: int) -> Counters:
    return Counters(
        monotonic=monotonic,
        s3_write=Histogram(s3, s3 * 0.040, ((0.05, s3),)),
        s3_write_errors=0,
        bytes_written=s3 * 1_000_000,
        block_write=Histogram(0, 0.0, ()),
        metadata_put=Histogram(s3, s3 * 0.002, ()),
    )


def _garage(
    merkle: int,
    *,
    monotonic: float = 0.0,
    errors: int = 0,
    disabled: bool | None = False,
    failed: tuple[GarageWritesFailure, ...] = (),
) -> WritesReading:
    return WritesReading(
        taken_at="2026-12-05T09:00:00Z",
        stats=GarageNodeStats(7000, merkle, 3, 940, 1200, errors),
        busy_workers=1,
        counters=_counters(monotonic, 1000 + int(monotonic) * 50),
        merkle_disabled=disabled,
        failed=failed,
    )


def _host(monotonic: float, io60: float | None, writes: int = 0) -> HostReading:
    disk = DiskCounters("sda", 8, 0, 100 + writes, 400 + writes * 4, 0, 0, 0, 0)
    return HostReading(
        monotonic=monotonic,
        io_full_avg10=io60,
        io_full_avg60=io60,
        data=disk,
        metadata=disk,
        failed=()
        if io60 is not None
        else (GarageWritesFailure("pressure", "unsupported"),),
    )


def _readings(
    before: WritesReading, after: WritesReading, io60: float | None = 2.0
) -> Readings:
    return Readings(
        Look(before, _host(0.0, io60), 0), Look(after, _host(10.0, io60, writes=50), 0)
    )


def _case(readings: Readings | None, log: list[str] | None = _QUIET_LOG) -> CaseFile:
    return judge_health(_CONFIG, _LIVE if readings else _PAST, readings, log)


def _get(case: CaseFile, suspect: str) -> SuspectReport:
    return next(r for r in case.reports if r.suspect == suspect)


def test_a_draining_merkle_queue_over_the_limit_is_still_implicated() -> None:
    # Mutation: ``b > MERKLE_QUEUE_LIMIT`` -> ``b > a`` (shrinking acquits): killed.
    # Mutation: ``avg60 >= IO_PRESSURE_LIMIT`` -> ``avg60 > 50``: killed.
    case = _case(_readings(_garage(26_056), _garage(26_004, monotonic=10.0), io60=41.0))
    merkle = _get(case, "Merkle queue")
    assert merkle.verdict is Verdict.IMPLICATED
    assert "26,056 -> 26,004 in 10 s: draining, -312/min" in merkle.evidence
    assert _get(case, "IO pressure").verdict is Verdict.IMPLICATED


@pytest.mark.parametrize(
    ("before", "after", "verdict", "state"),
    [
        (26_056, 26_056, Verdict.IMPLICATED, "stalled"),
        (80, 80, Verdict.CLEARED, "stalled"),
        (100, 101, Verdict.IMPLICATED, "accumulating"),
        (101, 100, Verdict.CLEARED, "draining"),
    ],
)
def test_merkle_queue_is_judged_on_its_length_against_100(
    before: int, after: int, verdict: Verdict, state: str
) -> None:
    # Mutation: ``b > MERKLE_QUEUE_LIMIT`` -> ``b >= MERKLE_QUEUE_LIMIT``: killed (101 -> 100).
    # Mutation: judge ``a`` instead of ``b``: killed (100 -> 101).
    merkle = _get(_case(_readings(_garage(before), _garage(after))), "Merkle queue")
    assert merkle.verdict is verdict
    assert f": {state}," in merkle.evidence


def test_updater_off_gives_no_merkle_verdict_and_says_so() -> None:
    # Mutation: drop the ``if after.merkle_disabled: return None`` branch: killed.
    case = _case(_readings(_garage(0), _garage(0, disabled=True)))
    assert "Merkle queue" not in [r.suspect for r in case.reports]
    assert any("disable_merkle_updater = true" in q for q in case.open_questions)


def test_merkle_with_garage_toml_unread_is_inconclusive() -> None:
    # Mutation: drop the ``merkle_disabled is None`` branch: killed (judged CLEARED).
    toml = (GarageWritesFailure("garage_toml", "unreadable"),)
    after = _garage(40, disabled=None, failed=toml)
    merkle = _get(_case(_readings(_garage(40, disabled=None), after)), "Merkle queue")
    assert merkle.verdict is Verdict.INCONCLUSIVE
    assert merkle.remedy == "grep disable_merkle_updater /etc/garage/garage.toml"


def test_maintenance_alone_is_cleared_and_beside_pressure_is_implicated() -> None:
    # Mutation: maintenance lines -> IMPLICATED whatever the partners say: killed.
    # Mutation: drop the IMPLICATED-partner branch: killed.
    log = [
        "2026-12-05T09:10:00.5Z  INFO garage_block::repair: "
        "Scrub worker initializing, now performing datastore scrub"
    ]
    calm = _get(_case(_readings(_garage(40), _garage(40)), log), "maintenance load")
    assert calm.verdict is Verdict.CLEARED
    assert calm.evidence == "scrub 1; first at 2026-12-05 09:10:00"
    hot = _readings(_garage(40), _garage(40), io60=41.0)
    loaded = _get(_case(hot, log), "maintenance load")
    assert loaded.verdict is Verdict.IMPLICATED
    assert "IO pressure" in loaded.detail


def test_maintenance_beside_an_unknown_partner_is_inconclusive() -> None:
    # Mutation: drop the INCONCLUSIVE-partner branch: killed (falls to CLEARED).
    log = [
        "2026-12-05T09:10:00Z  INFO garage_model::snapshot: Snapshotting metadata db to x"
    ]
    report = _get(_case(None, log), "maintenance load")
    assert report.verdict is Verdict.INCONCLUSIVE
    assert report.evidence.startswith("snapshot 1")


def test_any_resync_error_is_implicated() -> None:
    # Mutation: ``resync_errors > 0`` -> ``resync_errors > 3``: killed.
    case = _case(_readings(_garage(40), _garage(40, errors=3)))
    report = _get(case, "resync errors")
    assert report.verdict is Verdict.IMPLICATED
    assert "resync length 1,200 and GC todo 940" in report.detail
    clean = _get(_case(_readings(_garage(40), _garage(40))), "resync errors")
    assert clean.verdict is Verdict.CLEARED


def test_no_shutdown_lines_is_inconclusive_not_cleared() -> None:
    # Mutation: no lines -> CLEARED: killed.
    report = _get(_case(_readings(_garage(40), _garage(40))), "garage shutdowns")
    assert report.verdict is Verdict.INCONCLUSIVE
    assert report.evidence == "no graceful shutdown seen"
    assert "RestartCount" in report.remedy


def test_garage_shutdown_lines_are_read_exactly() -> None:
    # Mutation: a single worker's plain ``exited`` counted as a drain: killed (case 1).
    # Mutation: drop the drained-with-no-closing-line check: killed (case 2).
    single = ["2026-12-05T09:00:01Z  INFO w: Worker Block scrub worker (TID 4) exited"]
    assert _get(_case(None, single), "garage shutdowns").verdict is Verdict.INCONCLUSIVE
    drained = [
        "2026-12-05T09:05:00.1Z  INFO w: Worker resync (TID 1) exited (last state: Idle)",
        "2026-12-05T09:05:00.2Z  INFO w: All workers exited peacefully \\o/",
        "2026-12-05T09:30:00.1Z  INFO w: Worker resync (TID 1) exited (last state: Busy)",
    ]
    report = _get(_case(None, drained), "garage shutdowns")
    assert report.verdict is Verdict.IMPLICATED
    assert report.evidence == (
        "2026-12-05 09:05:00 graceful; "
        "workers drained with no closing line (killed mid-shutdown?)"
    )


def test_unread_log_makes_both_log_suspects_inconclusive() -> None:
    # Mutation: ``_no_log`` returns CLEARED: killed.
    # Mutation: ``--until`` left out of the docker argv: killed.
    case = _case(None, log=None)
    for suspect in ("maintenance load", "garage shutdowns"):
        report = _get(case, suspect)
        assert report.verdict is Verdict.INCONCLUSIVE
        assert report.remedy == (
            "/usr/bin/docker logs --timestamps --since 2026-12-04T09:00:00 "
            "--until 2026-12-04T10:00:00 garage"
        )


def test_a_missing_part_names_the_command_that_would_supply_it() -> None:
    # Mutation: ``_missing_garage`` remedy always "stormpulse garage writes": killed.
    # Mutation: IO pressure INCONCLUSIVE without its remedy: killed.
    gone = (
        GarageWritesFailure("node_stats", "not_configured"),
        GarageWritesFailure("metrics", "timeout"),
    )
    blank = WritesReading("2026-12-05T09:00:00Z", None, None, None, False, gone)
    case = _case(_readings(blank, blank, io60=None))
    assert _get(case, "Merkle queue").remedy == "stormpulse garage init"
    assert _get(case, "resync errors").verdict is Verdict.INCONCLUSIVE
    s3 = _get(case, "S3 write service")
    assert (s3.verdict, s3.remedy) == (Verdict.INCONCLUSIVE, "stormpulse garage writes")
    assert "timeout" in s3.evidence
    io = _get(case, "IO pressure")
    assert (io.verdict, io.remedy) == (Verdict.INCONCLUSIVE, "cat /proc/pressure/io")


def test_s3_service_is_evidence_without_a_verdict() -> None:
    # Mutation: s3 evidence reads the before reading's counters only: killed (no rates).
    case = _case(_readings(_garage(40), _garage(40, monotonic=10.0)))
    s3 = _get(case, "S3 write service")
    assert s3.verdict is Verdict.INCONCLUSIVE
    assert s3.evidence.startswith(
        "3,000.0 writes/min, mean 40.0 ms, p95 50.0 ms, 50.0 MB/s"
    )
    assert "data: device sda, write 4.0 ms" in _get(case, "IO pressure").detail


def test_io_pressure_names_the_busy_workers_as_evidence_and_judges_nothing_from_them() -> (
    None
):
    # Mutation: _io_pressure leaves the note out of its detail: killed.
    # Mutation: a busy worker implicates IO pressure: killed (io60 2 is CLEARED).
    import dataclasses

    busy = dataclasses.replace(
        _garage(40, monotonic=10.0),
        busy_workers=2,
        busy_worker_names=("object Merkle", "Block resync worker #1"),
    )
    io = _get(_case(_readings(_garage(40), busy)), "IO pressure")
    assert io.verdict is Verdict.CLEARED
    assert io.detail.endswith("; busy workers: object Merkle, Block resync worker #1")
    unread = _get(_case(_readings(busy, busy, io60=None)), "IO pressure")
    assert unread.verdict is Verdict.INCONCLUSIVE
    assert "busy workers: object Merkle, Block resync worker #1" in unread.detail


def test_past_window_takes_no_reading() -> None:
    # Mutation: ``window.until is None`` -> ``True``: killed (a reading is taken).
    def no(*_args: object) -> NoReturn:
        raise AssertionError("no reading for a past window")

    case = run_health(
        _CONFIG,
        _PAST,
        looker=Looker(take_garage=no, take_host=no, find=no),
        read_log=lambda *_: _QUIET_LOG,
    )
    for suspect in ("S3 write service", "IO pressure", "Merkle queue", "resync errors"):
        report = _get(case, suspect)
        assert (report.verdict, report.evidence) == (
            Verdict.INCONCLUSIVE,
            "readings are live only",
        )


def test_live_window_takes_two_readings_ten_seconds_apart() -> None:
    # Mutation: ``sleep(READING_GAP_SECONDS)`` -> ``sleep(1.0)``: killed.
    # Mutation: elapsed from the sleep, not the readings' clock: killed (rate is
    # -312/min, not -260).
    queue = iter([26_056, 26_004])
    read_at = iter([0.2, 12.2])
    slept: list[float] = []
    case = run_health(
        _CONFIG,
        _LIVE,
        looker=Looker(
            take_garage=lambda _c: _garage(next(queue)),
            take_host=lambda _p, _z: _host(next(read_at), 2.0),
            find=lambda _c: StoragePaths(None, None),
        ),
        read_log=lambda *_: _QUIET_LOG,
        sleep=slept.append,
    )
    assert slept == [10.0]
    assert "in 12 s: draining, -260/min" in _get(case, "Merkle queue").evidence


# ---- test-hunt round: boundaries the brief rules and the log's real stream ----


@pytest.mark.parametrize(
    ("io60", "verdict"),
    [(10.0, Verdict.IMPLICATED), (9.9, Verdict.CLEARED)],
)
def test_io_pressure_of_exactly_10_is_implicated_and_just_under_is_cleared(
    io60: float, verdict: Verdict
) -> None:
    # Brief decision 10: "10 or more". Mutation: ``>=`` -> ``>``: killed (10.0 CLEARED).
    # Mutation: IO_PRESSURE_LIMIT = 20.0: killed (10.0 CLEARED).
    report = _get(_case(_readings(_garage(40), _garage(40), io60=io60)), "IO pressure")
    assert report.verdict is verdict


def test_a_single_resync_error_is_implicated() -> None:
    # Brief decision 9: any block. Mutation: ``resync_errors > 0`` -> ``> 1``: killed.
    report = _get(_case(_readings(_garage(40), _garage(40, errors=1))), "resync errors")
    assert report.verdict is Verdict.IMPLICATED


def test_maintenance_beside_an_implicated_merkle_queue_is_implicated_with_quiet_io() -> (
    None
):
    # Brief decision 11: IO pressure OR the Merkle queue. Mutation: partners carry
    # IO pressure only: killed (CLEARED at io60 2).
    log = ["2026-12-05T09:10:00Z  INFO garage_api: Launching a full sync of tables"]
    case = _case(_readings(_garage(26_056), _garage(26_004), io60=2.0), log)
    assert _get(case, "IO pressure").verdict is Verdict.CLEARED
    report = _get(case, "maintenance load")
    assert report.verdict is Verdict.IMPLICATED
    assert report.detail == "Running beside implicated Merkle queue."


def test_a_graceful_shutdown_is_not_also_called_a_kill() -> None:
    # Mutation: a closing line no longer resets the drain flag: killed (the drains
    # before "All workers exited peacefully" add a "killed mid-shutdown?" entry).
    log = [
        "2026-12-05T09:05:00.1Z  INFO w: Worker resync (TID 1) exited (last state: Idle)",
        "2026-12-05T09:05:00.1Z  INFO w: Worker object Merkle (TID 2) exited (last state: Busy)",
        "2026-12-05T09:05:00.2Z  INFO w: All workers exited peacefully \\o/",
    ]
    report = _get(_case(None, log), "garage shutdowns")
    assert (report.verdict, report.evidence) == (
        Verdict.IMPLICATED,
        "2026-12-05 09:05:00 graceful",
    )


def test_a_shutdown_past_garages_deadline_is_named_forced() -> None:
    # worker.rs:164. Mutation: drop the "Some workers could not exit in time" marker:
    # killed (the drain reads as a kill with no closing line).
    log = [
        "2026-12-05T09:05:00.1Z  INFO w: Worker resync (TID 1) exited (last state: Busy)",
        "2026-12-05T09:05:08.1Z ERROR w: Some workers could not exit in time, we are "
        "cancelling some things in the middle",
    ]
    report = _get(_case(None, log), "garage shutdowns")
    assert report.evidence == "2026-12-05 09:05:08 forced after 8 s"


def test_the_log_is_read_from_stderr_where_garage_writes_it(tmp_path: Path) -> None:
    # Garage logs to stderr (src/garage/main.rs). A stand-in docker prints the drain
    # there. Mutation: read stdout only: killed (shutdowns INCONCLUSIVE, no lines).
    argv = tmp_path / "argv"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        f'echo "$@" > {argv}\n'
        "echo '2026-12-04T09:30:00.2Z  INFO w: All workers exited peacefully' >&2\n"
    )
    docker.chmod(0o755)
    config = GarageConfig(
        enabled=True,
        container_name="garage",
        garage_binary="/garage",
        docker_binary=str(docker),
        config_path=Path("/etc/garage/garage.toml"),
    )
    case = run_health(config, _PAST)
    report = _get(case, "garage shutdowns")
    assert (report.verdict, report.evidence) == (
        Verdict.IMPLICATED,
        "2026-12-04 09:30:00 graceful",
    )
    assert argv.read_text().split() == [
        "logs",
        "--timestamps",
        "--since",
        "2026-12-04T09:00:00",
        "--until",
        "2026-12-04T10:00:00",
        "garage",
    ]


def test_pressure_unread_names_why_and_is_not_judged() -> None:
    # Mutation: the unread-pressure branch returns CLEARED: killed.
    report = _get(_case(_readings(_garage(40), _garage(40), io60=None)), "IO pressure")
    assert report.verdict is Verdict.INCONCLUSIVE
    assert report.evidence == "/proc/pressure/io not read: unsupported"
