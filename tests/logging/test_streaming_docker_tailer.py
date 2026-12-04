"""Tests for StreamingDockerTailer (long-lived ``docker logs --follow``)."""

from __future__ import annotations

import dataclasses
import errno
import fcntl
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from stormpulse.config import LogGroupConfig
from stormpulse.logging.docker_tailer import StreamingDockerTailer
from stormpulse.logging.outcome import ReadFailed
from stormpulse.logging.positions import LogPositionStore
from stormpulse.protocol.reasons import ReadFailureReason


def _make_docker_group(name: str = "web", container: str = "web") -> LogGroupConfig:
    return LogGroupConfig(
        name=name,
        enabled=True,
        source_type="docker_stream",
        source_path=Path(""),
        filter_contains="",
        parser="docker_raw",
        ship_interval_seconds=10.0,
        max_lines_per_batch=50,
        container_name=container,
        docker_binary="/usr/bin/docker",
    )


@dataclass
class _FakeProc:
    """Stand-in for a subprocess.Popen with a real fd under stdout."""

    read_fd: int
    alive: bool = True
    terminated: bool = False
    killed: bool = False
    code: int = 0  # the exit status once dead

    def __post_init__(self) -> None:
        self.stdout = MagicMock()
        self.stdout.fileno = MagicMock(return_value=self.read_fd)

    def poll(self) -> int | None:
        return None if self.alive else self.code

    def wait(self, timeout: float | None = None) -> int:
        return self.code

    def terminate(self) -> None:
        self.terminated = True
        self.alive = False

    def kill(self) -> None:
        self.killed = True
        self.alive = False


def _make_pipe_nonblocking() -> tuple[int, int]:
    """Return a (read_fd, write_fd) pipe with the reader set non-blocking."""
    r, w = os.pipe()
    flags = fcntl.fcntl(r, fcntl.F_GETFL)
    fcntl.fcntl(r, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    return r, w


def _inject_fake_proc(
    tailer: StreamingDockerTailer,
    proc: _FakeProc,
) -> None:
    """Install ``proc`` as the tailer's running subprocess."""
    tailer._proc = proc  # type: ignore[assignment]
    tailer._buffer = b""


# ---------------------------------------------------------------------------
# Spawn arguments
# ---------------------------------------------------------------------------


def test_spawns_with_correct_args(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    group = _make_docker_group(container="my_web_1")
    store.set_docker_ts("web", "my_web_1", "2026-04-15T13:00:00.000000Z")
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        with patch(
            "stormpulse.logging.docker_tailer.subprocess.Popen",
            return_value=fake,
        ) as mock_popen:
            tailer._ensure_running()
        args = mock_popen.call_args.args[0]
        kwargs = mock_popen.call_args.kwargs
        assert args == [
            "/usr/bin/docker",
            "logs",
            "--follow",
            "--timestamps",
            "--since",
            "2026-04-15T13:00:00.000000Z",
            "my_web_1",
        ]
        assert kwargs["stdout"] == subprocess.PIPE
        assert kwargs["stderr"] == subprocess.STDOUT
        assert kwargs["shell"] is False
        assert kwargs["bufsize"] == 0
    finally:
        os.close(w)
        os.close(r)
        store.close()


def test_first_run_seeds_from_now(tmp_path: Path) -> None:
    """No stored ts → seed to a recent UTC timestamp and persist it."""
    store = LogPositionStore(tmp_path / "pos.db")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        with (
            patch(
                "stormpulse.logging.docker_tailer.subprocess.Popen",
                return_value=fake,
            ),
            patch.object(tailer, "_read_timeout", 0.05),
        ):
            lines, receipt = tailer.read_new_lines(max_lines=10)
            from_ts, to_ts = receipt.from_position, receipt.to_position
    finally:
        os.close(w)
        os.close(r)
    assert lines == []
    assert isinstance(from_ts, str)
    assert from_ts.startswith("20")
    assert "1970" not in from_ts
    assert from_ts == to_ts
    # The seed must have been persisted so a subsequent run doesn't re-seed.
    assert store.get_docker_ts("web") == from_ts
    store.close()


# ---------------------------------------------------------------------------
# Drain behaviour
# ---------------------------------------------------------------------------


def test_drains_available_lines(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        os.write(w, b"2026-04-15T13:00:01.000000000Z first\n")
        os.write(w, b"2026-04-15T13:00:02.000000000Z second\n")
        _inject_fake_proc(tailer, fake)
        with patch.object(tailer, "_read_timeout", 0.2):
            lines = tailer._drain_lines(max_lines=10)
    finally:
        os.close(w)
        os.close(r)

    assert lines == [
        "2026-04-15T13:00:01.000000000Z first",
        "2026-04-15T13:00:02.000000000Z second",
    ]
    store.close()


def test_returns_empty_when_silent(tmp_path: Path) -> None:
    """Timeout elapses with nothing on the pipe → empty result, not error."""
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        _inject_fake_proc(tailer, fake)
        with patch.object(tailer, "_read_timeout", 0.1):
            started = time.monotonic()
            lines, receipt = tailer.read_new_lines(max_lines=10)
            from_ts, to_ts = receipt.from_position, receipt.to_position
            elapsed = time.monotonic() - started
    finally:
        os.close(w)
        os.close(r)

    assert lines == []
    assert from_ts == to_ts == "2026-04-15T13:00:00.000000Z"
    # Must return within the timeout, not hang.
    assert elapsed < 1.0
    store.close()


def test_max_lines_respected(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        for i in range(20):
            os.write(w, f"2026-04-15T13:00:{i:02d}.000000Z line {i}\n".encode())
        _inject_fake_proc(tailer, fake)
        with patch.object(tailer, "_read_timeout", 0.2):
            lines = tailer._drain_lines(max_lines=5)
    finally:
        os.close(w)
        os.close(r)
    assert len(lines) == 5
    store.close()


def test_partial_line_buffered_across_calls(tmp_path: Path) -> None:
    """A chunk without a trailing newline must be held for the next call."""
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        os.write(w, b"2026-04-15T13:00:01.000000Z par")
        _inject_fake_proc(tailer, fake)
        with patch.object(tailer, "_read_timeout", 0.1):
            first = tailer._drain_lines(max_lines=10)
        os.write(w, b"tial\n")
        with patch.object(tailer, "_read_timeout", 0.1):
            second = tailer._drain_lines(max_lines=10)
    finally:
        os.close(w)
        os.close(r)

    assert first == []
    assert second == ["2026-04-15T13:00:01.000000Z partial"]
    store.close()


# ---------------------------------------------------------------------------
# Process lifecycle
# ---------------------------------------------------------------------------


def test_detects_dead_process(tmp_path: Path) -> None:
    """poll() returning non-None → proc cleared, respawn scheduled."""
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    dead = _FakeProc(read_fd=r, alive=False)
    try:
        _inject_fake_proc(tailer, dead)
        # Prime the backoff so we don't attempt a respawn on this call.
        tailer._last_respawn_attempt = time.monotonic()
        running = tailer._ensure_running()
    finally:
        os.close(w)
        os.close(r)

    assert running is False
    assert tailer._proc is None
    store.close()


def test_respawn_backoff(tmp_path: Path) -> None:
    """Second call within backoff window must not invoke Popen again."""
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r1, w1 = _make_pipe_nonblocking()
    try:
        # First spawn fails → sets _last_respawn_attempt.
        with patch(
            "stormpulse.logging.docker_tailer.subprocess.Popen",
            side_effect=FileNotFoundError,
        ) as mock_popen:
            assert tailer._ensure_running() is False
            # Second call within the 5s window should NOT call Popen again.
            assert tailer._ensure_running() is False
            assert mock_popen.call_count == 1
    finally:
        os.close(w1)
        os.close(r1)
    store.close()


def test_respawn_after_backoff(tmp_path: Path) -> None:
    """After the backoff window elapses, a respawn attempt is allowed."""
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        with (
            patch.object(tailer, "_RESPAWN_DELAY_SECONDS", 0.05),
            patch(
                "stormpulse.logging.docker_tailer.subprocess.Popen",
                side_effect=[FileNotFoundError, fake],
            ) as mock_popen,
        ):
            assert tailer._ensure_running() is False
            time.sleep(0.08)
            assert tailer._ensure_running() is True
            assert mock_popen.call_count == 2
    finally:
        os.close(w)
        os.close(r)
    store.close()


# ---------------------------------------------------------------------------
# Cursor contract
# ---------------------------------------------------------------------------


def test_to_ts_advanced_past_last_line(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        os.write(w, b"2026-04-15T13:23:51.766230288Z first\n")
        os.write(w, b"2026-04-15T13:23:53.100000000Z last\n")
        _inject_fake_proc(tailer, fake)
        with patch.object(tailer, "_read_timeout", 0.2):
            lines, receipt = tailer.read_new_lines(max_lines=10)
            from_ts, to_ts = receipt.from_position, receipt.to_position
    finally:
        os.close(w)
        os.close(r)

    assert len(lines) == 2
    assert from_ts == "2026-04-15T13:00:00.000000Z"
    # Advanced one microsecond past the last line's timestamp.
    assert to_ts == "2026-04-15T13:23:53.100001Z"
    store.close()


def test_confirm_shipped_persists(tmp_path: Path) -> None:
    """An issued receipt persists its end; an equal-valued one never issued again is refused."""
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    tailer = StreamingDockerTailer(_make_docker_group(), store)

    r, w = _make_pipe_nonblocking()
    try:
        os.write(w, b"2026-04-15T13:59:59.999999Z line\n")
        _inject_fake_proc(tailer, _FakeProc(read_fd=r))
        with patch.object(tailer, "_read_timeout", 0.2):
            _, receipt = tailer.read_new_lines(max_lines=10)
    finally:
        os.close(w)
        os.close(r)

    assert tailer.confirm_shipped(receipt)
    assert store.get_docker_ts("web") == "2026-04-15T14:00:00.000000Z"
    assert not tailer.confirm_shipped(receipt)
    store.close()


def test_confirm_does_not_wait_out_a_drain(tmp_path: Path) -> None:
    """An ACK landing while a read waits on a silent pipe returns at once."""
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    tailer = StreamingDockerTailer(_make_docker_group(), store)
    draining = threading.Event()
    drain = tailer._drain_lines

    def _signalled_drain(max_lines: int) -> list[str]:
        draining.set()
        return drain(max_lines)

    r, w = _make_pipe_nonblocking()
    try:
        os.write(w, b"2026-04-15T13:59:59.999999Z line\n")
        _inject_fake_proc(tailer, _FakeProc(read_fd=r))
        with patch.object(tailer, "_read_timeout", 0.2):
            _, receipt = tailer.read_new_lines(max_lines=10)
        with (
            patch.object(tailer, "_read_timeout", 2.0),
            patch.object(tailer, "_drain_lines", _signalled_drain),
        ):
            reader = threading.Thread(target=tailer.read_new_lines, args=(10,))
            reader.start()
            assert draining.wait(1.0)
            started = time.monotonic()
            assert tailer.confirm_shipped(receipt)
            elapsed = time.monotonic() - started
            reader.join()
    finally:
        os.close(w)
        os.close(r)

    assert elapsed < 0.5
    assert store.get_docker_ts("web") == "2026-04-15T14:00:00.000000Z"
    store.close()


def test_position_not_advanced_without_confirm(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        os.write(w, b"2026-04-15T13:23:51.000000Z new line\n")
        _inject_fake_proc(tailer, fake)
        with patch.object(tailer, "_read_timeout", 0.2):
            tailer.read_new_lines(max_lines=10)
    finally:
        os.close(w)
        os.close(r)
    assert store.get_docker_ts("web") == "2026-04-15T13:00:00.000000Z"
    store.close()


# ---------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------


def test_close_terminates_process(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        _inject_fake_proc(tailer, fake)
        tailer.close()
    finally:
        os.close(w)
        os.close(r)
    assert fake.terminated is True
    assert tailer._proc is None
    store.close()


def test_close_escalates_to_kill_on_timeout(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)

    call_count = {"n": 0}

    def slow_wait(timeout: float | None = None) -> int:
        call_count["n"] += 1
        # First wait (after terminate) times out; second wait (after kill) returns.
        if call_count["n"] == 1:
            raise subprocess.TimeoutExpired(cmd="docker", timeout=timeout or 0)
        return 0

    fake.wait = slow_wait  # type: ignore[method-assign]

    try:
        _inject_fake_proc(tailer, fake)
        tailer.close()
    finally:
        os.close(w)
        os.close(r)

    assert fake.terminated is True
    assert fake.killed is True
    store.close()


def test_close_is_noop_when_not_running(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)
    # Should not raise.
    tailer.close()
    store.close()


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


def test_merges_stderr_into_stdout(tmp_path: Path) -> None:
    """``stderr=subprocess.STDOUT`` so container errors surface alongside stdout."""
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        with patch(
            "stormpulse.logging.docker_tailer.subprocess.Popen",
            return_value=fake,
        ) as mock_popen:
            tailer._ensure_running()
        assert mock_popen.call_args.kwargs["stderr"] == subprocess.STDOUT
    finally:
        os.close(w)
        os.close(r)
    store.close()


def test_docker_binary_missing(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    with (
        patch(
            "stormpulse.logging.docker_tailer.subprocess.Popen",
            side_effect=FileNotFoundError,
        ),
        pytest.raises(ReadFailed) as failed,
    ):
        tailer.read_new_lines(max_lines=10)

    assert failed.value.reason is ReadFailureReason.TOOL_MISSING
    assert store.get_docker_ts("web") == "2026-04-15T13:00:00.000000Z"
    assert tailer._proc is None
    # Throttled, not respawned: still down, still the same reason.
    with pytest.raises(ReadFailed) as again:
        tailer.read_new_lines(max_lines=10)
    assert again.value.reason is ReadFailureReason.TOOL_MISSING
    store.close()


def test_read_new_lines_never_raises(tmp_path: Path) -> None:
    """An OSError reading a live follow's pipe returns what was read, not a crash."""
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = _make_docker_group()
    tailer = StreamingDockerTailer(group, store)

    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        # Put bytes on the pipe so select() reports ready and os.read is called.
        os.write(w, b"anything\n")
        _inject_fake_proc(tailer, fake)
        with (
            patch(
                "stormpulse.logging.docker_tailer.os.read",
                side_effect=OSError(errno.EIO, "pipe error"),
            ),
            patch.object(tailer, "_read_timeout", 0.2),
        ):
            lines, receipt = tailer.read_new_lines(max_lines=10)
    finally:
        os.close(w)
        os.close(r)
    assert lines == []
    store.close()


# ---------------------------------------------------------------------------
# A follow that cannot be read says why
# ---------------------------------------------------------------------------


def _dead_and_throttled(tmp_path: Path, code: int) -> StreamingDockerTailer:
    """A tailer whose follow has exited with ``code`` and may not respawn yet."""
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    tailer = StreamingDockerTailer(_make_docker_group(), store)
    r, w = _make_pipe_nonblocking()
    os.close(w)
    _inject_fake_proc(tailer, _FakeProc(read_fd=r, alive=False, code=code))
    tailer._last_respawn_attempt = time.monotonic()
    return tailer


def test_a_follow_that_exited_in_error_says_tool_failed_until_it_respawns(
    tmp_path: Path,
) -> None:
    tailer = _dead_and_throttled(tmp_path, code=1)
    for _ in range(2):  # the death, then the throttled read after it
        with pytest.raises(ReadFailed) as failed:
            tailer.read_new_lines(max_lines=10)
        assert failed.value.reason is ReadFailureReason.TOOL_FAILED
    assert tailer._proc is None


@pytest.mark.parametrize("code", [0, -9], ids=["clean-exit", "killed"])
def test_a_follow_that_ended_without_error_reads_empty_until_it_respawns(
    tmp_path: Path, code: int
) -> None:
    tailer = _dead_and_throttled(tmp_path, code=code)
    lines, receipt = tailer.read_new_lines(max_lines=10)
    assert lines == []
    assert receipt.from_position == receipt.to_position


@pytest.mark.parametrize(
    ("popen", "fcntl_error", "reason"),
    [
        pytest.param(
            PermissionError(13, "denied"),
            None,
            ReadFailureReason.READ_ERROR,
            id="spawn",
        ),
        pytest.param(None, OSError(5, "io"), ReadFailureReason.READ_ERROR, id="pipe"),
    ],
)
def test_a_follow_that_cannot_start_says_read_error(
    tmp_path: Path,
    popen: OSError | None,
    fcntl_error: OSError | None,
    reason: ReadFailureReason,
) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    tailer = StreamingDockerTailer(_make_docker_group(), store)
    r, w = _make_pipe_nonblocking()
    fake = _FakeProc(read_fd=r)
    try:
        with (
            patch(
                "stormpulse.logging.docker_tailer.subprocess.Popen",
                side_effect=popen,
                return_value=fake,
            ),
            patch(
                "stormpulse.logging.docker_tailer.fcntl.fcntl",
                side_effect=fcntl_error,
                return_value=0,
            ),
            pytest.raises(ReadFailed) as failed,
        ):
            tailer.read_new_lines(max_lines=10)
    finally:
        os.close(w)
        os.close(r)
    assert failed.value.reason is reason
    assert tailer._proc is None
    store.close()


def test_docker_s_own_complaint_never_ships_as_a_container_line(
    tmp_path: Path,
) -> None:
    """stderr merges into stdout: a follow that exits in error keeps its
    timestamped container lines and drops docker's untimestamped error text."""
    docker = tmp_path / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "print('2026-04-15T13:00:01.000000Z real', flush=True)\n"
        "sys.exit('Error response from daemon: No such container: web')\n"
    )
    docker.chmod(0o755)
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_docker_ts("web", "web", "2026-04-15T13:00:00.000000Z")
    group = dataclasses.replace(_make_docker_group(), docker_binary=str(docker))
    tailer = StreamingDockerTailer(group, store)
    try:
        lines, _ = tailer.read_new_lines(max_lines=10)
        assert lines == ["2026-04-15T13:00:01.000000Z real"]
        with pytest.raises(ReadFailed) as failed:  # down, and throttled
            tailer.read_new_lines(max_lines=10)
        assert failed.value.reason is ReadFailureReason.TOOL_FAILED
    finally:
        tailer.close()
        store.close()


def test_a_follow_that_closed_its_output_but_lingers_is_ended_not_leaked(
    tmp_path: Path,
) -> None:
    class _Lingering(_FakeProc):
        def wait(self, timeout: float | None = None) -> int:
            raise subprocess.TimeoutExpired("docker", timeout or 0)

    store = LogPositionStore(tmp_path / "pos.db")
    tailer = StreamingDockerTailer(_make_docker_group(), store)
    r, w = _make_pipe_nonblocking()
    lingering = _Lingering(read_fd=r)
    try:
        _inject_fake_proc(tailer, lingering)
        tailer._ended = True
        assert tailer._container_lines(["x"]) == ["x"]
    finally:
        os.close(w)
        os.close(r)
        store.close()
    assert lingering.terminated
    assert tailer._proc is None
