"""The writes reading on the wire: one every ``PERIOD_SECONDS``, off the collect path (CORE-016).

``WritesSampler.poll`` returns the cached reading and, when the period has passed and
none is running, starts the next on a thread of its own. That thread never holds the
state reader's lock, so a hung Garage delays the next reading and nothing else.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from stormpulse.garage.config import GarageConfig
from stormpulse.garage.writes_blocks import GarageWrites
from stormpulse.garage.writes_look import Look, Looker

logger = logging.getLogger(__name__)

PERIOD_SECONDS = 300.0


def _on_a_thread(work: Callable[[], None]) -> None:
    # collect runs in an asyncio worker and must return at once, so the reading
    # gets its own daemon thread: shutdown never waits on a hung Garage.
    threading.Thread(target=work, name="garage-writes", daemon=True).start()


class WritesSampler:
    """One reading at a time, cached between; rates against the last good reading."""

    def __init__(
        self,
        *,
        looker: Looker | None = None,
        clock: Callable[[], float] = time.monotonic,
        start: Callable[[Callable[[], None]], None] = _on_a_thread,
    ) -> None:
        self._clock = clock
        self._start = start
        # Touched only by the one running reading.
        self._looker = looker or Looker()
        self._previous: Look | None = None
        # Guards the three below; never held across a reading.
        self._lock = threading.Lock()
        self._running = False
        self._started_at: float | None = None
        self._latest: GarageWrites | None = None

    def poll(self, config: GarageConfig) -> GarageWrites | None:
        """The latest reading, None before one succeeds; starts the next when due."""
        with self._lock:
            now = self._clock()
            due = not self._running and (
                self._started_at is None or now - self._started_at >= PERIOD_SECONDS
            )
            if due:
                self._running, self._started_at = True, now
            latest = self._latest
        if due:
            try:
                self._start(lambda: self._sample(config))
            except BaseException:
                self._finish()
                raise
        return latest

    def _sample(self, config: GarageConfig) -> None:
        try:
            look = self._looker.look(config)
            if look.nothing_read():
                logger.warning("Garage writes reading empty: %s", look.reasons())
                return
            wire = look.since(self._previous)
            self._previous = look
            with self._lock:
                self._latest = wire
        except Exception:
            logger.warning("Garage writes reading failed", exc_info=True)
        finally:
            self._finish()

    def _finish(self) -> None:
        with self._lock:
            self._running = False
