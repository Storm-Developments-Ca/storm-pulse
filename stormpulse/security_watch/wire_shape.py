"""The declared shape of the security_watch state blob (CORE-008), derived from the live class."""

from __future__ import annotations

from typing import Any

from stormpulse.protocol import dataclass_wire_shape
from stormpulse.security_watch.state import SecurityWatchState

ROOT = "SecurityWatchState"


def security_watch_wire_shape() -> dict[str, Any]:
    """The root class name plus every class reachable from it."""
    return {"root": ROOT, "classes": dataclass_wire_shape(SecurityWatchState)}
