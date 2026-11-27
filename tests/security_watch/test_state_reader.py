"""Two speeds on the state loop: an accepted login leaves on the tick that reads
it, failed attempts leave once an hour as counts. The journal is a fake that
serves the real captures with its own cursors and times; the events are real."""

from __future__ import annotations

import itertools
import json
import stat
import threading
from pathlib import Path
from typing import Any

import pytest

from stormpulse import events
from stormpulse.integrations import integration_command_specs
from stormpulse.security_watch import integration
from stormpulse.security_watch.config import parse_security_watch_config
from stormpulse.security_watch.integration import SECURITY_WATCH_INTEGRATION
from stormpulse.security_watch.journal import (
    JournalReadFailed,
    JournalSeekFailed,
    Record,
)
from stormpulse.security_watch.state_reader import SecurityWatchStateReader
from tests.security_watch.test_sshd import lines
from tests.security_watch.test_sshd import record as sshd_record

H = 1795788000  # the top of a UTC hour: 2026-11-27T14:00:00Z
CONFIG = parse_security_watch_config({"enabled": True, "ssh_logins": True})
# Six failed connections per OpenSSH version: twelve, from six sources.
FAILED_SCENARIOS = (
    "failed_password",
    "failed_password_ipv6",
    "invalid_user_password",
    "invalid_user_no_password",
    "too_many_failures",
    "failed_keyboard_interactive_invalid_user",
)
VERSIONS = ("openssh-9.2", "openssh-10.0")
SOURCES = ("203.0.113.", "2001:db8:")


class FakeJournal:
    """Answers the reader's two reads over ``records``, as journalctl would."""

    def __init__(self, records: list[Record] | None = None) -> None:
        self.records = records or []
        self.calls: list[tuple[str, ...]] = []
        self.fail: JournalReadFailed | None = None
        self.fail_flag: str | None = None  # fail only this read; None fails both

    def add(self, at: float, scenario_lines: list[str]) -> None:
        for line in scenario_lines:
            self.records.append(Record(f"c{len(self.records) + 1}", at, line))

    def __call__(self, args: tuple[str, ...]) -> list[Record]:
        self.calls.append(args)
        flag, value = args
        if self.fail is not None and self.fail_flag in (None, flag):
            raise self.fail
        if flag == "--since":
            return [r for r in self.records if r.realtime_seconds >= int(value[1:])]
        cursors = [r.cursor for r in self.records]
        if value not in cursors:
            raise JournalSeekFailed("exit 1")
        return self.records[cursors.index(value) + 1 :]


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _attack(journal: FakeJournal, at: float) -> None:
    """One accepted login, then twelve failed connections."""
    journal.add(at, lines("openssh-10.0", "accepted_publickey"))
    for version in VERSIONS:
        for scenario in FAILED_SCENARIOS:
            journal.add(at + 1, lines(version, scenario))


def _reader(
    journal: FakeJournal, clock: Clock, tmp_path: Path
) -> SecurityWatchStateReader:
    return SecurityWatchStateReader(
        journal=journal, clock=clock, cursor_path=lambda: tmp_path / "sw.cursor"
    )


def _drain() -> list[dict[str, Any]]:
    """Ship the buffer and have the control plane ack it."""
    drained = events.buffer().drain("t")
    events.buffer().ack("t")
    return [e for e in drained if e["source"] == "security_watch"]


def _deliver(reader: SecurityWatchStateReader) -> list[dict[str, Any]]:
    """Ship and ack, then tick: the cursor moves past a login once it is acked."""
    drained = _drain()
    reader.collect(CONFIG)
    return drained


def _kinds(drained: list[dict[str, Any]]) -> list[str]:
    return [e["kind"] for e in drained]


def test_the_login_leaves_on_the_tick_and_the_twelve_wait_for_the_hour(
    tmp_path: Path,
) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    _attack(journal, H + 10)
    reader = _reader(journal, clock, tmp_path)

    state = reader.collect(CONFIG)
    (accepted,) = _drain()
    assert accepted["kind"] == "ssh_login_accepted"
    assert {k: accepted[k] for k in ("rating", "user", "source_address", "method")} == {
        "rating": 10,
        "user": "deploy",
        "source_address": "203.0.113.10",
        "method": "publickey",
    }
    assert accepted["fingerprint"].startswith("SHA256:")
    assert (state.failed_attempts, state.accepted_logins) == (12, 1)
    assert state.hour_started_at == "2026-11-27T14:00:00Z"

    clock.now = H + 1800
    reader.collect(CONFIG)
    assert _drain() == []  # still the same hour: nothing more leaves

    clock.now = H + 3600 + 5
    state = reader.collect(CONFIG)
    (rollup,) = _drain()
    assert rollup["kind"] == "ssh_logins"
    assert (rollup["failed_attempts"], rollup["accepted_logins"]) == (12, 1)
    assert rollup["distinct_sources"] == 6
    assert (state.failed_attempts, state.accepted_logins) == (0, 0)
    assert state.hour_started_at == "2026-11-27T15:00:00Z"


def test_no_address_leaves_in_the_rollup(tmp_path: Path) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    _attack(journal, H + 10)
    reader = _reader(journal, clock, tmp_path)
    reader.collect(CONFIG)
    _drain()
    clock.now = H + 3600
    reader.collect(CONFIG)
    (rollup,) = _drain()
    text = json.dumps(rollup)
    assert not any(prefix in text for prefix in SOURCES)
    assert "deploy" in [u["username"] for u in rollup["top_usernames"]]
    assert len(rollup["top_usernames"]) == 5
    assert all(u["count"] >= 1 for u in rollup["top_usernames"])


def test_the_state_blob_names_no_address_and_no_user(tmp_path: Path) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    _attack(journal, H + 10)
    state = _reader(journal, clock, tmp_path).collect(CONFIG)
    assert state.to_dict() == {
        "hour_started_at": "2026-11-27T14:00:00Z",
        "failed_attempts": 12,
        "accepted_logins": 1,
    }
    assert state.freshness().last_full_read_at == "2026-11-27T14:00:30Z"


def test_a_restart_neither_resends_the_login_nor_loses_the_twelve(
    tmp_path: Path,
) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    _attack(journal, H + 10)
    first = _reader(journal, clock, tmp_path)
    first.collect(CONFIG)
    assert _kinds(_deliver(first)) == ["ssh_login_accepted"]

    clock.now = H + 600
    restarted = _reader(journal, clock, tmp_path)
    state = restarted.collect(CONFIG)
    assert _drain() == []
    assert (state.failed_attempts, state.accepted_logins) == (12, 1)

    clock.now = H + 3600
    restarted.collect(CONFIG)
    (rollup,) = _drain()
    assert (rollup["failed_attempts"], rollup["accepted_logins"]) == (12, 1)


def test_a_login_after_the_restart_still_leaves(tmp_path: Path) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    _attack(journal, H + 10)
    first = _reader(journal, clock, tmp_path)
    first.collect(CONFIG)
    _deliver(first)
    journal.add(H + 400, lines("openssh-9.2", "accepted_password"))
    clock.now = H + 600
    state = _reader(journal, clock, tmp_path).collect(CONFIG)
    (accepted,) = _drain()
    assert (accepted["source_address"], accepted["method"]) == (
        "203.0.113.11",
        "password",
    )
    assert "fingerprint" not in accepted
    assert state.accepted_logins == 2


def test_a_login_from_a_known_address_rates_1_and_still_leaves(
    tmp_path: Path,
) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    journal.add(H + 10, lines("openssh-10.0", "accepted_publickey"))
    known = parse_security_watch_config(
        {"enabled": True, "ssh_logins": True, "known_ips": ["203.0.113.10"]}
    )
    _reader(journal, clock, tmp_path).collect(known)
    (accepted,) = _drain()
    assert accepted["rating"] == 1


def test_a_quiet_hour_still_sends_its_zero_rollup(tmp_path: Path) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    reader = _reader(journal, clock, tmp_path)
    reader.collect(CONFIG)
    assert _drain() == []
    clock.now = H + 3600
    reader.collect(CONFIG)
    (rollup,) = _drain()
    fields = ("failed_attempts", "distinct_sources", "accepted_logins", "top_usernames")
    assert {k: rollup[k] for k in fields} == {
        "failed_attempts": 0,
        "distinct_sources": 0,
        "accepted_logins": 0,
        "top_usernames": [],
    }


def test_lines_read_after_the_hour_count_in_the_hour_they_were_written(
    tmp_path: Path,
) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    reader = _reader(journal, clock, tmp_path)
    reader.collect(CONFIG)
    _attack(journal, H + 3590)  # written in the hour's last seconds
    journal.add(H + 3610, lines("openssh-10.0", "failed_password"))  # the next hour
    clock.now = H + 3620
    state = reader.collect(CONFIG)
    drained = _drain()
    assert _kinds(drained) == ["ssh_login_accepted", "ssh_logins"]
    assert (drained[1]["failed_attempts"], drained[1]["accepted_logins"]) == (12, 1)
    assert (state.failed_attempts, state.accepted_logins) == (1, 0)


def test_a_login_from_an_earlier_hour_is_still_sent_but_not_counted(
    tmp_path: Path,
) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    journal.add(H + 10, lines("openssh-10.0", "banner_scan_keyscan"))
    reader = _reader(journal, clock, tmp_path)
    reader.collect(CONFIG)
    clock.now = H + 3600 + 30
    reader.collect(CONFIG)
    _drain()
    # A backlog read late, written before the open hour began.
    journal.add(H + 100, lines("openssh-10.0", "accepted_publickey"))
    journal.add(H + 100, lines("openssh-10.0", "failed_password"))
    state = reader.collect(CONFIG)
    assert _kinds(_drain()) == ["ssh_login_accepted"]
    assert (state.failed_attempts, state.accepted_logins) == (0, 0)


def test_the_first_boot_reads_from_the_top_of_the_hour_then_after_the_cursor(
    tmp_path: Path,
) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    journal.add(H - 60, lines("openssh-10.0", "accepted_password"))  # before the hour
    journal.add(H + 10, lines("openssh-10.0", "accepted_publickey"))
    reader = _reader(journal, clock, tmp_path)
    reader.collect(CONFIG)
    (accepted,) = _drain()
    assert accepted["method"] == "publickey"
    reader.collect(CONFIG)
    assert journal.calls == [
        ("--since", f"@{H}"),
        ("--after-cursor", journal.records[-1].cursor),
    ]


def test_the_cursor_file_holds_the_last_cursor_only_owner_readable(
    tmp_path: Path,
) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    _attack(journal, H + 10)
    reader = _reader(journal, clock, tmp_path)
    reader.collect(CONFIG)
    _deliver(reader)
    path = tmp_path / "sw.cursor"
    assert path.read_text() == journal.records[-1].cursor
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_lost_cursor_rereads_the_hour_without_doubling_its_counts(
    tmp_path: Path,
) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    _attack(journal, H + 10)
    reader = _reader(journal, clock, tmp_path)
    reader.collect(CONFIG)
    _drain()
    for i, record in enumerate(journal.records):  # the journal was rebuilt
        journal.records[i] = Record(f"n{i}", record.realtime_seconds, record.line)
    state = reader.collect(CONFIG)
    # A login re-sent beats a login missed.
    assert _kinds(_drain()) == ["ssh_login_accepted"]
    assert (state.failed_attempts, state.accepted_logins) == (12, 1)
    assert journal.calls[-1] == ("--since", f"@{H}")


def test_a_failed_read_raises_and_the_next_tick_boots_again(tmp_path: Path) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    _attack(journal, H + 10)
    first = _reader(journal, clock, tmp_path)
    first.collect(CONFIG)
    _deliver(first)
    restarted = _reader(journal, clock, tmp_path)
    journal.fail = JournalReadFailed("exit 1")
    with pytest.raises(JournalReadFailed):
        restarted.collect(CONFIG)
    assert restarted.collect_fresh(CONFIG) is None
    journal.fail = None
    state = restarted.collect(CONFIG)
    assert _drain() == []
    assert (state.failed_attempts, state.accepted_logins) == (12, 1)


def test_a_failed_read_after_the_cursor_is_not_a_lost_cursor(tmp_path: Path) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    _attack(journal, H + 10)
    reader = _reader(journal, clock, tmp_path)
    reader.collect(CONFIG)
    _drain()
    journal.fail, journal.fail_flag = JournalReadFailed("exit 1"), "--after-cursor"
    with pytest.raises(JournalReadFailed):
        reader.collect(CONFIG)
    journal.fail = None
    reader.collect(CONFIG)
    assert _drain() == []  # nothing re-read, nothing re-sent


def test_the_integration_collects_state_with_a_refresh_and_a_shape() -> None:
    integ = SECURITY_WATCH_INTEGRATION
    assert integ.declared_config is not None
    parsed = integ.parse_config(dict(integ.declared_config))
    assert integ.enabled(parsed)
    assert list(integration_command_specs(integ, parsed)) == ["security_watch_refresh"]
    assert integ.wire_shape is not None
    assert integ.wire_shape() == {
        "root": "SecurityWatchState",
        "classes": {
            "SecurityWatchState": {
                "hour_started_at": None,
                "failed_attempts": None,
                "accepted_logins": None,
            }
        },
    }


def test_the_record_at_the_cursor_counts_after_a_restart(tmp_path: Path) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    accepted = [
        line
        for line in lines("openssh-10.0", "accepted_publickey")
        if "Accepted" in line
    ]
    journal.add(H + 10, accepted)
    first = _reader(journal, clock, tmp_path)
    first.collect(CONFIG)
    _deliver(first)
    state = _reader(journal, clock, tmp_path).collect(CONFIG)
    assert _drain() == []
    assert state.accepted_logins == 1


def test_a_restart_in_the_next_hour_reads_on_from_the_cursor(tmp_path: Path) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    _attack(journal, H + 10)
    first = _reader(journal, clock, tmp_path)
    first.collect(CONFIG)
    _deliver(first)
    journal.add(H + 3500, lines("openssh-9.2", "accepted_password"))  # while down
    journal.add(H + 3610, lines("openssh-10.0", "failed_password"))
    clock.now = H + 3630
    state = _reader(journal, clock, tmp_path).collect(CONFIG)
    (accepted,) = _drain()
    assert accepted["source_address"] == "203.0.113.11"
    assert (state.failed_attempts, state.accepted_logins) == (1, 0)
    assert state.summary() == "0 accepted, 1 failed this hour"


def test_an_empty_cursor_file_is_no_cursor(tmp_path: Path) -> None:
    (tmp_path / "sw.cursor").write_text("\n")
    journal, clock = FakeJournal(), Clock(H + 30)
    _reader(journal, clock, tmp_path).collect(CONFIG)
    assert journal.calls == [("--since", f"@{H}")]


def test_the_cursor_directory_is_made_on_first_save(tmp_path: Path) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    journal.add(H + 10, lines("openssh-10.0", "failed_password"))
    path = tmp_path / "share" / "stormpulse" / "sw.cursor"
    SecurityWatchStateReader(journal, clock, lambda: path).collect(CONFIG)
    assert path.read_text() == journal.records[-1].cursor


def test_a_cursor_that_cannot_be_saved_does_not_stop_the_login(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")
    journal, clock = FakeJournal(), Clock(H + 30)
    journal.add(H + 10, lines("openssh-10.0", "accepted_publickey"))
    reader = SecurityWatchStateReader(
        journal, clock, lambda: tmp_path / "file" / "sw.cursor"
    )
    state = reader.collect(CONFIG)
    assert _kinds(_drain()) == ["ssh_login_accepted"]
    assert state.accepted_logins == 1


def test_a_refresh_reports_a_failed_read_as_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = FakeJournal()
    journal.fail = JournalReadFailed("exit 1")
    reader = _reader(journal, Clock(H + 30), tmp_path)
    monkeypatch.setattr(integration, "_state_reader", reader)
    integ = SECURITY_WATCH_INTEGRATION
    assert integ.collect_state is not None and integ.collect_state_fresh is not None
    assert integ.collect_state_fresh(CONFIG) is None
    with pytest.raises(JournalReadFailed):
        integ.collect_state(CONFIG)


class _HeldJournal(FakeJournal):
    """Holds its first read open until released, as a slow journalctl would."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = itertools.count()
        self.held, self.release, self.second = (threading.Event() for _ in range(3))

    def __call__(self, args: tuple[str, ...]) -> list[Record]:
        if next(self.reads) == 0:
            self.held.set()
            assert self.release.wait(5)
        else:
            self.second.set()
        return super().__call__(args)


def test_a_refresh_during_a_slow_tick_does_not_send_the_login_twice(
    tmp_path: Path,
) -> None:
    """The loop and ``security_watch_refresh`` share one reader: a duplicate is a
    false second 10 on the operator's screen."""
    journal = _HeldJournal()
    journal.add(H + 10, lines("openssh-10.0", "accepted_publickey"))
    reader = _reader(journal, Clock(H + 30), tmp_path)
    tick = threading.Thread(target=reader.collect, args=(CONFIG,))
    refresh = threading.Thread(target=reader.collect_fresh, args=(CONFIG,))
    tick.start()
    assert journal.held.wait(5)
    refresh.start()
    journal.second.wait(0.5)  # an unguarded refresh reads while the tick is held
    journal.release.set()
    tick.join(5)
    refresh.join(5)
    assert _kinds(_drain()) == ["ssh_login_accepted"]


def test_the_cursor_lives_in_the_agent_user_s_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolved when read, not at import: $HOME is the agent user's at run time."""
    monkeypatch.setenv("HOME", str(tmp_path))
    journal, clock = FakeJournal(), Clock(H + 30)
    journal.add(H + 10, lines("openssh-10.0", "failed_password"))
    SecurityWatchStateReader(journal, clock).collect(CONFIG)
    path = tmp_path / ".local" / "share" / "stormpulse" / "security_watch.cursor"
    assert path.read_text() == journal.records[-1].cursor


def test_a_login_the_control_plane_never_acked_is_sent_again_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control plane is down, someone logs in, the agent restarts: the 10
    must still arrive. A missed 10 is the breach."""
    journal, clock = FakeJournal(), Clock(H + 30)
    journal.add(H + 5, [sshd_record("Invalid user pi from 203.0.113.99 port 40001")])
    _attack(journal, H + 10)
    first = _reader(journal, clock, tmp_path)
    first.collect(CONFIG)
    clock.now = H + 45
    first.collect(CONFIG)  # a later tick, still unacked
    monkeypatch.setattr(events, "_BUFFER", events.EventBuffer())  # the process died

    clock.now = H + 600
    state = _reader(journal, clock, tmp_path).collect(CONFIG)
    (accepted,) = _drain()
    assert (accepted["kind"], accepted["rating"]) == ("ssh_login_accepted", 10)
    assert (state.failed_attempts, state.accepted_logins) == (13, 1)


def test_the_cursor_waits_before_the_unacked_login_then_moves_on_ack(
    tmp_path: Path,
) -> None:
    journal, clock = FakeJournal(), Clock(H + 30)
    journal.add(H + 5, lines("openssh-9.2", "failed_password"))
    before_login = journal.records[-1].cursor
    _attack(journal, H + 10)
    reader = _reader(journal, clock, tmp_path)
    path = tmp_path / "sw.cursor"

    reader.collect(CONFIG)
    assert path.read_text() == before_login
    _deliver(reader)
    assert path.read_text() == journal.records[-1].cursor


def test_a_refused_login_batch_does_not_hold_the_cursor_forever(
    tmp_path: Path,
) -> None:
    """A nacked batch would be refused again; holding the cursor for it would
    re-send it on every restart."""
    journal, clock = FakeJournal(), Clock(H + 30)
    _attack(journal, H + 10)
    reader = _reader(journal, clock, tmp_path)
    reader.collect(CONFIG)
    events.buffer().drain("t")
    events.buffer().nack("t")
    reader.collect(CONFIG)
    assert (tmp_path / "sw.cursor").read_text() == journal.records[-1].cursor
