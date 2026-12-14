"""A job as the manager holds it and how it ends (CORE-017 d1): the accepted
job and its limits, the handler's ``JobOutcome``, the manager's ``JobEnd``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from stormpulse.protocol import (
    Ending,
    Envelope,
    FailureReason,
    ResultError,
    TransferStats,
)


class ProgressCallback(Protocol):
    """(stage, current, total, message, *, transfer=None, ...) -> awaitable.

    Stage is ``"running"`` or ``"finalizing"``; the manager opens each attempt with
    ``"starting"`` (CORE-017 d3) and a handler's own ``"starting"`` goes out as
    ``"running"``. ``object`` and ``step`` say what the handler is changing and
    where it got to, kept for an unknown ending. Keyword-only: a Protocol."""

    async def __call__(
        self,
        stage: str,
        current: int,
        total: int | None,
        message: str,
        *,
        transfer: TransferStats | None = None,
        bytes_freed: int | None = None,
        object: str | None = None,
        step: str | None = None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class JobOutcome:
    """A handler's result body; the manager adds wire identity and ``duration_ms``.
    ``extras`` ride under ``result``, shaped by ``CommandSpec.result``. ``error_code``
    (an adapter's word) and ``upstream_code`` (exit or Garage code) are the finer
    error; absent, reason and stderr become the ``ResultError``. ``retry_after_s``
    asks to run again within the command's window (CORE-012); never on success."""

    success: bool
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    failure_reason: FailureReason | None = None
    extras: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    upstream_code: str | None = None
    retry_after_s: int | None = None

    def __post_init__(self) -> None:
        if self.retry_after_s is None:
            return
        if self.success:
            raise ValueError("JobOutcome: a success cannot ask to run again")
        if type(self.retry_after_s) is not int or self.retry_after_s < 1:
            raise ValueError(
                f"JobOutcome: retry_after_s must be a whole number of seconds >= 1, "
                f"got {self.retry_after_s!r}"
            )

    @classmethod
    def cut(
        cls, said: str, reason: FailureReason = FailureReason.OUTCOME_UNKNOWN
    ) -> JobOutcome:
        """A failure the manager states for a handler that could not (a cut, a crash)."""
        return cls(success=False, exit_code=-1, stderr=said, failure_reason=reason)

    def finer_error(self) -> ResultError | None:
        """The ``ResultError`` a handler parsed, or None for the derived default."""
        if self.success or (self.error_code is None and self.upstream_code is None):
            return None
        return ResultError(
            code=self.error_code or str(self.failure_reason or "unspecified"),
            http_status=None,
            upstream_code=self.upstream_code,
            message=self.stderr,
        )


@dataclass(frozen=True, slots=True)
class JobEnd:
    """The one outcome the manager owns for a job (CORE-017 d1); a handler returns
    a ``JobOutcome`` and never builds this. ``object`` and ``step`` are the last
    the handler reported; their absence proves nothing (d3)."""

    ending: Ending
    object: str | None = None
    step: str | None = None

    @classmethod
    def of(cls, outcome: JobOutcome, object: str | None, step: str | None) -> JobEnd:
        """A handler's own result: ``outcome_unknown`` is unknown, else its success."""
        if outcome.failure_reason == FailureReason.OUTCOME_UNKNOWN:
            return cls(Ending.UNKNOWN, object, step)
        return cls(Ending.CONFIRMED if outcome.success else Ending.FAILED)


@dataclass(slots=True)
class Attempts:
    """A started job's run so far: what its handler last said it was changing and
    where (d1); the attempts begun, their work time, the jobs live at the last."""

    object: str | None = None
    step: str | None = None
    count: int = 0
    work_ms: int = 0
    concurrent: int = 0
    last: JobOutcome | None = None  # the latest attempt's own outcome

    def unknown(self) -> JobEnd:
        return JobEnd(Ending.UNKNOWN, self.object, self.step)


JobHandler = Callable[[ProgressCallback], Awaitable[JobOutcome]]
"""A long-running command body: given a progress callback, returns a
``JobOutcome``; never builds or sends envelopes itself."""


@dataclass(frozen=True, slots=True)
class JobLimits:
    """A job's clock: the envelope's signed ``ts`` starts ``queue_expiry_s``
    (d2); ``timeout_s`` cuts each attempt, None uncut, failed if read-only (d4)."""

    signed_ts: datetime | None = None
    timeout_s: int | None = None
    queue_expiry_s: int | None = None
    read_only: bool = False


@dataclass(frozen=True, slots=True)
class AcceptedJob:
    """One accepted job: its wire identity and what runs it, built once in start()."""

    request_id: str
    command: str
    group: str
    handler: JobHandler
    on_success: Callable[[], Awaitable[None]] | None = None
    params: dict[str, Any] | None = None
    retry_window_s: int | None = None
    limits: JobLimits = JobLimits()
    target: str | None = None  # the object its params name, read if it ends unknown

    def expired(self) -> bool:
        """Whether the job sat queued past its limit, by the clock the age check trusts."""
        limits = self.limits
        if limits.queue_expiry_s is None or limits.signed_ts is None:
            return False
        age_s = (datetime.now(UTC) - limits.signed_ts).total_seconds()
        return age_s > limits.queue_expiry_s


SendCallback = Callable[[Envelope], Awaitable[None]]
"""How the manager puts a message on the wire."""

ObjectReader = Callable[[str, str], Awaitable[dict[str, Any] | None]]
"""(command, object) -> what Garage holds for it, or None unread (CORE-017 d6)."""
