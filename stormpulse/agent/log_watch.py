"""For the process's life: per log group, the quiet-batch hour and whether its
reads are failing; for all groups, the unknown ``log.batch.ack`` count."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

# Fixed, not a config key: a quiet group sends an empty batch this often, a
# failing one repeats its failure event this often, and so do unknown ACKs.
QUIET_AFTER_SECONDS = 3600.0
STILL_FAILING_EVERY_SECONDS = 3600.0
# A failing group has recovered once its reads ran this long with no failure:
# a source that fails every few seconds never says so, however it restarts.
RECOVERED_AFTER_SECONDS = 60.0
UNKNOWN_ACKS_EVERY_SECONDS = 3600.0


@dataclass(slots=True)
class _Group:
    last_sent: float
    failing: bool = False
    failure_said_at: float = 0.0
    last_failed_at: float = 0.0


class LogGroupWatch:
    """Lives on the agent, not the session: a reconnect neither repeats a failure
    nor forgets one. Loop-thread only; ``time.monotonic()``, as ``PendingBatches``."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._started = clock()
        self._groups: dict[str, _Group] = {}

    def _group(self, name: str) -> _Group:
        return self._groups.setdefault(name, _Group(self._started))

    def sent(self, group: str) -> None:
        """``group`` sent a batch, empty or not: its quiet hour starts again."""
        self._group(group).last_sent = self._clock()

    def quiet_due(self, group: str) -> bool:
        """Whether ``group`` has sent nothing for an hour (since process start at most)."""
        return self._clock() - self._group(group).last_sent >= QUIET_AFTER_SECONDS

    def read_failed(self, group: str) -> bool:
        """Record a failed read; True when it is due on the wire: the first of a
        failing run, or an hour since the run last said so."""
        now, g = self._clock(), self._group(group)
        g.last_failed_at = now
        if g.failing and now - g.failure_said_at < STILL_FAILING_EVERY_SECONDS:
            return False
        g.failing, g.failure_said_at = True, now
        return True

    def read_ran(self, group: str) -> bool:
        """Record a read that ran; True when it ends a failing run: the first one
        a clean minute after the run's last failure (a recovery is due)."""
        g = self._group(group)
        if not g.failing or self._clock() - g.last_failed_at < RECOVERED_AFTER_SECONDS:
            return False
        g.failing = False
        return True


class UnknownAcks:
    """Counts ACKs naming no pending batch; said at the first, then at most hourly
    with the count held since. Loop-thread only; ``time.monotonic()``."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._held = 0
        self._said_at: float | None = None

    def seen(self) -> int:
        """Count one unknown ACK; the count due on the wire now, else 0 (held)."""
        self._held += 1
        return self.due()

    def due(self) -> int:
        """The held count once it may be said (never yet, or an hour since), else 0."""
        now = self._clock()
        if not self._held or (
            self._said_at is not None
            and now - self._said_at < UNKNOWN_ACKS_EVERY_SECONDS
        ):
            return 0
        count, self._held, self._said_at = self._held, 0, now
        return count
