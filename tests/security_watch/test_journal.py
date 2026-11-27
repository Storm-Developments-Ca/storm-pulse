"""The journal boundary against a real child process: a shell script on PATH
stands in for journalctl, so the spawn's argv, its exit and its stderr are what
the reader sees, never a faked ``subprocess``."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from stormpulse.security_watch import journal
from stormpulse.security_watch.journal import (
    JournalReadFailed,
    JournalSeekFailed,
    read_journal,
)

CAPTURE = (
    Path(__file__).parent / "captures" / "openssh-10.0" / "too_many_failures.jsonl"
)


def _journalctl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """Put a journalctl on PATH that logs its argv, then runs ``body``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    argv = tmp_path / "argv"
    script = bin_dir / "journalctl"
    script.write_text(f'#!/bin/sh\necho "$*" > {argv}\n{body}\n', encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return argv


def test_reads_sshd_by_identifier_from_the_system_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv = _journalctl(tmp_path, monkeypatch, f"cat {CAPTURE}")
    records = read_journal(("--after-cursor", "s=1;i=2"))
    assert argv.read_text().split() == [
        "--system",
        "-t",
        "sshd",
        "-t",
        "sshd-session",
        "--output",
        "json",
        "--no-pager",
        "--after-cursor",
        "s=1;i=2",
    ]
    assert len(records) == len(CAPTURE.read_text().splitlines())
    first = records[0]
    assert first.cursor.startswith("s=a1b5de71f04941fcbe3a4c8d7de3227e;")
    assert first.realtime_seconds == pytest.approx(1795788732.966181)
    assert first.line.rstrip("\n") == CAPTURE.read_text().splitlines()[0]


def test_a_record_with_no_cursor_or_time_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = (
        "echo '{\"MESSAGE\":\"x\",\"__REALTIME_TIMESTAMP\":\"1\"}'\n"
        "echo '{\"MESSAGE\":\"x\",\"__CURSOR\":\"a\"}'\n"
        "echo 'not json'\n"
        "echo '{\"__CURSOR\":5,\"__REALTIME_TIMESTAMP\":\"1\"}'\n"
        "echo '{\"__CURSOR\":\"b\",\"__REALTIME_TIMESTAMP\":\"2500000\"}'"
    )
    _journalctl(tmp_path, monkeypatch, body)
    records = read_journal(("--since", "@0"))
    assert [(r.cursor, r.realtime_seconds) for r in records] == [("b", 2.5)]


def test_the_cap_stops_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _journalctl(tmp_path, monkeypatch, f"cat {CAPTURE}; exec sleep 30")
    started = time.monotonic()
    records = read_journal(("--since", "@0"), limit=3)
    assert len(records) == 3
    assert time.monotonic() - started < 10


def test_a_cursor_journalctl_cannot_place_is_a_seek_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _journalctl(
        tmp_path,
        monkeypatch,
        "echo 'Failed to seek to cursor: Invalid argument' >&2; exit 1",
    )
    with pytest.raises(JournalSeekFailed):
        read_journal(("--after-cursor", "garbage"))


def test_any_other_failure_is_a_read_failure_not_a_lost_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _journalctl(
        tmp_path,
        monkeypatch,
        "echo 'No journal files were opened due to insufficient permissions.' >&2; exit 1",
    )
    with pytest.raises(JournalReadFailed) as raised:
        read_journal(("--after-cursor", "s=1"))
    assert not isinstance(raised.value, JournalSeekFailed)


def test_a_missing_journalctl_is_a_read_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(JournalReadFailed):
        read_journal(("--since", "@0"))


def test_a_timeout_keeps_what_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(journal, "_TIMEOUT_SECONDS", 1)
    _journalctl(tmp_path, monkeypatch, f"cat {CAPTURE}; exec sleep 30")
    records = read_journal(("--since", "@0"))
    assert len(records) == len(CAPTURE.read_text().splitlines())
