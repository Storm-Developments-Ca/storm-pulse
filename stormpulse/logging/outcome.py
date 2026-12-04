"""What a log read found: lines (a ``Batch``), nothing to ship (``Empty``), or no read (``Failed``)."""

from __future__ import annotations

from dataclasses import dataclass

from stormpulse.protocol.reasons import ReadFailureReason


class ReadFailed(Exception):
    """Raised by a reader whose read could not run. ``reason`` is from the closed
    list, never stderr text or a path."""

    def __init__(self, reason: ReadFailureReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Empty:
    """The read ran and nothing ships. ``more``: it filled its cap with filtered
    lines and consumed them, so read again now. ``at``: where the read ended, a
    quiet batch's zero-width range; None before a first position (unseeded journald)."""

    more: bool = False
    at: int | str | None = None


@dataclass(frozen=True, slots=True)
class Failed:
    """The read could not run, and why."""

    reason: ReadFailureReason
