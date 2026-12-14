"""CORE-017 step 1: the manager owns how a job ends. A queued Garage job expires
20 s after its signed timestamp and never runs; the manager opens every attempt
with ``starting``; the ``job_result`` event names the ending."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from stormpulse import events
from stormpulse.agent import Agent, dispatch
from stormpulse.commands import jobs, outcome
from stormpulse.commands.answers import JobAnswers
from stormpulse.commands.jobs import JobLimits, JobManager, JobOutcome, ProgressCallback
from stormpulse.commands.outcome import AcceptedJob, JobEnd
from stormpulse.config import CommandSpec
from stormpulse.garage import admin_api
from stormpulse.garage.commands.jobs import GARAGE_QUEUE_EXPIRY_S, build_job_specs
from stormpulse.protocol import Ending, FailureReason, MessageType
from tests.helpers import FakeWire, build_garage_config, envelope, signed
from tests.jobs.retry_support import asks, settle, sleep_on

_T0 = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def wall(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """The job record's wall clock, at ``_T0`` until the test moves it."""
    now = [_T0]

    class _Clock:
        @staticmethod
        def now(tz: Any = None) -> datetime:
            return now[0]

    monkeypatch.setattr(outcome, "datetime", _Clock)
    return now


def _outcomes() -> list[str]:
    return [e["outcome"] for e in events.buffer().drain("t")]


def _of(wire: FakeWire, kind: MessageType) -> list[dict[str, Any]]:
    return [e.payload for e in wire.sent if e.type is kind]


# -- the ending on the job_result event ---------------------------------------


@pytest.mark.asyncio
async def test_each_ending_reaches_the_job_result_event_as_itself(
    wire: FakeWire, wall: list[datetime]
) -> None:
    """Five words a week-later query tells apart: confirmed, failed and expired
    from real runs; unknown and not_started (producers land in later steps)
    through the one emitter every ending uses."""
    mgr = JobManager("agent-1", wire.send)

    async def ok(progress: ProgressCallback) -> JobOutcome:
        return JobOutcome(success=True)

    async def bad(progress: ProgressCallback) -> JobOutcome:
        return JobOutcome(success=False, failure_reason=FailureReason.AUTH_FAILED)

    mgr.start("ok", "c", "garage", ok)
    await settle(mgr)
    mgr.start("bad", "c", "garage", bad)
    await settle(mgr)
    mgr.start(
        "old",
        "c",
        "garage",
        ok,
        limits=JobLimits(signed_ts=_T0 - timedelta(seconds=25), queue_expiry_s=20),
    )
    await settle(mgr)
    job = AcceptedJob("r", "c", "garage", ok)
    for ending in (Ending.UNKNOWN, Ending.NOT_STARTED):
        JobAnswers.emit(job, JobEnd(ending), status="failed")

    seen = _outcomes()
    assert seen == ["confirmed", "failed", "expired", "unknown", "not_started"]
    assert set(seen) == {e.value for e in Ending}


# -- the queue limit (d2) -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_job_queued_past_its_limit_never_runs_and_is_answered_expired(
    wire: FakeWire, wall: list[datetime]
) -> None:
    """Fresh at acceptance, 21 s old when the permit frees: the check runs after
    the permit, so queue time counts. One cancelled frame, nothing else."""
    mgr = JobManager("agent-1", wire.send)
    mgr._sem = asyncio.Semaphore(1)
    release = asyncio.Event()
    ran: list[str] = []

    async def holder(progress: ProgressCallback) -> JobOutcome:
        await release.wait()
        return JobOutcome(success=True)

    async def queued(progress: ProgressCallback) -> JobOutcome:
        ran.append("queued")
        return JobOutcome(success=True)

    mgr.start("hold", "h", "garage", holder)
    await asyncio.sleep(0)
    wall[0] = _T0 + timedelta(seconds=1)
    mgr.start(
        "late",
        "c",
        "garage",
        queued,
        limits=JobLimits(signed_ts=_T0, queue_expiry_s=20),
    )
    await asyncio.sleep(0)
    wall[0] = _T0 + timedelta(seconds=21)
    release.set()
    await settle(mgr)

    assert ran == []
    late = [e for e in wire.sent if e.payload.get("request_id") == "late"]
    assert [(e.type, e.payload.get("reason")) for e in late] == [
        (MessageType.COMMAND_CANCELLED, "expired_in_queue")
    ]


@pytest.mark.asyncio
async def test_a_job_19s_old_at_its_permit_runs(
    wire: FakeWire, wall: list[datetime]
) -> None:
    mgr = JobManager("agent-1", wire.send)
    ran: list[str] = []

    async def handler(progress: ProgressCallback) -> JobOutcome:
        ran.append("ran")
        return JobOutcome(success=True)

    mgr.start(
        "r",
        "c",
        "garage",
        handler,
        limits=JobLimits(signed_ts=_T0 - timedelta(seconds=19), queue_expiry_s=20),
    )
    await settle(mgr)

    assert ran == ["ran"]
    assert _of(wire, MessageType.COMMAND_CANCELLED) == []
    assert [p["success"] for p in _of(wire, MessageType.COMMAND_RESULT)] == [True]


@pytest.mark.asyncio
async def test_a_retry_past_the_queue_limit_still_runs(
    wire: FakeWire,
    wall: list[datetime],
    clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit guards the first attempt only; a granted retry (CORE-012) spends
    its window, not the queue limit."""

    async def park(delay: float) -> None:
        clock[0] += delay
        wall[0] += timedelta(seconds=delay)

    sleep_on(monkeypatch, park)
    mgr = JobManager("agent-1", wire.send)
    calls = 0

    async def handler(progress: ProgressCallback) -> JobOutcome:
        nonlocal calls
        calls += 1
        return asks(after=30) if calls == 1 else JobOutcome(success=True)

    mgr.start(
        "r",
        "c",
        "garage",
        handler,
        retry_window_s=60,
        limits=JobLimits(signed_ts=_T0, queue_expiry_s=20),
    )
    await settle(mgr)

    assert calls == 2
    assert [p["attempts"] for p in _of(wire, MessageType.COMMAND_RESULT)] == [2]


# -- starting opens every attempt (d3) ----------------------------------------


@pytest.mark.parametrize("own_starting", [True, False])
@pytest.mark.asyncio
async def test_starting_opens_every_attempt_exactly_once(
    wire: FakeWire,
    clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
    own_starting: bool,
) -> None:
    """Whether or not the handler sends its own, each attempt's first frame is
    the manager's ``starting`` and no other ``starting`` follows in it."""

    async def park(delay: float) -> None:
        clock[0] += delay

    sleep_on(monkeypatch, park)
    mgr = JobManager("agent-1", wire.send)
    calls = 0

    async def handler(progress: ProgressCallback) -> JobOutcome:
        nonlocal calls
        calls += 1
        if own_starting:
            await progress("starting", 0, 1, "handler's own")
        await progress("running", 1, 1, "work")
        return asks() if calls == 1 else JobOutcome(success=True)

    mgr.start("r", "c", "demo", handler, retry_window_s=60)
    await settle(mgr)

    stages = [p["stage"] for p in _of(wire, MessageType.COMMAND_PROGRESS)]
    per_attempt = ["starting"] + ["running"] * (2 if own_starting else 1)
    # Attempt one, its park line, attempt two.
    assert stages == per_attempt + ["running"] + per_attempt


# -- only Garage jobs carry the limit -----------------------------------------


def _job(group: str) -> CommandSpec:
    return CommandSpec(
        group=group, command=["j"], timeout=5, mode="job", handler=lambda p: None
    )


def test_only_a_garage_job_carries_a_queue_limit(tmp_path: Path) -> None:
    """The Garage builder sets the limit; a spec declared anywhere else has none."""
    assert _job("caddy").queue_expiry_s is None
    assert _job("garage").queue_expiry_s is None
    garage = build_job_specs(build_garage_config(tmp_path))
    assert {s.queue_expiry_s for s in garage.values()} == {GARAGE_QUEUE_EXPIRY_S}
    assert GARAGE_QUEUE_EXPIRY_S == 20


# -- through dispatch: the signed ts reaches the check --------------------------


def _request(command: str, request_id: str, age_s: int, params: dict[str, Any]) -> str:
    body = {"command": command, "params": params, "nonce": f"n-{request_id}"}
    ts = datetime.now(UTC) - timedelta(seconds=age_s)
    return signed(
        envelope(MessageType.COMMAND_REQUEST, body, id=request_id, ts=ts)
    ).to_json()


async def _dispatch_garage_read(
    agent: Agent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, age_s: int
) -> tuple[list[Any], list[str]]:
    """A real Garage job through dispatch; returns the frames and admin calls."""
    calls: list[str] = []

    def exchange(admin_url: str, method: str, path: str, *a: Any, **k: Any) -> Any:
        calls.append(path)
        return 200, json.dumps({"accessKeyId": "GK1", "buckets": []}), False

    monkeypatch.setattr(admin_api, "_exchange", exchange)
    config = replace(
        build_garage_config(tmp_path),
        admin_url="http://127.0.0.1:3903",
        admin_token="t",
    )
    agent.registry.update(build_job_specs(config))
    sent: list[Any] = []

    async def send(env: Any) -> None:
        sent.append(env)

    ws = object()
    agent.job_manager = JobManager("agent-1", send, socket=ws)
    frame = _request("garage_get_key_buckets", "rq", age_s, {"key_id": "GK" + "a" * 24})
    await dispatch.dispatch_message(agent, ws, frame)  # type: ignore[arg-type]
    await settle(agent.job_manager)
    return sent, calls


@pytest.mark.asyncio
async def test_a_garage_job_signed_25s_ago_makes_no_admin_call(
    agent: Agent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sent, calls = await _dispatch_garage_read(agent, monkeypatch, tmp_path, 25)
    assert calls == []
    assert [(e.type, e.payload.get("reason")) for e in sent] == [
        (MessageType.COMMAND_CANCELLED, "expired_in_queue")
    ]


@pytest.mark.asyncio
async def test_a_garage_job_signed_19s_ago_reaches_garage(
    agent: Agent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sent, calls = await _dispatch_garage_read(agent, monkeypatch, tmp_path, 19)
    assert calls != []
    assert MessageType.COMMAND_RESULT in [e.type for e in sent]


@pytest.mark.asyncio
async def test_a_non_garage_job_signed_50s_ago_still_runs(agent: Agent) -> None:
    ran: list[str] = []

    async def run(progress: ProgressCallback) -> JobOutcome:
        ran.append("ran")
        return JobOutcome(success=True)

    agent.registry["some_job"] = CommandSpec(
        group="g", command=["some_job"], timeout=5, mode="job", handler=lambda p: run
    )
    sent: list[Any] = []

    async def send(env: Any) -> None:
        sent.append(env)

    ws = object()
    agent.job_manager = JobManager("agent-1", send, socket=ws)
    frame = _request("some_job", "old", 50, {})
    await dispatch.dispatch_message(agent, ws, frame)  # type: ignore[arg-type]
    await settle(agent.job_manager)
    assert ran == ["ran"]
    assert MessageType.COMMAND_CANCELLED not in [e.type for e in sent]


@pytest.mark.parametrize(("clock", "expiry"), [(7, 20), (None, None)])
@pytest.mark.asyncio
async def test_the_spec_clocks_and_signed_ts_reach_the_job(
    agent: Agent, clock: int | None, expiry: int | None
) -> None:
    """Dispatch is the hop: the spec's wall clock, queue limit and ``read_only``
    and the envelope's signed ``ts`` land on the accepted job's limits."""

    async def run(progress: ProgressCallback) -> JobOutcome:
        return JobOutcome(success=True)

    agent.registry["some_job"] = CommandSpec(
        group="g",
        command=["some_job"],
        timeout=7,
        mode="job",
        read_only=True,
        handler=lambda p: run,
        wall_clock_s=clock,
        queue_expiry_s=expiry,
    )
    ws = object()
    agent.job_manager = JobManager("agent-1", AsyncMock(), socket=ws)
    frame = _request("some_job", "t", 3, {})
    with patch.object(jobs, "AcceptedJob", wraps=AcceptedJob) as job:
        await dispatch.dispatch_message(agent, ws, frame)  # type: ignore[arg-type]
    await settle(agent.job_manager)
    (built,) = [c.args for c in job.call_args_list]
    limits = built[7]
    assert (limits.timeout_s, limits.queue_expiry_s) == (clock, expiry)
    assert limits.read_only is True
    assert limits.signed_ts is not None
    age_s = (datetime.now(UTC) - limits.signed_ts).total_seconds()
    assert 3 <= age_s < 4


@pytest.mark.asyncio
async def test_dispatch_names_a_writes_object_from_its_params(agent: Agent) -> None:
    """The settle target is the job's own param, read at dispatch (d4)."""
    from stormpulse.config import ParamDef

    async def run(progress: ProgressCallback) -> JobOutcome:
        return JobOutcome(success=True)

    agent.registry["some_write"] = CommandSpec(
        group="garage",
        command=["some_write"],
        timeout=7,
        mode="job",
        handler=lambda p: run,
        params={
            "key_id": ParamDef(placeholder="key_id", default=None, pattern="GK[0-9]")
        },
        settle_by=("garage_object_state", "key_id", "key_id"),
    )
    ws = object()
    agent.job_manager = JobManager("agent-1", AsyncMock(), socket=ws)
    frame = _request("some_write", "t", 0, {"key_id": "GK7"})
    with patch.object(jobs, "AcceptedJob", wraps=AcceptedJob) as job:
        await dispatch.dispatch_message(agent, ws, frame)  # type: ignore[arg-type]
    await settle(agent.job_manager)
    (built,) = [c.args for c in job.call_args_list]
    assert built[8] == "GK7"
