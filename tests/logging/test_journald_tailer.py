"""Tests for JournaldTailer.

The failure this class has to avoid is losing a window: a backlog larger than
one batch must drain over successive reads, never be skipped, and a journalctl
that cannot run must leave the stored cursor exactly where it was. Reads run
against a stand-in journalctl, a real process on a real pipe.
"""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from stormpulse.config import LogGroupConfig
from stormpulse.logging.follow import FollowPipe
from stormpulse.logging.outcome import ReadFailed
from stormpulse.logging.positions import LogPositionStore
from stormpulse.logging.receipt import Receipt
from stormpulse.logging.tailer import JournaldTailer
from stormpulse.protocol.reasons import ReadFailureReason


def _make_group(name: str = "guard", unit: str = "example.service") -> LogGroupConfig:
    return LogGroupConfig(
        name=name,
        enabled=True,
        source_type="journald",
        source_path=Path(""),
        filter_contains="",
        parser="journald",
        ship_interval_seconds=10.0,
        max_lines_per_batch=2,
        unit=unit,
    )


def _record(cursor: str, message: str, ts_us: int = 1_755_000_000_000_000) -> str:
    return json.dumps(
        {
            "__CURSOR": cursor,
            "__REALTIME_TIMESTAMP": str(ts_us),
            "MESSAGE": message,
        }
    )


def _receipt(to_cursor: str) -> Receipt:
    return Receipt("guard", "example.service", None, "s=1;i=9", to_cursor)


class _FakeProc:
    """A journalctl stand-in for ``Popen``: ``stdout`` yields records until killed."""

    def __init__(
        self, records: list[str], rc: int = 0, stderr: str = "", delay: float = 0.0
    ) -> None:
        self._records, self._rc, self._delay = records, rc, delay
        self.returncode: int | None = None
        self.killed = False
        self.pulled = 0
        self.stderr = io.StringIO(stderr)
        self.stdout = self._lines()

    def _lines(self) -> Iterator[str]:
        for record in self._records:
            time.sleep(self._delay)
            if self.killed:
                return
            self.pulled += 1
            yield record + "\n"
        self.returncode = self._rc

    def poll(self) -> int | None:
        return self.returncode

    def kill(self) -> None:
        """A no-op on an exited process, as SIGKILL to a reaped child is."""
        self.killed = True
        if self.returncode is None:
            self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = self._rc
        return self.returncode

    def __enter__(self) -> _FakeProc:
        return self

    def __exit__(self, *exc: object) -> None:
        self.wait()


def _popen(records: list[str] | str = "", rc: int = 0, stderr: str = "", **kw: Any):
    lines = records.splitlines() if isinstance(records, str) else records
    return patch(
        "stormpulse.logging.tailer.subprocess.Popen",
        return_value=_FakeProc(lines, rc, stderr, **kw),
    )


def test_first_run_seeds_from_newest_and_ships_nothing(tmp_path: Path) -> None:
    """Without the seed, a first start would replay the unit's whole journal."""
    store = LogPositionStore(tmp_path / "pos.db")
    tailer = JournaldTailer(_make_group(), store)

    with _popen(_record("s=1;i=9", "old line")) as popen:
        lines, receipt = tailer.read_new_lines(10)

    assert lines == []
    assert store.get_cursor("guard") == "s=1;i=9"
    assert "--lines" in popen.call_args[0][0]


def test_an_empty_journal_leaves_the_group_unseeded(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    tailer = JournaldTailer(_make_group(), store)

    with _popen():
        tailer.read_new_lines(10)

    assert store.get_cursor("guard") is None


# Honours --lines 1 and --follow --after-cursor by position in the unit's record
# file, logs each start, and fails as journalctl does when ``fail`` exists.
_STAND_IN = """\
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
root = Path({root!r})
unit = args[args.index("--unit") + 1]
with (root / "spawns.log").open("a") as f:
    f.write(json.dumps({{"pid": os.getpid(), "args": args}}) + chr(10))
if (root / "fail").exists():
    sys.exit("No such unit")
path = root / (unit + ".jsonl")
def records():
    return path.read_text().split(chr(10))[:-1] if path.exists() else []
def cursor_of(record):
    try:
        return json.loads(record)["__CURSOR"]
    except ValueError:
        return None
if "--lines" in args:
    print(*records()[-1:], sep=chr(10))
    sys.exit(0)
cursors = [cursor_of(r) for r in records()]
after = args[args.index("--after-cursor") + 1]
if after not in cursors:
    sys.exit("Failed to seek to cursor")
seen = cursors.index(after) + 1
for _ in range(3000 if "--follow" in args else 1):
    now = records()
    for record in now[seen:]:
        sys.stdout.write(record + chr(10))
    sys.stdout.flush()
    seen = len(now)
    time.sleep(0.02)
"""


@dataclass
class Journal:
    """One unit's journal behind the stand-in, and the tailer reading it."""

    root: Path
    store: LogPositionStore
    tailer: JournaldTailer

    def write(self, *records: str) -> None:
        with (self.root / "example.service.jsonl").open("a") as f:
            f.writelines(record + "\n" for record in records)

    def spawns(self) -> list[dict[str, Any]]:
        log = self.root / "spawns.log"
        return [json.loads(line) for line in log.read_text().splitlines()]

    def read(self, max_lines: int = 2) -> tuple[list[str], Receipt]:
        """One read that got lines, retried while the stand-in starts."""
        deadline = time.monotonic() + 5
        while True:
            lines, receipt = self.tailer.read_new_lines(max_lines)
            if lines or time.monotonic() > deadline:
                return lines, receipt

    def messages(self, max_lines: int = 2) -> list[str]:
        lines, receipt = self.read(max_lines)
        self.tailer.confirm_shipped(receipt)
        return [json.loads(line)["MESSAGE"] for line in lines]


@pytest.fixture
def journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Journal]:
    """A journal seeded at cursor ``s=1;i=9``, with the checkpoint on it."""
    exe = tmp_path / "bin" / "journalctl"
    exe.parent.mkdir()
    exe.write_text(f"#!{sys.executable}\n" + _STAND_IN.format(root=str(tmp_path)))
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ['PATH']}")
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_cursor("guard", "example.service", "s=1;i=9")
    j = Journal(tmp_path, store, JournaldTailer(_make_group(), store))
    j.write(_record("s=1;i=9", "seed"))
    yield j
    j.tailer.close()
    store.close()


def _backlog(first: int, last: int) -> list[str]:
    return [_record(f"s=1;i={i}", f"line {i}") for i in range(first, last + 1)]


def test_reads_after_the_stored_cursor(journal: Journal) -> None:
    journal.write(_record("s=1;i=10", "new line"))

    lines, receipt = journal.read(10)

    argv = journal.spawns()[0]["args"]
    assert argv[argv.index("--after-cursor") + 1] == "s=1;i=9"
    assert "--follow" in argv and "--lines" not in argv
    assert "--boot=all" in argv, "--follow alone skips lines from before a reboot"
    assert len(lines) == 1
    assert (receipt.from_position, receipt.to_position) == ("s=1;i=9", "s=1;i=10")


def test_a_backlog_drains_oldest_first_through_one_journalctl(
    journal: Journal,
) -> None:
    """Starting journalctl costs seconds on a big journal: a backlog pays it once."""
    journal.write(*_backlog(10, 15))

    drained = [journal.messages(2) for _ in range(3)]

    assert drained == [
        ["line 10", "line 11"],
        ["line 12", "line 13"],
        ["line 14", "line 15"],
    ]
    assert journal.store.get_cursor("guard") == "s=1;i=15"
    assert len(journal.spawns()) == 1, "journalctl was started again mid-backlog"


def test_lines_written_later_arrive_through_the_same_journalctl(
    journal: Journal,
) -> None:
    journal.write(_record("s=1;i=10", "first"))
    assert journal.messages() == ["first"]

    journal.write(_record("s=1;i=11", "later"))

    assert journal.messages() == ["later"]
    assert len(journal.spawns()) == 1


def test_a_deep_backlog_is_left_in_the_pipe_not_read_into_memory(
    journal: Journal,
) -> None:
    """The reader takes a batch and stops: journalctl blocks on its full pipe."""
    journal.write(*_backlog(10, 20_009))

    lines, receipt = journal.read(2)
    time.sleep(0.3)

    assert len(lines) == 2 and receipt.to_position == "s=1;i=11"
    assert journal.tailer.buffered_bytes() < 200_000


def test_a_read_never_exceeds_the_per_interval_cap(journal: Journal) -> None:
    journal.write(*_backlog(10, 1_509))

    lines, _ = journal.read(5_000)

    assert len(lines) == 1_000


def test_an_unconfirmed_batch_is_read_again_from_the_checkpoint(
    journal: Journal,
) -> None:
    """A batch whose ACK never came must not be skipped by the open stream."""
    journal.write(*_backlog(10, 13))
    first, _ = journal.read(2)

    again, receipt = journal.read(2)

    assert again == first
    assert receipt.from_position == "s=1;i=9"
    assert journal.store.get_cursor("guard") == "s=1;i=9"


def test_a_journalctl_that_died_is_reported_then_started_again_at_the_checkpoint(
    journal: Journal, caplog: pytest.LogCaptureFixture
) -> None:
    """A reader killed from outside must show up, not be replaced in silence."""
    journal.write(*_backlog(10, 11))
    assert journal.messages() == ["line 10", "line 11"]
    os.kill(journal.spawns()[0]["pid"], 9)

    with pytest.raises(ReadFailed) as failed:
        journal.tailer.read_new_lines(2)
    journal.write(*_backlog(12, 13))

    assert failed.value.reason is ReadFailureReason.TOOL_FAILED
    assert "exit -9" in caplog.text
    assert journal.messages() == ["line 12", "line 13"]
    argv = journal.spawns()[-1]["args"]
    assert argv[argv.index("--after-cursor") + 1] == "s=1;i=11"


def test_a_stream_that_cannot_be_read_is_ended_and_started_again(
    journal: Journal,
) -> None:
    """journalctl still runs but its pipe fails: the reader must not stay stuck on it."""
    journal.write(*_backlog(10, 11))
    assert journal.messages() == ["line 10", "line 11"]
    journal.write(*_backlog(12, 13))

    with (
        patch("stormpulse.logging.follow.os.read", side_effect=OSError("EIO")),
        pytest.raises(ReadFailed) as failed,
    ):
        journal.tailer.read_new_lines(2)

    assert failed.value.reason is ReadFailureReason.READ_ERROR
    assert journal.messages() == ["line 12", "line 13"]
    first, second = journal.spawns()
    with pytest.raises(ProcessLookupError):
        os.kill(first["pid"], 0)
    assert second["args"][second["args"].index("--after-cursor") + 1] == "s=1;i=11"


def test_close_ends_journalctl(journal: Journal) -> None:
    journal.write(_record("s=1;i=10", "line"))
    journal.read()
    pid = journal.spawns()[0]["pid"]

    journal.tailer.close()

    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_confirm_shipped_persists_the_cursor(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    tailer = JournaldTailer(_make_group(), store)

    assert tailer.confirm_shipped(_receipt("s=1;i=11"))

    assert store.get_cursor("guard") == "s=1;i=11"


def test_confirm_shipped_ignores_an_empty_cursor(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_cursor("guard", "example.service", "s=1;i=9")
    tailer = JournaldTailer(_make_group(), store)

    assert not tailer.confirm_shipped(_receipt(""))

    assert store.get_cursor("guard") == "s=1;i=9", (
        "an empty cursor must not erase position"
    )


def test_unparseable_records_are_read_again_and_never_advance_the_cursor(
    journal: Journal,
) -> None:
    journal.write("not json", "also not json")

    lines, receipt = journal.read(10)
    again, _ = journal.read(10)

    assert lines == again == ["not json", "also not json"]
    assert receipt.to_position == receipt.from_position == "s=1;i=9", (
        "re-reading beats losing the window"
    )


def test_a_missing_journalctl_says_the_tool_is_missing(journal: Journal) -> None:
    with (
        patch("stormpulse.logging.tailer._JOURNALCTL_BINARY", "/nonexistent/jctl"),
        pytest.raises(ReadFailed) as failed,
    ):
        journal.tailer.read_new_lines(10)

    assert failed.value.reason is ReadFailureReason.TOOL_MISSING
    assert journal.store.get_cursor("guard") == "s=1;i=9"


def test_a_nonzero_exit_says_the_tool_failed_and_carries_no_stderr(
    journal: Journal,
) -> None:
    (journal.root / "fail").touch()

    with pytest.raises(ReadFailed) as failed:
        for _ in range(20):
            journal.tailer.read_new_lines(10)

    assert failed.value.reason is ReadFailureReason.TOOL_FAILED
    assert "unit" not in str(failed.value)
    assert journal.store.get_cursor("guard") == "s=1;i=9"


def test_a_seed_that_cannot_run_says_so_and_stays_unseeded(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    tailer = JournaldTailer(_make_group(), store)

    with (
        _popen(stderr="Failed to open journal", rc=1),
        pytest.raises(ReadFailed) as failed,
    ):
        tailer.read_new_lines(10)

    assert failed.value.reason is ReadFailureReason.TOOL_FAILED
    assert store.get_cursor("guard") is None


def test_the_unit_is_passed_to_journalctl(journal: Journal) -> None:
    journal.tailer.read_new_lines(10)

    argv = journal.spawns()[0]["args"]
    assert argv[argv.index("--unit") + 1] == "example.service"


def test_confirm_shipped_refuses_another_groups_or_units_cursor(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    store.set_cursor("guard", "example.service", "s=1;i=9")
    tailer = JournaldTailer(_make_group(), store)

    assert not tailer.confirm_shipped(
        Receipt("other", "example.service", None, "", "s=1;i=11")
    )
    assert not tailer.confirm_shipped(
        Receipt("guard", "other.service", None, "", "s=1;i=11")
    )
    assert store.get_cursor("guard") == "s=1;i=9"


def test_an_exit_is_seen_even_when_output_closes_first() -> None:
    """Output ends a moment before the exit can be collected: still an exit, with its code."""
    pipe = FollowPipe(["sh", "-c", "exec 1>&-; sleep 0.3; exit 3"])
    try:
        deadline = time.monotonic() + 5
        while not pipe.ended and time.monotonic() < deadline:
            pipe.lines(10, 0.05)
        assert pipe.ended
        assert pipe.exit_code() == 3
    finally:
        pipe.close()
