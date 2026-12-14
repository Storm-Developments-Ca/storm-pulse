"""How the agent binds its one job manager (CORE-017): the session fence (d5), a
job's clocks from its spec (d2, d4), and the read that settles an unknown (d6)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from stormpulse.commands.jobs import JobLimits, JobManager, JobOutcome
from stormpulse.commands.outcome import ObjectReader
from stormpulse.commands.registry import validate_params
from stormpulse.protocol import TransferStats

if TYPE_CHECKING:
    from datetime import datetime

    from stormpulse.agent import Agent
    from stormpulse.config import CommandSpec


async def _unheard(
    stage: str,
    current: int,
    total: int | None,
    message: str,
    *,
    transfer: TransferStats | None = None,
    bytes_freed: int | None = None,
    object: str | None = None,
    step: str | None = None,
) -> None:
    """The read's progress goes nowhere: only its state rides ``command.settled``."""


def object_reader(agent: Agent) -> ObjectReader:
    """Read an unknown job's object through its command's ``settle_by``; None when
    the command names no read, the read is not served here, or it fails."""

    async def read(command: str, obj: str) -> dict[str, Any] | None:
        spec = agent.registry.get(command)
        if spec is None or spec.settle_by is None:
            return None
        name, param, _ = spec.settle_by
        reader = agent.registry.get(name)
        if reader is None or reader.handler is None:
            return None
        handler = reader.handler(validate_params(reader, {param: obj}))
        if handler is None:
            return None
        outcome: JobOutcome = await handler(_unheard)
        return outcome.extras if outcome.success else None

    return read


def live_manager(agent: Agent, epoch: int | None) -> JobManager | None:
    """The one session fence (CORE-017 d5): the manager while ``epoch`` is still
    the live session and admission is open, else None. A result never passes
    here: the manager holds it and resends it through whichever session is live."""
    manager = agent.job_manager
    if (
        manager is None
        or manager.closing
        or epoch is None
        or manager.link.epoch != epoch
    ):
        return None
    return manager


def job_target(cmd_def: CommandSpec, params: dict[str, Any]) -> str | None:
    """The object an unknown end reads, named by the job's own params (d4)."""
    by = cmd_def.settle_by
    return (params.get(by[2]) or None) if by and by[2] else None


def job_limits(cmd_def: CommandSpec, signed_ts: datetime) -> JobLimits:
    """The spec's clocks for one job, its queue limit counted from ``signed_ts``."""
    return JobLimits(
        signed_ts=signed_ts,
        timeout_s=cmd_def.wall_clock_s,
        queue_expiry_s=cmd_def.queue_expiry_s,
        read_only=cmd_def.read_only,
    )
