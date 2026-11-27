"""The one file security_watch keeps: the journal cursor of the last record it
read, so a restart neither re-sends a login nor skips one. Nothing else is
stored; a cursor names a journal position, not a person."""

from __future__ import annotations

import logging
from pathlib import Path

from stormpulse.init.checks import InitError
from stormpulse.init.files import user_data_dir, write_file

logger = logging.getLogger(__name__)

_FILE_NAME = "security_watch.cursor"


def default_cursor_path() -> Path:
    # Resolved at call time: $HOME can differ between import and use.
    return user_data_dir() / _FILE_NAME


def load_cursor(path: Path) -> str | None:
    """The stored cursor, or None when there is none or it cannot be read."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def save_cursor(path: Path, cursor: str) -> None:
    """Write atomically, owner-only. A failure is logged, never raised: the
    events already left, and the next tick tries again."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_file(path, cursor.encode("utf-8"), 0o600)
    except (OSError, InitError) as exc:
        logger.warning("security_watch cursor not saved: %s", exc)
