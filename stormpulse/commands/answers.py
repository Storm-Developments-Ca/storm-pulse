"""How a job's ending reaches the wire and the record (CORE-017 d1, d4, d5):
one terminal answer per job, its ``job_result`` event, and the read that
settles an unknown one."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from stormpulse import events
from stormpulse.commands.outcome import (
    AcceptedJob,
    Attempts,
    JobEnd,
    JobOutcome,
    ObjectReader,
    ProgressCallback,
)
from stormpulse.commands.session import SessionLink
from stormpulse.protocol import (
    CancelReason,
    CommandCancelledPayload,
    CommandProgressPayload,
    CommandResultPayload,
    CommandSettledPayload,
    Ending,
    FailureReason,
    TransferStats,
    make,
)

logger = logging.getLogger(__name__)

_JOB_RESULT_FIELDS = frozenset(
    {
        "command",
        "status",
        "failure_reason",
        "error",
        "duration_ms",
        "concurrent",
        "bucket_id",
        "quota_pending",
        "quota_running",
        "quota_rejected",
        "params",
        "attempts",
        "retries_exhausted",
        "outcome",
    }
)
JOB_RESULT = "job_result"
# CORE-017 binds Garage alone: other groups' shutdown answers stay as they were.
KNOWN_OUTCOME_GROUPS = frozenset({"garage"})
_PARAM_CONTEXT_MAX_CHARS = 100
events.declare_event("jobs", JOB_RESULT, _JOB_RESULT_FIELDS)


def _param_context(params: dict[str, Any] | None) -> dict[str, Any]:
    """A job's small params as wide-event context, so a quota event says which
    quota it set. Values past the cap (a caddy tenants manifest) and keys a typed
    field already carries are dropped: one nested ``params`` field, no bloat."""
    if not params:
        return {}
    return {
        key: value
        for key, value in params.items()
        if key not in _JOB_RESULT_FIELDS | events.ENVELOPE_FIELDS
        and len(str(value)) <= _PARAM_CONTEXT_MAX_CHARS
    }


class JobAnswers:
    """Every frame a job sends after acceptance. ``answered`` names the jobs whose
    terminal answer is out; nothing follows it but ``command.settled``."""

    def __init__(
        self,
        agent_id: str,
        link: SessionLink,
        read_object: ObjectReader | None,
        closing: Callable[[], bool],
    ) -> None:
        self._agent_id = agent_id
        self._link = link
        # Settles an unknown ending (d4); unwired, ``state`` goes out null.
        self._read_object = read_object
        self._closing = closing
        self.answered: set[str] = set()

    async def cancel(
        self, job: AcceptedJob, reason: CancelReason, concurrent: int
    ) -> None:
        """Answer a job that never ran: its event, then ``command.cancelled``."""
        expired = reason is CancelReason.EXPIRED_IN_QUEUE
        if expired:
            logger.warning(
                "Job %s (request_id=%s) %s", job.command, job.request_id, reason
            )
        self.emit(
            job,
            JobEnd(Ending.EXPIRED if expired else Ending.NOT_STARTED),
            status="cancelled",
            error=reason,
            duration_ms=0,
            concurrent=concurrent,
            attempts=0,
        )
        self.answered.add(job.request_id)
        payload = CommandCancelledPayload(
            request_id=job.request_id, command=job.command, reason=reason
        )
        await self._link.answer(job.request_id, make(self._agent_id, payload))

    async def shed(
        self,
        request_id: str,
        command: str,
        group: str,
        params: dict[str, Any] | None,
        pressure: dict[str, int],
    ) -> None:
        """A quota job refused at admission: its ``rejected`` event with the
        manager's ``pressure`` (concurrent and quota counts), then the terminal
        ``agent_overloaded`` result. No handler runs."""
        events.emit(
            JOB_RESULT,
            source="jobs",
            command=command,
            command_ref=request_id,
            status="rejected",
            failure_reason=FailureReason.AGENT_OVERLOADED,
            error="quota admission ceiling reached",
            duration_ms=0,
            bucket_id=(params or {}).get("bucket_id", ""),
            params=_param_context(params) or None,
            **pressure,
        )
        result = CommandResultPayload.failed(
            request_id,
            command,
            group,
            FailureReason.AGENT_OVERLOADED,
            "Agent quota admission ceiling reached; retry next tick.",
        )
        await self._link.answer(request_id, make(self._agent_id, result))

    async def finish(
        self, job: AcceptedJob, outcome: JobOutcome, run: Attempts, end: JobEnd
    ) -> None:
        """Send the one terminal result, its event, then the on_success hook."""
        self._record(job, outcome, run, end)
        await self._send_result(job, outcome, run, end)
        if outcome.success:
            await self._after_success(job)

    async def overrun(
        self, job: AcceptedJob, attempt: asyncio.Task[JobOutcome], run: Attempts
    ) -> None:
        """Answer an attempt past its wall clock now, then wait out its last admin
        call and rollback, the caller's permit held so the cap holds (d4)."""
        limit = f"Command '{job.command}' ran past its {job.limits.timeout_s}s limit"
        if job.limits.read_only:
            end = JobEnd(Ending.FAILED)
            cut = JobOutcome.cut(f"{limit}; it changed nothing.", FailureReason.TIMEOUT)
        else:
            end = run.unknown()
            cut = JobOutcome.cut(
                f"{limit} and may have changed Garage; command.settled follows."
            )
        await self.finish(job, cut, run, end)
        late = await attempt
        logger.warning(
            "Job %s (request_id=%s) returned past its limit, success=%s",
            job.command,
            job.request_id,
            late.success,
        )
        if not self._closing():
            await self.settle(job, end)

    async def stopped(
        self, job: AcceptedJob, run: Attempts, reason: CancelReason
    ) -> None:
        """A started job cancelled by shutdown: it may have changed something. A
        Garage job says ``unknown`` (d5); any other keeps ``command.cancelled``."""
        end = run.unknown()
        if job.group not in KNOWN_OUTCOME_GROUPS:
            self.emit(
                job,
                end,
                status="cancelled",
                error=reason,
                duration_ms=run.work_ms,
                concurrent=run.concurrent,
                attempts=run.count,
            )
            self.answered.add(job.request_id)
            payload = CommandCancelledPayload(
                request_id=job.request_id, command=job.command, reason=reason
            )
            await self._link.answer(job.request_id, make(self._agent_id, payload))
            return
        cut = JobOutcome.cut(
            f"Command '{job.command}' was stopped with the agent and may have changed state."
        )
        self._record(job, cut, run, end)
        await self._send_result(job, cut, run, end)

    async def settle(self, job: AcceptedJob, end: JobEnd) -> None:
        """After an unknown ending, read its object and send ``command.settled``
        (d4, d6); a read that cannot run settles with null state."""
        if end.ending is not Ending.UNKNOWN:
            return
        state: dict[str, Any] | None = None
        if self._read_object is not None and end.object is not None:
            try:
                state = await self._read_object(job.command, end.object)
            except Exception as exc:
                logger.error(
                    "Job %s: reading its object failed (%s)",
                    job.request_id,
                    type(exc).__name__,
                )
        payload = CommandSettledPayload(
            request_id=job.request_id,
            command=job.command,
            object=end.object,
            state=state,
        )
        await self._link.send_now(make(self._agent_id, payload))

    @staticmethod
    def emit(job: AcceptedJob, end: JobEnd, **fields: Any) -> None:
        """One ``job_result`` event, its ``outcome`` the manager's word on the end."""
        params = job.params
        events.emit(
            JOB_RESULT,
            source="jobs",
            command=job.command,
            command_ref=job.request_id,
            outcome=end.ending,
            bucket_id=(params or {}).get("bucket_id", ""),
            params=_param_context(params) or None,
            **fields,
        )

    def progress_callback(self, job: AcceptedJob, run: Attempts) -> ProgressCallback:
        """The per-job progress callback: it records ``object`` and ``step`` and
        sends a handler's ``starting`` as ``running``, the manager having
        already opened the attempt (d3)."""

        async def progress(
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
            run.object = object or run.object
            run.step = step or run.step
            stage = "running" if stage == "starting" else stage
            await self.progress(
                job, stage, current, total, message, transfer, bytes_freed
            )

        return progress

    async def progress(
        self,
        job: AcceptedJob,
        stage: str,
        current: int,
        total: int | None,
        message: str,
        transfer: TransferStats | None = None,
        bytes_freed: int | None = None,
    ) -> None:
        """Send one ``command.progress``; a lost send is logged, never raised.
        None follows the terminal result, as from an attempt past its clock."""
        send = self._link.send
        if send is None or self._closing() or job.request_id in self.answered:
            return
        # The one place TransferStats is flattened onto the wire. Its field
        # names ARE the wire names, so it is spread (a test pins the match);
        # non-transfer commands keep the payload's None defaults.
        payload = CommandProgressPayload(
            request_id=job.request_id,
            command=job.command,
            group=job.group,
            stage=stage,
            current=current,
            total=total,
            message=message,
            bytes_freed=bytes_freed,
            **(asdict(transfer) if transfer else {}),
        )
        try:
            await send(make(self._agent_id, payload))
        except Exception:
            # Don't crash the job if a single progress send fails - the
            # job will keep working and hit the next progress event or
            # the terminal result, where send-failure is logged again.
            logger.warning(
                "Failed to send command.progress for %s (stage=%s)",
                job.request_id,
                stage,
            )

    def _record(
        self, job: AcceptedJob, outcome: JobOutcome, run: Attempts, end: JobEnd
    ) -> None:
        """Log the outcome and emit its durable ``job_result`` event."""
        logger.info(
            "Job %s (request_id=%s) finished success=%s attempts=%d duration_ms=%d "
            "concurrent=%d",
            job.command,
            job.request_id,
            outcome.success,
            run.count,
            run.work_ms,
            run.concurrent,
        )
        # The durable record: command.result reaches the dashboard once and
        # evaporates with the relay; this event is what an investigator
        # queries a week later (the evaporated-os_error lesson, 2026-07-03).
        self.emit(
            job,
            end,
            status="success" if outcome.success else "failed",
            failure_reason=outcome.failure_reason,
            error=outcome.stderr if not outcome.success else "",
            duration_ms=run.work_ms,
            concurrent=run.concurrent,
            attempts=run.count,
            retries_exhausted=outcome.retry_after_s is not None or None,
        )

    async def _send_result(
        self, job: AcceptedJob, outcome: JobOutcome, run: Attempts, end: JobEnd
    ) -> None:
        """Send the one ``command.result``; a lost send is logged, never raised."""
        request_id = job.request_id
        payload = CommandResultPayload(
            request_id=request_id,
            command=job.command,
            group=job.group,
            success=outcome.success,
            exit_code=outcome.exit_code,
            stdout=outcome.stdout,
            stderr=outcome.stderr,
            duration_ms=run.work_ms,
            failure_reason=outcome.failure_reason,
            result=outcome.extras or None,
            error=outcome.finer_error(),
            attempts=run.count,
            # The last attempt still asked to run again and was not given one.
            retries_exhausted=outcome.retry_after_s is not None,
            outcome=end.ending,
            object=end.object,
            step=end.step,
        )
        envelope = make(self._agent_id, payload)
        # The outcome is committed before send yields; peer receipt remains uncertain,
        # so it is held for resending until acked (d5).
        self.answered.add(request_id)
        self._link.pending.hold(request_id, envelope)
        send = self._link.send
        if send is None:
            return
        try:
            await send(envelope)
        except Exception as exc:
            # ERROR not WARNING: silent loss of a signed command's terminal
            # result means the dashboard never learns the outcome. That's a
            # real failure, not a transient blip.
            logger.error(
                "Command %s finished, but its result couldn't reach the control plane (%s). "
                "Check the connection and confirm the operation's state before retrying.",
                request_id,
                type(exc).__name__,
            )

    @staticmethod
    async def _after_success(job: AcceptedJob) -> None:
        """Run the on_success hook, if any; a failure is logged, never raised."""
        if job.on_success is None:
            return
        try:
            await job.on_success()
        except Exception as exc:
            # ERROR not WARNING: on_success skipping means post-mutation
            # cleanup (fresh metrics push, state refresh) never happens.
            logger.error(
                "Command %s succeeded, but its state refresh failed (%s). "
                "Run 'stormpulse integration doctor %s' and confirm the resource state.",
                job.request_id,
                type(exc).__name__,
                job.group,
            )
