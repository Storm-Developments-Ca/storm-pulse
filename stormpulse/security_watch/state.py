"""The state blob: the open hour's running counts and nothing else. No
address and no username: those leave only in the declared events."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from stormpulse.integrations import Freshness


@dataclass(frozen=True, slots=True)
class SecurityWatchState:
    """The open hour (UTC, ISO-8601) and what it has counted so far."""

    hour_started_at: str
    failed_attempts: int
    accepted_logins: int
    # Off the blob: the push envelope carries when this was read (CORE-011 d5).
    read: Freshness = field(default=Freshness(), metadata={"wire": False})

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("read")
        return d

    def freshness(self) -> Freshness:
        return self.read

    def summary(self) -> str:
        return (
            f"{self.accepted_logins} accepted, {self.failed_attempts} failed this hour"
        )
