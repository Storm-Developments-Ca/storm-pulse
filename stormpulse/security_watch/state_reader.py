"""Two speeds on the one state loop (CORE-005 d9): every tick reads the journal
after the cursor and sends each accepted login at once; failed attempts wait
for the hourly rollup. Hours are UTC, attributed by when journald wrote the line."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from stormpulse import events
from stormpulse.integrations import Freshness
from stormpulse.security_watch.config import SecurityWatchConfig
from stormpulse.security_watch.cursor import (
    default_cursor_path,
    load_cursor,
    save_cursor,
)
from stormpulse.security_watch.journal import (
    JournalReadFailed,
    JournalSeekFailed,
    Record,
    read_journal,
)
from stormpulse.security_watch.readings import emit_accepted, emit_rollup
from stormpulse.security_watch.sshd import (
    AcceptedLogin,
    AuthFailure,
    FailedAttempts,
    parse_line,
)
from stormpulse.security_watch.state import SecurityWatchState

logger = logging.getLogger(__name__)

HOUR_SECONDS = 3600
Journal = Callable[[tuple[str, ...]], list[Record]]


def _hour_of(seconds: float) -> int:
    return int(seconds) - int(seconds) % HOUR_SECONDS


def _iso(seconds: float) -> str:
    stamp = datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")
    return stamp.replace("+00:00", "Z")


@dataclass(slots=True)
class _Hour:
    started: int
    failed: FailedAttempts = field(default_factory=FailedAttempts)
    accepted: int = 0


class SecurityWatchStateReader:
    """Holds the open hour and the cursor. The stored cursor stops before the
    first login the control plane has not acked, so a restart re-sends it; boot
    rebuilds the hour up to that cursor without re-sending."""

    def __init__(
        self,
        journal: Journal = read_journal,
        clock: Callable[[], float] = time.time,
        cursor_path: Callable[[], Path] = default_cursor_path,
    ) -> None:
        self._journal = journal
        self._clock = clock
        self._cursor_path = cursor_path
        self._cursor: str | None = None  # the last record read
        self._saved: str | None = None  # the cursor on disk
        # (cursor before the login, its event seq) for each login not yet acked.
        self._unacked: list[tuple[str | None, int]] = []
        self._hour: _Hour | None = None  # None until a boot read succeeds
        # The periodic loop and a refresh share one reader; one read at a time.
        self._lock = threading.Lock()

    def collect(self, config: SecurityWatchConfig) -> SecurityWatchState:
        """Read, send, roll the hour when it has turned. Raises
        ``JournalReadFailed``, so the loop reports ``collect_failed``."""
        with self._lock:
            now = self._clock()
            if self._hour is None:
                self._boot(config, _hour_of(now))
            records = self._read_new()
            for record in records:
                login = self._count(record, config)
                if login and (seq := emit_accepted(login)) is not None:
                    self._unacked.append((self._cursor, seq))
                self._cursor = record.cursor
            self._roll_to(_hour_of(now))
            self._save()
            return self._state(now)

    def collect_fresh(self, config: SecurityWatchConfig) -> SecurityWatchState | None:
        """The same read, now; None on a failed read (``COLLECTION_FAILED``)."""
        try:
            return self.collect(config)
        except JournalReadFailed as exc:
            logger.warning("sshd journal read failed on refresh: %s", exc)
            return None

    def _boot(self, config: SecurityWatchConfig, started: int) -> None:
        """The hour as counted before a restart: records up to the stored cursor
        were sent then, so they count here and are not sent again. A failed
        read leaves the reader unbooted, so the next tick boots again."""
        self._cursor = self._saved = load_cursor(self._cursor_path())
        replay = (
            [] if self._cursor is None else self._journal(("--since", f"@{started}"))
        )
        self._hour = _Hour(started)
        seen = [r.cursor for r in replay]
        if self._cursor in seen:
            for record in replay[: seen.index(self._cursor) + 1]:
                self._count(record, config)

    def _read_new(self) -> list[Record]:
        """After the cursor; from the top of the hour when there is none, or when
        the journal no longer holds it. Re-sending a login beats missing one."""
        assert self._hour is not None
        if self._cursor is not None:
            try:
                return self._journal(("--after-cursor", self._cursor))
            except JournalSeekFailed:
                logger.warning("sshd journal cursor lost; re-reading the hour")
        records = self._journal(("--since", f"@{self._hour.started}"))
        if self._cursor is not None:
            self._hour = _Hour(self._hour.started)  # the hour is re-read whole
        return records

    def _count(
        self, record: Record, config: SecurityWatchConfig
    ) -> AcceptedLogin | None:
        """Count the record in the open hour if it falls there; the login it holds,
        whatever its hour, so the caller can send it."""
        assert self._hour is not None
        written = _hour_of(record.realtime_seconds)
        self._roll_to(written)
        counted = written == self._hour.started
        match parse_line(record.line, config.known_ips):
            case AcceptedLogin() as login:
                if counted:
                    self._hour.accepted += 1
                return login
            case AuthFailure() as failure if counted:
                self._hour.failed.observe(failure)
        return None

    def _save(self) -> None:
        """Store the read position, held back to before the oldest unacked login.
        A dropped or refused event counts as settled: re-sending would not help."""
        held = events.buffer().holds_any
        self._unacked = [(c, s) for c, s in self._unacked if held(range(s, s + 1))]
        point = self._unacked[0][0] if self._unacked else self._cursor
        if point is not None and point != self._saved:
            save_cursor(self._cursor_path(), point)
            self._saved = point

    def _roll_to(self, started: int) -> None:
        """Close the open hour into its rollup once a later hour begins."""
        assert self._hour is not None
        if started > self._hour.started:
            emit_rollup(self._hour.failed, self._hour.accepted)
            self._hour = _Hour(started)

    def _state(self, now: float) -> SecurityWatchState:
        assert self._hour is not None
        return SecurityWatchState(
            hour_started_at=_iso(self._hour.started),
            failed_attempts=self._hour.failed.attempts,
            accepted_logins=self._hour.accepted,
            read=Freshness(last_full_read_at=_iso(now)),
        )
