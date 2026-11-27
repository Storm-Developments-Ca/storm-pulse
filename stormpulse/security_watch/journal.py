"""The only place this package runs journalctl to read sshd. A copy of the
logging tailer's capped read (features may not import each other), matched on
the identifier, never the unit (CORE-014 d3)."""

from __future__ import annotations

import json
import logging
import signal
import subprocess
import threading
from dataclasses import dataclass

from stormpulse.security_watch.sshd import SSHD_IDENTIFIERS

logger = logging.getLogger(__name__)

MAX_RECORDS_PER_READ = 10_000
_TIMEOUT_SECONDS = 15
_STDERR_CHARS = 512
# journalctl's words for a cursor it cannot place, on systemd 252, 257 and 261 alike.
_SEEK_FAILED = "Failed to seek to cursor"
_IDENTIFIER_ARGS = tuple(arg for ident in SSHD_IDENTIFIERS for arg in ("-t", ident))
_ARGV = ("journalctl", "--system", *_IDENTIFIER_ARGS, "--output", "json", "--no-pager")


class JournalReadFailed(RuntimeError):
    """journalctl is missing or exited non-zero. The exit code only."""


class JournalSeekFailed(JournalReadFailed):
    """The stored cursor names no position this journal holds."""


@dataclass(frozen=True, slots=True)
class Record:
    """One journal record as printed, with where it sits and when it was written."""

    cursor: str
    realtime_seconds: float
    line: str


def _record(line: str) -> Record | None:
    try:
        doc = json.loads(line)
        cursor, usec = doc["__CURSOR"], int(doc["__REALTIME_TIMESTAMP"])
    except (ValueError, TypeError, KeyError):
        return None
    return Record(cursor, usec / 1e6, line) if isinstance(cursor, str) else None


def read_journal(
    args: tuple[str, ...], limit: int = MAX_RECORDS_PER_READ
) -> list[Record]:
    """Up to ``limit`` records after ``args``' start, oldest first, stopped at the
    cap so a backlog drains over ticks. A record with no cursor or time is dropped:
    it has no place to resume from. Raises ``JournalReadFailed``; a kill keeps what was read."""
    try:
        proc = subprocess.Popen(
            [*_ARGV, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            shell=False,
        )
    except OSError as exc:
        raise JournalReadFailed(type(exc).__name__) from None
    timed_out = threading.Event()

    def expire() -> None:
        timed_out.set()
        proc.kill()

    killer = threading.Timer(_TIMEOUT_SECONDS, expire)
    records: list[Record] = []
    with proc:
        assert proc.stdout is not None and proc.stderr is not None
        killer.start()
        for line in proc.stdout:
            if (record := _record(line)) is not None:
                records.append(record)
            if len(records) >= limit:
                proc.kill()  # the rest of the backlog is the next read's
                break
        error = proc.stderr.read(_STDERR_CHARS)
        proc.wait()
        killer.cancel()
    if timed_out.is_set():
        logger.warning("journalctl timed out after %d sshd record(s)", len(records))
    elif proc.returncode not in (0, -signal.SIGKILL):
        failed = JournalSeekFailed if _SEEK_FAILED in error else JournalReadFailed
        raise failed(f"exit {proc.returncode}")
    return records
