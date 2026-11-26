"""Background-task substrate for long-running commands.

Jobs do not survive an agent reconnect: every in-flight task is cancelled and
no terminal ``command.result`` follows. Graceful stop: each gets a
``command.cancelled``; lost socket: the dashboard infers it from the disconnect.
Handler exceptions other than ``CancelledError`` become a failure, ``os_error``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from stormpulse import events
from stormpulse.protocol import (
    CancelReason,
    CommandCancelledPayload,
    CommandProgressPayload,
    CommandResultPayload,
    Envelope,
    FailureReason,
    ResultError,
    TransferStats,
    make,
)

logger = logging.getLogger(__name__)


class JobManagerClosing(Exception):
    """The session is ending and cannot accept another job."""


class ProgressCallback(Protocol):
    """(stage, current, total, message, *, transfer=None) -> awaitable.

    Stage is ``"starting"``, ``"running"`` or ``"finalizing"``; each attempt opens
    with ``"starting"`` and ``current=0`` (CORE-012). ``transfer`` is keyword-only,
    passed only by a job moving bytes; a Protocol because ``Callable`` cannot
    express a keyword-only parameter."""

    async def __call__(
        self,
        stage: str,
        current: int,
        total: int | None,
        message: str,
        *,
        transfer: TransferStats | None = None,
        bytes_freed: int | None = None,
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


JobHandler = Callable[[ProgressCallback], Awaitable[JobOutcome]]

LongRunningFactory = Callable[  # skylos: ignore - published Feature contract type
    [dict[str, Any]], "JobHandler | None"
]
"""Given the validated runtime params, build the ``JobHandler`` for a
long-running command. Returns ``None`` when the command is registered
but cannot be served on this install (e.g. its feature config is
missing). Each Feature publishes a dict of these factories that the
agent composes at bootstrap.
"""
"""A long-running command body.

Receives a progress callback. Returns a ``JobOutcome``. Should not
construct or send envelopes itself.
"""


SendCallback = Callable[[Envelope], Awaitable[None]]
"""How the manager puts a message on the wire."""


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
    }
)
_JOB_RESULT = "job_result"
_PARAM_CONTEXT_MAX_CHARS = 100
events.declare_event("jobs", _JOB_RESULT, _JOB_RESULT_FIELDS)


def _param_context(params: dict[str, Any] | None) -> dict[str, Any]:
    """A job's small params, as wide-event context.

    A quota event should say which quota it set; the params carry that
    story. Values longer than the cap (a caddy tenants manifest) and keys
    a typed field already carries are not repeated, so context rides as
    one nested ``params`` field without bloating the wire.
    """
    if not params:
        return {}
    return {
        key: value
        for key, value in params.items()
        if key not in _JOB_RESULT_FIELDS | events.ENVELOPE_FIELDS
        and len(str(value)) <= _PARAM_CONTEXT_MAX_CHARS
    }


@dataclass(frozen=True, slots=True)
class _Job:
    """One accepted job: its wire identity and what runs it, built once in start()."""

    request_id: str
    command: str
    group: str
    handler: JobHandler
    on_success: Callable[[], Awaitable[None]] | None
    params: dict[str, Any] | None
    retry_window_s: int | None


class _RetryWindow:
    """The span a job's attempts may cover (CORE-012 d3). It opens at the first
    permit, so time queued for one spends none of it; with no declared window it
    grants nothing. ``open`` is idempotent, called by every attempt."""

    def __init__(self, window_s: int | None) -> None:
        self._window_s = window_s
        self._deadline: float | None = None

    def open(self) -> None:
        if self._deadline is None and self._window_s is not None:
            self._deadline = time.monotonic() + self._window_s

    def grants(self, delay_s: int) -> bool:
        """Whether a park of ``delay_s`` still ends inside the window."""
        if self._deadline is None:
            return False
        return delay_s <= self._deadline - time.monotonic()

    def admits(self) -> bool:
        """Whether an attempt may still start: now is at or before the deadline."""
        return self.grants(0)


@dataclass(frozen=True, slots=True)
class _Tally:
    """What a job's attempts add up to at its terminal result. ``retries_exhausted``
    is set when the last attempt still asked to run again and was not given one."""

    attempts: int
    work_ms: int
    concurrent: int
    retries_exhausted: bool


class JobManager:
    """Owns the asyncio.Task for each in-flight long-running command.

    One instance per active WebSocket connection. Recreated on reconnect.
    """

    # Max job bodies (handler + on_success) running at once. Both hit Garage's
    # serialized admin API, which a burst saturates; that API sets the bound, so
    # it is hardcoded. Acceptance stays unbounded, only execution is capped.
    MAX_CONCURRENT_JOBS = 6

    # Cap accepted quota jobs at one execution wave to bound repeated retries.
    # Excess requests receive agent_overloaded and retry on a later tick.
    # Other commands retain their existing admission behavior.
    QUOTA_COMMAND = "garage_bucket_set_quota"

    def __init__(self, agent_id: str, send: SendCallback) -> None:
        self._agent_id = agent_id
        self._send = send
        self._jobs: dict[str, asyncio.Task[None]] = {}
        # request_id -> command, so quota jobs can be counted without parsing
        # task names. Cleaned up wherever ``_jobs`` is (both pop sites + clear).
        self._job_command: dict[str, Any] = {}
        self._sem = asyncio.Semaphore(self.MAX_CONCURRENT_JOBS)
        # Jobs currently holding an execution permit (running the handler/hook),
        # distinct from accepted-but-queued. The gap between this and
        # ``active_count()`` is queue pressure; both ride the metrics push (#3).
        self._running = 0
        # Quota-specific pressure for the metrics jobs block. ``_quota_running``
        # mirrors ``_running`` but only for set_quota jobs; ``_quota_rejected``
        # is cumulative (never reset) so a shed wave stays visible after drain.
        self._quota_running = 0
        self._quota_rejected = 0
        self._terminal_attempts: set[str] = set()
        self._closing = False
        self._shutdown_lock = asyncio.Lock()

    @property
    def closing(self) -> bool:
        return self._closing

    def start(
        self,
        request_id: str,
        command: str,
        group: str,
        handler: JobHandler,
        on_success: Callable[[], Awaitable[None]] | None = None,
        params: dict[str, Any] | None = None,
        retry_window_s: int | None = None,
    ) -> None:
        """Spawn a background task for ``handler``.

        ``on_success`` is awaited after a successful terminal ``command.result``,
        so a post-mutation refresh cannot be overwritten by a stale state push.
        Raises ValueError if ``request_id`` is already running: duplicate
        dispatch is a caller bug, never swallowed."""
        if self._closing:
            raise JobManagerClosing(
                "This connection is closing. Retry after Storm Pulse reconnects."
            )
        if request_id in self._jobs and not self._jobs[request_id].done():
            raise ValueError(f"Job already running: {request_id}")
        logger.info(
            "Starting job %s (request_id=%s, group=%s)",
            command,
            request_id,
            group,
        )
        job = _Job(
            request_id, command, group, handler, on_success, params, retry_window_s
        )
        task = asyncio.create_task(self._run(job), name=f"job:{command}:{request_id}")
        self._jobs[request_id] = task
        self._job_command[request_id] = command
        self._terminal_attempts.discard(request_id)
        task.add_done_callback(
            lambda completed: self._finish_job(request_id, completed)
        )

    def _finish_job(self, request_id: str, task: asyncio.Task[None]) -> None:
        if self._jobs.get(request_id) is not task:
            return
        self._jobs.pop(request_id, None)
        self._job_command.pop(request_id, None)
        self._terminal_attempts.discard(request_id)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error(
                "Job %s stopped before its result could be prepared (%s). "
                "Check the integration and confirm the resource state before retrying.",
                request_id,
                type(error).__name__,
            )

    def is_running(self, request_id: str) -> bool:
        """Return True if a task for ``request_id`` exists and isn't done."""
        task = self._jobs.get(request_id)
        return task is not None and not task.done()

    async def send_now(self, envelope: Envelope) -> bool:
        """Push an envelope to the wire using this connection's send callback.

        Used by the agent to emit one-off results (e.g. a synthetic failure
        when a long-running command has no registered handler). Logs and
        swallows send failures - the caller is in a non-recoverable path.
        """
        try:
            await self._send(envelope)
            return True
        except Exception:
            logger.warning(
                "send_now failed for envelope %s (type=%s)",
                envelope.id,
                envelope.type.value,
                exc_info=True,
            )
            return False

    def active_count(self) -> int:
        """Owned tasks not finished: queued work, execution and follow-up."""
        return sum(1 for t in self._jobs.values() if not t.done())

    def load(self) -> dict[str, int]:
        """Queue-depth snapshot for the metrics push (observability #3).

        ``pending`` is every accepted job not yet done (running + waiting for an
        execution permit); ``running`` is those holding a permit (<=
        ``MAX_CONCURRENT_JOBS``). The gap between them is queue pressure - jobs
        parked on the semaphore. This is where the concurrency cap becomes
        observable: under a burst ``running`` pins at the cap while ``pending``
        climbs past it, instead of the old unbounded stampede.
        """
        return {
            "pending": self.active_count(),
            "running": self._running,
            "quota_pending": self._quota_pending(),
            "quota_running": self._quota_running,
            "quota_rejected": self._quota_rejected,
        }

    def _quota_pending(self) -> int:
        """Accepted, not-yet-done set_quota jobs (running + queued for a permit).

        Gated on ``not task.done()`` (the same done-ness ``active_count`` uses),
        so a quota job cancelled while parked on the semaphore drops out here the
        instant its task is done, even before its stale ``_job_command`` entry is
        reaped - the count never inflates.
        """
        return sum(
            1
            for rid, task in self._jobs.items()
            if not task.done() and self._job_command.get(rid) == self.QUOTA_COMMAND
        )

    def quota_admission_open(self) -> bool:
        """Whether another ``garage_bucket_set_quota`` job may be accepted.

        The ceiling is one full execution wave (``MAX_CONCURRENT_JOBS``). Past
        it, quota jobs are shed rather than queued (see ``QUOTA_COMMAND``).
        Execution is already capped by the semaphore; this caps ACCEPTANCE,
        quota-only.
        """
        return not self._closing and self._quota_pending() < self.MAX_CONCURRENT_JOBS

    def should_shed_quota(self, command: str) -> bool:
        """True when ``command`` is a quota job and the ceiling is reached.

        The whole quota-identity + ceiling decision lives here so the dispatch
        path stays ignorant of both; it just asks and, on True, calls
        ``reject_quota_overloaded``.
        """
        return command == self.QUOTA_COMMAND and not self.quota_admission_open()

    async def reject_quota_overloaded(
        self,
        request_id: str,
        command: str,
        group: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        """Shed a quota job past the admission ceiling.

        Bumps the cumulative rejected counter, emits a queryable ``job_result``
        event carrying current quota pressure (the story an investigator reads a
        week later), and sends the terminal ``agent_overloaded``
        ``command.result`` so the control plane's dispatch fails fast instead of
        waiting on a job that was never accepted. Runs no handler and mutates no
        Garage/quota state - the mismatch is left for a later tick to retry.
        """
        self._quota_rejected += 1
        events.emit(
            _JOB_RESULT,
            source="jobs",
            command=command,
            command_ref=request_id,
            status="rejected",
            failure_reason=FailureReason.AGENT_OVERLOADED,
            error="quota admission ceiling reached",
            duration_ms=0,
            concurrent=len(self._jobs),
            bucket_id=(params or {}).get("bucket_id", ""),
            quota_pending=self._quota_pending(),
            quota_running=self._quota_running,
            quota_rejected=self._quota_rejected,
            params=_param_context(params) or None,
        )
        result = CommandResultPayload.failed(
            request_id,
            command,
            group,
            FailureReason.AGENT_OVERLOADED,
            "Agent quota admission ceiling reached; retry next tick.",
        )
        await self.send_now(make(self._agent_id, result))

    async def shutdown_all(self, reason: CancelReason | None = None) -> None:
        """Close admission and settle every task; only unresolved jobs get cancellation.

        A result send may already have written before yielding. Once attempted,
        cancellation cannot claim the command failed; disconnect handles ambiguity.
        """
        self._closing = True
        async with self._shutdown_lock:
            active = {rid: task for rid, task in self._jobs.items() if not task.done()}
            cancelled = {
                rid: self._job_command[rid]
                for rid in active
                if rid not in self._terminal_attempts
            }
            for task in active.values():
                task.cancel()
            await asyncio.gather(*active.values(), return_exceptions=True)
            if reason is not None:
                for rid, command in cancelled.items():
                    cancelled_payload = CommandCancelledPayload(
                        request_id=rid, command=command, reason=reason
                    )
                    await self.send_now(make(self._agent_id, cancelled_payload))

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _run(self, job: _Job) -> None:
        """Drive the job through its attempts to one terminal result.

        Each attempt holds a permit; the terminal one keeps it through the result
        and on_success hook. A granted ask (CORE-012) parks WITHOUT its permit, so
        deferred jobs cannot starve the cap; the next attempt starts only if the
        window is open once it holds one. ``duration_ms`` is handler work only."""
        # Attribute every admin call made by this job's handler AND its
        # on_success hook (both run in this task's context) to this command.
        events.trigger_var.set("job")
        events.command_ref_var.set(job.request_id)
        progress = self._make_progress_callback(job)
        window = _RetryWindow(job.retry_window_s)
        attempts = 0
        work_ms = 0
        delay: int | None = None
        while True:
            if delay is not None:
                await asyncio.sleep(delay)
            async with self._permit(job.command):
                window.open()
                if attempts == 0 or window.admits():
                    attempts += 1
                    start = time.monotonic()
                    # Jobs spawned right now (running + queued for a permit), so a
                    # high count signals queue pressure, not that this many ran.
                    concurrent = len(self._jobs)
                    outcome = await self._attempt(job, progress)
                    if self._closing:
                        return
                    work_ms += int((time.monotonic() - start) * 1000)
                    delay = outcome.retry_after_s
                    if delay is not None and window.grants(delay):
                        await progress(
                            "running",
                            0,
                            None,
                            f"Attempt {attempts} will run again in {delay}s: {outcome.stderr}",
                        )
                        continue
                # Reached past the window too (overslept or queued): the last
                # real outcome is terminal, as if its ask had not been granted.
                exhausted = outcome.retry_after_s is not None
                await self._finish(
                    job, outcome, _Tally(attempts, work_ms, concurrent, exhausted)
                )
                return

    @asynccontextmanager
    async def _permit(self, command: str) -> AsyncIterator[None]:
        """One execution permit, with the running counters it implies.

        The counters rise only AFTER the semaphore is acquired, so a job
        cancelled while queued or parked never touches them; the finally runs on
        normal exit, crash and cancel alike, so neither can leak.
        """
        is_quota = command == self.QUOTA_COMMAND
        async with self._sem:
            self._running += 1
            if is_quota:
                self._quota_running += 1
            try:
                yield
            finally:
                self._running -= 1
                if is_quota:
                    self._quota_running -= 1

    async def _attempt(self, job: _Job, progress: ProgressCallback) -> JobOutcome:
        """Run the handler once; an exception becomes an ``os_error`` outcome.

        ``CancelledError`` (disconnect or shutdown) propagates and no terminal
        result follows: the dashboard infers the failure from the disconnect.
        """
        try:
            return await job.handler(progress)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            message = (
                f"Command '{job.command}' couldn't finish ({type(exc).__name__}). "
                f"Run 'stormpulse integration doctor {job.group}' and confirm the "
                "operation's state before retrying."
            )
            logger.error("Job %s: %s", job.request_id, message)
            return JobOutcome(
                success=False,
                exit_code=-1,
                stderr=message,
                failure_reason=FailureReason.OS_ERROR,
            )

    async def _finish(self, job: _Job, outcome: JobOutcome, tally: _Tally) -> None:
        """Send the one terminal result, its event, then the on_success hook."""
        self._record(job, outcome, tally)
        await self._send_result(job, outcome, tally)
        if outcome.success:
            await self._after_success(job)

    def _record(self, job: _Job, outcome: JobOutcome, tally: _Tally) -> None:
        """Log the outcome and emit its durable ``job_result`` event."""
        request_id, command, params = job.request_id, job.command, job.params
        logger.info(
            "Job %s (request_id=%s) finished success=%s attempts=%d duration_ms=%d "
            "concurrent=%d",
            command,
            request_id,
            outcome.success,
            tally.attempts,
            tally.work_ms,
            tally.concurrent,
        )
        # The durable record: command.result reaches the dashboard once and
        # evaporates with the relay; this event is what an investigator
        # queries a week later (the evaporated-os_error lesson, 2026-07-03).
        events.emit(
            _JOB_RESULT,
            source="jobs",
            command=command,
            command_ref=request_id,
            status="success" if outcome.success else "failed",
            failure_reason=outcome.failure_reason,
            error=outcome.stderr if not outcome.success else "",
            duration_ms=tally.work_ms,
            concurrent=tally.concurrent,
            bucket_id=(params or {}).get("bucket_id", ""),
            params=_param_context(params) or None,
            attempts=tally.attempts,
            retries_exhausted=tally.retries_exhausted or None,
        )

    async def _send_result(self, job: _Job, outcome: JobOutcome, tally: _Tally) -> None:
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
            duration_ms=tally.work_ms,
            failure_reason=outcome.failure_reason,
            result=outcome.extras or None,
            error=outcome.finer_error(),
            attempts=tally.attempts,
            retries_exhausted=tally.retries_exhausted,
        )
        envelope = make(self._agent_id, payload)
        # The outcome is committed before send yields; peer receipt remains uncertain.
        self._terminal_attempts.add(request_id)
        try:
            await self._send(envelope)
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

    async def _after_success(self, job: _Job) -> None:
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

    def _make_progress_callback(self, job: _Job) -> ProgressCallback:
        """Build the per-job progress callback bound to wire identity."""
        request_id, command, group = job.request_id, job.command, job.group

        async def progress(
            stage: str,
            current: int,
            total: int | None,
            message: str,
            *,
            transfer: TransferStats | None = None,
            bytes_freed: int | None = None,
        ) -> None:
            if self._closing:
                return
            # The one place TransferStats is flattened onto the wire. Its field
            # names ARE the wire names, so it is spread (a test pins the match);
            # non-transfer commands keep the payload's None defaults.
            payload = CommandProgressPayload(
                request_id=request_id,
                command=command,
                group=group,
                stage=stage,
                current=current,
                total=total,
                message=message,
                bytes_freed=bytes_freed,
                **(asdict(transfer) if transfer else {}),
            )
            envelope = make(self._agent_id, payload)
            try:
                await self._send(envelope)
            except Exception:
                # Don't crash the job if a single progress send fails - the
                # job will keep working and hit the next progress event or
                # the terminal result, where send-failure is logged again.
                logger.warning(
                    "Failed to send command.progress for %s (stage=%s)",
                    request_id,
                    stage,
                )

        return progress
