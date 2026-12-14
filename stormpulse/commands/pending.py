"""Terminal answers held until the control plane acks them (CORE-017 d5).

Memory only, and never logged: a create's result carries a new key's secret,
which lives here only until its ack or its five minutes, whichever is first.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable

from stormpulse.protocol import Envelope


class PendingAnswers:
    """At most ``LIMIT`` answers, each kept at most ``TTL_S``, one per request.

    Whatever leaves unacked (an overflow, an expiry, an agent restart) is
    settled by a read on the control plane's side, never resent (d5, d6)."""

    LIMIT = 50
    TTL_S = 300

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        # request_id -> (when held, the answer); insertion order is age order.
        self._held: OrderedDict[str, tuple[float, Envelope]] = OrderedDict()

    def hold(self, request_id: str, envelope: Envelope) -> None:
        """Keep ``envelope`` as the request's answer; past the limit the oldest goes."""
        self._held.pop(request_id, None)
        self._held[request_id] = (self._clock(), envelope)
        while len(self._held) > self.LIMIT:
            self._held.popitem(last=False)

    def ack(self, request_id: str) -> bool:
        """Release the request's answer; False when none is held."""
        return self._held.pop(request_id, None) is not None

    def due(self) -> list[Envelope]:
        """Every answer still inside its time, oldest first; the expired are dropped."""
        cutoff = self._clock() - self.TTL_S
        for request_id in [r for r, (at, _) in self._held.items() if at < cutoff]:
            del self._held[request_id]
        return [envelope for _, envelope in self._held.values()]

    def __len__(self) -> int:
        return len(self._held)
