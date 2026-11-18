"""Tests for the outbox: the frame on the wire, and no failure absorbed."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.frames import Close

from stormpulse.agent import outbox
from stormpulse.protocol import HeartbeatPayload, make


@pytest.mark.asyncio
async def test_send_writes_the_envelope_json() -> None:
    ws = AsyncMock()
    envelope = make("agent-1", HeartbeatPayload())
    await outbox.send(ws, envelope)
    ws.send.assert_awaited_once_with(envelope.to_json())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [ConnectionClosed(Close(1011, "gone"), None), OSError("broken pipe")],
    ids=["connection-closed", "other"],
)
async def test_send_propagates_every_failure(error: Exception) -> None:
    # Producers own their failure handling; the outbox must not absorb any.
    ws = AsyncMock()
    ws.send.side_effect = error
    with pytest.raises(type(error)):
        await outbox.send(ws, make("agent-1", HeartbeatPayload()))
