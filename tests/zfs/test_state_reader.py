"""The 300 s reader: one poll path, the periodic collect raises, the fresh one
returns None (CORE-013 d2; brief rulings)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from stormpulse.agent import loops, refresh
from stormpulse.agent.integrations_runtime import IntegrationRuntime
from stormpulse.protocol import FailureReason
from stormpulse.zfs import integration
from stormpulse.zfs.config import ZfsConfig
from stormpulse.zfs.state import ZfsStatusUnparseable
from stormpulse.zfs.state_reader import ZfsStateReader, ZpoolStatusFailed
from tests.zfs.test_captures import load_capture

_CONFIG = ZfsConfig(enabled=True)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Zpool:
    """Stands in for ``zpool status``: answers with a capture, or fails as told."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls = 0
        self.rc = 0
        self.stdout = json.dumps(load_capture("two_pools"))
        self.raises: BaseException | None = None
        monkeypatch.setattr("stormpulse.zfs.zpool.subprocess.run", self._run)

    def _run(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        assert argv[1] == "status"
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.rc, self.stdout, "")


@pytest.fixture
def zpool(monkeypatch: pytest.MonkeyPatch) -> _Zpool:
    return _Zpool(monkeypatch)


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def reader(clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> ZfsStateReader:
    fresh = ZfsStateReader(clock=clock)
    monkeypatch.setattr(integration, "_state_reader", fresh)
    return fresh


def _fail(zpool: _Zpool, how: str) -> None:
    if how == "exit":
        zpool.rc = 1
    elif how == "unparseable":
        zpool.stdout = json.dumps(load_capture("healthy"))[:-3]
    elif how == "missing":
        zpool.raises = FileNotFoundError("zpool")
    else:
        zpool.raises = subprocess.TimeoutExpired(["zpool"], 15)


_FAILURES = ["exit", "unparseable", "missing", "timeout"]
_RAISED = {
    "exit": ZpoolStatusFailed,
    "unparseable": ZfsStatusUnparseable,
    "missing": FileNotFoundError,
    "timeout": subprocess.TimeoutExpired,
}


def test_one_poll_serves_until_300_seconds_pass(
    reader: ZfsStateReader, clock: _Clock, zpool: _Zpool
) -> None:
    first = reader.collect(_CONFIG)
    clock.now += 299.9
    assert reader.collect(_CONFIG) is first
    assert zpool.calls == 1
    clock.now += 0.1
    assert reader.collect(_CONFIG) is not first
    assert zpool.calls == 2


def test_a_poll_stamps_when_it_read_for_the_envelope(
    reader: ZfsStateReader, zpool: _Zpool
) -> None:
    state = reader.collect(_CONFIG)
    assert state is not None and state.freshness().last_full_read_at.endswith("Z")
    assert [p.name for p in state.pools] == ["backup", "tank"]


def test_a_fresh_collect_always_polls_and_restarts_the_clock(
    reader: ZfsStateReader, clock: _Clock, zpool: _Zpool
) -> None:
    reader.collect(_CONFIG)
    clock.now += 200
    fresh = reader.collect_fresh(_CONFIG)
    assert zpool.calls == 2
    clock.now += 299
    assert reader.collect(_CONFIG) is fresh
    assert zpool.calls == 2


@pytest.mark.parametrize("how", _FAILURES)
def test_a_failed_periodic_read_raises_once_then_waits_a_full_period(
    reader: ZfsStateReader, clock: _Clock, zpool: _Zpool, how: str
) -> None:
    _fail(zpool, how)
    with pytest.raises(_RAISED[how]):
        reader.collect(_CONFIG)
    zpool.rc, zpool.raises = 0, None
    zpool.stdout = json.dumps(load_capture("healthy"))
    clock.now += 299
    assert reader.collect(_CONFIG) is None
    assert zpool.calls == 1
    clock.now += 1
    assert reader.collect(_CONFIG) is not None
    assert zpool.calls == 2


@pytest.mark.parametrize("how", _FAILURES)
def test_a_failed_fresh_read_returns_none_and_keeps_the_clock(
    reader: ZfsStateReader, clock: _Clock, zpool: _Zpool, how: str
) -> None:
    last = reader.collect(_CONFIG)
    _fail(zpool, how)
    clock.now += 10
    assert reader.collect_fresh(_CONFIG) is None
    assert reader.collect(_CONFIG) is last


def test_a_tick_during_a_refresh_waits_and_serves_its_state(
    reader: ZfsStateReader, zpool: _Zpool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refresh and the loop collect on separate threads. A due tick that lands
    mid-refresh waits for it and serves its state, not a second zpool run."""
    entered, release = threading.Event(), threading.Event()
    answer = zpool._run

    def slow(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if zpool.calls == 0:
            entered.set()
            release.wait(5)
        return answer(argv, **kwargs)

    monkeypatch.setattr("stormpulse.zfs.zpool.subprocess.run", slow)
    results: dict[str, Any] = {}
    refresh_thread = threading.Thread(
        target=lambda: results.update(fresh=reader.collect_fresh(_CONFIG))
    )
    tick_thread = threading.Thread(
        target=lambda: results.update(tick=reader.collect(_CONFIG))
    )
    refresh_thread.start()
    assert entered.wait(5)
    tick_thread.start()
    tick_thread.join(0.2)
    release.set()
    refresh_thread.join(5)
    tick_thread.join(5)
    assert zpool.calls == 1
    assert results["tick"] is results["fresh"] is not None


def _agent(interval: float = 15) -> Any:
    runtime = IntegrationRuntime(
        id="zfs",
        status="live",
        disabled_reason=None,
        config=_CONFIG,
        descriptor=integration.ZFS_INTEGRATION,
    )
    return SimpleNamespace(
        integrations={"zfs": runtime},
        config=SimpleNamespace(metrics=SimpleNamespace(push_interval_seconds=interval)),
        shutdown=asyncio.Event(),
    )


@pytest.mark.asyncio
async def test_twenty_loop_ticks_inside_300_seconds_run_zpool_once(
    reader: ZfsStateReader,
    clock: _Clock,
    zpool: _Zpool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = 0

    async def tick(shutdown: asyncio.Event, interval: float) -> bool:
        nonlocal ticks
        ticks += 1
        clock.now += 14  # 20 ticks span 266 s
        return ticks >= 20

    monkeypatch.setattr(loops, "sleep_or_shutdown", tick)
    agent = _agent()
    await loops.integration_state_loop(agent, None, "zfs")  # type: ignore[arg-type]
    assert (ticks, zpool.calls) == (20, 1)
    assert agent.integrations["zfs"].state is not None


@pytest.mark.asyncio
async def test_a_failing_refresh_reports_collection_failed(
    reader: ZfsStateReader, zpool: _Zpool
) -> None:
    zpool.rc = 2
    result = await refresh.collect_refresh_result(_agent(), "zfs_refresh", "r1", "zfs")
    assert (result.success, result.failure_reason) == (
        False,
        FailureReason.COLLECTION_FAILED,
    )
    assert zpool.calls == 1
