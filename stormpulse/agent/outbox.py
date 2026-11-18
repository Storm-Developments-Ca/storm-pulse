"""The one door outbound frames leave through.

A pass-through: no queue, no retry, and it catches nothing, so each producer
keeps its own failure handling.
"""

from __future__ import annotations

from websockets.asyncio.client import ClientConnection

from stormpulse.protocol import Envelope


async def send(ws: ClientConnection, envelope: Envelope) -> None:
    """Serialize ``envelope`` and send it on ``ws``."""
    await ws.send(envelope.to_json())
