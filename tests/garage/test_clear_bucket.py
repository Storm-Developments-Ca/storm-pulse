"""Tests for stormpulse.garage.jobs.clear_bucket.run_clear_bucket.

The clear is a self-converging drain loop, so the fake client is stateful:
list reflects what delete removed. Covers auth_failed, clear_stalled, empty
bucket, single- and multi-round success, a timed-out delete that still
converges, counting-up progress, and dispatch via make_clear_bucket_handler.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from stormpulse.commands.jobs import JobOutcome
from stormpulse.garage.config import GarageConfig
from stormpulse.garage.jobs.clear_bucket import (
    make_clear_bucket_handler,
    run_clear_bucket,
    run_clear_bucket_credential_less,
)
from stormpulse.garage.s3 import (
    DeleteResult,
    ListResult,
    MultipartListResult,
    MultipartUpload,
    S3AuthError,
    S3Error,
    S3ErrorEntry,
    S3ObjectEntry,
)

_PREFIX = "f1dc32249aa1d80a"  # the control plane's 16-char garage_bucket_id

# ---------------------------------------------------------------------------
# Test scaffolding
# ---------------------------------------------------------------------------


class _FakeS3Client:
    """Stateful in-memory bucket: list returns what delete has not removed.

    Injection: ``list_raises``, ``list_raises_on_calls`` (1-based, raising
    ``list_error``, a timeout by default); ``stuck_keys`` (never deleted);
    ``delete_raises_times`` (first N deletes raise ``delete_error``, a timeout by
    default), freeing all (``delete_frees_before_raise``) or only ``delete_frees_keys``;
    ``insert_on_raise`` (keys added then); ``uploads`` (MPU parts ListObjectsV2 hides);
    ``delete_timeout_above`` (over N keys times out); ``uploads_list_raises``.
    """

    def __init__(
        self,
        *,
        objects: dict[str, int] | None = None,
        list_raises: Exception | None = None,
        stuck_keys: set[str] | None = None,
        delete_raises_times: int = 0,
        delete_frees_before_raise: bool = False,
        delete_frees_keys: set[str] | None = None,
        insert_on_raise: dict[str, int] | None = None,
        list_raises_on_calls: set[int] | None = None,
        list_error: S3Error | None = None,
        delete_error: S3Error | None = None,
        delete_timeout_above: int | None = None,
        uploads: dict[str, str] | None = None,
        uploads_list_raises: Exception | None = None,
    ) -> None:
        self._objects = dict(objects or {})
        self._list_raises = list_raises
        self._stuck = set(stuck_keys or ())
        self._delete_raises_times = delete_raises_times
        self._delete_frees_before_raise = delete_frees_before_raise
        self._delete_frees_keys = delete_frees_keys
        self._insert_on_raise = dict(insert_on_raise or {})
        self._list_raises_on_calls = set(list_raises_on_calls or ())
        self._list_error = list_error or S3Error(
            "GET /b -> transport error: The read operation timed out"
        )
        self._delete_error = delete_error or S3Error(
            "POST /b -> transport error: The read operation timed out"
        )
        self._delete_timeout_above = delete_timeout_above
        self._uploads = dict(uploads or {})
        self._uploads_list_raises = uploads_list_raises
        self.delete_calls: list[list[str]] = []
        self.list_calls = 0
        self.aborted: list[tuple[str, str]] = []

    def list_multipart_uploads(
        self, bucket: str, max_uploads: int = 1000
    ) -> MultipartListResult:
        if self._uploads_list_raises is not None:
            raise self._uploads_list_raises
        return MultipartListResult(
            uploads=[
                MultipartUpload(key=k, upload_id=v) for k, v in self._uploads.items()
            ],
            is_truncated=False,
        )

    def abort_multipart_upload(self, bucket: str, key: str, upload_id: str) -> None:
        self.aborted.append((key, upload_id))
        self._uploads.pop(key, None)

    def head_bucket(self, bucket: str) -> None:  # pragma: no cover - unused now
        pass

    def list_objects_v2(
        self,
        bucket: str,
        continuation_token: str | None = None,
        max_keys: int = 1000,
        prefix: str | None = None,
    ) -> ListResult:
        self.list_calls += 1
        if self._list_raises is not None:
            raise self._list_raises
        if self.list_calls in self._list_raises_on_calls:
            raise self._list_error
        keys = sorted(self._objects)[:max_keys]  # Byte order, as S3 lists.
        return ListResult(
            contents=[S3ObjectEntry(key=k, size=self._objects[k]) for k in keys],
            is_truncated=len(self._objects) > len(keys),
            next_continuation_token=None,
            key_count=len(keys),
        )

    def delete_objects(self, bucket: str, keys: list[str]) -> DeleteResult:
        self.delete_calls.append(list(keys))
        assert len(self.delete_calls) < 1000, "runaway delete loop"
        if (
            self._delete_timeout_above is not None
            and len(keys) > self._delete_timeout_above
        ):
            raise S3Error("POST /b -> transport error: The read operation timed out")
        if self._delete_raises_times > 0:
            self._delete_raises_times -= 1
            if self._delete_frees_before_raise:
                for k in keys:
                    if k not in self._stuck:
                        self._objects.pop(k, None)
            for k in self._delete_frees_keys or ():
                self._objects.pop(k, None)
            self._objects.update(self._insert_on_raise)
            self._insert_on_raise = {}
            raise self._delete_error
        deleted: list[str] = []
        errors: list[S3ErrorEntry] = []
        for k in keys:
            if k in self._stuck:
                errors.append(
                    S3ErrorEntry(key=k, code="AccessDenied", message="denied"),
                )
            else:
                self._objects.pop(k, None)
                deleted.append(k)
        return DeleteResult(deleted=deleted, errors=errors)


class _WaitRecorder:
    """Stands in for ``asyncio.sleep``: records each wait, never sleeps."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


@pytest.fixture(autouse=True)
def _no_real_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    # One patch covers every caller, the credential-less path included.
    from stormpulse.garage.jobs import clear_bucket as mod

    monkeypatch.setattr(mod, "_sleep", _WaitRecorder())


class _ProgressRecorder:
    """Captures progress callback invocations for assertion."""

    def __init__(self) -> None:
        self.events: list[tuple[str, int, int | None, str, int | None]] = []

    async def __call__(
        self,
        stage: str,
        current: int,
        total: int | None,
        message: str,
        *,
        transfer: object | None = None,
        bytes_freed: int | None = None,
        object: str | None = None,
        step: str | None = None,
    ) -> None:
        self.events.append((stage, current, total, message, bytes_freed))


# ---------------------------------------------------------------------------
# auth_failed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auth_failure_returns_auth_failed_outcome() -> None:
    # The list is the credential proof (no separate HeadBucket pre-flight): a
    # wrong key raises S3AuthError from ListObjectsV2, and the ordered catch
    # keeps it classified as auth_failed rather than a stalled-clear give-up.
    client = _FakeS3Client(list_raises=S3AuthError("403 Forbidden", status=403))
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "test-bucket")  # type: ignore[arg-type]

    assert outcome.success is False
    assert outcome.failure_reason == "auth_failed"
    assert outcome.extras["deleted_count"] == 0
    assert outcome.extras["bytes_freed"] == 0
    assert "Admin secret" in outcome.extras["error"]
    assert client.delete_calls == []
    # The modal leaves "0 objects" the instant the job starts, before the
    # first (failing) list, so the caller never sees a frozen loader.
    assert progress.events[0][0] == "running"


# ---------------------------------------------------------------------------
# clear_stalled - persistent transport error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persistent_list_failure_stalls_after_bounded_rounds() -> None:
    client = _FakeS3Client(list_raises=S3Error("500 ServerError", status=500))
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "test-bucket")  # type: ignore[arg-type]

    assert outcome.success is False
    assert outcome.failure_reason == "clear_stalled"
    assert outcome.extras["deleted_count"] == 0
    assert "500 ServerError" in outcome.extras["error"]
    # Bounded: it gives up, it does not spin forever.
    assert client.list_calls == 3


# ---------------------------------------------------------------------------
# empty bucket
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_bucket_succeeds_with_zero_counts() -> None:
    client = _FakeS3Client()  # no objects
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "empty-bucket")  # type: ignore[arg-type]

    assert outcome.success is True
    assert outcome.extras["deleted_count"] == 0
    assert outcome.extras["bytes_freed"] == 0
    assert outcome.extras["failed_count"] == 0
    assert outcome.extras["errors"] == []
    assert client.delete_calls == []
    assert "duration_seconds" in outcome.extras


# ---------------------------------------------------------------------------
# success
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_clean_drain_reports_objects_and_bytes() -> None:
    client = _FakeS3Client(objects={"a": 100, "b": 200, "c": 300})
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "test-bucket")  # type: ignore[arg-type]

    assert outcome.success is True
    assert outcome.extras["deleted_count"] == 3
    assert outcome.extras["bytes_freed"] == 600
    assert outcome.extras["failed_count"] == 0
    assert outcome.extras["errors"] == []
    # Progress counts UP and carries bytes_freed; the terminal stage is
    # finalizing, and total is always None (a drain has no known total).
    running = [e for e in progress.events if e[0] == "running"]
    assert running[-1][1] == 3  # current (objects)
    assert running[-1][4] == 600  # bytes_freed
    assert all(e[2] is None for e in progress.events)  # no total on the wire
    assert progress.events[-1][0] == "finalizing"


@pytest.mark.asyncio
async def test_drain_across_multiple_list_rounds() -> None:
    # 1500 objects, list pages cap at 1000, so the drain needs two populated
    # list rounds plus the final empty one.
    client = _FakeS3Client(objects={f"k{i}": 1 for i in range(1500)})
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "test-bucket")  # type: ignore[arg-type]

    assert outcome.success is True
    assert outcome.extras["deleted_count"] == 1500
    assert client.list_calls == 3  # 1000, 500, empty
    # 250-key delete sub-batches: 4 for the first page, 2 for the second.
    assert [len(c) for c in client.delete_calls] == [250, 250, 250, 250, 250, 250]


@pytest.mark.asyncio
async def test_delete_batches_capped_at_250() -> None:
    client = _FakeS3Client(objects={f"k{i}": 1 for i in range(600)})
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "test-bucket")  # type: ignore[arg-type]

    assert outcome.success is True
    assert [len(c) for c in client.delete_calls] == [250, 250, 100]


# ---------------------------------------------------------------------------
# transient tolerance - the reported-bug regression
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transient_delete_timeout_then_converges() -> None:
    """A delete raises a transport timeout once; the loop retries and succeeds.

    Garage did NOT process this batch, so the keys reappear on the next list
    and get deleted. The old code aborted the whole job here.
    """
    client = _FakeS3Client(objects={"a": 1, "b": 1}, delete_raises_times=1)
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "test-bucket")  # type: ignore[arg-type]

    assert outcome.success is True
    assert outcome.extras["deleted_count"] == 2


@pytest.mark.asyncio
async def test_timeout_after_server_side_delete_still_converges() -> None:
    """Garage deletes server-side but the response times out (the exact bug:
    bytes drop to 0 in real time yet the call reports 'timed out').

    The freed keys don't come back, so the next list is empty and the job
    succeeds instead of falsely reporting failure.
    """
    client = _FakeS3Client(
        objects={"a": 10, "b": 20},
        delete_raises_times=1,
        delete_frees_before_raise=True,
    )
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "test-bucket")  # type: ignore[arg-type]

    assert outcome.success is True  # bucket IS empty; no false failure
    # The empty re-list proves both gone: counted, not reported as 0.
    assert outcome.extras["deleted_count"] == 2
    assert outcome.extras["bytes_freed"] == 30


# ---------------------------------------------------------------------------
# keys the node deleted after a timeout are counted from the next list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_that_deleted_nothing_credits_nothing() -> None:
    client = _FakeS3Client(objects={"a": 1, "b": 2}, delete_timeout_above=0)

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]

    assert outcome.failure_reason == "clear_stalled"
    assert outcome.extras["deleted_count"] == 0
    assert outcome.extras["bytes_freed"] == 0


@pytest.mark.asyncio
async def test_partial_server_side_delete_credits_exactly_the_missing_keys() -> None:
    objects = {"a": 1, "b": 2, "c": 4, "d": 8, "e": 16}
    client = _FakeS3Client(
        objects=objects, delete_raises_times=1, delete_frees_keys={"b", "d"}
    )
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "b")  # type: ignore[arg-type]

    assert outcome.success is True
    # The re-list credits b and d (2 keys, 10 bytes) before any resend.
    assert ("running", 2, None, "Deleted 2", 10) in progress.events
    assert outcome.extras["deleted_count"] == 5
    assert outcome.extras["bytes_freed"] == 31


@pytest.mark.asyncio
async def test_sent_key_pushed_past_a_truncated_page_is_not_credited() -> None:
    # 900 keys land ahead of the timed-out batch: the 1000-key page ends at
    # k0099, so k0100..k0249 are off the page, not proven gone.
    client = _FakeS3Client(
        objects={f"k{i:04}": 1 for i in range(1000)},
        delete_raises_times=1,
        insert_on_raise={f"a{i:04}": 1 for i in range(900)},
    )
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "b")  # type: ignore[arg-type]

    assert outcome.success is True
    assert outcome.extras["deleted_count"] == 1900
    assert all(e[1] <= 1900 for e in progress.events)


@pytest.mark.asyncio
async def test_credited_keys_reset_the_no_progress_count() -> None:
    # Every delete answers 500 after the node freed it: no response counts a
    # key, but each re-list credits the batch, so four rounds never stall.
    err = S3Error("POST /b -> HTTP 500: InternalError", status=500)
    client = _FakeS3Client(
        objects={f"k{i:04}": 1 for i in range(1000)},
        delete_raises_times=10,
        delete_frees_before_raise=True,
        delete_error=err,
    )

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]

    assert outcome.success is True
    assert len(client.delete_calls) == 4
    assert outcome.extras["deleted_count"] == 1000


@pytest.mark.asyncio
async def test_pending_keys_survive_a_failed_list() -> None:
    client = _FakeS3Client(
        objects={"a": 3, "b": 4},
        delete_raises_times=1,
        delete_frees_before_raise=True,
        list_raises_on_calls={2},
    )

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]

    assert outcome.success is True
    assert client.list_calls == 3  # page, failed list, empty list
    assert outcome.extras["deleted_count"] == 2
    assert outcome.extras["bytes_freed"] == 7


# ---------------------------------------------------------------------------
# a timed-out batch shrinks; only failures at the floor count
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deletes_timing_out_above_n_keys_halve_down_and_converge() -> None:
    client = _FakeS3Client(
        objects={f"k{i:03}": 1 for i in range(300)}, delete_timeout_above=40
    )

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]

    assert outcome.success is True
    assert outcome.extras["deleted_count"] == 300
    sizes = [len(c) for c in client.delete_calls]
    # 250 -> 125 -> 62 -> 31 fits; it never grows back within the run.
    assert sizes[:4] == [250, 125, 62, 31]
    assert set(sizes[3:]) <= {31, 300 % 31}


@pytest.mark.asyncio
async def test_timing_out_at_every_size_reaches_floor_then_stalls() -> None:
    client = _FakeS3Client(
        objects={f"k{i:03}": 1 for i in range(300)}, delete_timeout_above=0
    )

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]

    assert outcome.failure_reason == "clear_stalled"
    assert "timed out" in outcome.extras["error"]
    # Seven halvings excused, then _MAX_NO_PROGRESS_ROUNDS (3) tries at 1 key.
    halvings = [250, 125, 62, 31, 15, 7, 3]
    assert [len(c) for c in client.delete_calls] == halvings + [1, 1, 1]


@pytest.mark.asyncio
async def test_timed_out_short_batch_is_resent_halved() -> None:
    # Halve what was sent (100), not the batch size (250).
    client = _FakeS3Client(
        objects={f"k{i:03}": 1 for i in range(100)}, delete_raises_times=1
    )

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]

    assert outcome.success is True
    assert [len(c) for c in client.delete_calls] == [100, 50, 50]


@pytest.mark.asyncio
async def test_server_named_wait_neither_shrinks_nor_counts() -> None:
    # Five SlowDowns outlast _MAX_NO_PROGRESS_ROUNDS; none of them shrinks.
    slow_down = S3Error("POST /b -> HTTP 503: SlowDown", status=503, retry_after_s=1.0)
    client = _FakeS3Client(
        objects={f"k{i:03}": 1 for i in range(300)},
        delete_raises_times=5,
        delete_error=slow_down,
    )

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]

    assert outcome.success is True
    assert [len(c) for c in client.delete_calls] == [250] * 6 + [50]


@pytest.mark.asyncio
async def test_http_error_without_wait_counts_and_keeps_size() -> None:
    err = S3Error("POST /b -> HTTP 500: InternalError", status=500)
    client = _FakeS3Client(
        objects={f"k{i:03}": 1 for i in range(300)},
        delete_raises_times=10,
        delete_error=err,
    )

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]

    assert outcome.failure_reason == "clear_stalled"
    assert [len(c) for c in client.delete_calls] == [250, 250, 250]


# ---------------------------------------------------------------------------
# a wait before every request that follows a failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_waits_double_across_consecutive_failures_to_a_cap() -> None:
    # Ten timeouts, each followed by a list that succeeds and does not reset;
    # no wait after the tenth, since the stall returns at once.
    client = _FakeS3Client(
        objects={f"k{i:03}": 1 for i in range(300)}, delete_timeout_above=0
    )
    rec = _WaitRecorder()

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b", wait=rec)  # type: ignore[arg-type]

    assert outcome.failure_reason == "clear_stalled"
    assert rec.waits == [5, 10, 20, 40, 60, 60, 60, 60, 60]


@pytest.mark.asyncio
async def test_a_delete_that_answers_resets_the_wait() -> None:
    # Two timeouts (5, 10), then every delete answers; the failed list after
    # waits 5 again.
    client = _FakeS3Client(
        objects={f"k{i:03}": 1 for i in range(300)},
        delete_raises_times=2,
        list_raises_on_calls={4},
    )
    rec = _WaitRecorder()

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b", wait=rec)  # type: ignore[arg-type]

    assert outcome.success is True
    assert rec.waits == [5, 10, 5]


@pytest.mark.asyncio
@pytest.mark.parametrize(("asked", "waited"), [(7.0, 7.0), (600.0, 60.0)])
async def test_server_named_wait_is_used_and_capped(
    asked: float, waited: float
) -> None:
    slow_down = S3Error(
        "POST /b -> HTTP 503: SlowDown", status=503, retry_after_s=asked
    )
    client = _FakeS3Client(
        objects={"a": 1}, delete_raises_times=1, delete_error=slow_down
    )
    rec = _WaitRecorder()

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b", wait=rec)  # type: ignore[arg-type]

    assert outcome.success is True
    assert rec.waits == [waited]


@pytest.mark.asyncio
async def test_a_run_with_no_failure_never_waits() -> None:
    client = _FakeS3Client(objects={f"k{i}": 1 for i in range(600)})
    rec = _WaitRecorder()

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b", wait=rec)  # type: ignore[arg-type]

    assert outcome.success is True
    assert rec.waits == []


@pytest.mark.asyncio
async def test_list_answering_a_server_named_wait_never_counts() -> None:
    # Five SlowDowns on the list outlast _MAX_NO_PROGRESS_ROUNDS; each is waited out.
    slow_down = S3Error("GET /b -> HTTP 503: SlowDown", status=503, retry_after_s=2.0)
    client = _FakeS3Client(
        objects={"a": 1}, list_raises_on_calls={1, 2, 3, 4, 5}, list_error=slow_down
    )
    rec = _WaitRecorder()

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b", wait=rec)  # type: ignore[arg-type]

    assert outcome.success is True
    assert rec.waits == [2.0] * 5


@pytest.mark.asyncio
async def test_default_wait_goes_through_the_module_seam() -> None:
    # No wait= passed, as both production callers do: the patched _sleep hears it.
    from stormpulse.garage.jobs import clear_bucket as mod

    client = _FakeS3Client(objects={"a": 1}, delete_raises_times=1)

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]

    assert outcome.success is True
    assert mod._sleep.waits == [5.0]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_wait_that_would_cross_the_wall_clock_gives_up_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 4 s of wall time left, 5 s owed: stalled with the timeout, no sleep.
    from stormpulse.garage.jobs import clear_bucket as mod

    monkeypatch.setattr(mod, "_elapsed", lambda started_at: mod._MAX_WALL_SECONDS - 4.0)
    client = _FakeS3Client(objects={"a": 1}, delete_timeout_above=0)
    rec = _WaitRecorder()

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b", wait=rec)  # type: ignore[arg-type]

    assert outcome.failure_reason == "clear_stalled"
    assert "timed out" in outcome.extras["error"]
    assert rec.waits == []
    assert len(client.delete_calls) == 1


@pytest.mark.asyncio
async def test_list_timeout_neither_shrinks_the_batch_nor_is_excused() -> None:
    # A list sends no keys: its timeout is an idle round at full size, so
    # three in a row stall and a recovered run still deletes 250 at a time.
    client = _FakeS3Client(
        objects={f"k{i:03}": 1 for i in range(300)}, list_raises_on_calls={1}
    )
    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]
    assert outcome.success is True
    assert [len(c) for c in client.delete_calls] == [250, 50]

    dead = _FakeS3Client(objects={"a": 1}, list_raises_on_calls={1, 2, 3, 4})
    outcome = await run_clear_bucket(_ProgressRecorder(), dead, "b")  # type: ignore[arg-type]
    assert outcome.failure_reason == "clear_stalled"
    assert dead.list_calls == 3


@pytest.mark.asyncio
async def test_http_error_without_wait_still_backs_off() -> None:
    # Only a transport failure halves; any failure without Retry-After waits.
    err = S3Error("POST /b -> HTTP 500: InternalError", status=500)
    client = _FakeS3Client(objects={"a": 1}, delete_raises_times=10, delete_error=err)
    rec = _WaitRecorder()

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b", wait=rec)  # type: ignore[arg-type]

    assert outcome.failure_reason == "clear_stalled"
    assert rec.waits == [5, 10]


@pytest.mark.asyncio
async def test_idle_rounds_apart_from_progress_never_stall() -> None:
    # Three list failures, each followed by a page that deletes: the idle
    # count resets on progress, so they never add up to a give-up.
    err = S3Error("GET /b -> HTTP 500: InternalError", status=500)
    client = _FakeS3Client(
        objects={f"k{i:04}": 1 for i in range(2500)},
        list_raises_on_calls={1, 3, 5},
        list_error=err,
    )

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]

    assert outcome.success is True
    assert outcome.extras["deleted_count"] == 2500


@pytest.mark.asyncio
async def test_stall_counts_a_key_freed_past_the_end_of_a_short_page() -> None:
    # The node freed "c" during a timeout; the re-list (a, b, complete) proves
    # it gone though it sorts after the page's last key. a and b never go.
    client = _FakeS3Client(
        objects={"a": 1, "b": 2, "c": 40},
        stuck_keys={"a", "b"},
        delete_raises_times=1,
        delete_frees_keys={"c"},
    )

    outcome = await run_clear_bucket(_ProgressRecorder(), client, "b")  # type: ignore[arg-type]

    assert outcome.failure_reason == "clear_stalled"
    assert outcome.extras["deleted_count"] == 1
    assert outcome.extras["bytes_freed"] == 40


# ---------------------------------------------------------------------------
# clear_stalled - a permanently stuck object
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_permanently_stuck_object_stalls_reporting_deleted_so_far() -> None:
    client = _FakeS3Client(objects={"a": 1, "b": 1, "x": 1}, stuck_keys={"x"})
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "test-bucket")  # type: ignore[arg-type]

    assert outcome.success is False
    assert outcome.failure_reason == "clear_stalled"
    assert outcome.extras["deleted_count"] == 2  # a and b did go
    assert {e["Key"] for e in outcome.extras["errors"]} == {"x"}
    assert "Retry to continue" in outcome.extras["error"]


@pytest.mark.asyncio
async def test_stalled_errors_truncated_to_first_ten() -> None:
    stuck = {f"k{i}" for i in range(15)}
    client = _FakeS3Client(objects={k: 1 for k in stuck}, stuck_keys=stuck)
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "test-bucket")  # type: ignore[arg-type]

    assert outcome.failure_reason == "clear_stalled"
    assert outcome.extras["failed_count"] == 15
    assert len(outcome.extras["errors"]) == 10  # trimmed on the wire


# ---------------------------------------------------------------------------
# make_clear_bucket_handler
# ---------------------------------------------------------------------------


def _make_config(*, admin: bool = True) -> GarageConfig:
    return GarageConfig(
        enabled=True,
        container_name="garaged",
        garage_binary="/garage",
        docker_binary="/usr/bin/docker",
        config_path=Path("/opt/garage/garage.toml"),
        admin_url="http://127.0.0.1:3903" if admin else "",
        admin_token="tok" if admin else "",
    )


def test_handler_factory_returns_none_for_missing_params() -> None:
    handler = make_clear_bucket_handler(_make_config(), {"bucket_name": "x"})
    assert handler is None


def test_handler_factory_returns_none_for_bad_endpoint() -> None:
    handler = make_clear_bucket_handler(
        _make_config(),
        {
            "bucket_name": "x",
            "s3_endpoint": "not-a-url",
            "region": "garage",
            "access_key_id": "GK1",
            "secret_access_key": "secret",
        },
    )
    assert handler is None


def test_handler_factory_returns_handler_with_valid_params() -> None:
    handler = make_clear_bucket_handler(
        _make_config(),
        {
            "bucket_name": "x",
            "s3_endpoint": "http://localhost:3900",
            "region": "garage",
            "access_key_id": "GK1",
            "secret_access_key": "secret",
        },
    )
    assert handler is not None
    assert callable(handler)


def test_handler_factory_rejects_half_a_credential_pair() -> None:
    handler = make_clear_bucket_handler(
        _make_config(),
        {
            "bucket_name": "x",
            "s3_endpoint": "http://localhost:3900",
            "region": "garage",
            "access_key_id": "GK1",
        },
    )
    assert handler is None


def test_handler_factory_credential_less_requires_bucket_id() -> None:
    handler = make_clear_bucket_handler(
        _make_config(),
        {
            "s3_endpoint": "http://localhost:3900",
            "region": "garage",
        },
    )
    assert handler is None


def test_handler_factory_returns_credential_less_handler() -> None:
    handler = make_clear_bucket_handler(
        _make_config(),
        {
            "bucket_id": _PREFIX,
            "s3_endpoint": "http://localhost:3900",
            "region": "garage",
        },
    )
    assert handler is not None
    assert callable(handler)


# ---------------------------------------------------------------------------
# credential-less purge clear
# ---------------------------------------------------------------------------


class _FakeAdmin:
    """Records admin_api calls and returns configurable canned results."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.create_key_result: tuple[dict[str, Any] | None, str] = (
            {"accessKeyId": "GKPURGE", "secretAccessKey": "purge-secret"},
            "",
        )
        self.allow_result: tuple[bool, str] = (True, "")
        self.alias_result: tuple[bool, str] = (True, "")
        self.delete_key_result: tuple[bool, str] = (True, "")

    def create_key(
        self,
        *,
        admin_url: str,
        admin_token: str,
        name: str,
    ) -> tuple[dict[str, Any] | None, str]:
        self.calls.append(("create_key", {"name": name}))
        return self.create_key_result

    def allow_bucket_key(
        self,
        *,
        admin_url: str,
        admin_token: str,
        bucket_ref: str,
        access_key_id: str,
        read: bool,
        write: bool,
        owner: bool = False,
    ) -> tuple[bool, str]:
        self.calls.append(
            (
                "allow_bucket_key",
                {
                    "bucket_ref": bucket_ref,
                    "access_key_id": access_key_id,
                    "read": read,
                    "write": write,
                    "owner": owner,
                },
            )
        )
        return self.allow_result

    def add_bucket_alias_local(
        self,
        *,
        admin_url: str,
        admin_token: str,
        bucket_ref: str,
        access_key_id: str,
        local_alias: str,
    ) -> tuple[bool, str]:
        self.calls.append(
            (
                "add_bucket_alias_local",
                {
                    "bucket_ref": bucket_ref,
                    "access_key_id": access_key_id,
                    "local_alias": local_alias,
                },
            )
        )
        return self.alias_result

    def delete_key(
        self,
        *,
        admin_url: str,
        admin_token: str,
        access_key_id: str,
    ) -> tuple[bool, str]:
        self.calls.append(("delete_key", {"access_key_id": access_key_id}))
        return self.delete_key_result

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


def _patch_admin(monkeypatch: pytest.MonkeyPatch, fake: _FakeAdmin) -> None:
    for fn in (
        "create_key",
        "allow_bucket_key",
        "add_bucket_alias_local",
        "delete_key",
    ):
        monkeypatch.setattr(
            f"stormpulse.garage.jobs.clear_bucket.admin_api.{fn}",
            getattr(fake, fn),
        )


def _patch_s3_client(
    monkeypatch: pytest.MonkeyPatch,
    client: _FakeS3Client,
) -> dict[str, str]:
    """Substitute the GarageS3Client constructor; record the creds it got."""
    seen: dict[str, str] = {}

    def fake_ctor(
        *,
        endpoint: str,
        region: str,
        access_key: str,
        secret_key: str,
    ) -> _FakeS3Client:
        seen.update(
            endpoint=endpoint,
            region=region,
            access_key=access_key,
            secret_key=secret_key,
        )
        return client

    monkeypatch.setattr(
        "stormpulse.garage.jobs.clear_bucket.GarageS3Client",
        fake_ctor,
    )
    return seen


async def _run_credential_less(
    fake_admin: _FakeAdmin,
    *,
    admin: bool = True,
) -> tuple[JobOutcome, _ProgressRecorder]:
    progress = _ProgressRecorder()
    outcome = await run_clear_bucket_credential_less(
        progress=progress,
        garage_config=_make_config(admin=admin),
        bucket_id=_PREFIX,
        endpoint="http://localhost:3900",
        region="garage",
    )
    return outcome, progress


@pytest.mark.asyncio
async def test_credential_less_mints_grants_aliases_clears_destroys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAdmin()
    _patch_admin(monkeypatch, fake)
    client = _FakeS3Client(objects={"a": 1, "b": 1})
    seen = _patch_s3_client(monkeypatch, client)

    outcome, _ = await _run_credential_less(fake)

    assert outcome.success is True
    assert outcome.extras["deleted_count"] == 2
    assert outcome.extras["credential_less"] is True
    assert outcome.extras["purge_key_id"] == "GKPURGE"
    assert outcome.extras["manual_cleanup_required"] == []
    # Full sequence, key destroyed last.
    assert fake.names() == [
        "create_key",
        "allow_bucket_key",
        "add_bucket_alias_local",
        "delete_key",
    ]
    # The key is granted on the bucket ID, the clear runs via the
    # key-scoped alias (S3 addresses by name, never id), and the alias
    # carries the agent-side purge name, never an owner-chosen one.
    assert fake.calls[1][1]["bucket_ref"] == _PREFIX
    alias = fake.calls[2][1]["local_alias"]
    assert alias == f"{_PREFIX[:8]}-purge"
    assert seen["access_key"] == "GKPURGE"
    assert seen["secret_key"] == "purge-secret"


@pytest.mark.asyncio
async def test_credential_less_secret_never_in_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAdmin()
    _patch_admin(monkeypatch, fake)
    client = _FakeS3Client(objects={"a": 1})
    _patch_s3_client(monkeypatch, client)

    outcome, _ = await _run_credential_less(fake)

    wire = repr(outcome)
    assert "purge-secret" not in wire


@pytest.mark.asyncio
async def test_credential_less_unconfigured_admin_fails_loud() -> None:
    outcome, _ = await _run_credential_less(_FakeAdmin(), admin=False)

    assert outcome.success is False
    assert outcome.failure_reason == "admin_api_unconfigured"
    assert "admin_token_file" in outcome.stderr


@pytest.mark.asyncio
async def test_credential_less_mint_failure_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAdmin()
    fake.create_key_result = (None, "503 admin API down")
    _patch_admin(monkeypatch, fake)

    outcome, _ = await _run_credential_less(fake)

    assert outcome.success is False
    assert outcome.failure_reason == "purge_key_mint_failed"
    assert "503 admin API down" in outcome.stderr
    # Nothing was minted, so nothing to destroy.
    assert "delete_key" not in fake.names()


@pytest.mark.asyncio
async def test_credential_less_grant_failure_still_destroys_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAdmin()
    fake.allow_result = (False, "no such bucket")
    _patch_admin(monkeypatch, fake)

    outcome, _ = await _run_credential_less(fake)

    assert outcome.success is False
    assert outcome.failure_reason == "purge_key_grant_failed"
    assert fake.names()[-1] == "delete_key"


@pytest.mark.asyncio
async def test_credential_less_alias_failure_still_destroys_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAdmin()
    fake.alias_result = (False, "alias rejected")
    _patch_admin(monkeypatch, fake)

    outcome, _ = await _run_credential_less(fake)

    assert outcome.success is False
    assert outcome.failure_reason == "purge_alias_failed"
    assert fake.names()[-1] == "delete_key"


@pytest.mark.asyncio
async def test_credential_less_clear_failure_still_destroys_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAdmin()
    _patch_admin(monkeypatch, fake)
    # Auth failure surfaces from the list (the credential proof), not a
    # separate HeadBucket; the temp key must still be destroyed after.
    client = _FakeS3Client(
        list_raises=S3AuthError("403 Forbidden", status=403),
    )
    _patch_s3_client(monkeypatch, client)

    outcome, _ = await _run_credential_less(fake)

    assert outcome.success is False
    assert outcome.failure_reason == "auth_failed"
    assert fake.names()[-1] == "delete_key"
    assert outcome.extras["credential_less"] is True


@pytest.mark.asyncio
async def test_credential_less_leak_logged_when_clear_raises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The leaked-key trail must survive the raise path, not just the return path."""
    fake = _FakeAdmin()
    fake.delete_key_result = (False, "admin API down")
    _patch_admin(monkeypatch, fake)
    client = _FakeS3Client(list_raises=RuntimeError("mid-clear network blip"))
    _patch_s3_client(monkeypatch, client)

    with caplog.at_level("ERROR"), pytest.raises(RuntimeError):
        await _run_credential_less(fake)

    # Key delete was still attempted, and its failure is on the record.
    assert fake.names()[-1] == "delete_key"
    assert "GKPURGE" in caplog.text
    assert "could not be deleted" in caplog.text


@pytest.mark.asyncio
async def test_credential_less_leaked_key_is_loud_in_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAdmin()
    fake.delete_key_result = (False, "admin API hiccup")
    _patch_admin(monkeypatch, fake)
    client = _FakeS3Client(objects={"a": 1})
    _patch_s3_client(monkeypatch, client)

    outcome, _ = await _run_credential_less(fake)

    # The clear itself succeeded; the leaked key rides the result loudly.
    assert outcome.success is True
    assert outcome.extras["manual_cleanup_required"] == [
        {"type": "key", "id": "GKPURGE"},
    ]


# ---------------------------------------------------------------------------
# Incomplete multipart uploads: an empty object list is not an empty bucket
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_clear_reports_an_in_flight_upload_and_does_not_abort_it() -> None:
    """Objects drain; the upload is named, kept, and the fix is spelled out.

    Fail-safe KEEP. An upload seconds old is a live tenant operation, so the
    ordinary clear reports it rather than destroying it.
    """
    client = _FakeS3Client(objects={"a.bin": 10}, uploads={"inflight.bin": "u-1"})
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "bucket")  # type: ignore[arg-type]

    assert outcome.success
    assert outcome.extras["unfinished_uploads"] == 1
    assert "incomplete multipart upload" in outcome.stdout
    assert "garage_bucket_cleanup_uploads" in outcome.stdout
    assert client.aborted == [], "the ordinary clear aborted a live upload"


@pytest.mark.asyncio
async def test_clear_with_no_uploads_reports_zero_and_stays_quiet() -> None:
    """The clean case must not grow a scary message."""
    client = _FakeS3Client(objects={"a.bin": 10})
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "bucket")  # type: ignore[arg-type]

    assert outcome.extras["unfinished_uploads"] == 0
    assert "incomplete" not in outcome.stdout
    assert outcome.stdout == "Cleared 1 object(s)"


@pytest.mark.asyncio
async def test_an_unreachable_upload_check_reports_unknown_not_zero() -> None:
    """A failed check must never read as "no uploads".

    Reporting zero here would be the same lie in a new place: the clear would
    claim a clean bucket on the strength of a check that did not run.
    """
    client = _FakeS3Client(
        objects={"a.bin": 10},
        uploads_list_raises=S3Error("ListMultipartUploads -> transport error"),
    )
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "bucket")  # type: ignore[arg-type]

    assert outcome.success
    assert outcome.extras["unfinished_uploads"] is None
    assert "could not check" in outcome.stdout


# ---------------------------------------------------------------------------
# wall clock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wall_clock_backstop_is_twelve_hours() -> None:
    # The number a bucket owner reads in the give-up message. Thirty minutes was
    # short once the server paces deletes: twelve hours lets a paced clear finish
    # in one run, and the give-up shape must survive the change.
    from stormpulse.garage.jobs import clear_bucket as mod

    assert mod._MAX_WALL_SECONDS == 43200


@pytest.mark.asyncio
async def test_wall_clock_gives_up_with_the_freed_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The clock reads "just started" once, then "past the cap", so one round
    # runs before the backstop trips: stalled, with that round's freed count.
    # Faked clock, not a zero cap: a zero cap raced the wall clock.
    from stormpulse.garage.jobs import clear_bucket as mod

    readings = iter([0.0])
    monkeypatch.setattr(mod, "_elapsed", lambda started_at: next(readings, 99_999.0))
    client = _FakeS3Client(objects={"a": 1, "b": 1})
    progress = _ProgressRecorder()

    outcome = await run_clear_bucket(progress, client, "test-bucket")  # type: ignore[arg-type]

    assert outcome.success is False
    assert outcome.failure_reason == "clear_stalled"
    assert "clear exceeded 43200s" in outcome.extras["error"]
    assert outcome.extras["deleted_count"] == 2
    assert outcome.extras["bytes_freed"] == 2
    assert len(client.delete_calls) == 1
