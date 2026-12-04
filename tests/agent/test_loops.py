"""Tests for the periodic loop bodies."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from stormpulse import events
from stormpulse.agent import Agent, loops
from stormpulse.agent.log_watch import LogGroupWatch, UnknownAcks
from stormpulse.config import LogGroupConfig
from stormpulse.garage.state_reader import GarageStateReader
from stormpulse.integrations import Freshness
from stormpulse.logging.positions import LogPositionStore
from stormpulse.logging.reader import LogReader
from stormpulse.logging.receipt import Receipt
from stormpulse.logging.shipper import LogShipper
from stormpulse.logging.tailer import LogTailer
from stormpulse.protocol import MetricsPayload
from tests.helpers import (
    FAKE_METRICS,
    get_garage_state,
    make_fake_garage_state,
)

# ---------------------------------------------------------------------------
# sleep_or_shutdown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_set_wake_cuts_the_sleep_short_and_is_not_shutdown() -> None:
    shutdown, wake = asyncio.Event(), asyncio.Event()
    asyncio.get_running_loop().call_later(0.01, wake.set)
    started = asyncio.get_running_loop().time()
    fired = await loops.sleep_or_shutdown(shutdown, 10.0, wake=wake)
    assert asyncio.get_running_loop().time() - started < 1.0
    assert fired is False and wake.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("set_wake", [False, True])
async def test_shutdown_reads_true_with_or_without_a_wake(*, set_wake: bool) -> None:
    shutdown, wake = asyncio.Event(), asyncio.Event()
    shutdown.set()
    if set_wake:
        wake.set()
    assert await loops.sleep_or_shutdown(shutdown, 10.0, wake=wake) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown_set", [False, True])
async def test_without_a_wake_only_shutdown_reads_true(*, shutdown_set: bool) -> None:
    shutdown = asyncio.Event()
    if shutdown_set:
        shutdown.set()
    assert await loops.sleep_or_shutdown(shutdown, 0.01) is shutdown_set


@pytest.mark.asyncio
async def test_an_unset_wake_sleeps_the_whole_interval() -> None:
    started = asyncio.get_running_loop().time()
    fired = await loops.sleep_or_shutdown(asyncio.Event(), 0.05, wake=asyncio.Event())
    assert fired is False
    assert asyncio.get_running_loop().time() - started >= 0.04


@pytest.mark.asyncio
async def test_a_cancelled_sleep_leaves_no_waiter_behind() -> None:
    before = asyncio.all_tasks()
    sleeper = asyncio.ensure_future(
        loops.sleep_or_shutdown(asyncio.Event(), 10.0, wake=asyncio.Event())
    )
    await asyncio.sleep(0.01)
    sleeper.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sleeper
    assert asyncio.all_tasks() == before


@pytest.mark.asyncio
async def test_a_woken_sleep_leaves_no_waiter_behind() -> None:
    # The log loop wakes on every ACK; a leaked shutdown waiter per wake grows forever.
    before = asyncio.all_tasks()
    wake = asyncio.Event()
    wake.set()
    assert await loops.sleep_or_shutdown(asyncio.Event(), 10.0, wake=wake) is False
    assert asyncio.all_tasks() == before


# ---------------------------------------------------------------------------
# Heartbeat loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_heartbeat_loop_sends_messages(
    agent: Agent, shutdown: asyncio.Event
) -> None:
    ws = AsyncMock()
    sent: list[str] = []
    ws.send = AsyncMock(side_effect=lambda msg: sent.append(msg))

    async def stop_after_delay() -> None:
        await asyncio.sleep(0.15)
        shutdown.set()

    await asyncio.gather(
        loops.heartbeat_loop(agent, ws),
        stop_after_delay(),
    )
    assert len(sent) >= 2
    for msg in sent:
        data = json.loads(msg)
        assert data["type"] == "heartbeat"


@pytest.mark.asyncio
async def test_heartbeat_loop_stops_on_shutdown(
    agent: Agent, shutdown: asyncio.Event
) -> None:
    ws = AsyncMock()
    shutdown.set()
    await loops.heartbeat_loop(agent, ws)
    ws.send.assert_not_called()


# ---------------------------------------------------------------------------
# Metrics loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@patch("stormpulse.agent.integrations_runtime.collect_metrics")
async def test_metrics_loop_sends_metrics(
    mock_collect: MagicMock,
    agent: Agent,
    shutdown: asyncio.Event,
) -> None:
    mock_collect.return_value = FAKE_METRICS
    ws = AsyncMock()
    sent: list[str] = []
    ws.send = AsyncMock(side_effect=lambda msg: sent.append(msg))

    async def stop_after_delay() -> None:
        await asyncio.sleep(0.15)
        shutdown.set()

    await asyncio.gather(
        loops.metrics_loop(agent, ws),
        stop_after_delay(),
    )
    assert len(sent) >= 2
    for msg in sent:
        data = json.loads(msg)
        assert data["type"] == "metrics.push"
    assert mock_collect.call_count >= 2


@pytest.mark.asyncio
@patch("stormpulse.agent.integrations_runtime.collect_metrics")
async def test_metrics_loop_survives_collection_error(
    mock_collect: MagicMock,
    agent: Agent,
    shutdown: asyncio.Event,
) -> None:
    call_count = 0

    def side_effect(*args: object) -> MetricsPayload:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("psutil broke")
        return FAKE_METRICS

    mock_collect.side_effect = side_effect
    ws = AsyncMock()

    async def stop_after_delay() -> None:
        await asyncio.sleep(0.15)
        shutdown.set()

    await asyncio.gather(
        loops.metrics_loop(agent, ws),
        stop_after_delay(),
    )
    # Should have continued past the error and sent at least one metrics push
    assert ws.send.call_count >= 1


# ---------------------------------------------------------------------------
# Integration state loop (disabled case gated at reconnect - see TestGarageLiveGate)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@patch.object(GarageStateReader, "collect")
async def test_integration_state_loop_updates_state(
    mock_collect: MagicMock,
    agent_with_garage: Callable[..., Agent],
    shutdown: asyncio.Event,
) -> None:
    fake = make_fake_garage_state()
    mock_collect.return_value = fake
    ag = agent_with_garage()
    ws = AsyncMock()

    async def stop_after_delay() -> None:
        await asyncio.sleep(0.12)
        shutdown.set()

    await asyncio.gather(
        loops.integration_state_loop(ag, ws, "garage"), stop_after_delay()
    )
    assert get_garage_state(ag) is fake
    assert mock_collect.call_count >= 1


@pytest.mark.asyncio
@patch.object(GarageStateReader, "collect")
async def test_a_collect_that_raises_emits_one_event_naming_the_integration(
    mock_collect: MagicMock,
    agent_with_garage: Callable[..., Agent],
    shutdown: asyncio.Event,
) -> None:
    """The exception's text stays on the host; its class name and the id leave."""

    def collect_once(config: object) -> object:
        shutdown.set()
        raise RuntimeError("GET http://127.0.0.1:3903/v2/GetClusterStatus refused")

    mock_collect.side_effect = collect_once
    ag = agent_with_garage()
    events.buffer().drain("before")
    await loops.integration_state_loop(ag, AsyncMock(), "garage")
    failed = [
        e for e in events.buffer().drain("after") if e["kind"] == "collect_failed"
    ]
    assert [(e["source"], e["integration"], e["error"]) for e in failed] == [
        ("integrations", "garage", "RuntimeError")
    ]
    assert failed[0]["trigger"] == "periodic_walk"


@pytest.mark.asyncio
@patch.object(GarageStateReader, "collect")
async def test_integration_state_loop_folds_what_the_read_said_of_itself(
    mock_collect: MagicMock,
    agent_with_garage: Callable[..., Agent],
    shutdown: asyncio.Event,
) -> None:
    """CORE-011 d5: the periodic collect is the third writer of ``runtime.state``;
    it owes the ids it re-read and carries the read's completeness like the others."""
    fresh = replace(make_fake_garage_state(), read=Freshness(False, "t0", ("a" * 64,)))

    def collect_once(config: object) -> object:
        shutdown.set()  # one tick, then the loop's sleep returns at once
        return fresh

    mock_collect.side_effect = collect_once
    ag = agent_with_garage()
    await loops.integration_state_loop(ag, AsyncMock(), "garage")
    rt = ag.integrations["garage"]
    assert get_garage_state(ag) is fresh
    assert (rt.complete, rt.last_full_read_at, list(rt.changed_revisions)) == (
        False,
        "t0",
        ["a" * 64],
    )


@pytest.mark.asyncio
@patch("stormpulse.agent.integrations_runtime.collect_metrics")
async def test_generation_does_not_rewind_across_sessions(
    mock_collect: MagicMock,
    agent_with_garage: Callable[..., Agent],
    shutdown: asyncio.Event,
) -> None:
    """The metrics loop is per session; the runtime it reads is per process
    (CORE-011 d5), so a reconnect's first push continues the count."""
    mock_collect.return_value = FAKE_METRICS
    ag = agent_with_garage()
    generations: list[int] = []

    async def send(msg: str) -> None:
        generations.append(
            json.loads(msg)["payload"]["integrations"]["garage"]["generation"]
        )
        shutdown.set()  # one push per session

    for _ in range(2):
        shutdown.clear()
        await loops.metrics_loop(ag, AsyncMock(send=AsyncMock(side_effect=send)))
    assert generations == [1, 2]


# ---------------------------------------------------------------------------
# Events and log loops: the frame each one puts on the wire
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_events_loop_ships_the_drained_batch_and_keeps_it_in_flight(
    agent: Agent, shutdown: asyncio.Event
) -> None:
    """One ``events.batch`` per drain, the events as buffered, under the id the
    buffer holds in flight until the ack that names it."""
    buf = events.buffer()
    buf.append({"ts": "t", "source": "test", "kind": "one"})
    buf.append({"ts": "t", "source": "test", "kind": "two"})
    ws = AsyncMock()
    sent: list[str] = []
    ws.send = AsyncMock(side_effect=lambda msg: sent.append(msg))

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        shutdown.set()

    await asyncio.gather(loops.events_loop(agent, ws), stop_soon())
    assert len(sent) == 1
    frame = json.loads(sent[0])
    assert frame["type"] == "events.batch"
    assert [e["kind"] for e in frame["payload"]["events"]] == ["one", "two"]
    assert len(buf) == 0
    assert buf.ack(frame["payload"]["batch_id"]) is True


@pytest.mark.asyncio
async def test_events_loop_ships_unknown_acks_held_past_their_hour(
    agent: Agent, shutdown: asyncio.Event
) -> None:
    """A count held inside the hour is not lost when unknown ACKs stop coming."""
    clock = _Clock()
    agent.unknown_log_acks = UnknownAcks(clock)
    agent.unknown_log_acks.seen()
    agent.unknown_log_acks.seen()
    agent.unknown_log_acks.seen()
    clock.at += HOUR
    ws = AsyncMock()

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        shutdown.set()

    await asyncio.gather(loops.events_loop(agent, ws), stop_soon())
    [frame] = _frames(ws)
    shipped = [
        (e["kind"], e["count"])
        for e in frame["payload"]["events"]
        if e["source"] == "logs"
    ]
    assert shipped == [("log_batch_ack_unknown", 2)]


def _pulse_log_group(tmp_path: Path) -> tuple[Path, LogGroupConfig]:
    """One stormpulse-format line on disk and the file group that tails it."""
    log = tmp_path / "pulse.log"
    log.write_text(
        json.dumps(
            {
                "ts": "2026-04-10T13:00:00Z",
                "level": "INFO",
                "message": "m",
                "event_type": "connection",
            }
        )
        + "\n"
    )
    group = LogGroupConfig(
        name="pulse",
        enabled=True,
        source_type="file",
        source_path=log,
        filter_contains="",
        parser="stormpulse",
        ship_interval_seconds=10.0,
        max_lines_per_batch=50,
    )
    return log, group


@pytest.mark.asyncio
async def test_log_loop_ships_the_collected_batch_as_the_group_declares_it(
    agent: Agent, shutdown: asyncio.Event, tmp_path: Path
) -> None:
    """A ``log.batch`` names the group and its parser, carries the parsed lines
    and the positions, and is pending until the ack with its id arrives."""
    log, group = _pulse_log_group(tmp_path)
    store = LogPositionStore(tmp_path / "pos.db")
    agent.shippers["pulse"] = LogShipper(group, LogTailer(group, store))
    ws = AsyncMock()
    sent: list[str] = []
    ws.send = AsyncMock(side_effect=lambda msg: sent.append(msg))

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        shutdown.set()

    try:
        await asyncio.gather(
            loops.log_loop(agent, ws, "pulse", lambda: None), stop_soon()
        )
    finally:
        store.close()
    assert len(sent) == 1
    frame = json.loads(sent[0])
    assert frame["type"] == "log.batch"
    payload = frame["payload"]
    assert (payload["group"], payload["parser"], payload["dropped"]) == (
        "pulse",
        "stormpulse",
        0,
    )
    assert [line["message"] for line in payload["lines"]] == ["m"]
    assert payload["from_position"] == 0
    assert payload["to_position"] == log.stat().st_size
    assert payload["batch_id"] in agent.pending_batches


@pytest.mark.asyncio
async def test_log_loop_journals_declined_apart_and_keeps_it_off_the_wire(
    agent: Agent,
    shutdown: asyncio.Event,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two anonymous requests: the journal says declined=2 dropped=0, and the
    frame keeps the declared ``log.batch`` shape, so the contract digest holds."""
    log, group = _pulse_log_group(tmp_path)
    scanner = (
        "2026-10-27T19:16:00.000000Z  INFO garage_api_common::generic_server: "
        "203.0.113.9 (via [::1]:1234) GET /\n"
    )
    log.write_text(scanner * 2)
    group = replace(group, parser="garage_s3")
    store = LogPositionStore(tmp_path / "pos.db")
    agent.shippers["pulse"] = LogShipper(group, LogTailer(group, store))
    ws = AsyncMock()
    sent: list[str] = []
    ws.send = AsyncMock(side_effect=lambda msg: sent.append(msg))

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        shutdown.set()

    try:
        with caplog.at_level("INFO", logger="stormpulse.agent.loops"):
            await asyncio.gather(
                loops.log_loop(agent, ws, "pulse", lambda: None), stop_soon()
            )
    finally:
        store.close()
    assert "group=pulse lines=0 declined=2 dropped=0 duration_ms=" in caplog.text
    payload = json.loads(sent[0])["payload"]
    assert (payload["lines"], payload["dropped"]) == ([], 0)
    assert "declined" not in payload


async def _one_filtered_tick(
    agent: Agent, shutdown: asyncio.Event, tmp_path: Path
) -> tuple[Path, LogPositionStore, AsyncMock]:
    """Run ``log_loop`` one tick over a file whose only line the filter excludes."""
    log, group = _pulse_log_group(tmp_path)
    group = replace(group, filter_contains="needle")
    store = LogPositionStore(tmp_path / "pos.db")
    agent.shippers["pulse"] = LogShipper(group, LogTailer(group, store))
    ws = AsyncMock()

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        shutdown.set()

    await asyncio.gather(loops.log_loop(agent, ws, "pulse", lambda: None), stop_soon())
    return log, store, ws


@pytest.mark.asyncio
async def test_log_loop_consumes_a_wholly_filtered_read_without_a_frame(
    agent: Agent, shutdown: asyncio.Event, tmp_path: Path
) -> None:
    log, store, ws = await _one_filtered_tick(agent, shutdown, tmp_path)
    try:
        assert store.get("pulse") == (log.stat().st_size, log.stat().st_ino)
    finally:
        store.close()
    ws.send.assert_not_called()


@pytest.mark.asyncio
async def test_log_loop_drains_a_backlog_on_each_ack_not_each_interval(
    agent: Agent, shutdown: asyncio.Event, tmp_path: Path
) -> None:
    """Three lines, a cap of one, a ten-second interval: all three ship inside
    one tick when each ACK lands moments after its send, because the loop is
    woken by the ACK rather than the interval. A burst drains at wire speed."""
    log, group = _pulse_log_group(tmp_path)
    log.write_text(log.read_text() * 3)
    group = replace(group, max_lines_per_batch=1)
    store = LogPositionStore(tmp_path / "pos.db")
    shipper = LogShipper(group, LogTailer(group, store))
    agent.shippers["pulse"] = shipper
    sent: list[str] = []
    acks: set[asyncio.Task[None]] = set()

    async def ack_later(batch_id: str) -> None:
        """The ACK path as acks.py runs it, a round trip after the send."""
        await asyncio.sleep(0.02)
        receipt = agent.pending_batches.peek(batch_id)
        assert receipt is not None and shipper.confirm(receipt)
        agent.pending_batches.pop(batch_id)

    async def send(msg: str) -> None:
        sent.append(msg)
        acks.add(asyncio.create_task(ack_later(json.loads(msg)["payload"]["batch_id"])))

    ws = AsyncMock()
    ws.send = AsyncMock(side_effect=send)

    async def stop_soon() -> None:
        await asyncio.sleep(0.3)
        shutdown.set()

    try:
        await asyncio.gather(
            loops.log_loop(agent, ws, "pulse", lambda: None), stop_soon()
        )
        await asyncio.gather(*acks)
    finally:
        store.close()
    assert len(sent) == 3


@pytest.mark.asyncio
async def test_log_loop_waits_the_interval_after_a_partial_batchs_ack(
    agent: Agent, shutdown: asyncio.Event, tmp_path: Path
) -> None:
    """Only a full batch reads again on its ACK. A partial one waits the interval,
    so a line written after its ACK stays unread inside one ten-second tick."""
    log, group = _pulse_log_group(tmp_path)
    store = LogPositionStore(tmp_path / "pos.db")
    shipper = LogShipper(group, LogTailer(group, store))
    agent.shippers["pulse"] = shipper
    sent: list[str] = []
    acks: set[asyncio.Task[None]] = set()

    async def ack_later(batch_id: str) -> None:
        await asyncio.sleep(0.02)
        receipt = agent.pending_batches.peek(batch_id)
        assert receipt is not None and shipper.confirm(receipt)
        with log.open("a") as fh:
            fh.write(log.read_text().splitlines()[0] + "\n")
        agent.pending_batches.pop(batch_id)

    async def send(msg: str) -> None:
        sent.append(msg)
        acks.add(asyncio.create_task(ack_later(json.loads(msg)["payload"]["batch_id"])))

    ws = AsyncMock()
    ws.send = AsyncMock(side_effect=send)

    async def stop_soon() -> None:
        await asyncio.sleep(0.3)
        shutdown.set()

    try:
        await asyncio.gather(
            loops.log_loop(agent, ws, "pulse", lambda: None), stop_soon()
        )
        await asyncio.gather(*acks)
    finally:
        store.close()
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_log_loop_drains_a_filtered_backlog_without_waiting_the_interval(
    agent: Agent, shutdown: asyncio.Event, tmp_path: Path
) -> None:
    """A filtered read moves its own Checkpoint, so no ACK comes: the loop reads
    again at once, and a match past three full filtered reads ships in one tick."""
    log, group = _pulse_log_group(tmp_path)
    log.write_text('{"message": "skip"}\n' * 6 + log.read_text())
    group = replace(group, filter_contains='"m"', max_lines_per_batch=2)
    store = LogPositionStore(tmp_path / "pos.db")
    agent.shippers["pulse"] = LogShipper(group, LogTailer(group, store))
    ws = AsyncMock()

    async def stop_soon() -> None:
        await asyncio.sleep(0.2)
        shutdown.set()

    try:
        await asyncio.gather(
            loops.log_loop(agent, ws, "pulse", lambda: None), stop_soon()
        )
    finally:
        store.close()
    [frame] = _frames(ws)
    assert [e["message"] for e in frame["payload"]["lines"]] == ["m"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["empty", "missing"])
async def test_a_read_that_ships_nothing_sends_nothing(
    agent: Agent, tmp_path: Path, source: str
) -> None:
    """An empty read and a failed one both reach the loop; neither is a batch."""
    log, group = _pulse_log_group(tmp_path)
    if source == "empty":
        log.write_text("")
    else:
        log.unlink()
    store = LogPositionStore(tmp_path / "pos.db")
    shipper = LogShipper(group, LogTailer(group, store))
    ws = AsyncMock()
    try:
        nxt = await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    finally:
        store.close()
    assert nxt is loops._Next.SLEEP
    ws.send.assert_not_called()
    assert len(agent.pending_batches) == 0


def _reads_ahead_tailer(line: str) -> MagicMock:
    """A tailer that reads past its receipts, as the streaming one does."""
    tailer = MagicMock(spec=LogReader)
    tailer.reads_ahead = True
    tailer.read_new_lines.return_value = (
        [line],
        Receipt("pulse", "stream", None, 1, 2),
    )
    return tailer


@pytest.mark.asyncio
async def test_log_loop_never_holds_a_tailer_that_reads_ahead(
    agent: Agent, shutdown: asyncio.Event, tmp_path: Path
) -> None:
    log, group = _pulse_log_group(tmp_path)
    agent.shippers["pulse"] = LogShipper(
        group, _reads_ahead_tailer(log.read_text().strip())
    )
    agent.pending_batches.add("in-flight", Receipt("pulse", "stream", None, 0, 1))
    ws = AsyncMock()

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        shutdown.set()

    await asyncio.gather(loops.log_loop(agent, ws, "pulse", lambda: None), stop_soon())
    ws.send.assert_called()


@pytest.mark.asyncio
async def test_log_loop_reads_nothing_while_the_groups_batch_is_in_flight(
    agent: Agent, shutdown: asyncio.Event, tmp_path: Path
) -> None:
    """A pull read starts at the Checkpoint, so a second read before the ACK
    would ship the same range twice (1.6 % of one burst's rows, measured)."""
    log, group = _pulse_log_group(tmp_path)
    store = LogPositionStore(tmp_path / "pos.db")
    agent.shippers["pulse"] = LogShipper(group, LogTailer(group, store))
    agent.pending_batches.add("in-flight", Receipt("pulse", str(log), None, 0, 1))
    ws = AsyncMock()

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        shutdown.set()

    try:
        await asyncio.gather(
            loops.log_loop(agent, ws, "pulse", lambda: None), stop_soon()
        )
    finally:
        store.close()
    ws.send.assert_not_called()


# ---------------------------------------------------------------------------
# Quiet batches and read failures
# ---------------------------------------------------------------------------

HOUR = 3600.0
MINUTE = 60.0


class _Clock:
    def __init__(self) -> None:
        self.at = 1000.0

    def __call__(self) -> float:
        return self.at


def _watched(agent: Agent) -> _Clock:
    """Give the agent a watch on a clock the test moves; the process starts now."""
    clock = _Clock()
    agent.log_watch = LogGroupWatch(clock)
    return clock


def _file_shipper(tmp_path: Path, *, content: str = "", filt: str = "") -> LogShipper:
    log, group = _pulse_log_group(tmp_path)
    log.write_text(content)
    store = LogPositionStore(tmp_path / "pos.db")
    return LogShipper(replace(group, filter_contains=filt), LogTailer(group, store))


def _frames(ws: AsyncMock) -> list[dict[str, Any]]:
    return [json.loads(call.args[0]) for call in ws.send.call_args_list]


def _log_events() -> list[tuple[str, ...]]:
    """Every ``logs`` event emitted since the last call, as (kind, fields...)."""
    drained = events.buffer().drain(f"t-{id(object())}")
    assert not [e for e in drained if e["kind"] == "dropped_events"]
    return [
        (e["kind"], *(e[f] for f in ("group", "failure_reason") if f in e))
        for e in drained
        if e["source"] == "logs"
    ]


@pytest.mark.asyncio
async def test_a_quiet_group_sends_one_empty_batch_an_hour(
    agent: Agent, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Empty, with a zero-width range where the read ended; journaled as any
    batch is; pending without a receipt, so it holds no read."""
    clock = _watched(agent)
    shipper = _file_shipper(tmp_path)
    ws = AsyncMock()
    clock.at += HOUR - 1
    await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    assert _frames(ws) == []
    clock.at += 1
    with caplog.at_level("INFO", logger="stormpulse.agent.loops"):
        nxt = await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
        await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    assert nxt is loops._Next.SLEEP
    [frame] = _frames(ws)
    payload = frame["payload"]
    assert (frame["type"], payload["group"], payload["lines"], payload["dropped"]) == (
        "log.batch",
        "pulse",
        [],
        0,
    )
    assert payload["from_position"] == payload["to_position"] == 0
    assert payload["batch_id"] in agent.pending_batches
    assert agent.pending_batches.receipts() == ()
    assert not agent.pending_batches.in_flight("pulse")
    assert "group=pulse lines=0 declined=0 dropped=0 duration_ms=" in caplog.text
    clock.at += HOUR
    await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    assert len(_frames(ws)) == 2


@pytest.mark.asyncio
async def test_a_batch_with_lines_starts_the_quiet_hour_again(
    agent: Agent, tmp_path: Path
) -> None:
    clock = _watched(agent)
    log, group = _pulse_log_group(tmp_path)
    store = LogPositionStore(tmp_path / "pos.db")
    shipper = LogShipper(group, LogTailer(group, store))
    ws = AsyncMock()
    clock.at += HOUR
    await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    [batch] = _frames(ws)
    receipt = agent.pending_batches.pop(batch["payload"]["batch_id"])
    assert receipt is not None and shipper.confirm(receipt)
    clock.at += HOUR - 1
    await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    assert len(_frames(ws)) == 1
    clock.at += 1
    await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    assert _frames(ws)[1]["payload"]["from_position"] == log.stat().st_size


@pytest.mark.asyncio
async def test_a_wholly_filtered_read_is_quiet_at_its_end(
    agent: Agent, tmp_path: Path
) -> None:
    clock = _watched(agent)
    line = '{"message": "skip"}\n'
    shipper = _file_shipper(tmp_path, content=line, filt="needle")
    ws = AsyncMock()
    clock.at += HOUR
    await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    [frame] = _frames(ws)
    assert frame["payload"]["lines"] == []
    assert frame["payload"]["from_position"] == len(line)
    assert frame["payload"]["to_position"] == len(line)


@pytest.mark.asyncio
async def test_a_reader_at_no_position_yet_sends_no_quiet_batch(
    agent: Agent, tmp_path: Path
) -> None:
    """journald before its seed: a receipt of empty cursors, nothing to stand at."""
    clock = _watched(agent)
    _, group = _pulse_log_group(tmp_path)
    tailer = MagicMock(spec=LogReader)
    tailer.reads_ahead = False
    tailer.read_new_lines.return_value = ([], Receipt("pulse", "unit", None, "", ""))
    ws = AsyncMock()
    clock.at += HOUR
    await loops._ship_one(agent, ws, LogShipper(group, tailer), "pulse", lambda: None)
    ws.send.assert_not_called()
    assert len(agent.pending_batches) == 0


@pytest.mark.asyncio
async def test_a_failing_read_is_said_at_its_start_hourly_and_at_its_recovery(
    agent: Agent, tmp_path: Path
) -> None:
    """Never a quiet batch while failing, however long the group has been silent."""
    clock = _watched(agent)
    log, group = _pulse_log_group(tmp_path)
    log.unlink()
    store = LogPositionStore(tmp_path / "pos.db")
    shipper = LogShipper(group, LogTailer(group, store))
    ws = AsyncMock()
    _log_events()
    clock.at += HOUR
    seen = []
    for step in (0.0, 1.0, HOUR - 1, 0.0):
        clock.at += step
        await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
        seen.append(_log_events())
    ws.send.assert_not_called()
    failed = ("log_read_failed", "pulse", "source_missing")
    assert seen == [[failed], [], [failed], []]
    log.write_text("")
    await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    assert _log_events() == []  # it ran, but not yet for a clean minute
    clock.at += MINUTE
    await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    assert _log_events() == [("log_read_recovered", "pulse")]


@pytest.mark.asyncio
async def test_a_source_that_returns_with_lines_ships_them_and_says_it_recovered(
    agent: Agent, tmp_path: Path
) -> None:
    """The lines ship at once; the recovery is said a clean minute later."""
    clock = _watched(agent)
    log, group = _pulse_log_group(tmp_path)
    content = log.read_text()
    log.unlink()
    store = LogPositionStore(tmp_path / "pos.db")
    shipper = LogShipper(group, LogTailer(group, store))
    ws = AsyncMock()
    _log_events()
    try:
        await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
        log.write_text(content)
        await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
        assert _log_events() == [("log_read_failed", "pulse", "source_missing")]
        [frame] = _frames(ws)
        assert [e["message"] for e in frame["payload"]["lines"]] == ["m"]
        clock.at += MINUTE
        await loops._ship_one(agent, ws, shipper, "pulse", lambda: None)
    finally:
        store.close()
    assert _log_events() == [("log_read_recovered", "pulse")]


@pytest.mark.asyncio
async def test_a_reconnect_neither_repeats_a_failure_nor_forgets_it(
    agent: Agent, shutdown: asyncio.Event, tmp_path: Path
) -> None:
    """Broken before the drop, mended during it: one failure, one recovery."""
    clock = _watched(agent)
    log, group = _pulse_log_group(tmp_path)
    log.unlink()
    store = LogPositionStore(tmp_path / "pos.db")
    agent.shippers["pulse"] = LogShipper(group, LogTailer(group, store))
    _log_events()

    async def one_session() -> None:
        shutdown.clear()

        async def stop_soon() -> None:
            await asyncio.sleep(0.05)
            shutdown.set()

        await asyncio.gather(
            loops.log_loop(agent, AsyncMock(), "pulse", lambda: None), stop_soon()
        )

    try:
        await one_session()
        await one_session()
        log.write_text("")
        clock.at += MINUTE
        await one_session()
    finally:
        store.close()
    assert [kind for kind, *_ in _log_events()] == [
        "log_read_failed",
        "log_read_recovered",
    ]
