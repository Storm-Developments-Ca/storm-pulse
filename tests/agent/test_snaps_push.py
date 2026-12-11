"""The inventory.snaps loop: sends at session start, then only when the list differs."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from stormpulse.agent import Agent, snaps_push
from stormpulse.protocol import InventorySnapsPayload, SnapPackage

_ONE = InventorySnapsPayload(snaps=[SnapPackage(name="core24", version="20261022")])
_TWO = InventorySnapsPayload(
    snaps=[*_ONE.snaps, SnapPackage(name="hwctl", version="0.11.1")]
)


@pytest.fixture(autouse=True)
def fast_poll() -> Iterator[None]:
    original = snaps_push.POLL_INTERVAL_SECONDS
    snaps_push.POLL_INTERVAL_SECONDS = 0.02
    yield
    snaps_push.POLL_INTERVAL_SECONDS = original


def _sent(ws: AsyncMock) -> list[dict[str, Any]]:
    frames = [json.loads(c.args[0]) for c in ws.send.await_args_list]
    return [f for f in frames if f["type"] == "inventory.snaps"]


async def _run(
    agent: Agent, ws: AsyncMock, collect: Callable[[], InventorySnapsPayload | None]
) -> None:
    async def stop() -> None:
        await asyncio.sleep(0.17)
        agent.shutdown.set()

    await asyncio.gather(snaps_push.snaps_push_loop(agent, ws, collect=collect), stop())


@pytest.mark.asyncio
async def test_sends_once_at_session_start_and_not_again_while_the_list_holds(
    agent: Agent,
) -> None:
    ws = AsyncMock()
    await _run(agent, ws, lambda: _ONE)
    sent = _sent(ws)
    assert len(sent) == 1
    assert sent[0]["payload"] == {"snaps": [{"name": "core24", "version": "20261022"}]}


@pytest.mark.asyncio
async def test_a_changed_list_sends_once_more(agent: Agent) -> None:
    results = [_ONE, _ONE]
    ws = AsyncMock()
    await _run(agent, ws, lambda: results.pop(0) if results else _TWO)
    assert [len(f["payload"]["snaps"]) for f in _sent(ws)] == [1, 2]


@pytest.mark.asyncio
async def test_an_empty_list_is_sent_since_it_says_snapd_holds_none(
    agent: Agent,
) -> None:
    ws = AsyncMock()
    await _run(agent, ws, lambda: InventorySnapsPayload(snaps=[]))
    assert [f["payload"] for f in _sent(ws)] == [{"snaps": []}]


@pytest.mark.asyncio
async def test_a_failed_collect_sends_nothing_and_retries_at_the_next_poll(
    agent: Agent,
) -> None:
    results: list[InventorySnapsPayload | None] = [None, None]
    ws = AsyncMock()
    await _run(agent, ws, lambda: results.pop(0) if results else _ONE)
    assert len(_sent(ws)) == 1


@pytest.mark.asyncio
async def test_a_failed_send_keeps_the_old_baseline(agent: Agent) -> None:
    ws = AsyncMock()
    ws.send.side_effect = [RuntimeError("buffer full"), None, None]
    await _run(agent, ws, lambda: _ONE)
    assert ws.send.await_count == 2
