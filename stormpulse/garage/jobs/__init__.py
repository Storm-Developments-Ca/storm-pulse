"""Garage's long-running job handlers, one module per ``mode="job"`` command;
each exports a ``make_*_handler`` factory that ``garage/commands/jobs.py`` consumes."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from stormpulse.garage import admin_api
from stormpulse.protocol import FailureReason


class RollbackStatus(StrEnum):
    """How far a failed job's reverse-order cleanup got; ``rollback_status`` on the wire."""

    COMPLETE = "complete"
    PARTIAL = "partial"
    NOT_REQUIRED = "not_required"


def key_left_by_name(name: str) -> list[dict[str, str]]:
    """``manual_cleanup_required`` for a key that may exist with no id known: a
    CreateKey that timed out (CORE-017 d4) or answered without one."""
    return [{"type": "key_unknown_id", "name": name}]


@dataclass(frozen=True, slots=True)
class CreateKeyMiss:
    """Why a CreateKey brought back no key, and what it may have left behind."""

    reason: FailureReason
    rollback_status: RollbackStatus
    cleanup: list[dict[str, str]]

    def extras(self) -> dict[str, Any]:
        return {
            "rollback_status": self.rollback_status.value,
            "manual_cleanup_required": self.cleanup,
        }


def create_key_miss(err: str, name: str, failed: FailureReason) -> CreateKeyMiss:
    """A CreateKey that timed out may have made the key: unknown, named by the
    name it asked for, never ``not_required`` (CORE-017 d4). Else ``failed``."""
    if admin_api.is_timed_out(err):
        left = key_left_by_name(name)
        return CreateKeyMiss(
            FailureReason.OUTCOME_UNKNOWN, RollbackStatus.PARTIAL, left
        )
    return CreateKeyMiss(failed, RollbackStatus.NOT_REQUIRED, [])


def final_reason(reason: FailureReason, rollback: RollbackStatus) -> FailureReason:
    """A partial rollback reports ``rollback_failed``; unknown outranks it, since
    the key it would roll back may not exist at all."""
    if rollback == RollbackStatus.PARTIAL and reason != FailureReason.OUTCOME_UNKNOWN:
        return FailureReason.ROLLBACK_FAILED
    return reason
