"""Periodic per-connection task bodies (heartbeat, metrics, integration state, log shipping, event spools) plus shared ``sleep_or_shutdown``."""

from __future__ import annotations

import asyncio
import enum
import logging
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed

from stormpulse import events
from stormpulse.agent import acks, outbox
from stormpulse.agent.event_spool import SpoolFeeder
from stormpulse.agent.integrations_runtime import (
    build_metrics_envelope,
    discard_push,
    replace_runtime_state,
)
from stormpulse.agent.log_watch import LogGroupWatch
from stormpulse.integrations import LogEnricher
from stormpulse.logging.outcome import Empty, Failed
from stormpulse.logging.receipt import Receipt
from stormpulse.logging.shipper import Batch, LogShipper
from stormpulse.protocol import (
    EventsBatchPayload,
    HeartbeatPayload,
    LogBatchPayload,
    make,
)

if TYPE_CHECKING:
    from stormpulse.agent import Agent

logger = logging.getLogger(__name__)

# A reader that raises says so on the wire, not only in the journal. The class
# name alone: exception text can carry a URL, a path or a process's stderr.
_COLLECT_FAILED = "collect_failed"
events.declare_event("integrations", _COLLECT_FAILED, {"integration", "error"})

# A log read that cannot run, said on its start, hourly while it lasts, and on
# recovery. The group and a closed reason only: never stderr or a path.
_READ_FAILED = "log_read_failed"
_READ_RECOVERED = "log_read_recovered"
events.declare_event("logs", _READ_FAILED, {"group", "failure_reason"})
events.declare_event("logs", _READ_RECOVERED, {"group"})


async def sleep_or_shutdown(
    shutdown: asyncio.Event,
    interval: float,
    *,
    wake: asyncio.Event | None = None,
) -> bool:
    """Sleep *interval* seconds, cut short by shutdown or a set *wake*.
    Returns ``True`` only for shutdown; a caller that cares reads ``wake.is_set()``."""
    if wake is None:
        try:
            await asyncio.wait_for(shutdown.wait(), timeout=interval)
            return True
        except TimeoutError:
            return False
    waits = {asyncio.ensure_future(shutdown.wait()), asyncio.ensure_future(wake.wait())}
    try:
        await asyncio.wait(waits, timeout=interval, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in waits:
            task.cancel()
        await asyncio.gather(*waits, return_exceptions=True)
    return shutdown.is_set()


async def heartbeat_loop(agent: Agent, ws: ClientConnection) -> None:
    """Send periodic heartbeats until shutdown or disconnect."""
    interval = agent.config.dashboard.heartbeat_interval_seconds
    agent_id = agent.config.agent.id
    while not agent.shutdown.is_set():
        heartbeat = make(agent_id, HeartbeatPayload())
        await outbox.send(ws, heartbeat)
        logger.debug("Sent heartbeat %s", heartbeat.id)
        if await sleep_or_shutdown(agent.shutdown, interval):
            return


async def metrics_loop(agent: Agent, ws: ClientConnection) -> None:
    """Collect and push metrics at the configured interval."""
    interval = agent.config.metrics.push_interval_seconds
    while not agent.shutdown.is_set():
        envelope = None
        try:
            envelope = await build_metrics_envelope(agent)
            await outbox.send(ws, envelope)
            logger.debug("Sent metrics push %s", envelope.id)
        except ConnectionClosed:
            if envelope is not None:
                discard_push(agent.integrations, envelope.id)
            raise
        except Exception:
            if envelope is not None:
                discard_push(agent.integrations, envelope.id)
            logger.warning("Failed to collect/send metrics", exc_info=True)
        if await sleep_or_shutdown(agent.shutdown, interval):
            return


async def integration_state_loop(
    agent: Agent, ws: ClientConnection, integ_id: str
) -> None:
    """Refresh one live Integration's state on the metrics-push cadence (CORE-005
    decision 9: faster collection is discarded work that still pays backend cost)."""
    runtime = agent.integrations[integ_id]
    # collect_state is the Integration's own reader; garage composes its
    # sub-cadences inside GarageStateReader (decision 9), never a knob here.
    descriptor = runtime.descriptor
    assert descriptor.collect_state is not None
    interval = agent.config.metrics.push_interval_seconds
    # Attribute every admin call made under this loop (contextvars
    # propagate into asyncio.to_thread) to the periodic walk.
    events.trigger_var.set("periodic_walk")
    while not agent.shutdown.is_set():
        try:
            state = await asyncio.to_thread(descriptor.collect_state, runtime.config)
            if state is not None:
                replace_runtime_state(runtime, state)
                logger.debug("Refreshed %s state", integ_id)
        except Exception as exc:
            logger.warning("Failed to collect %s state", integ_id, exc_info=True)
            events.emit(
                _COLLECT_FAILED,
                source="integrations",
                integration=integ_id,
                error=type(exc).__name__,
            )
        if await sleep_or_shutdown(agent.shutdown, interval):
            return


class _Next(enum.Enum):
    """When ``log_loop`` reads again: after the interval, on this batch's ACK, or now."""

    SLEEP = enum.auto()
    ON_ACK = enum.auto()
    NOW = enum.auto()


async def log_loop(
    agent: Agent,
    ws: ClientConnection,
    group_name: str,
    resolver_provider: Callable[[], LogEnricher | None],
) -> None:
    """Tail, parse, batch, and ship logs for one group. ``resolver_provider`` is its
    tick-fresh enrichment join, wired from ``log_enrichers`` by the composition root."""
    shipper = agent.shippers[group_name]
    interval = shipper.ship_interval_seconds
    # A pull read starts at the Checkpoint, which only an ACK moves, so a second
    # read with one batch in flight ships the same range twice. A tailer that
    # reads ahead of its receipts by design says so and is never held.
    held_while_pending = not shipper.tailer.reads_ahead
    pending = agent.pending_batches
    while not agent.shutdown.is_set():
        nxt = _Next.SLEEP
        try:
            pending.prune_stale()
            # The hold keeps a held group at one batch in flight, so the release
            # it waits on below is always this batch's, never a stale one.
            if held_while_pending and pending.in_flight(group_name):
                nxt = _Next.ON_ACK
            else:
                nxt = await _ship_one(agent, ws, shipper, group_name, resolver_provider)
        except ConnectionClosed:
            raise
        except Exception:
            logger.warning("Log loop error for group %s", group_name, exc_info=True)

        if nxt is _Next.NOW:
            # A filtered backlog moved its Checkpoint itself: no ACK to wait on.
            await asyncio.sleep(0)
            continue
        # A full batch means a backlog: read again when its ACK moves the
        # Checkpoint, so a burst drains at wire speed instead of one batch an interval.
        wake = pending.released(group_name) if nxt is _Next.ON_ACK else None
        if await sleep_or_shutdown(agent.shutdown, interval, wake=wake):
            return


async def _ship_one(
    agent: Agent,
    ws: ClientConnection,
    shipper: LogShipper,
    group_name: str,
    resolver_provider: Callable[[], LogEnricher | None],
) -> _Next:
    """Collect one read, say what it found, ship it; returns when to read again.
    A read that found nothing ships a quiet batch once the group's hour is up."""
    started = time.monotonic()
    # Tick-fresh enrichment map; state is reassigned
    # atomically, so each tick sees a consistent view.
    resolver = resolver_provider()
    outcome = await asyncio.to_thread(
        shipper.collect_batch,
        resolver,
        pending=agent.pending_batches.receipts(),
    )
    _observe(agent.log_watch, group_name, outcome)
    if isinstance(outcome, Failed):
        return _Next.SLEEP
    if isinstance(outcome, Batch):
        await _send(
            agent,
            ws,
            shipper,
            started,
            lines=outcome.lines,
            dropped=outcome.dropped,
            declined=outcome.declined,
            span=(outcome.from_position, outcome.to_position),
            receipt=outcome.receipt,
        )
        return _Next.ON_ACK if outcome.more else _Next.SLEEP
    if outcome.at is not None and agent.log_watch.quiet_due(group_name):
        # Zero-width at where the read ended; no receipt, so nothing confirms.
        await _send(
            agent,
            ws,
            shipper,
            started,
            lines=[],
            dropped=0,
            declined=0,
            span=(outcome.at, outcome.at),
            receipt=None,
        )
    return _Next.NOW if outcome.more else _Next.SLEEP


def _observe(
    watch: LogGroupWatch, group_name: str, outcome: Batch | Empty | Failed
) -> None:
    """Journal and emit a read failure or recovery when the watch says one is due."""
    if isinstance(outcome, Failed):
        if watch.read_failed(group_name):
            logger.warning(
                "Log read failed group=%s reason=%s", group_name, outcome.reason
            )
            events.emit(
                _READ_FAILED,
                source="logs",
                group=group_name,
                failure_reason=outcome.reason,
            )
    elif watch.read_ran(group_name):
        logger.info("Log read recovered group=%s", group_name)
        events.emit(_READ_RECOVERED, source="logs", group=group_name)


async def _send(
    agent: Agent,
    ws: ClientConnection,
    shipper: LogShipper,
    started: float,
    *,
    lines: list[dict[str, Any]],
    dropped: int,
    declined: int,
    span: tuple[int | str, int | str],
    receipt: Receipt | None,
) -> None:
    """Ship one ``log.batch``, pending until its ACK. Without a receipt (a quiet
    batch) it read no range, so nothing confirms or holds on it."""
    group_name = shipper.group_name
    batch_id = str(uuid.uuid4())
    log_batch = LogBatchPayload(
        group=group_name,
        parser=shipper.parser_name,
        batch_id=batch_id,
        lines=lines,
        dropped=dropped,
        from_position=span[0],
        to_position=span[1],
    )
    envelope = make(agent.config.agent.id, log_batch)
    if receipt is None:
        agent.pending_batches.add_quiet(batch_id, group_name)
    else:
        agent.pending_batches.add(batch_id, receipt)
    await outbox.send(ws, envelope)
    agent.log_watch.sent(group_name)
    # INFO + duration_ms while shipping is being proven out; drop to
    # debug once steady.
    duration_ms = int((time.monotonic() - started) * 1000)
    logger.info(
        "Shipped log.batch %s group=%s lines=%d declined=%d dropped=%d duration_ms=%d",
        batch_id,
        group_name,
        len(lines),
        declined,
        dropped,
        duration_ms,
    )


async def events_loop(agent: Agent, ws: ClientConnection) -> None:
    """Drain the wide-event buffer and ship ``events.batch`` envelopes.

    Pinned to the metrics push cadence: events power read-time analysis,
    not liveness, so a dedicated interval knob would be a constant
    wearing a dial's clothing (the capacity-model rule). Batches stay
    in-flight in the buffer until the dashboard acks them; the fresh
    session requeues whatever the previous connection never acked
    (see reconnect).
    """
    interval = agent.config.metrics.push_interval_seconds
    buf = events.buffer()
    agent_id = agent.config.agent.id
    while not agent.shutdown.is_set():
        try:
            # Unknown ACKs held back inside the hour ride the first drain after it.
            acks.say_unknown_log_acks(agent)
            batch_id = str(uuid.uuid4())
            batch = buf.drain(batch_id)
            if batch:
                events_batch = EventsBatchPayload(batch_id=batch_id, events=batch)
                envelope = make(agent_id, events_batch)
                await outbox.send(ws, envelope)
                logger.debug("Shipped events.batch %s events=%d", batch_id, len(batch))
        except ConnectionClosed:
            raise
        except Exception:
            logger.warning("Events loop error", exc_info=True)
        if await sleep_or_shutdown(agent.shutdown, interval):
            return


async def event_spool_loop(agent: Agent, feeder: SpoolFeeder) -> None:
    """Feed one Integration's spool into the event buffer on the events cadence:
    the events loop ships what this reads, so a faster read only waits."""
    interval = agent.config.metrics.push_interval_seconds
    while not agent.shutdown.is_set():
        try:
            await asyncio.to_thread(feeder.tick)
        except Exception:
            logger.warning(
                "Event spool error for %s", feeder.source.name, exc_info=True
            )
        if await sleep_or_shutdown(agent.shutdown, interval):
            return
