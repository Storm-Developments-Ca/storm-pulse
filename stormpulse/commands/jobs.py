"""Background-task substrate for long-running commands. The manager outlives
the socket (CORE-017 d5): a disconnect drops only jobs still waiting for a
permit (``not_started``); a started job runs on, its answer resent each session
until acked. A graceful stop answers queued jobs ``shutdown``, started ones
``unknown``. A handler exception is ``os_error``."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from stormpulse import events
from stormpulse.commands.answers import JobAnswers
from stormpulse.commands.outcome import (
    AcceptedJob,
    Attempts,
    JobEnd,
    JobHandler,
    JobLimits,
    JobOutcome,
    ObjectReader,
    ProgressCallback,
    SendCallback,
)
from stormpulse.commands.session import SessionLink
from stormpulse.protocol import CancelReason, FailureReason

__all__ = [
    "JobHandler",
    "JobLimits",
    "JobManager",
    "JobManagerClosing",
    "JobOutcome",
    "LongRunningFactory",
    "ProgressCallback",
]

logger = logging.getLogger(__name__)


class JobManagerClosing(Exception):
    """The session is ending and cannot accept another job."""


LongRunningFactory = Callable[  # skylos: ignore - published Feature contract type
    [dict[str, Any]], "JobHandler | None"
]
"""Given the validated runtime params, build the ``JobHandler`` for a
long-running command. Returns ``None`` when the command is registered
but cannot be served on this install (e.g. its feature config is
missing). Each Feature publishes a dict of these factories that the
agent composes at bootstrap.
"""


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


class JobManager:
    """Owns the asyncio.Task for each in-flight long-running command: admission,
    execution permits and the attempt loop. One per agent, outliving each socket;
    ``link`` is the live session and ``answers`` says how each job ends."""

    # Max job bodies (handler + on_success) running at once. Both hit Garage's
    # serialized admin API, which a burst saturates; that API sets the bound, so
    # it is hardcoded. Acceptance stays unbounded, only execution is capped.
    MAX_CONCURRENT_JOBS = 6

    # Cap accepted quota jobs at one execution wave to bound repeated retries.
    # Excess requests receive agent_overloaded and retry on a later tick.
    # Other commands retain their existing admission behavior.
    QUOTA_COMMAND = "garage_bucket_set_quota"

    def __init__(
        self,
        agent_id: str,
        send: SendCallback | None = None,
        read_object: ObjectReader | None = None,
        *,
        socket: object = None,
    ) -> None:
        self._agent_id = agent_id
        self.link = SessionLink()
        if send is not None:
            self.link.attach(send, socket)
        self.answers = JobAnswers(
            agent_id, self.link, read_object, lambda: self._closing
        )
        self._jobs: dict[str, asyncio.Task[None]] = {}
        # request_id -> its job, so quota jobs are counted and a dropped job is
        # answered without parsing task names. Popped wherever ``_jobs`` is.
        self._accepted: dict[str, AcceptedJob] = {}
        # Jobs that took a permit and have not finished: ``register.in_flight``.
        self._started: dict[str, Attempts] = {}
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
        self._closing = False
        self._shutdown_lock = asyncio.Lock()

    @property
    def closing(self) -> bool:
        return self._closing

    async def connect(self, send: SendCallback, socket: object) -> int:
        """Open a session on ``socket`` and resend every unacked answer (CORE-017 d5)."""
        epoch = self.link.attach(send, socket)
        await self.link.resend_due()
        return epoch

    async def disconnect(self) -> None:
        """The socket is gone: a job without a permit is dropped and answered
        ``not_started``; a started job runs on and answers through the next one."""
        self.link.detach()
        queued = self._unresolved(started=False)
        dropped = [self._accepted[rid] for rid in queued]
        for task in queued.values():
            task.cancel()
        await asyncio.gather(*queued.values(), return_exceptions=True)
        for job in dropped:
            await self.answers.cancel(job, CancelReason.NOT_STARTED, len(self._jobs))

    def in_flight(self) -> list[str]:
        """Request ids of started jobs still running, for ``register.in_flight``."""
        return [rid for rid in self._started if self.is_running(rid)]

    def start(
        self,
        request_id: str,
        command: str,
        group: str,
        handler: JobHandler,
        on_success: Callable[[], Awaitable[None]] | None = None,
        params: dict[str, Any] | None = None,
        retry_window_s: int | None = None,
        limits: JobLimits = JobLimits(),
        target: str | None = None,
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
        job = AcceptedJob(
            request_id,
            command,
            group,
            handler,
            on_success,
            params,
            retry_window_s,
            limits,
            target,
        )
        task = asyncio.create_task(self._run(job), name=f"job:{command}:{request_id}")
        self._jobs[request_id] = task
        self._accepted[request_id] = job
        self.answers.answered.discard(request_id)
        task.add_done_callback(
            lambda completed: self._finish_job(request_id, completed)
        )

    def _finish_job(self, request_id: str, task: asyncio.Task[None]) -> None:
        if self._jobs.get(request_id) is not task:
            return
        self._jobs.pop(request_id, None)
        self._accepted.pop(request_id, None)
        self._started.pop(request_id, None)
        self.answers.answered.discard(request_id)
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
            if not task.done()
            and (job := self._accepted.get(rid)) is not None
            and job.command == self.QUOTA_COMMAND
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
        pressure = {
            "concurrent": len(self._jobs),
            "quota_pending": self._quota_pending(),
            "quota_running": self._quota_running,
            "quota_rejected": self._quota_rejected,
        }
        await self.answers.shed(request_id, command, group, params, pressure)

    async def shutdown_all(self, reason: CancelReason | None = None) -> None:
        """Close admission and cancel every task. With a ``reason``, each job not
        yet answered is told: a queued one ``command.cancelled``, a started Garage
        one an ``unknown`` result, since it may have changed something (CORE-017 d5).
        A result already attempted is never contradicted."""
        self._closing = True
        async with self._shutdown_lock:
            active = {rid: task for rid, task in self._jobs.items() if not task.done()}
            queued = [self._accepted[rid] for rid in self._unresolved(started=False)]
            started = [
                (self._accepted[rid], self._started[rid])
                for rid in self._unresolved(started=True)
            ]
            for task in active.values():
                task.cancel()
            await asyncio.gather(*active.values(), return_exceptions=True)
            if reason is None:
                return
            for job in queued:
                await self.answers.cancel(job, reason, len(self._jobs))
            for job, run in started:
                await self.answers.stopped(job, run, reason)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _unresolved(self, *, started: bool) -> dict[str, asyncio.Task[None]]:
        """Running jobs with no terminal answer yet, started or still queued."""
        return {
            rid: task
            for rid, task in self._jobs.items()
            if not task.done()
            and rid not in self.answers.answered
            and (rid in self._started) is started
        }

    async def _run(self, job: AcceptedJob) -> None:
        """Drive the job through its attempts to one terminal answer. Each pass
        holds a permit; a granted ask (CORE-012) parks WITHOUT it, so deferred
        jobs cannot starve the cap."""
        # Attribute every admin call made by this job's handler AND its
        # on_success hook (both run in this task's context) to this command.
        events.trigger_var.set("job")
        events.command_ref_var.set(job.request_id)
        run = Attempts(object=job.target)
        progress = self.answers.progress_callback(job, run)
        window = _RetryWindow(job.retry_window_s)
        delay: int | None = 0
        while delay is not None:
            if delay:
                await asyncio.sleep(delay)
            async with self._permit(job.command):
                delay = await self._pass(job, run, progress, window)

    async def _pass(
        self,
        job: AcceptedJob,
        run: Attempts,
        progress: ProgressCallback,
        window: _RetryWindow,
    ) -> int | None:
        """One pass under a permit: a granted retry's delay, or None once the job
        is answered. The terminal answer keeps the permit through on_success; an
        attempt reached past its window ends on the last real outcome."""
        if run.count == 0 and job.expired():
            await self.answers.cancel(
                job, CancelReason.EXPIRED_IN_QUEUE, len(self._jobs)
            )
            return None
        window.open()
        outcome = run.last
        if outcome is None or window.admits():
            outcome = run.last = await self._attempt(job, run, progress)
            if outcome is None:
                return None
            delay = outcome.retry_after_s
            if delay is not None and window.grants(delay):
                said = (
                    f"Attempt {run.count} will run again in {delay}s: {outcome.stderr}"
                )
                await progress("running", 0, None, said)
                return delay
        end = JobEnd.of(outcome, run.object, run.step)
        await self.answers.finish(job, outcome, run, end)
        await self.answers.settle(job, end)
        return None

    async def _attempt(
        self, job: AcceptedJob, run: Attempts, progress: ProgressCallback
    ) -> JobOutcome | None:
        """Open and run one attempt against its wall clock. None when it needs no
        further answer: it ran past the clock (answered then), or a stop closed it."""
        run.count += 1
        self._started[job.request_id] = run
        await self.answers.progress(
            job, "starting", 0, None, f"Attempt {run.count} started"
        )
        start = time.monotonic()
        # Jobs spawned right now (running + queued for a permit), so a high
        # count signals queue pressure, not that this many ran.
        run.concurrent = len(self._jobs)
        attempt = asyncio.create_task(_body(job, progress))
        in_time = await _within(attempt, job.limits.timeout_s)
        run.work_ms += int((time.monotonic() - start) * 1000)
        if not in_time:
            await self.answers.overrun(job, attempt, run)
            return None
        return None if self._closing else attempt.result()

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


async def _body(job: AcceptedJob, progress: ProgressCallback) -> JobOutcome:
    """Run the handler once; an exception becomes an ``os_error`` outcome.

    ``CancelledError`` (a shutdown, or a queued drop) propagates; the
    manager answers for the job, never this attempt."""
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
        return JobOutcome.cut(message, FailureReason.OS_ERROR)


async def _within(attempt: asyncio.Task[JobOutcome], limit_s: int | None) -> bool:
    """Whether the attempt ended inside its wall clock; a cancel reaches it too."""
    try:
        done, _ = await asyncio.wait({attempt}, timeout=limit_s)
    except asyncio.CancelledError:
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        raise
    return bool(done)
