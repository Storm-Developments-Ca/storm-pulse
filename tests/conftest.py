"""Shared pytest fixtures."""

from __future__ import annotations

import asyncio
import socket
import ssl
from collections.abc import Generator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from stormpulse.agent import Agent
from stormpulse.auth import NonceStore
from stormpulse.config import Config
from stormpulse.garage import integration as garage_integration
from stormpulse.garage.state_reader import GarageStateReader
from stormpulse.signoff import SignoffState
from tests.helpers import SECRET, build_config, matched_test_session, unsealed_state


@pytest.fixture(autouse=True)
def _cli_gate_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """CI runs the suite as root; tests/test_refuse_root.py proves the gate."""
    monkeypatch.setattr("stormpulse.cli.refuse_root", lambda _euid: None)


@pytest.fixture(autouse=True)
def _fresh_garage_state_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test a fresh process-global garage state reader.

    The reader is a process-global so its topology cache survives reconnects.
    Shared across tests, it would leak call counters and cached topology into
    any test using the real ``collect``; a fresh instance per test keeps
    isolation structural.
    """
    monkeypatch.setattr(garage_integration, "_state_reader", GarageStateReader())


@pytest.fixture(autouse=True)
def _fresh_event_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test a fresh process-global event buffer.

    The buffer is a process-lifetime singleton by design (like the state
    reader above): it must survive websocket reconnects so flap events
    recorded while disconnected ship on the next session. Tests exercising
    code that emits (jobs, admin API, reconnect) would otherwise share one
    buffer and leak events across tests.
    """
    import stormpulse.events as events_module

    monkeypatch.setattr(events_module, "_BUFFER", events_module.EventBuffer())


@pytest.fixture(autouse=True)
def _garage_preconditions_pass_in_tests() -> Generator[None, None, None]:
    """Default Garage preconditions to PASS in every test.

    The real checks shell out to ``findmnt`` and ``docker`` and fail closed
    here, silently dropping the garage commands from every test Agent. Tests of
    the failed path patch ``run_preconditions`` themselves; it is resolved at
    call time (CORE-005).
    """
    with patch.object(
        garage_integration,
        "run_preconditions",
        return_value=None,
    ):
        yield


@pytest.fixture
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("localhost", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def nonce_store(tmp_path: Path) -> Generator[NonceStore, None, None]:
    store = NonceStore(tmp_path / "nonces.db")
    yield store
    store.close()


@pytest.fixture
def shutdown() -> asyncio.Event:
    return asyncio.Event()


@pytest.fixture
def ssl_ctx() -> MagicMock:
    """A mock SSLContext suitable for tests that don't actually connect."""
    return MagicMock(spec=ssl.SSLContext)


@pytest.fixture
def config(tmp_path: Path) -> Config:
    """Default Config for unit tests - no garage, no real port."""
    return build_config(tmp_path)


@pytest.fixture
def signoff_state(config: Config) -> SignoffState:
    """Default unsealed SignoffState rooted at the test's tmp_path."""
    return unsealed_state(config.storage.db_path.parent)


@pytest.fixture
def agent(
    config: Config,
    nonce_store: NonceStore,
    ssl_ctx: MagicMock,
    shutdown: asyncio.Event,
    signoff_state: SignoffState,
) -> Agent:
    return matched_test_session(
        Agent(
            config, SECRET, nonce_store, ssl_ctx, shutdown, signoff_state=signoff_state
        )
    )
