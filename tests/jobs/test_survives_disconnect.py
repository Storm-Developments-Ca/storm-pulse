"""CORE-017 step 3 (d5): the manager outlives the socket. A disconnect drops only
jobs still queued for a permit, each answered ``not_started``; a started job runs
on. Every terminal answer is held, at most 50 for at most 5 minutes, and resent
on each new session until a ``command.result.ack`` names it."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from stormpulse import events
from stormpulse.agent import Agent, dispatch, job_session
from stormpulse.commands.jobs import JobManager, JobOutcome, ProgressCallback
from stormpulse.commands.pending import PendingAnswers
from stormpulse.config import CommandSpec
from stormpulse.protocol import (
    CancelReason,
    CommandCancelledPayload,
    HeartbeatPayload,
    MessageType,
    make,
)
from tests.helpers import FakeWire, envelope, signed
from tests.jobs.retry_support import settle


def _blocking() -> tuple[asyncio.Event, asyncio.Event, Any]:
    """A handler that says it began, then waits for the test to release it."""
    began, release = asyncio.Event(), asyncio.Event()

    async def handler(progress: ProgressCallback) -> JobOutcome:
        began.set()
        await release.wait()
        return JobOutcome(success=True)

    return began, release, handler


def _answers(wire: FakeWire) -> list[tuple[str, Any, Any]]:
    """Each terminal frame as (type, request_id, outcome or reason)."""
    return [
        (
            e.type.value,
            e.payload["request_id"],
            e.payload.get("outcome") or e.payload.get("reason"),
        )
        for e in wire.sent
        if e.type in (MessageType.COMMAND_RESULT, MessageType.COMMAND_CANCELLED)
    ]


@pytest.mark.asyncio
async def test_a_queued_job_dropped_by_a_disconnect_never_runs_and_is_not_started(
    wire: FakeWire,
) -> None:
    """Only the job without a permit is dropped; its answer waits for the next
    socket, and its event says ``not_started``, never ``expired``."""
    ran: list[str] = []

    async def queued(progress: ProgressCallback) -> JobOutcome:
        ran.append("queued")
        return JobOutcome(success=True)

    mgr = JobManager("agent-1", FakeWire().send)
    mgr._sem = asyncio.Semaphore(1)
    began, release, holder = _blocking()
    mgr.start("rq-run", "demo", "demo", holder)
    await began.wait()
    mgr.start("rq-queued", "demo", "demo", queued)
    await asyncio.sleep(0)

    await mgr.disconnect()
    assert not mgr.is_running("rq-queued")
    assert mgr.is_running("rq-run")

    await mgr.connect(wire.send, object())
    assert _answers(wire) == [("command.cancelled", "rq-queued", "not_started")]
    jobs_events = [e for e in events.buffer().drain("b") if e["kind"] == "job_result"]
    assert [(e["command_ref"], e["outcome"]) for e in jobs_events] == [
        ("rq-queued", "not_started")
    ]

    release.set()
    await settle(mgr)
    assert ran == []
    assert _answers(wire)[-1] == ("command.result", "rq-run", "confirmed")


@pytest.mark.asyncio
async def test_a_reconnect_mid_job_keeps_it_running_and_in_flight(
    wire: FakeWire,
) -> None:
    """A started job is not cancelled by the cut; ``in_flight`` names it until it
    ends, and names neither a queued job nor a finished one."""
    mgr = JobManager("agent-1", FakeWire().send)
    began, release, handler = _blocking()
    mgr.start("rq-1", "demo", "demo", handler)
    await began.wait()

    await mgr.disconnect()
    await mgr.connect(wire.send, object())
    assert mgr.is_running("rq-1")
    mgr._sem = asyncio.Semaphore(0)  # the next job queues behind a permit
    mgr.start("rq-queued", "demo", "demo", handler)
    await asyncio.sleep(0)
    assert mgr.in_flight() == ["rq-1"]

    release.set()
    await asyncio.wait_for(mgr._jobs["rq-1"], timeout=1)
    assert mgr.in_flight() == []
    assert _answers(wire) == [("command.result", "rq-1", "confirmed")]
    await mgr.shutdown_all()


@pytest.mark.asyncio
async def test_a_result_finished_while_disconnected_arrives_on_the_next_socket(
    wire: FakeWire,
) -> None:
    """No socket at the finish: the result is held, not lost, and its progress
    is dropped without raising."""
    mgr = JobManager("agent-1", FakeWire().send)
    began, release = asyncio.Event(), asyncio.Event()

    async def handler(progress: ProgressCallback) -> JobOutcome:
        began.set()
        await release.wait()
        await progress("running", 1, 1, "while the socket is gone")
        return JobOutcome(success=True)

    mgr.start("rq-1", "demo", "demo", handler)
    await began.wait()
    await mgr.disconnect()
    release.set()
    await settle(mgr)

    await mgr.connect(wire.send, object())
    assert [e.type for e in wire.sent] == [MessageType.COMMAND_RESULT]
    assert _answers(wire) == [("command.result", "rq-1", "confirmed")]


@pytest.mark.asyncio
async def test_an_ack_removes_the_answer_and_only_that_one(wire: FakeWire) -> None:
    async def quick(progress: ProgressCallback) -> JobOutcome:
        return JobOutcome(success=True)

    mgr = JobManager("agent-1", FakeWire().send)
    for rid in ("rq-1", "rq-2"):
        mgr.start(rid, "demo", "demo", quick)
    await settle(mgr)

    assert mgr.link.acknowledge("rq-1") is True
    assert mgr.link.acknowledge("rq-1") is False
    await mgr.connect(wire.send, object())
    assert [a[1] for a in _answers(wire)] == ["rq-2"]


@pytest.mark.asyncio
async def test_a_command_result_ack_frame_releases_the_answer(agent: Agent) -> None:
    """The inbound frame reaches the manager through dispatch's table."""
    sent: list[Any] = []

    async def send(env: Any) -> None:
        sent.append(env)

    mgr = JobManager("agent-1", AsyncMock())
    agent.job_manager = mgr
    await mgr.link.answer("rq-1", make("agent-1", HeartbeatPayload()))
    ack = envelope(MessageType.COMMAND_RESULT_ACK, {"request_id": "rq-1"})
    await dispatch.dispatch_message(agent, AsyncMock(), ack.to_json())
    await mgr.connect(send, object())
    assert sent == []


@pytest.mark.asyncio
async def test_every_session_has_its_own_epoch(agent: Agent) -> None:
    """The epoch held while disconnected is not the next session's: a fence
    built in the gap never passes once a socket is back."""
    mgr = JobManager("agent-1", AsyncMock(), socket=object())
    agent.job_manager = mgr
    first = mgr.link.epoch
    await mgr.disconnect()
    gap = mgr.link.epoch
    ws = object()
    second = await mgr.connect(AsyncMock(), ws)
    assert len({first, gap, second}) == 3
    assert mgr.link.epoch_of(ws) == second
    assert job_session.live_manager(agent, gap) is None
    assert job_session.live_manager(agent, second) is mgr


def test_the_51st_answer_evicts_the_oldest() -> None:
    pending = PendingAnswers()
    frames = [make("a", HeartbeatPayload()) for _ in range(51)]
    for i, frame in enumerate(frames):
        pending.hold(f"rq-{i}", frame)
    assert len(pending) == 50
    assert pending.due() == frames[1:]


def test_an_answer_older_than_five_minutes_is_not_resent() -> None:
    now = [0.0]
    pending = PendingAnswers(clock=lambda: now[0])
    old, fresh = make("a", HeartbeatPayload()), make("a", HeartbeatPayload())
    pending.hold("rq-old", old)
    now[0] = 1.0
    pending.hold("rq-fresh", fresh)
    now[0] = 300.0
    assert pending.due() == [old, fresh]
    now[0] = 300.5
    assert pending.due() == [fresh]
    assert pending.ack("rq-old") is False


def test_a_second_answer_for_one_request_replaces_the_first_as_the_newest() -> None:
    pending = PendingAnswers()
    first, other, second = (make("a", HeartbeatPayload()) for _ in range(3))
    pending.hold("rq-1", first)
    pending.hold("rq-2", other)
    pending.hold("rq-1", second)
    assert pending.due() == [other, second]


@pytest.mark.asyncio
async def test_a_quota_shed_is_held_and_resent_like_any_answer(wire: FakeWire) -> None:
    mgr = JobManager("agent-1", FakeWire().send)
    await mgr.reject_quota_overloaded("rq-shed", mgr.QUOTA_COMMAND, "garage")
    await mgr.disconnect()
    await mgr.connect(wire.send, object())
    assert [a[:2] for a in _answers(wire)] == [("command.result", "rq-shed")]


def _job_frame(request_id: str) -> str:
    body = {"command": "some_job", "params": {}, "nonce": f"n-{request_id}"}
    return signed(envelope(MessageType.COMMAND_REQUEST, body, id=request_id)).to_json()


@pytest.mark.asyncio
async def test_a_dispatch_from_a_stale_session_is_rejected(agent: Agent) -> None:
    """A frame read on the old socket after the new session opened never starts
    a job; it is refused ``session_closing`` on the socket it came from."""
    ran: list[str] = []

    async def run(progress: ProgressCallback) -> JobOutcome:
        ran.append("ran")
        return JobOutcome(success=True)

    agent.registry["some_job"] = CommandSpec(
        group="g", command=["some_job"], timeout=5, mode="job", handler=lambda p: run
    )
    old_ws, new_ws = AsyncMock(), AsyncMock()
    mgr = JobManager("agent-1", AsyncMock(), socket=old_ws)
    agent.job_manager = mgr
    await mgr.disconnect()
    await mgr.connect(AsyncMock(), new_ws)

    await dispatch.dispatch_message(agent, old_ws, _job_frame("stale"))
    await settle(mgr)
    assert ran == []
    reply = json.loads(old_ws.send.call_args.args[0])
    assert reply["payload"]["failure_reason"] == "session_closing"
    new_ws.send.assert_not_called()

    await dispatch.dispatch_message(agent, new_ws, _job_frame("live"))
    await settle(mgr)
    assert ran == ["ran"]


@pytest.mark.asyncio
async def test_shutdown_still_cancels_a_job_that_outlived_its_socket(
    wire: FakeWire,
) -> None:
    """A started Garage job carried over a reconnect is stopped by shutdown and
    reported ``unknown`` on the live socket."""
    mgr = JobManager("agent-1", FakeWire().send)
    began, _release, handler = _blocking()
    mgr.start("rq-1", "demo", "garage", handler)
    await began.wait()
    await mgr.disconnect()
    await mgr.connect(wire.send, object())

    await mgr.shutdown_all(CancelReason.SHUTDOWN)
    assert mgr.active_count() == 0
    assert _answers(wire) == [("command.result", "rq-1", "unknown")]


@pytest.mark.asyncio
async def test_shutdown_keeps_cancelling_a_started_job_outside_garage(
    wire: FakeWire,
) -> None:
    """CORE-017 binds Garage alone: a started caddy job stopped by shutdown is
    still ``command.cancelled`` ``shutdown``, its event honest that it began."""
    mgr = JobManager("agent-1", wire.send)
    began, _release, handler = _blocking()
    mgr.start("rq-1", "caddy_reload", "caddy", handler)
    await began.wait()
    events.buffer().drain("t")

    await mgr.shutdown_all(CancelReason.SHUTDOWN)
    assert _answers(wire) == [("command.cancelled", "rq-1", "shutdown")]
    (event,) = [e for e in events.buffer().drain("t") if e["kind"] == "job_result"]
    assert (event["outcome"], event["status"], event["attempts"]) == (
        "unknown",
        "cancelled",
        1,
    )


@pytest.mark.asyncio
async def test_a_failed_resend_stops_the_pass_and_keeps_every_answer(
    wire: FakeWire,
) -> None:
    """A socket that fails one resend is not hammered with the rest; nothing is
    lost, and the next session resends every answer in age order."""
    tries: list[str] = []

    async def dead(env: Any) -> None:
        tries.append(env.payload["request_id"])
        raise ConnectionError("socket gone")

    mgr = JobManager("agent-1")
    for rid in ("rq-1", "rq-2", "rq-3"):
        await mgr.link.answer(rid, make("agent-1", _cancel(rid)))
    await mgr.connect(dead, object())
    assert tries == ["rq-1"]
    assert len(mgr.link.pending) == 3

    await mgr.connect(wire.send, object())
    assert [a[1] for a in _answers(wire)] == ["rq-1", "rq-2", "rq-3"]


def _cancel(request_id: str) -> CommandCancelledPayload:
    return CommandCancelledPayload(
        request_id=request_id, command="demo", reason=CancelReason.NOT_STARTED
    )


@pytest.mark.asyncio
async def test_a_request_dropped_not_started_and_sent_again_reports_its_progress(
    wire: FakeWire,
) -> None:
    """Dropped by a disconnect, the id is not marked answered for good: sent
    again, it runs with its progress on the wire and its own result."""
    mgr = JobManager("agent-1", FakeWire().send)
    mgr._sem = asyncio.Semaphore(1)
    began, release, holder = _blocking()
    mgr.start("rq-run", "demo", "demo", holder)
    await began.wait()

    async def talks(progress: ProgressCallback) -> JobOutcome:
        await progress("running", 1, 1, "working")
        return JobOutcome(success=True)

    mgr.start("rq-again", "demo", "demo", talks)
    await asyncio.sleep(0)
    await mgr.disconnect()
    await mgr.connect(wire.send, object())
    release.set()
    await settle(mgr)

    mgr.start("rq-again", "demo", "demo", talks)
    await settle(mgr)
    again = [e for e in wire.sent if e.payload.get("request_id") == "rq-again"]
    assert [
        e.payload.get("stage") or e.payload.get("outcome") or e.payload.get("reason")
        for e in again
    ] == ["not_started", "starting", "running", "confirmed"]


@pytest.mark.asyncio
async def test_a_refusal_at_dispatch_is_held_and_resent(agent: Agent) -> None:
    """A job refused before it starts (no handler on this host) is a terminal
    answer like any other: held, and resent on the next session until acked."""
    agent.registry["some_job"] = CommandSpec(
        group="g", command=["some_job"], timeout=5, mode="job", handler=lambda p: None
    )
    ws = AsyncMock()
    mgr = JobManager("agent-1", FakeWire().send, socket=ws)
    agent.job_manager = mgr
    await dispatch.dispatch_message(agent, ws, _job_frame("refused"))

    await mgr.disconnect()
    wire = FakeWire()
    await mgr.connect(wire.send, object())
    (resent,) = [e.payload for e in wire.sent]
    assert (resent["request_id"], resent["failure_reason"]) == ("refused", "os_error")
