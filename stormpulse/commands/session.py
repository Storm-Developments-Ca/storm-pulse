"""The live session a job manager speaks through (CORE-017 d5): its send, its
socket, its epoch, and the answers held until the control plane acks them."""

from __future__ import annotations

import itertools
import logging

from stormpulse.commands.outcome import SendCallback
from stormpulse.commands.pending import PendingAnswers
from stormpulse.protocol import Envelope

logger = logging.getLogger(__name__)

# Session epochs, unique across links so a replaced one never matches (d5).
_EPOCHS = itertools.count(1)


class SessionLink:
    """Whichever socket is live, or none; a new epoch on every attach and detach."""

    def __init__(self) -> None:
        self.send: SendCallback | None = None
        self._socket: object = None
        self.epoch = next(_EPOCHS)
        self.pending = PendingAnswers()

    def attach(self, send: SendCallback, socket: object) -> int:
        self.send, self._socket, self.epoch = send, socket, next(_EPOCHS)
        return self.epoch

    def detach(self) -> None:
        self.send, self._socket, self.epoch = None, None, next(_EPOCHS)

    def epoch_of(self, socket: object) -> int | None:
        """The epoch ``socket`` serves, or None when it is not the live session."""
        if self.send is None or socket is not self._socket:
            return None
        return self.epoch

    async def resend_due(self) -> None:
        """Resend every unacked answer, oldest first, until a send fails."""
        for envelope in self.pending.due():
            if not await self.send_now(envelope):
                break

    def acknowledge(self, request_id: str) -> bool:
        """The control plane stored this request's answer: stop resending it."""
        return self.pending.ack(request_id)

    async def answer(self, request_id: str, envelope: Envelope) -> bool:
        """Send a terminal answer, held until acked even when this send fails."""
        self.pending.hold(request_id, envelope)
        return await self.send_now(envelope)

    async def send_now(self, envelope: Envelope) -> bool:
        """Push an envelope through the live session; False when there is none
        or the send fails, which is logged and swallowed."""
        send = self.send
        if send is None:
            return False
        try:
            await send(envelope)
            return True
        except Exception:
            logger.warning(
                "send_now failed for envelope %s (type=%s)",
                envelope.id,
                envelope.type.value,
                exc_info=True,
            )
            return False
