"""Handler for ``garage_bucket_clear``: bulk-delete a bucket via local S3.

Owner-secret mode: the secret lives in memory for the job only, never
persisted or logged. Purge mode (``bucket_id`` only): mint a temp key, grant
it, give it a throwaway local alias (S3 addresses by name and local aliases
are key-scoped, so the key resolves nothing without one), clear, destroy.
The temp secret never leaves the node. Failures: ``auth_failed``,
``clear_stalled``, ``admin_api_unconfigured``, ``purge_*_failed``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from stormpulse.commands.jobs import JobHandler, JobOutcome, ProgressCallback
from stormpulse.garage import admin_api
from stormpulse.garage.config import GarageConfig
from stormpulse.garage.s3 import (
    GarageS3Client,
    S3AuthError,
    S3Error,
)
from stormpulse.protocol import FailureReason

logger = logging.getLogger(__name__)


_DELETE_BATCH_SIZE = 250  # Keep each DeleteObjects well under the 30s socket read.
_MAX_REPORTED_ERRORS = 10  # Trim the errors array on the wire to keep messages small.
_MAX_NO_PROGRESS_ROUNDS = 3  # Consecutive rounds freeing zero objects before giving up.
# TODO: this hand-rolled drain loop exists only because Garage has no native
# clear. Direction: the owner-credential mode leaves the ``garage`` group and
# becomes an rclone-backed job (``rclone size`` for an exact total, ``rclone
# delete`` never ``purge``, ``rclone size`` again as the convergence proof) on a
# box that advertises ``rclone``. The credential-less mode splits: this node keeps
# only the mint-a-throwaway-key / delete-it steps over the admin API, and the
# delete itself runs on that same rclone job, on a key this node minted for it,
# so no owner credential ever reaches a job. Behaviours the rclone job must
# keep: no wall clock (the cap here only ever bounded custody of a credential),
# a no-progress kill reported as ``clear_stalled`` with the window measured on a
# real run rather than copied from _MAX_NO_PROGRESS_ROUNDS, and that window as a
# parameter so a harness reaches the stalled outcome in seconds.
_MAX_WALL_SECONDS = (
    1800  # Hard backstop: a clear never runs longer than this (600 until 0.5.1).
)


@dataclass(frozen=True, slots=True)
class ClearBucketResult:
    """What ``garage_bucket_clear`` returns under ``result``; the purge path adds
    the credential-less fields and the upload abort count."""

    deleted_count: int
    bytes_freed: int
    failed_count: int
    errors: list[dict[str, str]]
    duration_seconds: float
    error: str | None = None
    unfinished_uploads: int | None = None
    uploads_aborted: int | None = None
    credential_less: bool | None = None
    purge_key_id: str | None = None
    manual_cleanup_required: list[dict[str, str]] | None = None


def make_clear_bucket_handler(
    garage_config: GarageConfig,
    params: dict[str, str],
) -> JobHandler | None:
    """Build a JobHandler for ``garage_bucket_clear`` from runtime params.

    ``bucket_name`` + endpoint + region + key pair selects owner-secret mode;
    ``bucket_id`` + endpoint + region with no credentials selects purge.
    None when neither fits, so the caller emits a structured failure.
    """
    has_key_id = bool(params.get("access_key_id"))
    has_secret = bool(params.get("secret_access_key"))
    if has_key_id != has_secret:
        logger.error(
            "garage_bucket_clear got half a credential pair; send both "
            "access_key_id and secret_access_key for a customer-secret "
            "clear, or neither plus bucket_id for a credential-less "
            "purge clear",
        )
        return None

    if not (params.get("s3_endpoint") and params.get("region")):
        logger.error(
            "garage_bucket_clear missing required params: %s",
            [k for k in ("s3_endpoint", "region") if not params.get(k)],
        )
        return None
    endpoint = params["s3_endpoint"]
    region = params["region"]

    if not has_key_id:
        if not params.get("bucket_id"):
            logger.error(
                "garage_bucket_clear without credentials requires bucket_id "
                "(the 16-char garage_bucket_id, never the local alias)",
            )
            return None
        bucket_id = params["bucket_id"]

        async def credential_less_handler(
            progress: ProgressCallback,
        ) -> JobOutcome:
            return await run_clear_bucket_credential_less(
                progress=progress,
                garage_config=garage_config,
                bucket_id=bucket_id,
                endpoint=endpoint,
                region=region,
            )

        return credential_less_handler

    if not params.get("bucket_name"):
        logger.error(
            "garage_bucket_clear missing required param: bucket_name",
        )
        return None

    bucket = params["bucket_name"]
    access_key = params["access_key_id"]
    secret_key = params["secret_access_key"]

    try:
        client = GarageS3Client(
            endpoint=endpoint,
            region=region,
            access_key=access_key,
            secret_key=secret_key,
        )
    except ValueError:
        logger.exception("Failed to construct GarageS3Client for clear_bucket")
        return None

    async def handler(progress: ProgressCallback) -> JobOutcome:
        return await run_clear_bucket(progress, client, bucket)

    return handler


async def run_clear_bucket_credential_less(
    *,
    progress: ProgressCallback,
    garage_config: GarageConfig,
    bucket_id: str,
    endpoint: str,
    region: str,
) -> JobOutcome:
    """Mint a temporary key, alias it onto the bucket, clear, destroy the key.

    The purge path: at purge time there is no bucket-owner session, so no
    owner secret can ride in the envelope. The key is
    minted first; everything after runs under a finally that deletes it, so
    no failure path leaks a live key. Deleting the key drops its local
    alias with it.
    """
    started_at = time.monotonic()
    admin_url, admin_token = garage_config.admin_url, garage_config.admin_token
    if not (admin_url and admin_token):
        # Fail loud: a credential-less clear never silently no-ops.
        return _credential_less_failure(
            failure_reason=FailureReason.ADMIN_API_UNCONFIGURED,
            stderr=(
                "Garage admin API not configured (admin_url + admin_token); set "
                "[garage] admin_url and admin_token_file."
            ),
            started_at=started_at,
        )

    # Agent-side naming, like provisioning: never the owner's chosen name.
    purge_name = f"{bucket_id[:8]}-purge"

    await progress("starting", 0, None, "Minting temporary purge key")
    key_info, err = await asyncio.to_thread(
        admin_api.create_key,
        admin_url=admin_url,
        admin_token=admin_token,
        name=purge_name,
    )
    access_key_id = (key_info or {}).get("accessKeyId") or ""
    temp_secret = (key_info or {}).get("secretAccessKey") or ""
    if not (access_key_id and temp_secret):
        return _credential_less_failure(
            failure_reason=FailureReason.PURGE_KEY_MINT_FAILED,
            stderr=(
                f"CreateKey failed for purge key {purge_name!r}: "
                f"{err or 'no key material in response'}"
            ),
            started_at=started_at,
        )

    try:
        outcome = await _clear_with_temp_key(
            progress=progress,
            admin_url=admin_url,
            admin_token=admin_token,
            bucket_id=bucket_id,
            endpoint=endpoint,
            region=region,
            access_key_id=access_key_id,
            temp_secret=temp_secret,
            purge_alias=purge_name,
            started_at=started_at,
        )
    finally:
        key_deleted, delete_err = await asyncio.to_thread(
            admin_api.delete_key,
            admin_url=admin_url,
            admin_token=admin_token,
            access_key_id=access_key_id,
        )
        if not key_deleted:
            # A leaked purge key holds read/write on a tenant bucket. Logged
            # HERE so the trail survives even when the clear raised or was
            # cancelled and no outcome ever reaches the wire.
            logger.error(
                "purge key %s could not be deleted after clear of bucket %s: %s; "
                "delete it via the admin API (DeleteKey)",
                access_key_id,
                bucket_id[:16],
                delete_err,
            )

    outcome.extras["credential_less"] = True
    outcome.extras["purge_key_id"] = access_key_id
    if key_deleted:
        outcome.extras.setdefault("manual_cleanup_required", [])
    else:
        # Loud on the wire too, so the operator sees it in the result.
        outcome.extras["manual_cleanup_required"] = [
            {"type": "key", "id": access_key_id},
        ]
    return outcome


async def _clear_with_temp_key(
    *,
    progress: ProgressCallback,
    admin_url: str,
    admin_token: str,
    bucket_id: str,
    endpoint: str,
    region: str,
    access_key_id: str,
    temp_secret: str,
    purge_alias: str,
    started_at: float,
) -> JobOutcome:
    """Grant + alias the minted key, then run the ordinary clear via the alias."""
    ok, err = await asyncio.to_thread(
        admin_api.allow_bucket_key,
        admin_url=admin_url,
        admin_token=admin_token,
        bucket_ref=bucket_id,
        access_key_id=access_key_id,
        read=True,
        write=True,
    )
    if not ok:
        return _credential_less_failure(
            failure_reason=FailureReason.PURGE_KEY_GRANT_FAILED,
            stderr=f"AllowBucketKey failed for bucket {bucket_id[:16]}: {err}",
            started_at=started_at,
        )

    ok, err = await asyncio.to_thread(
        admin_api.add_bucket_alias_local,
        admin_url=admin_url,
        admin_token=admin_token,
        bucket_ref=bucket_id,
        access_key_id=access_key_id,
        local_alias=purge_alias,
    )
    if not ok:
        return _credential_less_failure(
            failure_reason=FailureReason.PURGE_ALIAS_FAILED,
            stderr=(
                f"AddBucketAlias (local) failed for bucket {bucket_id[:16]}: "
                f"{err}. Without a key-scoped alias the minted key cannot "
                "address the bucket over S3."
            ),
            started_at=started_at,
        )

    try:
        client = GarageS3Client(
            endpoint=endpoint,
            region=region,
            access_key=access_key_id,
            secret_key=temp_secret,
        )
    except ValueError as exc:
        return _credential_less_failure(
            failure_reason=FailureReason.OS_ERROR,
            stderr=f"Failed to construct S3 client for purge clear: {exc}",
            started_at=started_at,
        )

    outcome = await run_clear_bucket(progress, client, purge_alias)

    # Purge may abort in-flight uploads an ordinary clear must keep: the bucket
    # is being destroyed, and leftover parts are unreachable resident bytes.
    aborted = await _abort_all_uploads(client, purge_alias)
    outcome.extras["uploads_aborted"] = aborted
    if aborted:
        outcome.extras["unfinished_uploads"] = 0
    return outcome


async def _abort_all_uploads(client: GarageS3Client, bucket: str) -> int:
    """Abort every in-flight upload in a bucket being purged. Returns the count.

    Best-effort per upload: one that will not abort is logged and the rest
    still go, since leaving the others resident helps nobody.
    """
    try:
        listing = await asyncio.to_thread(client.list_multipart_uploads, bucket)
    except S3Error as exc:
        logger.warning("could not list uploads to abort in %s: %s", bucket, exc)
        return 0
    aborted = 0
    for upload in listing.uploads:
        try:
            await asyncio.to_thread(
                client.abort_multipart_upload, bucket, upload.key, upload.upload_id
            )
        except S3Error as exc:
            logger.warning(
                "could not abort upload %s of %s in %s: %s",
                upload.upload_id[:12],
                upload.key,
                bucket,
                exc,
            )
            continue
        aborted += 1
    return aborted


def _credential_less_failure(
    *,
    failure_reason: FailureReason,
    stderr: str,
    started_at: float,
) -> JobOutcome:
    """A failure outcome shaped like run_clear_bucket's, pre-clear."""
    return JobOutcome(
        success=False,
        exit_code=-1,
        stderr=stderr,
        failure_reason=failure_reason,
        extras={
            "deleted_count": 0,
            "bytes_freed": 0,
            "failed_count": 0,
            "errors": [],
            "duration_seconds": _elapsed(started_at),
            "error": stderr,
        },
    )


async def run_clear_bucket(
    progress: ProgressCallback,
    client: GarageS3Client,
    bucket: str,
) -> JobOutcome:
    """Drain every object from ``bucket`` via the local Garage S3 endpoint.

    A self-converging loop: list one page, delete it in batches, re-list. An
    empty list is the only success proof, so an unconfirmed delete just
    reappears and is retried, and memory stays O(one page). Progress counts
    confirmed deletes and bytes up. Gives up after ``_MAX_NO_PROGRESS_ROUNDS``
    idle rounds or ``_MAX_WALL_SECONDS``; a re-dispatch resumes safely.
    """
    started_at = time.monotonic()
    deleted_total = 0
    bytes_freed = 0
    no_progress_rounds = 0
    last_errors: list[dict[str, str]] = []
    last_transport: str | None = None

    # Leave the "0 objects" state immediately: a large bucket's first list can
    # take a beat, and the caller must see the job is alive before then.
    await progress("running", 0, None, "Clearing", bytes_freed=0)

    while True:
        if _elapsed(started_at) > _MAX_WALL_SECONDS:
            return _clear_stalled(
                deleted_total,
                bytes_freed,
                last_errors,
                last_transport or f"clear exceeded {_MAX_WALL_SECONDS}s",
                started_at,
            )

        # The first signed list is the credential proof. S3AuthError is caught
        # before S3Error (its base) so a wrong secret reports auth_failed.
        try:
            page = await asyncio.to_thread(client.list_objects_v2, bucket)
        except S3AuthError as exc:
            return _auth_failure(exc, started_at)
        except S3Error as exc:
            no_progress_rounds += 1
            last_transport = str(exc)
            if no_progress_rounds >= _MAX_NO_PROGRESS_ROUNDS:
                return _clear_stalled(
                    deleted_total, bytes_freed, last_errors, last_transport, started_at
                )
            continue

        if not page.contents:
            break  # Empty list: the bucket is drained. This is the success proof.

        size_by_key = {o.key: o.size for o in page.contents}
        keys = list(size_by_key)
        deleted_before = deleted_total
        last_errors = []

        for i in range(0, len(keys), _DELETE_BATCH_SIZE):
            batch = keys[i : i + _DELETE_BATCH_SIZE]
            try:
                result = await asyncio.to_thread(client.delete_objects, bucket, batch)
            except S3Error as exc:
                # Transient: bail this page and re-list. Garage may have deleted
                # some of the batch server-side; those keys won't come back, so
                # the loop still makes forward progress.
                last_transport = str(exc)
                break
            deleted_total += len(result.deleted)
            bytes_freed += sum(size_by_key.get(k, 0) for k in result.deleted)
            last_errors.extend(
                {"Key": err.key, "Code": err.code, "Message": err.message}
                for err in result.errors
            )
            await progress(
                "running",
                deleted_total,
                None,
                f"Deleted {deleted_total}",
                bytes_freed=bytes_freed,
            )

        if deleted_total == deleted_before:
            no_progress_rounds += 1
            if no_progress_rounds >= _MAX_NO_PROGRESS_ROUNDS:
                return _clear_stalled(
                    deleted_total,
                    bytes_freed,
                    last_errors,
                    last_transport or "no objects could be deleted",
                    started_at,
                )
        else:
            no_progress_rounds = 0

    # An empty list is not proof of empty: incomplete multipart parts stay
    # resident and are invisible to ListObjectsV2 (and uncounted by quota), so
    # "cleared" without this check would hide the bucket owner's bytes.
    unfinished = await _count_unfinished_uploads(client, bucket)

    await progress("finalizing", deleted_total, None, "Done", bytes_freed=bytes_freed)
    return JobOutcome(
        success=True,
        exit_code=0,
        stdout=_clear_summary(deleted_total, unfinished),
        extras={
            "deleted_count": deleted_total,
            "bytes_freed": bytes_freed,
            "failed_count": 0,
            "errors": [],
            "unfinished_uploads": unfinished,
            "duration_seconds": _elapsed(started_at),
        },
    )


async def _count_unfinished_uploads(client: GarageS3Client, bucket: str) -> int | None:
    """How many multipart uploads are still in flight. None if unknowable.

    Best-effort by design: a failure to run this check must not fail a clear
    that already drained every object. But it must not read as zero either,
    so an unchecked bucket reports None and the summary says so.
    """
    try:
        result = await asyncio.to_thread(client.list_multipart_uploads, bucket)
    except S3Error as exc:
        logger.warning(
            "could not list multipart uploads for %s after clear; "
            "cannot confirm the bucket holds nothing: %s",
            bucket,
            exc,
        )
        return None
    return len(result.uploads)


def _clear_summary(deleted_total: int, unfinished: int | None) -> str:
    """The operator- and owner-facing line. Never claims more than it knows."""
    base = f"Cleared {deleted_total} object(s)"
    if unfinished is None:
        return f"{base}; could not check for incomplete multipart uploads"
    if unfinished:
        return (
            f"{base}; {unfinished} incomplete multipart upload(s) still hold "
            f"data in this bucket. They are invisible to the object list and "
            f"are not counted against the bucket quota. Abort them with "
            f"garage_bucket_cleanup_uploads."
        )
    return base


def _auth_failure(exc: S3Error, started_at: float) -> JobOutcome:
    """Wrong-credential outcome. Distinct reason so consumers don't retry it."""
    return JobOutcome(
        success=False,
        exit_code=-1,
        stderr=f"Authentication failed: {exc}",
        failure_reason=FailureReason.AUTH_FAILED,
        extras={
            "deleted_count": 0,
            "bytes_freed": 0,
            "failed_count": 0,
            "errors": [],
            "duration_seconds": _elapsed(started_at),
            "error": "Could not authenticate. Check your Admin secret key.",
        },
    )


def _clear_stalled(
    deleted_total: int,
    bytes_freed: int,
    errors: list[dict[str, str]],
    detail: str,
    started_at: float,
) -> JobOutcome:
    """Gave-up outcome: freed what it could, the rest awaits a retry.

    Not a partial-success accounting claim - the bucket is simply not yet
    empty. Re-dispatch (dashboard retry or purge tick) resumes from here.
    """
    return JobOutcome(
        success=False,
        exit_code=-1,
        stderr=f"Clear stalled after freeing {deleted_total} object(s): {detail}",
        failure_reason=FailureReason.CLEAR_STALLED,
        extras={
            "deleted_count": deleted_total,
            "bytes_freed": bytes_freed,
            "failed_count": len(errors),
            "errors": errors[:_MAX_REPORTED_ERRORS],
            "duration_seconds": _elapsed(started_at),
            "error": (
                f"Cleared {deleted_total} object(s) but could not finish "
                f"({detail}). Retry to continue."
            ),
        },
    )


def _elapsed(started_at: float) -> float:
    return round(time.monotonic() - started_at, 3)
