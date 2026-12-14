"""CORE-017 step 2: a Garage job's timeout is a wall clock on each attempt. Past it
a write is answered ``unknown`` at once, keeps its permit until its last call and
rollback return, then ``command.settled`` says what Garage holds. A read-only job
still fails; bucket clear is not cut; a CreateKey that timed out is unknown."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from stormpulse.agent import Agent
from stormpulse.agent.job_session import job_target, object_reader
from stormpulse.commands.jobs import (
    JobHandler,
    JobLimits,
    JobManager,
    JobOutcome,
    ProgressCallback,
)
from stormpulse.config import CommandSpec
from stormpulse.garage import admin_api
from stormpulse.garage.commands.jobs import build_job_specs
from stormpulse.garage.config import GarageConfig
from stormpulse.garage.jobs.provision_account_key import (
    make_provision_account_key_handler,
)
from stormpulse.garage.jobs.provision_additional_key import (
    make_provision_additional_key_handler,
)
from stormpulse.garage.jobs.provision_bucket import (
    make_provision_customer_bucket_handler,
)
from stormpulse.garage.jobs.rotate_key import make_rotate_customer_key_handler
from stormpulse.protocol import CancelReason, Envelope, FailureReason, MessageType
from tests.helpers import FakeWire, build_garage_config
from tests.jobs.retry_support import settle


def _frames(wire: FakeWire, request_id: str) -> list[Envelope]:
    return [e for e in wire.sent if e.payload.get("request_id") == request_id]


def _kinds(frames: list[Envelope]) -> list[str]:
    return [
        f"{e.type.value}:{e.payload['stage']}"
        if e.type is MessageType.COMMAND_PROGRESS
        else e.type.value
        for e in frames
    ]


async def _until(check: Callable[[], bool]) -> None:
    """Yield until ``check`` holds; the 1 s clocks below run on real loop time."""
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.01)


def _slow_write(
    release: asyncio.Event, did: list[str], object: str = "key-1"
) -> JobHandler:
    """A write whose admin call outlives the clock, then rolls back."""

    async def handler(progress: ProgressCallback) -> JobOutcome:
        await progress("running", 0, 2, "creating", object=object, step="key_create")
        await release.wait()
        await progress("running", 1, 2, "rolling back")
        did.append("rollback")
        return JobOutcome(success=False, stderr="late")

    return handler


# -- a write past its clock: unknown, then settled ------------------------------


@pytest.mark.asyncio
async def test_a_write_past_its_1s_clock_is_unknown_then_settled(
    wire: FakeWire,
) -> None:
    reads: list[tuple[str, str]] = []

    async def read(command: str, object: str) -> dict[str, Any]:
        reads.append((command, object))
        return {"present": True}

    mgr = JobManager("agent-1", wire.send, read_object=read)
    release = asyncio.Event()
    did: list[str] = []
    mgr.start(
        "w",
        "garage_rotate",
        "garage",
        _slow_write(release, did),
        limits=JobLimits(timeout_s=1),
    )

    await _until(lambda: MessageType.COMMAND_RESULT in [e.type for e in wire.sent])
    (result,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_RESULT]
    assert (result["success"], result["failure_reason"], result["outcome"]) == (
        False,
        "outcome_unknown",
        "unknown",
    )
    assert (result["object"], result["step"]) == ("key-1", "key_create")
    # The admin call is still out: the permit is held, nothing is read yet.
    assert mgr._running == 1
    assert reads == [] and did == []

    release.set()
    await settle(mgr)

    assert did == ["rollback"]
    assert reads == [("garage_rotate", "key-1")]
    # No progress after the terminal answer; the settle is the last word.
    assert _kinds(_frames(wire, "w")) == [
        "command.progress:starting",
        "command.progress:running",
        "command.result",
        "command.settled",
    ]
    settled = _frames(wire, "w")[-1].payload
    assert settled == {
        "request_id": "w",
        "command": "garage_rotate",
        "object": "key-1",
        "state": {"present": True},
    }
    assert mgr._running == 0


@pytest.mark.asyncio
async def test_with_no_reader_the_settle_says_unread(wire: FakeWire) -> None:
    """A manager built with no reader settles with ``state`` null: settle by a read."""
    mgr = JobManager("agent-1", wire.send)

    async def unknown(progress: ProgressCallback) -> JobOutcome:
        await progress("running", 0, 1, "x", object="b-1", step="bucket_create")
        return JobOutcome(success=False, failure_reason=FailureReason.OUTCOME_UNKNOWN)

    mgr.start("u", "c", "garage", unknown)
    await settle(mgr)

    (settled,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_SETTLED]
    assert (settled["object"], settled["state"]) == ("b-1", None)


@pytest.mark.asyncio
async def test_a_failing_reader_still_settles(wire: FakeWire) -> None:
    async def read(command: str, object: str) -> dict[str, Any]:
        raise OSError("admin api gone")

    mgr = JobManager("agent-1", wire.send, read_object=read)
    release = asyncio.Event()
    release.set()
    mgr.start("w", "c", "garage", _slow_write(release, []))
    await settle(mgr)
    # A late success-false here is a plain failure: no unknown, no read, no settle.
    assert MessageType.COMMAND_SETTLED not in [e.type for e in wire.sent]

    async def unknown(progress: ProgressCallback) -> JobOutcome:
        await progress("running", 0, 1, "x", object="k", step="s")
        return JobOutcome(success=False, failure_reason=FailureReason.OUTCOME_UNKNOWN)

    mgr.start("u", "c", "garage", unknown)
    await settle(mgr)
    (settled,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_SETTLED]
    assert (settled["request_id"], settled["state"]) == ("u", None)


# -- the agent's own read, wired (d4, d6) ---------------------------------------


def _garage_holds(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Garage's admin API holding one key per name, each sent back with a secret."""
    keys = [{"id": f"GK{n}", "name": name} for n, name in enumerate(names)]
    monkeypatch.setattr(admin_api, "list_keys", lambda **kw: (keys, ""))

    def info(**kw: Any) -> tuple[dict[str, Any], str]:
        name = next(k["name"] for k in keys if k["id"] == kw["access_key_id"])
        return {
            "accessKeyId": kw["access_key_id"],
            "name": name,
            "secretAccessKey": "s",
        }, ""

    monkeypatch.setattr(admin_api, "get_key_info", info)


async def _settled_by_agent(
    agent: Agent, wire: FakeWire, tmp_path: Path, command: str
) -> dict[str, Any]:
    agent.registry.update(build_job_specs(_config(tmp_path)))
    mgr = JobManager("agent-1", wire.send, read_object=object_reader(agent))

    async def lost_create(progress: ProgressCallback) -> JobOutcome:
        await progress("running", 0, 1, "x", object="key-1", step="new_key_create")
        return JobOutcome(success=False, failure_reason=FailureReason.OUTCOME_UNKNOWN)

    mgr.start("u", command, "garage", lost_create)
    await settle(mgr)
    (settled,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_SETTLED]
    return settled


@pytest.mark.asyncio
async def test_a_lost_create_settles_with_the_key_garage_holds_by_its_name(
    agent: Agent, wire: FakeWire, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _garage_holds(monkeypatch, "key-1", "other")
    settled = await _settled_by_agent(
        agent, wire, tmp_path, "garage_rotate_customer_key"
    )
    state = settled["state"]
    assert (state["kind"], state["ref"], state["present"]) == ("key", "key-1", True)
    assert [k["key_id"] for k in state["keys"]] == ["GK0"]
    assert "secretAccessKey" not in str(state)


@pytest.mark.asyncio
async def test_a_lost_delete_is_read_by_the_key_id_its_params_name(
    agent: Agent, wire: FakeWire, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write's handler names no object; its params do, so the unknown end
    carries that id and the settle reads that key (d4, d6)."""
    _garage_holds(monkeypatch, "key-1")
    agent.registry.update(build_job_specs(_config(tmp_path)))
    mgr = JobManager("agent-1", wire.send, read_object=object_reader(agent))

    async def lost(progress: ProgressCallback) -> JobOutcome:
        return JobOutcome(success=False, failure_reason=FailureReason.OUTCOME_UNKNOWN)

    mgr.start("u", "garage_delete_key", "garage", lost, target="GK0")
    await settle(mgr)
    (result,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_RESULT]
    (settled,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_SETTLED]
    assert (result["object"], settled["object"]) == ("GK0", "GK0")
    state = settled["state"]
    assert (state["kind"], state["ref"], state["present"]) == ("key", "GK0", True)
    assert [k["key_id"] for k in state["keys"]] == ["GK0"]


def test_every_garage_write_names_what_settles_it(tmp_path: Path) -> None:
    """Every write reads back through garage_object_state, by a param that read
    takes and, a create aside, the job's own param naming the object."""
    specs = build_job_specs(build_garage_config(tmp_path))
    reader = specs["garage_object_state"].params
    creates = {
        "garage_provision_customer_bucket",
        "garage_provision_additional_key",
        "garage_provision_account_key",
        "garage_rotate_customer_key",
    }
    for name, spec in specs.items():
        if spec.read_only:
            assert spec.settle_by is None, name
            continue
        assert spec.settle_by is not None, name
        read, by, own = spec.settle_by
        assert (read, by in reader) == ("garage_object_state", True), name
        if name in creates:
            assert (by, own) == ("key_name", None), name
        else:
            assert own in spec.params and by != "key_name", name


def test_a_job_target_is_the_value_of_its_own_named_param() -> None:
    spec = CommandSpec(
        group="garage",
        command=["w"],
        timeout=5,
        mode="job",
        handler=lambda p: None,
        settle_by=("garage_object_state", "key_id", "account_key_id"),
    )
    assert job_target(spec, {"account_key_id": "GK1", "key_id": "GK2"}) == "GK1"
    assert job_target(spec, {"account_key_id": ""}) is None
    create = replace(spec, settle_by=("garage_object_state", "key_name", None))
    assert job_target(create, {"account_key_id": "GK1"}) is None


# -- the cap holds through the overrun ----------------------------------------


@pytest.mark.asyncio
async def test_the_permit_count_never_exceeds_the_cap_during_an_overrun(
    wire: FakeWire,
) -> None:
    """Six writes overrun and are answered; the seventh waits for a permit
    until their admin calls return, so Garage never sees more than the cap."""
    mgr = JobManager("agent-1", wire.send)
    cap = mgr.MAX_CONCURRENT_JOBS
    release = asyncio.Event()
    peak: list[int] = []
    ran: list[str] = []

    async def queued(progress: ProgressCallback) -> JobOutcome:
        peak.append(mgr._running)
        ran.append("queued")
        return JobOutcome(success=True)

    for n in range(cap):
        mgr.start(
            f"w{n}",
            "c",
            "garage",
            _slow_write(release, []),
            limits=JobLimits(timeout_s=1),
        )
    mgr.start("next", "c", "garage", queued, limits=JobLimits(timeout_s=1))

    def answered() -> int:
        return sum(1 for e in wire.sent if e.type is MessageType.COMMAND_RESULT)

    await _until(lambda: answered() == cap)
    await asyncio.sleep(0.05)
    assert ran == []
    assert mgr._running == cap

    release.set()
    await settle(mgr)
    assert ran == ["queued"]
    assert peak and max(peak) <= cap


# -- read-only jobs still fail --------------------------------------------------


@pytest.mark.asyncio
async def test_a_read_only_job_past_its_clock_fails_and_settles_nothing(
    wire: FakeWire,
) -> None:
    reads: list[str] = []

    async def read(command: str, object: str) -> dict[str, Any]:
        reads.append(object)
        return {}

    mgr = JobManager("agent-1", wire.send, read_object=read)
    release = asyncio.Event()
    mgr.start(
        "r",
        "c",
        "garage",
        _slow_write(release, []),
        limits=JobLimits(timeout_s=1, read_only=True),
    )
    await _until(lambda: MessageType.COMMAND_RESULT in [e.type for e in wire.sent])
    assert mgr._running == 1
    release.set()
    await settle(mgr)

    (result,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_RESULT]
    assert (result["failure_reason"], result["outcome"], result["object"]) == (
        "timeout",
        "failed",
        None,
    )
    assert reads == []
    assert MessageType.COMMAND_SETTLED not in [e.type for e in wire.sent]


@pytest.mark.asyncio
async def test_a_job_inside_its_clock_is_its_own_result(wire: FakeWire) -> None:
    mgr = JobManager("agent-1", wire.send)

    async def quick(progress: ProgressCallback) -> JobOutcome:
        return JobOutcome(success=True)

    mgr.start("q", "c", "garage", quick, limits=JobLimits(timeout_s=1))
    await settle(mgr)
    (result,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_RESULT]
    assert (result["success"], result["outcome"], result["object"]) == (
        True,
        "confirmed",
        None,
    )


# -- which jobs carry the clock -------------------------------------------------


def test_every_garage_job_but_the_three_unmeasured_carries_its_timeout_as_a_clock(
    tmp_path: Path,
) -> None:
    """Clear, the stats walk and upload cleanup were never timed on a large
    bucket: their timeouts stay references until a measured run (d4)."""
    specs = build_job_specs(build_garage_config(tmp_path))
    unmeasured = {
        "garage_bucket_clear",
        "garage_walk_bucket_stats",
        "garage_bucket_cleanup_uploads",
    }
    uncut = {name for name, spec in specs.items() if spec.wall_clock_s is None}
    assert uncut == unmeasured
    assert specs["garage_bucket_clear"].timeout == 600
    assert all(
        spec.wall_clock_s == spec.timeout
        for name, spec in specs.items()
        if name not in unmeasured
    )
    other = CommandSpec(
        group="caddy", command=["j"], timeout=5, mode="job", handler=lambda p: None
    )
    assert other.wall_clock_s is None


# -- a CreateKey that timed out is unknown, never NOT_REQUIRED ------------------


def _config(tmp_path: Path) -> GarageConfig:
    return replace(
        build_garage_config(tmp_path),
        admin_url="http://127.0.0.1:3903",
        admin_token="t",
    )


_KEY = "the-key-name"
_CREATES: dict[str, Callable[[GarageConfig], JobHandler | None]] = {
    "rotate": lambda c: make_rotate_customer_key_handler(
        c,
        {
            "old_key_id": "GK" + "0" * 24,
            "new_key_name": _KEY,
            "bucket_id": "f1dc32249aa1d80a",
            "local_alias": "alias",
            "key_tier": "rw",
        },
    ),
    "provision_bucket": lambda c: make_provision_customer_bucket_handler(
        c, {"display_name": "b", "key_name_admin": _KEY}
    ),
    "additional_key": lambda c: make_provision_additional_key_handler(
        c,
        {
            "new_key_name": _KEY,
            "bucket_id": "f1dc32249aa1d80a",
            "local_alias": "alias",
            "key_tier": "ro",
        },
    ),
    "account_key": lambda c: make_provision_account_key_handler(
        c, {"new_key_name": _KEY, "allow_create_bucket": "true"}
    ),
}


def _create_key_answers(monkeypatch: pytest.MonkeyPatch, timed_out: bool) -> list[str]:
    calls: list[str] = []

    def exchange(admin_url: str, method: str, path: str, *a: Any, **k: Any) -> Any:
        calls.append(path)
        return None, "Could not reach Garage admin API: timed out", timed_out

    monkeypatch.setattr(admin_api, "_exchange", exchange)
    return calls


@pytest.mark.parametrize("name", sorted(_CREATES))
@pytest.mark.asyncio
async def test_a_create_key_timeout_is_unknown_by_its_key_name(
    name: str, wire: FakeWire, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _create_key_answers(monkeypatch, timed_out=True)
    handler = _CREATES[name](_config(tmp_path))
    assert handler is not None
    mgr = JobManager("agent-1", wire.send)
    mgr.start("c", name, "garage", handler)
    await settle(mgr)

    assert calls == ["/v2/CreateKey"]
    (result,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_RESULT]
    assert (result["failure_reason"], result["outcome"], result["object"]) == (
        "outcome_unknown",
        "unknown",
        _KEY,
    )
    assert result["result"]["rollback_status"] != "not_required"
    assert result["result"]["manual_cleanup_required"] == [
        {"type": "key_unknown_id", "name": _KEY}
    ]
    (settled,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_SETTLED]
    assert settled["object"] == _KEY


@pytest.mark.parametrize("name", sorted(_CREATES))
@pytest.mark.asyncio
async def test_a_create_key_refused_outright_made_nothing(
    name: str, wire: FakeWire, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unreachable admin API is not a timeout: nothing was made, and it says so."""
    _create_key_answers(monkeypatch, timed_out=False)
    handler = _CREATES[name](_config(tmp_path))
    assert handler is not None
    mgr = JobManager("agent-1", wire.send)
    mgr.start("c", name, "garage", handler)
    await settle(mgr)

    (result,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_RESULT]
    assert result["outcome"] == "failed"
    assert result["failure_reason"].endswith("key_create_failed")
    assert result["result"]["rollback_status"] == "not_required"
    assert MessageType.COMMAND_SETTLED not in [e.type for e in wire.sent]


def test_only_a_timed_out_admin_error_reads_as_timed_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for timed_out in (True, False):
        monkeypatch.setattr(
            admin_api,
            "_exchange",
            lambda *a, timed_out=timed_out, **k: (None, "unreached", timed_out),
        )
        _, err = admin_api.create_key(admin_url="http://x", admin_token="t", name="n")
        assert admin_api.is_timed_out(err) is timed_out


def test_a_garage_error_that_only_mentions_a_timeout_is_not_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the transport's own flag marks a timeout: an answered error whose body
    says "timed out: " made nothing knowable as unknown, and stays a failure."""
    monkeypatch.setattr(
        admin_api,
        "_exchange",
        lambda *a, **k: (504, "upstream timed out: gateway", False),
    )
    _, err = admin_api.create_key(admin_url="http://x", admin_token="t", name="n")
    assert "timed out: " in err
    assert admin_api.is_timed_out(err) is False


# -- what an unknown end names, and what it reads ---------------------------------


@pytest.mark.asyncio
async def test_an_unknown_end_keeps_the_object_a_later_progress_did_not_name(
    wire: FakeWire,
) -> None:
    """A handler names its object once; later progress without one never erases
    it, so the result and the read still say which key may exist."""
    reads: list[tuple[str, str]] = []

    async def read(command: str, object: str) -> dict[str, Any]:
        reads.append((command, object))
        return {"present": False}

    async def lost(progress: ProgressCallback) -> JobOutcome:
        await progress("running", 0, 2, "creating", object="key-1", step="key_create")
        await progress("running", 1, 2, "waiting on Garage")
        return JobOutcome(success=False, failure_reason=FailureReason.OUTCOME_UNKNOWN)

    mgr = JobManager("agent-1", wire.send, read_object=read)
    mgr.start("u", "garage_rotate", "garage", lost)
    await settle(mgr)

    (result,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_RESULT]
    assert (result["object"], result["step"]) == ("key-1", "key_create")
    assert reads == [("garage_rotate", "key-1")]


@pytest.mark.asyncio
async def test_an_unknown_end_that_named_no_object_reads_nothing(
    wire: FakeWire,
) -> None:
    """No object, nothing to read: the settle goes out unread, the reader untouched."""
    reads: list[Any] = []

    async def read(command: str, object: str) -> dict[str, Any]:
        reads.append(object)
        return {"present": False}

    async def lost(progress: ProgressCallback) -> JobOutcome:
        return JobOutcome(success=False, failure_reason=FailureReason.OUTCOME_UNKNOWN)

    mgr = JobManager("agent-1", wire.send, read_object=read)
    mgr.start("u", "c", "garage", lost)
    await settle(mgr)

    (settled,) = [e.payload for e in wire.sent if e.type is MessageType.COMMAND_SETTLED]
    assert (settled["object"], settled["state"]) == (None, None)
    assert reads == []


@pytest.mark.asyncio
async def test_a_read_that_fails_settles_unread_never_as_absent(
    agent: Agent, wire: FakeWire, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed read's body says ``present: false``; passing it on would tell the
    control plane a lost create made nothing. It settles with null state."""
    monkeypatch.setattr(admin_api, "list_keys", lambda **kw: (None, "HTTP 500"))
    settled = await _settled_by_agent(
        agent, wire, tmp_path, "garage_rotate_customer_key"
    )
    assert (settled["object"], settled["state"]) == ("key-1", None)


@pytest.mark.asyncio
async def test_a_command_with_no_settle_read_makes_no_admin_call(
    agent: Agent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader answers None for a command that names no read, without raising
    and without touching Garage."""
    calls: list[str] = []

    def list_keys(**kw: Any) -> tuple[list[dict[str, Any]], str]:
        calls.append("list")
        return [], ""

    monkeypatch.setattr(admin_api, "list_keys", list_keys)
    agent.registry.update(build_job_specs(_config(tmp_path)))
    read = object_reader(agent)
    assert await read("garage_get_key_buckets", "key-1") is None
    assert await read("no_such_command", "key-1") is None
    assert calls == []


@pytest.mark.asyncio
async def test_a_stop_during_an_overrun_reads_nothing(wire: FakeWire) -> None:
    """Shutdown lands while a cut write waits out its admin call; a handler that
    swallows the cancel and returns still gets no read and no settle."""
    reads: list[str] = []

    async def read(command: str, object: str) -> dict[str, Any]:
        reads.append(object)
        return {"present": True}

    async def stubborn(progress: ProgressCallback) -> JobOutcome:
        await progress("running", 0, 1, "creating", object="key-1", step="key_create")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return JobOutcome(success=False, stderr="stopped late")
        return JobOutcome(success=True)

    mgr = JobManager("agent-1", wire.send, read_object=read)
    mgr.start("w", "c", "garage", stubborn, limits=JobLimits(timeout_s=1))
    await _until(lambda: MessageType.COMMAND_RESULT in [e.type for e in wire.sent])

    await mgr.shutdown_all(CancelReason.SHUTDOWN)
    assert reads == []
    assert _kinds(_frames(wire, "w"))[-1] == "command.result"
