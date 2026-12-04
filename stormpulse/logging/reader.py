"""What a log group's reader owes the shipper and the log loop."""

from __future__ import annotations

from collections.abc import Collection
from typing import Protocol

from stormpulse.logging.receipt import Receipt


class LogReader(Protocol):
    """One log source, read from a worker thread; checkpointed only on ACK.

    A read that cannot run raises ``ReadFailed`` with a closed reason; nothing
    else escapes it. Only ``confirm_shipped`` and ``skip_filtered`` move the
    checkpoint, and every class defining them runs the cursor-contract suite.
    """

    @property
    def reads_ahead(self) -> bool:
        """True when it reads past its receipts by design, so the loop never holds it."""

    def read_new_lines(
        self, max_lines: int, pending: Collection[Receipt] | None = None
    ) -> tuple[list[str], Receipt]:
        """Up to ``max_lines`` new lines and their receipt; ``[]`` when nothing is new.
        ``pending``: receipts awaiting ACK, for a reader that gates on them."""

    def confirm_shipped(self, receipt: Receipt) -> bool:
        """Move the checkpoint for an ACKed receipt; False when it refuses it."""

    def skip_filtered(
        self, receipt: Receipt, pending: Collection[Receipt] | None
    ) -> bool:
        """Consume a wholly filtered read without the wire; False when it holds it."""
