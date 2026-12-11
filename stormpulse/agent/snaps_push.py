"""Send ``inventory.snaps`` at session start and whenever ``snap list`` changes."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed

from stormpulse.agent import outbox
from stormpulse.agent.loops import sleep_or_shutdown
from stormpulse.protocol import InventorySnapsPayload, make
from stormpulse.system_inventory import collect_snaps

if TYPE_CHECKING:
    from stormpulse.agent import Agent

logger = logging.getLogger(__name__)

# Snaps refresh outside dpkg, with no status file to watch: the list is read and compared.
POLL_INTERVAL_SECONDS = 300.0


async def snaps_push_loop(
    agent: Agent,
    ws: ClientConnection,
    *,
    collect: Callable[[], InventorySnapsPayload | None] = collect_snaps,
) -> None:
    """Send the snap list once per session, then again each time it differs.

    Only a sent list becomes the baseline; a failed collect or send retries next poll.
    """
    agent_id = agent.config.agent.id
    sent: InventorySnapsPayload | None = None
    while True:
        payload = await asyncio.to_thread(collect)
        if payload is not None and payload != sent:
            try:
                await outbox.send(ws, make(agent_id, payload))
            except ConnectionClosed:
                raise
            except Exception:
                logger.warning("Failed to send inventory.snaps", exc_info=True)
            else:
                sent = payload
                logger.info("Sent %d snaps", len(payload.snaps))
        if await sleep_or_shutdown(agent.shutdown, POLL_INTERVAL_SECONDS):
            return
