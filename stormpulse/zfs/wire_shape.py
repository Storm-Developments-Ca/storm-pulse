"""The declared shape of the zfs state blob (CORE-008), derived from the live classes."""

from __future__ import annotations

from typing import Any

from stormpulse.protocol import dataclass_wire_shape
from stormpulse.zfs.state import ZfsState

ROOT = "ZfsState"


def zfs_wire_shape() -> dict[str, Any]:
    """The root class name plus every class reachable from it, fields and nesting."""
    return {"root": ROOT, "classes": dataclass_wire_shape(ZfsState)}
