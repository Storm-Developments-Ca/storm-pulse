"""The 300 s pool read (CORE-013 d2): the reader's own sub-cadence inside the one
state loop (CORE-005 d9). One poll path, shared by the periodic and fresh collects."""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

from stormpulse.integrations import Freshness
from stormpulse.zfs.config import ZfsConfig
from stormpulse.zfs.readings import emit_readings
from stormpulse.zfs.state import ZfsState, ZfsStatusUnparseable, parse_status
from stormpulse.zfs.zpool import run_zpool

logger = logging.getLogger(__name__)


class ZpoolStatusFailed(RuntimeError):
    """``zpool status`` exited non-zero. The exit code only: stderr stays in the journal."""


class _Every:
    """Due on first use, then once ``period`` has passed on ``clock`` since the
    last ``mark``. Only the caller marks.
    A copy of garage's: features may not import each other."""

    def __init__(self, period: float, clock: Callable[[], float]) -> None:
        self._period = period
        self._clock = clock
        self._last: float | None = None

    def due(self) -> bool:
        return self._last is None or self._clock() - self._last >= self._period

    def mark(self) -> None:
        self._last = self._clock()


def _stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


class ZfsStateReader:
    """Polls ``zpool status`` once per ``POLL_SECONDS`` and serves the last state between."""

    POLL_SECONDS = 300.0

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._due = _Every(self.POLL_SECONDS, clock)
        self._last: ZfsState | None = None
        # The periodic loop and a refresh share one reader; one poll at a time.
        self._lock = threading.Lock()

    def collect(self, config: ZfsConfig) -> ZfsState | None:
        """Poll when due, else the last state. Raises on a failed read, so the
        loop reports ``collect_failed``; the next attempt waits a full period."""
        with self._lock:
            if self._due.due():
                return self._poll(config)
            return self._last

    def collect_fresh(self, config: ZfsConfig) -> ZfsState | None:
        """Poll now and restart the clock; None on a failed read, which the
        refresh command reports as ``COLLECTION_FAILED``."""
        with self._lock:
            try:
                return self._poll(config)
            except (OSError, subprocess.TimeoutExpired, ZpoolStatusFailed) as exc:
                logger.warning("zpool status failed on refresh: %s", type(exc).__name__)
            except ZfsStatusUnparseable as exc:
                logger.warning("zpool status unparseable on refresh: %s", exc)
            return None

    def _poll(self, config: ZfsConfig) -> ZfsState:
        # Marked before the read: a broken zpool is retried once a period, not every tick.
        self._due.mark()
        proc = run_zpool(config, "status")
        if proc.returncode != 0:
            raise ZpoolStatusFailed(f"exit {proc.returncode}")
        state = parse_status(proc.stdout or "", Freshness(last_full_read_at=_stamp()))
        self._last = state
        emit_readings(state)
        return state
