"""Synchronous file tailer.

Reads new lines from the last-recorded byte position; rotation detected by
inode comparison. Caller runs this in a thread via ``asyncio.to_thread``.

Position is NOT advanced until the caller confirms the batch shipped - this
is the at-least-once delivery guarantee across restarts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import subprocess
import threading
from collections.abc import Callable, Collection

from stormpulse.config import LogGroupConfig
from stormpulse.logging.follow import FollowPipe
from stormpulse.logging.outcome import ReadFailed
from stormpulse.logging.positions import LogPositionStore
from stormpulse.logging.receipt import FileGeneration, Receipt, holds_back
from stormpulse.protocol.reasons import ReadFailureReason

logger = logging.getLogger(__name__)

MAX_LINES_PER_INTERVAL = 1000

_JOURNALCTL_BINARY = "journalctl"
_JOURNALCTL_TIMEOUT_SECONDS = 15
# Bytes of a file's head that name its generation alongside the inode.
_HEAD_BYTES = 4096


def is_own(receipt: Receipt, group: LogGroupConfig, source: str) -> bool:
    """True when ``receipt`` was issued for this group's current source."""
    return receipt.group == group.name and receipt.source == source


def consume_filtered(
    confirm: Callable[[Receipt], bool],
    receipt: Receipt,
    pending: Collection[Receipt] | None,
) -> bool:
    """Pull tailers: checkpoint a wholly filtered read unless a pending one may hold matches below it.

    Held while ``pending`` is unknown (None) or any receipt in it may carry
    matches below this read's end: their ACK, not this, moves past them.
    """
    if pending is None or any(holds_back(p, receipt) for p in pending):
        return False
    return confirm(receipt)


def _generation(fd: int, inode: int, upto: int) -> FileGeneration:
    """The generation of open file ``fd``: its inode and its first ``upto`` bytes (capped)."""
    head = os.pread(fd, min(_HEAD_BYTES, upto), 0)
    digest = hashlib.blake2b(head, digest_size=16).digest()
    return FileGeneration(inode, len(head), digest)


def _holds(fd: int, st: os.stat_result, gen: FileGeneration) -> bool:
    """True when open file ``fd`` (stat ``st``) is still generation ``gen``."""
    return _generation(fd, st.st_ino, gen.head_len) == gen


class LogTailer:
    """Tail a single log file with persisted position and rotation detection."""

    # A pull read: the log loop holds it while its batch is in flight.
    reads_ahead = False

    def __init__(self, group: LogGroupConfig, position_store: LogPositionStore) -> None:
        self._group = group
        self._store = position_store

    def _receipt(
        self, generation: FileGeneration | None, start: int, end: int
    ) -> Receipt:
        return Receipt(
            self._group.name, str(self._group.source_path), generation, start, end
        )

    def read_new_lines(
        self, max_lines: int, pending: Collection[Receipt] | None = None
    ) -> tuple[list[str], Receipt]:
        """Read up to ``max_lines`` new lines; return them and the read's receipt.

        The receipt's range runs from the start offset to just past the last
        line read; its generation names the file read. Nothing is stored until
        ``confirm_shipped`` is handed that receipt after the batch is ACKed.
        Raises ``ReadFailed`` when the file is missing or the OS refuses the read.
        """
        path = self._group.source_path
        capped = min(max_lines, MAX_LINES_PER_INTERVAL)
        lines: list[str] = []
        start = 0
        try:
            # Start, read and generation all from one descriptor: a rename
            # between two opens would pair one file's offset with another.
            with open(path, "rb") as f:
                st = os.fstat(f.fileno())
                start = self._resume_point(f.fileno(), st)
                f.seek(start)
                while len(lines) < capped and (raw := f.readline()):
                    lines.append(raw.decode("utf-8", errors="replace"))
                end = f.tell()
                generation = _generation(f.fileno(), st.st_ino, end)
        except FileNotFoundError:
            raise ReadFailed(ReadFailureReason.SOURCE_MISSING) from None
        except OSError as exc:
            logger.warning("Failed reading %s: %s", path, exc)
            raise ReadFailed(ReadFailureReason.READ_ERROR) from None
        return (lines, self._receipt(generation, start, end))

    def _resume_point(self, fd: int, st: os.stat_result) -> int:
        """The stored offset if it belongs to open file ``fd``'s generation, else 0.

        Another inode, a file shorter than the offset, or a head that no longer
        matches the stored one (copytruncate, regrown) is a new generation. A row
        stored without a head trusts its offset.
        """
        cp = self._store.checkpoint(self._group.name)
        if cp.inode is not None and cp.inode != st.st_ino:
            logger.info(
                "Log rotation detected for group %s (inode %s -> %s)",
                self._group.name,
                cp.inode,
                st.st_ino,
            )
            return 0
        held = cp.generation is None or _holds(fd, st, cp.generation)
        return cp.position if held and cp.position <= st.st_size else 0

    def confirm_shipped(self, receipt: Receipt) -> bool:
        """Store the receipt's end if the file still holds the generation it read.

        Refused (False): another group or source, an inode the path no longer
        names, a shorter file, a rewritten head, or a range that does not cover
        the checkpoint (a late or duplicate ACK ends at or before it; one past
        it would skip an unconfirmed gap).
        """
        owned = self._own_range(receipt)
        if owned is None:
            return False
        gen, start, end = owned
        base = self._base_for(gen, end)
        if base is None or not start <= base < end:
            return False
        self._store.set(
            self._group.name, str(self._group.source_path), end, gen.inode, head=gen
        )
        return True

    def skip_filtered(
        self, receipt: Receipt, pending: Collection[Receipt] | None
    ) -> bool:
        """Consume a wholly filtered read; see ``consume_filtered``."""
        return consume_filtered(self.confirm_shipped, receipt, pending)

    def _own_range(self, receipt: Receipt) -> tuple[FileGeneration, int, int] | None:
        """The receipt's generation and byte range, or None if this tailer never issued it."""
        gen, start, end = receipt.generation, receipt.from_position, receipt.to_position
        if not is_own(receipt, self._group, str(self._group.source_path)):
            return None
        if gen is None or not isinstance(start, int) or not isinstance(end, int):
            return None
        return gen, start, end

    def _base_for(self, gen: FileGeneration, end: int) -> int | None:
        """The checkpoint a receipt of ``gen`` must cover.

        None if the path left ``gen`` or is short of ``end``.
        """
        try:
            with open(self._group.source_path, "rb") as f:
                st = os.fstat(f.fileno())
                if not _holds(f.fileno(), st, gen) or st.st_size < end:
                    return None
                return self._resume_point(f.fileno(), st)
        except OSError:
            return None


class JournaldTailer:
    """Tail a systemd unit's journal through one ``journalctl --follow``.

    The position is the journal's own cursor, so no offset or rotation to
    track. Starting journalctl can cost seconds on a big journal, so one stays
    open and each read takes a batch from it; it restarts at the checkpoint
    whenever the checkpoint is not where the stream stands. Run via
    ``asyncio.to_thread``.
    """

    # A pull read: the log loop holds it while its batch is in flight.
    reads_ahead = False

    # How long a read waits for a first record before saying nothing is new.
    _EMPTY_WAIT_SECONDS = 0.5

    def __init__(self, group: LogGroupConfig, position_store: LogPositionStore) -> None:
        self._group = group
        self._store = position_store
        self._follow: FollowPipe | None = None
        # The cursor the open stream has delivered up to; None: not trusted.
        self._at: str | None = None
        # Read (log worker) and close (shutdown) run in different threads.
        self._lock = threading.Lock()

    def _argv(self, args: list[str]) -> list[str]:
        return [
            _JOURNALCTL_BINARY,
            "--unit",
            self._group.unit,
            "--output",
            "json",
            "--no-pager",
            *args,
        ]

    def _spawn(self, args: list[str]) -> subprocess.Popen[str]:
        """One journalctl, its output piped; ``ReadFailed`` when the binary is missing."""
        try:
            return subprocess.Popen(
                self._argv(args),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                shell=False,
            )
        except FileNotFoundError:
            logger.warning(
                "journalctl not found for group %s; journald groups need systemd",
                self._group.name,
            )
            raise ReadFailed(ReadFailureReason.TOOL_MISSING) from None

    def _records(self, args: list[str], limit: int) -> list[str]:
        """Up to ``limit`` records from one journalctl run, taken as it prints them
        and stopped there, so a read costs one batch however deep the backlog.
        ``ReadFailed`` when journalctl cannot run, fails, or times out with nothing.
        A kill, ours at the cap or the deadline's, keeps what was read: the
        receipt ends at the last record taken."""
        proc = self._spawn(args)
        timed_out = threading.Event()

        def expire() -> None:
            timed_out.set()
            proc.kill()

        killer = threading.Timer(_JOURNALCTL_TIMEOUT_SECONDS, expire)
        records: list[str] = []
        with proc:
            assert proc.stdout is not None and proc.stderr is not None
            killer.start()
            for line in proc.stdout:
                if line.strip():
                    records.append(line.rstrip("\n"))
                if len(records) >= limit:
                    break
            killer.cancel()
            proc.kill()  # the rest of the backlog is the next read's; a no-op once exited
            error = proc.stderr.readline().strip()[:200]
        if timed_out.is_set():
            logger.warning(
                "journalctl timed out for group %s after %d record(s)",
                self._group.name,
                len(records),
            )
            if not records:
                raise ReadFailed(ReadFailureReason.READ_TIMED_OUT)
        elif proc.returncode not in (0, -signal.SIGKILL):
            logger.warning(
                "journalctl failed for group %s (exit %d): %s",
                self._group.name,
                proc.returncode,
                error,
            )
            raise ReadFailed(ReadFailureReason.TOOL_FAILED)
        return records

    @staticmethod
    def _cursor_of(record_line: str) -> str:
        """The ``__CURSOR`` of one JSON record, or '' if it has none."""
        try:
            record = json.loads(record_line)
        except (ValueError, TypeError):
            return ""
        if not isinstance(record, dict):
            return ""
        cursor = record.get("__CURSOR")
        return cursor if isinstance(cursor, str) else ""

    def _receipt(self, from_cursor: str, to_cursor: str) -> Receipt:
        return Receipt(self._group.name, self._group.unit, None, from_cursor, to_cursor)

    def _seed(self) -> None:
        """Store the newest record's cursor; an empty journal stays unseeded, retried
        next interval. A seed that cannot run raises ``ReadFailed``."""
        seed = self._records(["--lines", "1"], 1)
        cursor = self._cursor_of(seed[-1]) if seed else ""
        if cursor:
            self._store.set_cursor(self._group.name, self._group.unit, cursor)

    def read_new_lines(
        self, max_lines: int, pending: Collection[Receipt] | None = None
    ) -> tuple[list[str], Receipt]:
        """Return up to ``max_lines`` JSON records after the cursor, and their receipt.

        The receipt ends at the last record taken, so a backlog drains over
        intervals; ``--lines`` with ``--after-cursor`` would keep the NEWEST n and
        drop the oldest. With no cursor yet, seed from the newest record, ship nothing.
        """
        stored = self._store.get_cursor(self._group.name)
        if stored is None:
            self._seed()
            return ([], self._receipt("", ""))

        follow = self._following(stored)
        taken = follow.lines(
            min(max_lines, MAX_LINES_PER_INTERVAL), self._EMPTY_WAIT_SECONDS
        )
        if not taken:
            self._check_alive(follow)
            return ([], self._receipt(stored, stored))

        to_cursor = ""
        for record_line in reversed(taken):
            to_cursor = self._cursor_of(record_line)
            if to_cursor:
                break
        if not to_cursor:
            # No cursor to advance to, so the position stays and the stream is
            # no longer trusted: re-reading is the failure, losing the window is not.
            self._at = None
            return (taken, self._receipt(stored, stored))
        self._at = to_cursor
        return (taken, self._receipt(stored, to_cursor))

    def _following(self, stored: str) -> FollowPipe:
        """The open stream when it stands at ``stored``, else a new one from there.

        They differ when a batch was never acknowledged or the stream ended.
        """
        with self._lock:
            if self._follow is not None and self._at == stored:
                return self._follow
            self._close()
            try:
                # --follow alone prints the current boot only (systemd 261), which
                # would skip what a unit wrote between the checkpoint and a reboot.
                self._follow = FollowPipe(
                    self._argv(["--follow", "--boot=all", "--after-cursor", stored])
                )
            except FileNotFoundError:
                logger.warning(
                    "journalctl not found for group %s; journald groups need systemd",
                    self._group.name,
                )
                raise ReadFailed(ReadFailureReason.TOOL_MISSING) from None
            except OSError as exc:
                logger.warning(
                    "journalctl could not start for group %s: %s",
                    self._group.name,
                    exc,
                )
                raise ReadFailed(ReadFailureReason.READ_ERROR) from None
            self._at = stored
            return self._follow

    def _check_alive(self, follow: FollowPipe) -> None:
        """An ended stream is dropped and the read fails, so the loss is reported.

        The next read starts a new journalctl at the checkpoint. A follow never
        ends on its own, so any exit, a signal included, is a failure.
        """
        if not follow.ended:
            return
        code = follow.exit_code()
        with self._lock:
            self._close()
        if code is None:
            logger.warning(
                "journalctl output could not be read for group %s; ended it",
                self._group.name,
            )
            raise ReadFailed(ReadFailureReason.READ_ERROR)
        logger.warning(
            "journalctl ended for group %s (exit %d)", self._group.name, code
        )
        raise ReadFailed(ReadFailureReason.TOOL_FAILED)

    def _close(self) -> None:
        if self._follow is not None:
            self._follow.close()
        self._follow = None
        self._at = None

    def close(self) -> None:
        """End journalctl. Called on agent shutdown."""
        with self._lock:
            self._close()

    def buffered_bytes(self) -> int:
        """Bytes read from journalctl and not yet handed out."""
        follow = self._follow
        return follow.buffered_bytes() if follow is not None else 0

    def confirm_shipped(self, receipt: Receipt) -> bool:
        """Store the receipt's end cursor; refuse an empty one or another unit's."""
        cursor = receipt.to_position
        if not is_own(receipt, self._group, self._group.unit):
            return False
        if not isinstance(cursor, str) or not cursor:
            return False
        self._store.set_cursor(self._group.name, self._group.unit, cursor)
        return True

    def skip_filtered(
        self, receipt: Receipt, pending: Collection[Receipt] | None
    ) -> bool:
        """Consume a wholly filtered read; see ``consume_filtered``."""
        return consume_filtered(self.confirm_shipped, receipt, pending)
