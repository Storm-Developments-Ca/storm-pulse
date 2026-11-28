"""Coordinate reading, parsing, batching, and shipping for one log group."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from stormpulse.config import LogGroupConfig
from stormpulse.logging.docker_tailer import DockerTailer, StreamingDockerTailer
from stormpulse.logging.parsers import PARSERS
from stormpulse.logging.receipt import Receipt
from stormpulse.logging.tailer import JournaldTailer, LogTailer

logger = logging.getLogger(__name__)

# ``(key_id, bucket-name) -> bucket_id``. A bare callable because logging may
# not import garage; the agent layer builds and passes the resolver in.
BucketIdResolver = Callable[[str, str], str]

# Only this parser's lines carry the key_id the resolver needs beside the
# bucket name; other parsers leave bucket_id off the wire entirely.
_BUCKET_ID_PARSER = "garage_s3"

# How often a group with nothing to ship says so, so the control plane can tell
# a quiet source from a pipeline that stopped.
IDLE_BEAT_SECONDS = 3600.0

AnyTailer = LogTailer | DockerTailer | StreamingDockerTailer | JournaldTailer


@dataclass(frozen=True, slots=True)
class Batch:
    """A batch of parsed log entries ready to ship."""

    lines: list[dict[str, Any]]
    dropped: int
    receipt: Receipt
    # The read filled its cap, so the source likely holds more: the loop reads
    # again on this batch's ACK instead of sleeping the interval.
    more: bool = False
    # An idle beat: the read reached its source and found nothing to ship. It
    # carries no range, so it is sent untracked and its ACK confirms nothing.
    idle: bool = False

    @property
    def from_position(self) -> int | str:
        return self.receipt.from_position

    @property
    def to_position(self) -> int | str:
        return self.receipt.to_position


class LogShipper:
    """Pull lines from a tailer, filter, parse, and batch for shipping."""

    def __init__(
        self,
        group: LogGroupConfig,
        tailer: AnyTailer,
    ) -> None:
        self._group = group
        self._tailer = tailer
        parser = PARSERS.get(group.parser)
        if parser is None:
            raise ValueError(f"Unknown parser: {group.parser!r}")
        self._parser: Callable[[str], dict[str, Any] | None] = parser
        self._last_batch = (
            time.monotonic()
        )  # a real batch or a beat, whichever was last

    @property
    def group_name(self) -> str:
        return self._group.name

    @property
    def parser_name(self) -> str:
        return self._group.parser

    @property
    def tailer(self) -> AnyTailer:
        return self._tailer

    @property
    def ship_interval_seconds(self) -> float:
        return self._group.ship_interval_seconds

    def collect_batch(
        self,
        bucket_id_resolver: BucketIdResolver | None = None,
        *,
        pending: Collection[Receipt] | None = None,
    ) -> Batch | None:
        """Read, filter and parse new lines from a worker thread.

        Return None when no lines match (an idle beat once every
        ``IDLE_BEAT_SECONDS`` instead), or an empty batch with a drop count when
        every matching line fails parsing. The current-state resolver maps
        (key_id, bucket name) to bucket_id for garage_s3; unresolved IDs are empty.
        ``pending``: receipts awaiting ACK; the tailer gates.
        """
        raw_lines, receipt = self._tailer.read_new_lines(
            self._group.max_lines_per_batch, pending
        )
        if not raw_lines:
            return self._idle_beat(receipt)
        filter_substr = self._group.filter_contains
        matched = [line for line in raw_lines if filter_substr in line]
        # Nothing matched the filter - not our business, nothing to ship.
        if not matched:
            self._skip_filtered(receipt, pending)
            return self._idle_beat(receipt)
        parsed, dropped = self._parse(matched, bucket_id_resolver)
        more = len(raw_lines) >= self._group.max_lines_per_batch
        self._last_batch = time.monotonic()
        return Batch(parsed, dropped, receipt, more=more)

    def _idle_beat(self, receipt: Receipt) -> Batch | None:
        """An empty batch when a beat is due and the read reached its source.

        A read that failed (source gone, tool missing) never beats: silence is
        then the truth, and the control plane reads the stream as dead.
        """
        now = time.monotonic()
        if now - self._last_batch < IDLE_BEAT_SECONDS:
            return None
        if not getattr(self._tailer, "read_ok", False):
            return None
        self._last_batch = now
        return Batch([], 0, receipt, idle=True)

    def _parse(
        self, lines: list[str], bucket_id_resolver: BucketIdResolver | None
    ) -> tuple[list[dict[str, Any]], int]:
        """Parse matched lines; return the entries and how many failed to parse."""
        stamp_bucket_id = self._group.parser == _BUCKET_ID_PARSER
        parsed: list[dict[str, Any]] = []
        for line in lines:
            entry = self._parser(line)
            if entry is None:
                continue
            if stamp_bucket_id:
                entry["bucket_id"] = (
                    bucket_id_resolver(entry.get("key_id", ""), entry.get("bucket", ""))
                    if bucket_id_resolver is not None
                    else ""
                )
            parsed.append(entry)
        return parsed, len(lines) - len(parsed)

    def _skip_filtered(
        self, receipt: Receipt, pending: Collection[Receipt] | None
    ) -> None:
        """Checkpoint a wholly filtered read locally; no wire, no empty batch."""
        if self._tailer.skip_filtered(receipt, pending):
            logger.debug(
                "Filtered range consumed for group %s to %s",
                self._group.name,
                receipt.to_position,
            )

    def confirm(self, receipt: Receipt) -> bool:
        """Hand an ACKed receipt to this group's own tailer; False when it refuses."""
        if self._tailer.confirm_shipped(receipt):
            return True
        logger.info(
            "Refused log receipt for group %s (issued for %s at %s)",
            self._group.name,
            receipt.group,
            receipt.source,
        )
        return False
