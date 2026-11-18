"""Outer connect / run-tasks / reconnect-with-backoff loop. ``run_with_backoff`` is what ``Agent.run`` calls."""

from __future__ import annotations

import asyncio
import functools
import logging
import random
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from stormpulse import events
from stormpulse.agent import dispatch, loops, outbox
from stormpulse.agent.integrations_runtime import discard_pending_pushes
from stormpulse.agent.packages_push import packages_push_loop
from stormpulse.agent.register import await_register_ok, send_register
from stormpulse.agent.session import SessionCompatibility
from stormpulse.agent.signoff_nag import signoff_nag_loop
from stormpulse.agent.signoff_push import signoff_state_push_loop
from stormpulse.commands.jobs import JobManager
from stormpulse.integrations import LogEnricher, registered_integrations
from stormpulse.protocol import CancelReason, ProtocolError

if TYPE_CHECKING:
    from stormpulse.agent import Agent

logger = logging.getLogger(__name__)
events.declare_event("ws", "reconnect", {"reason", "error", "category"})


async def run_with_backoff(agent: Agent) -> None:
    """Connect, run the per-session task group, reconnect on failure (1.5× backoff + 25% jitter, clamped)."""
    url = agent.config.dashboard.url
    delay = agent.config.dashboard.reconnect_min_seconds
    attempts = 0
    first_failure_at: float | None = None

    while not agent.shutdown.is_set():
        session_start: float | None = None
        try:
            attempts += 1
            if attempts == 1:
                logger.info("Connecting to %s", url)
            else:
                since = (
                    f", {time.monotonic() - first_failure_at:.0f}s since first failure"
                    if first_failure_at is not None
                    else ""
                )
                logger.info(
                    "Connecting to %s (attempt %d%s)",
                    url,
                    attempts,
                    since,
                )
            async with connect(
                url,
                ssl=agent._ssl_ctx,
                open_timeout=10,
                ping_interval=20,
                ping_timeout=20,
                compression=None,
            ) as ws:
                session_start = time.monotonic()
                await _run_session(agent, ws, url)
                # Clean return = registered at least once; reset attempt tracking.
                attempts = 0
                first_failure_at = None
                delay = agent.config.dashboard.reconnect_min_seconds
        except* ConnectionClosed as eg:
            if first_failure_at is None:
                first_failure_at = time.monotonic()
            _log_connection_event(
                agent,
                "Connection closed",
                "warning",
                eg.exceptions[0],
            )
        except* OSError as eg:
            if first_failure_at is None:
                first_failure_at = time.monotonic()
            _log_connection_event(
                agent,
                "Connection error",
                "warning",
                eg.exceptions[0],
            )
        except* ProtocolError as eg:
            # A refused handshake (CORE-011 d2): a raise, never a return, so the
            # backoff keeps growing instead of resetting on a session that never ran.
            if first_failure_at is None:
                first_failure_at = time.monotonic()
            _log_connection_event(
                agent,
                "Handshake refused",
                "warning",
                eg.exceptions[0],
            )
        except* Exception as eg:
            if first_failure_at is None:
                first_failure_at = time.monotonic()
            _log_connection_event(
                agent,
                "Unexpected error",
                "error",
                eg.exceptions[0],
                category="error",
            )

        if agent.shutdown.is_set():
            break

        # A session that outlived the max backoff was a real, stable
        # connection: its drop opens a NEW failure era. Real sessions
        # always end via ConnectionClosed, so the clean-return reset
        # above never ran and every blip paid the fully-clamped delay
        # ("attempt 51, 445246s since first failure" - the 2026-07-09
        # deploy-blackout incident, where each ~10s daphne restart cost
        # a 60-75s command blackout). Gated on session length, not mere
        # registration, so a connect-register-drop loop still backs off.
        if (
            session_start is not None
            and time.monotonic() - session_start
            >= agent.config.dashboard.reconnect_max_seconds
        ):
            attempts = 0
            first_failure_at = time.monotonic()
            delay = agent.config.dashboard.reconnect_min_seconds

        delay = await _sleep_with_jitter(agent, delay)

    for tailer in agent.streaming_tailers:
        tailer.close()
    logger.info("Agent shutting down")


def log_enricher_provider(
    agent: Agent, parser: str
) -> Callable[[], LogEnricher | None]:
    """Build one log group's tick-fresh enricher provider from the contract's
    ``log_enrichers``; an undeclared parser always yields ``None``."""
    for integ in registered_integrations():
        build = (integ.log_enrichers or {}).get(parser)
        if build is not None:
            integ_id = integ.id

            def provider() -> LogEnricher | None:
                # Rebuilt per batch from the declarer's CURRENT state; a None state
                # builds the honest empty enricher, keeping the wire shape constant.
                runtime = agent.integrations.get(integ_id)
                return build(runtime.state if runtime is not None else None)

            return provider
    return lambda: None


async def _run_session(
    agent: Agent,
    ws: ClientConnection,
    url: str,
) -> None:
    """Run one connection's worth of work: register, await register.ok, then the task group."""
    agent.session_compatibility = None
    local_digest = await send_register(agent, ws, url)
    registration = await await_register_ok(ws)
    agent.session_compatibility = SessionCompatibility(
        local_digest, registration.contract_digest
    )
    if not agent.session_compatibility.compatible:
        logger.warning("%s", agent.session_compatibility.guidance)

    agent_id = agent.config.agent.id
    agent.job_manager = JobManager(agent_id, functools.partial(outbox.send, ws))
    try:
        # Batches the previous connection never acked go back to the
        # buffer front so the new session's events loop re-ships them.
        requeued = events.buffer().requeue_unacked()
        if requeued:
            logger.info("Requeued %d unacked events from previous session", requeued)

        async with asyncio.TaskGroup() as tg:
            tg.create_task(_shutdown_watcher(agent, ws))
            tg.create_task(loops.heartbeat_loop(agent, ws))
            tg.create_task(loops.metrics_loop(agent, ws))
            tg.create_task(loops.events_loop(agent, ws))
            for feeder in agent.event_spools.values():
                tg.create_task(loops.event_spool_loop(agent, feeder))
            tg.create_task(dispatch.receive_loop(agent, ws))
            # Per live Integration: a periodic state loop if it collects state.
            # caddy does not, so no loop spins up for it (CORE-005).
            for integ_id, runtime in agent.integrations.items():
                if runtime.status != "live":
                    continue
                if runtime.descriptor.collect_state is not None:
                    tg.create_task(loops.integration_state_loop(agent, ws, integ_id))
            tg.create_task(signoff_nag_loop(agent, ws))
            tg.create_task(signoff_state_push_loop(agent, ws))
            tg.create_task(packages_push_loop(agent, ws))
            for group_name, shipper in agent.shippers.items():
                provider = log_enricher_provider(agent, shipper.parser_name)
                tg.create_task(loops.log_loop(agent, ws, group_name, provider))
    finally:
        discard_pending_pushes(agent.integrations)
        await agent.job_manager.shutdown_all()
        agent.job_manager = None
        agent.session_compatibility = None


async def _shutdown_watcher(agent: Agent, ws: ClientConnection) -> None:
    """On shutdown: cancel the jobs and send their ``command.cancelled`` while the
    socket is open, then close it so ``recv()`` unblocks (otherwise systemd
    SIGKILLs us at ``TimeoutStopSec``)."""
    await agent.shutdown.wait()
    if agent.job_manager is not None:
        await agent.job_manager.shutdown_all(CancelReason.SHUTDOWN)
    await ws.close()


async def _sleep_with_jitter(agent: Agent, delay: float) -> float:
    """Wait *delay* (+25% jitter); return the next exponentially-backed-off delay, clamped to ``reconnect_max_seconds``."""
    jitter = random.uniform(0, delay * 0.25)
    wait = delay + jitter
    logger.info("Reconnecting in %.1fs", wait)
    try:
        await asyncio.wait_for(agent.shutdown.wait(), timeout=wait)
    except TimeoutError:
        pass
    return min(delay * 1.5, agent.config.dashboard.reconnect_max_seconds)


def _log_connection_event(
    agent: Agent,
    message: str,
    level: str,
    exc: BaseException,
    *,
    category: str = "connection",
) -> None:
    """Log a connection lifecycle event to both the std logger and PulseLogger."""
    if level == "error":
        logger.error("%s: %s", message, exc, exc_info=True)
    else:
        logger.warning("%s: %s", message, exc)
    # Flap events are recorded here, while disconnected, and shipped once
    # the next session's events loop drains the buffer - so the flapping
    # period itself is never a telemetry blind spot (the 45-drops-behind-
    # a-green-dot lesson, 2026-06-27).
    events.emit(
        "reconnect", source="ws", reason=message, error=str(exc), category=category
    )
    if agent.pulse_logger is None:
        return
    log_fn = getattr(agent.pulse_logger, level)
    log_fn(message, category, {"reason": str(exc)})
