"""A new key's secret is delivered, never stored (CORE-017 d5).

A canary credential rides a real create through the pending list, a dying
socket, a resend, an ack, an expiry, a handler exception and a shutdown, with
every logger at DEBUG and the agent's state on ``tmp_path``. It must reach the
wire, and no log record or file under the state dir."""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from collections.abc import Coroutine, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from websockets.exceptions import ConnectionClosed

from stormpulse.agent import Agent, dispatch, outbox
from stormpulse.agent.reconnect import _run_session
from stormpulse.commands.jobs import JobManager, JobOutcome, ProgressCallback
from stormpulse.commands.pending import PendingAnswers
from stormpulse.garage.commands.jobs import build_job_specs
from stormpulse.protocol import SPEAKS, CancelReason, MessageType
from tests.helpers import CONTRACT_DIGEST, build_garage_config, envelope, signed
from tests.jobs.retry_support import settle

CANARY = "c4n4ry5ecretXq7Zp0w3rT1sN3v3rAtR3st0000000000000000000000000000"
KEY_ID = "GK" + "c" * 24


class _Every(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def records() -> Iterator[list[logging.LogRecord]]:
    """Every record any logger makes, at DEBUG, whatever it propagates to."""
    every = _Every()
    root = logging.getLogger()
    named = [
        lg
        for lg in logging.Logger.manager.loggerDict.values()
        if isinstance(lg, logging.Logger)
    ]
    saved = [(lg, lg.level, lg.disabled) for lg in [root, *named]]
    logging.disable(logging.NOTSET)
    for lg in [root, *named]:
        lg.setLevel(logging.DEBUG)
        lg.disabled = False
        if lg is root or not lg.propagate:
            lg.addHandler(every)
    yield every.records
    for lg, level, disabled in saved:
        lg.setLevel(level)
        lg.disabled = disabled
        lg.removeHandler(every)


def _logged(records: list[logging.LogRecord]) -> list[str]:
    """Each record holding the canary: its message, args, exception or extras."""
    found = []
    for r in records:
        # A record whose args do not fit its format fails here: a broken log call
        # is a defect the scan must surface, never skip.
        text = [r.getMessage(), str(r.msg), repr(r.args), repr(vars(r))]
        text.append(r.stack_info or "")
        if r.exc_info and r.exc_info[1] is not None:
            text.append("".join(traceback.format_exception(r.exc_info[1])))
        if CANARY in "".join(text):
            found.append(f"{r.name}:{r.lineno} {r.levelname}")
    return found


def _stored(state_dir: Path) -> list[str]:
    return [
        str(p.relative_to(state_dir))
        for p in state_dir.rglob("*")
        if p.is_file() and CANARY.encode() in p.read_bytes()
    ]


def _at_rest(records: list[logging.LogRecord], state_dir: Path) -> list[str]:
    return _logged(records) + _stored(state_dir)


class _Garage:
    """An admin API that mints the canary on CreateKey and answers ``{}`` else."""

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.path = ""

    def request(self, method: str, path: str, **_: Any) -> None:
        self.path = path

    def getresponse(self) -> SimpleNamespace:
        body = (
            {"accessKeyId": KEY_ID, "secretAccessKey": CANARY, "name": "acme"}
            if "CreateKey" in self.path
            else {}
        )
        return SimpleNamespace(status=200, read=lambda: json.dumps(body).encode())

    def close(self) -> None:
        pass


@pytest.fixture
def garage(agent: Agent, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("http.client.HTTPConnection", _Garage)
    config = replace(
        build_garage_config(tmp_path),
        admin_url="http://127.0.0.1:3903",
        admin_token="t",
    )
    agent.registry.update(build_job_specs(config))


def _create(request_id: str) -> str:
    body = {
        "command": "garage_provision_account_key",
        "params": {"new_key_name": "acme"},
        "nonce": f"n-{request_id}",
    }
    return signed(
        envelope(MessageType.COMMAND_REQUEST, body, id=request_id, ts=datetime.now(UTC))
    ).to_json()


def _socket(*, dies_at_result: bool = False) -> MagicMock:
    """A socket whose last frame is the ``register.ok``; optionally it dies as
    the result goes out, so the answer is held, not delivered."""

    delivered: list[str] = []

    async def send(raw: str) -> None:
        if dies_at_result and '"command.result"' in raw:
            raise ConnectionClosed(None, None)
        delivered.append(raw)

    ok = envelope(
        MessageType.REGISTER_OK,
        {"protocol": SPEAKS[-1], "contract_digest": CONTRACT_DIGEST},
        agent_id="cp",
    ).to_json()
    ws = MagicMock(send=AsyncMock(side_effect=send), close=AsyncMock())
    ws.recv = AsyncMock(side_effect=[ok, ConnectionClosed(None, None)])
    ws.delivered = delivered
    return ws


def _sent(ws: MagicMock) -> str:
    """Every frame the socket took, whole, as the control plane would read it."""
    return "".join(ws.delivered)


class _NoLoops:
    """``asyncio.TaskGroup`` for a session that resends and returns: no loops run."""

    async def __aenter__(self) -> _NoLoops:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def create_task(self, coro: Coroutine[Any, Any, None]) -> None:
        coro.close()


async def _session(agent: Agent, ws: MagicMock) -> None:
    """One real session on ``ws``: register, resend what is held, then the cut."""
    with (
        patch("asyncio.TaskGroup", _NoLoops),
        patch("stormpulse.agent.register.collect_system_inventory", return_value={}),
    ):
        await _run_session(agent, ws, "wss://cp/ws/")


async def _bound(agent: Agent, ws: MagicMock) -> JobManager:
    manager = JobManager(agent.config.agent.id)
    await manager.connect(partial(outbox.send, ws), ws)
    agent.job_manager = manager
    return manager


@pytest.mark.asyncio
@pytest.mark.usefixtures("garage")
async def test_a_created_secret_is_resent_acked_and_never_at_rest(
    agent: Agent, records: list[logging.LogRecord], tmp_path: Path
) -> None:
    """The create's result dies on its socket, waits in the pending list, goes
    out whole on the next session, and an ack ends it."""
    dying = _socket(dies_at_result=True)
    manager = await _bound(agent, dying)
    await dispatch.dispatch_message(agent, dying, _create("rq-create"))
    await settle(manager)
    assert CANARY not in _sent(dying)
    assert _at_rest(records, tmp_path) == []

    await manager.disconnect()
    await _session(agent, resent := _socket())
    assert CANARY in _sent(resent)
    assert _at_rest(records, tmp_path) == []  # per stage: a later write can hide it

    ack = envelope(MessageType.COMMAND_RESULT_ACK, {"request_id": "rq-create"})
    await dispatch.dispatch_message(agent, resent, ack.to_json())
    assert not manager.link.acknowledge("rq-create")
    await dispatch.dispatch_message(agent, resent, ack.to_json())
    await _session(agent, after_ack := _socket())
    assert CANARY not in _sent(after_ack)

    assert any(r.levelno == logging.DEBUG for r in records)
    assert _at_rest(records, tmp_path) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("garage")
async def test_an_expired_secret_is_dropped_and_never_at_rest(
    agent: Agent, records: list[logging.LogRecord], tmp_path: Path
) -> None:
    """Finished with no socket and never acked: past its 300 s it is gone, and
    nothing kept it anywhere else."""
    now = [1000.0]
    manager = await _bound(agent, ws := _socket())
    manager.link.pending = PendingAnswers(clock=lambda: now[0])
    ws.send.side_effect = ConnectionClosed(None, None)
    await dispatch.dispatch_message(agent, ws, _create("rq-late"))
    await settle(manager)
    await manager.disconnect()
    assert len(manager.link.pending) == 1

    now[0] += PendingAnswers.TTL_S + 1
    await _session(agent, later := _socket())
    assert CANARY not in _sent(later)
    assert len(manager.link.pending) == 0
    assert _at_rest(records, tmp_path) == []


@pytest.mark.asyncio
async def test_a_handler_exception_carrying_the_secret_is_never_at_rest(
    agent: Agent, records: list[logging.LogRecord], tmp_path: Path
) -> None:
    """A handler that dies holding the secret: its exception names it, the
    agent's log names only the exception's type."""

    async def handler(progress: ProgressCallback) -> JobOutcome:
        raise RuntimeError(f"CreateKey answered {CANARY}")

    manager = await _bound(agent, ws := _socket())
    manager.start("rq-boom", "garage_provision_account_key", "garage", handler)
    await settle(manager)
    assert '"os_error"' in _sent(ws)
    assert any("RuntimeError" in r.getMessage() for r in records)
    assert _at_rest(records, tmp_path) == []


@pytest.mark.asyncio
async def test_a_shutdown_mid_create_is_unknown_and_never_at_rest(
    agent: Agent, records: list[logging.LogRecord], tmp_path: Path
) -> None:
    """Stopped after it reported the secret in progress: the frame was
    delivered, the ``unknown`` answer is held in memory, nothing is stored."""
    began = asyncio.Event()

    async def handler(progress: ProgressCallback) -> JobOutcome:
        await progress("running", 1, 2, f"minted {CANARY}", object="acme", step="s")
        began.set()
        await asyncio.Event().wait()
        return JobOutcome(success=True)

    manager = await _bound(agent, ws := _socket())
    manager.start("rq-stop", "garage_provision_account_key", "garage", handler)
    await began.wait()
    await manager.shutdown_all(CancelReason.SHUTDOWN)
    assert CANARY in _sent(ws)
    assert '"unknown"' in _sent(ws)
    assert _at_rest(records, tmp_path) == []
