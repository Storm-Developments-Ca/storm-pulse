"""Tests for the per-group quiet hour and failing run."""

from __future__ import annotations

from stormpulse.agent.log_watch import (
    QUIET_AFTER_SECONDS,
    STILL_FAILING_EVERY_SECONDS,
    UNKNOWN_ACKS_EVERY_SECONDS,
    LogGroupWatch,
    UnknownAcks,
)

HOUR = 3600.0
MINUTE = 60.0


class Clock:
    def __init__(self, at: float = 100.0) -> None:
        self.at = at

    def __call__(self) -> float:
        return self.at


def test_the_hour_is_one_hour() -> None:
    assert (
        QUIET_AFTER_SECONDS
        == STILL_FAILING_EVERY_SECONDS
        == UNKNOWN_ACKS_EVERY_SECONDS
        == HOUR
    )


def test_a_group_is_quiet_an_hour_after_process_start_not_before() -> None:
    clock = Clock()
    watch = LogGroupWatch(clock)
    clock.at += HOUR - 0.001
    assert not watch.quiet_due("g")
    clock.at += 0.001
    assert watch.quiet_due("g")


def test_any_batch_sent_starts_the_groups_hour_again() -> None:
    clock = Clock()
    watch = LogGroupWatch(clock)
    clock.at += HOUR
    watch.sent("g")
    clock.at += HOUR - 0.001
    assert not watch.quiet_due("g")
    clock.at += 0.001
    assert watch.quiet_due("g")


def test_one_groups_batch_leaves_anothers_hour_alone() -> None:
    clock = Clock()
    watch = LogGroupWatch(clock)
    clock.at += HOUR
    watch.sent("a")
    assert watch.quiet_due("b")


def test_a_failing_run_is_said_at_its_start_then_hourly() -> None:
    clock = Clock()
    watch = LogGroupWatch(clock)
    said = []
    for step in (0.0, 1.0, HOUR - 1.001, 0.001, 1.0):
        clock.at += step
        said.append(watch.read_failed("g"))
    assert said == [True, False, False, True, False]


def test_a_recovery_is_the_first_read_a_clean_minute_after_the_last_failure() -> None:
    clock = Clock()
    watch = LogGroupWatch(clock)
    assert not watch.read_ran("g")
    watch.read_failed("g")
    clock.at += 30.0
    watch.read_failed("g")
    clock.at += MINUTE - 0.001
    assert not watch.read_ran("g")
    clock.at += 0.001
    assert [watch.read_ran("g"), watch.read_ran("g")] == [True, False]


def test_a_source_failing_every_few_seconds_says_so_once_and_never_recovers() -> None:
    """A follow that restarts, runs and dies again: one failure, no flap."""
    clock = Clock()
    watch = LogGroupWatch(clock)
    said = []
    for _ in range(100):
        said.append(("failed", watch.read_failed("g")))
        clock.at += 5.0
        said.append(("ran", watch.read_ran("g")))
        clock.at += 1.0
    assert [what for what, due in said if due] == ["failed"]


def test_a_new_failing_run_after_a_recovery_is_said_at_once() -> None:
    clock = Clock()
    watch = LogGroupWatch(clock)
    watch.read_failed("g")
    clock.at += MINUTE
    assert watch.read_ran("g")
    assert watch.read_failed("g")


def test_failing_runs_are_per_group() -> None:
    clock = Clock()
    watch = LogGroupWatch(clock)
    watch.read_failed("a")
    assert watch.read_failed("b")
    clock.at += MINUTE
    assert not watch.read_ran("c")
    assert watch.read_ran("a")


def test_a_hundred_unknown_acks_in_an_hour_are_said_once_then_with_a_count() -> None:
    clock = Clock()
    acks = UnknownAcks(clock)
    said = [acks.seen()]
    for _ in range(99):
        clock.at += 1.0
        said.append(acks.seen())
    assert said == [1] + [0] * 99
    clock.at = 100.0 + HOUR - 0.001
    assert acks.due() == 0
    clock.at += 0.001
    assert [acks.due(), acks.due()] == [99, 0]


def test_an_unknown_ack_after_a_quiet_hour_is_said_at_once() -> None:
    clock = Clock()
    acks = UnknownAcks(clock)
    assert acks.due() == 0
    acks.seen()
    clock.at += HOUR
    assert acks.seen() == 1
