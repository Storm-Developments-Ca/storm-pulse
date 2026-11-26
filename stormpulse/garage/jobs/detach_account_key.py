"""Handler for ``garage_detach_account_key``: remove one key's grant on a bucket.

DenyBucketKey, then RemoveBucketAlias (local; the admin key's alias keeps the
bucket named), then a GetKeyInfo read-back confirming the grant is gone. The
key survives. Confirmed only by the deny result plus that read-back, never a
404 or a reconcile snapshot. A failed alias drop is cosmetic: flagged for
manual cleanup, the detach still succeeds.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from stormpulse.commands.jobs import JobHandler, JobOutcome, ProgressCallback
from stormpulse.garage import admin_api
from stormpulse.garage.config import GarageConfig
from stormpulse.protocol import FailureReason

logger = logging.getLogger(__name__)


_TOTAL_STEPS = 3


@dataclass(frozen=True, slots=True)
class DetachAccountKeyResult:
    """What ``garage_detach_account_key`` returns under ``result``."""

    bucket_id: str
    account_key_id: str
    confirmed_detached: bool
    manual_cleanup_required: list[dict[str, Any]]
    garage_stderr: str
    duration_seconds: float
    alias_removed: bool | None = None


def make_detach_account_key_handler(
    garage_config: GarageConfig,
    params: dict[str, str],
) -> JobHandler | None:
    """Build a JobHandler from runtime params.

    Required: ``bucket_id``, ``account_key_id``, ``local_alias``. Returns
    ``None`` if any are missing.
    """
    required = ("bucket_id", "account_key_id", "local_alias")
    if not all(params.get(k) for k in required):
        logger.error(
            "garage_detach_account_key missing required params: %s",
            [k for k in required if not params.get(k)],
        )
        return None

    bucket_id = params["bucket_id"]
    account_key_id = params["account_key_id"]
    local_alias = params["local_alias"]

    async def handler(progress: ProgressCallback) -> JobOutcome:
        return await run_detach_account_key(
            progress=progress,
            garage_config=garage_config,
            bucket_id=bucket_id,
            account_key_id=account_key_id,
            local_alias=local_alias,
        )

    return handler


async def run_detach_account_key(
    progress: ProgressCallback,
    garage_config: GarageConfig,
    bucket_id: str,
    account_key_id: str,
    local_alias: str,
) -> JobOutcome:
    """Deny the grant, drop the alias, and confirm the grant is gone."""
    started_at = time.monotonic()
    admin_url, admin_token = garage_config.admin_url, garage_config.admin_token
    if not (admin_url and admin_token):
        # Fail loud: a migrated operation never silently no-ops.
        return _failure(
            failure_reason=FailureReason.ADMIN_API_UNCONFIGURED,
            bucket_id=bucket_id,
            account_key_id=account_key_id,
            stderr=(
                "Garage admin API not configured (admin_url + admin_token); set "
                "[garage] admin_url and admin_token_file."
            ),
            started_at=started_at,
        )

    # ---- Step 1: DenyBucketKey (the security-critical step) ----
    await progress("starting", 0, _TOTAL_STEPS, "Revoking account-key grant")
    ok, err = await asyncio.to_thread(
        admin_api.deny_bucket_key,
        admin_url=admin_url,
        admin_token=admin_token,
        bucket_ref=bucket_id,
        access_key_id=account_key_id,
        read=True,
        write=True,
        owner=True,
    )
    if not ok:
        return _failure(
            failure_reason=FailureReason.GRANT_REVOKE_FAILED,
            bucket_id=bucket_id,
            account_key_id=account_key_id,
            stderr=err,
            started_at=started_at,
        )

    # ---- Step 2: RemoveBucketAlias (cosmetic; best-effort) ----
    await progress("running", 1, _TOTAL_STEPS, "Dropping account-key alias")
    alias_ok, _ = await asyncio.to_thread(
        admin_api.remove_bucket_alias_local,
        admin_url=admin_url,
        admin_token=admin_token,
        bucket_ref=bucket_id,
        access_key_id=account_key_id,
        local_alias=local_alias,
    )
    manual: list[dict[str, Any]] = []
    if not alias_ok:
        manual.append(
            {
                "type": "local_alias",
                "key_id": account_key_id,
                "alias": local_alias,
            }
        )

    # ---- Step 3: read-back confirmation (the Q1 grant-absent proof) ----
    await progress("running", 2, _TOTAL_STEPS, "Confirming grant removed")
    kinfo, kerr = await asyncio.to_thread(
        admin_api.get_key_info,
        admin_url=admin_url,
        admin_token=admin_token,
        access_key_id=account_key_id,
    )
    if kinfo is None:
        # The key itself being gone (404) also means the grant is gone, but
        # detach should never destroy the key; treat an unreadable key as
        # unconfirmed rather than asserting success.
        return _failure(
            failure_reason=FailureReason.GRANT_ABSENCE_UNCONFIRMED,
            bucket_id=bucket_id,
            account_key_id=account_key_id,
            stderr=f"read-back GetKeyInfo failed: {kerr}",
            started_at=started_at,
        )
    if _still_granted(kinfo, bucket_id):
        return _failure(
            failure_reason=FailureReason.GRANT_STILL_PRESENT,
            bucket_id=bucket_id,
            account_key_id=account_key_id,
            stderr=(
                "DenyBucketKey returned success but the read-back still shows "
                "the account key holding a grant on the bucket."
            ),
            started_at=started_at,
        )

    # ---- Success: grant confirmed gone ----
    await progress("finalizing", _TOTAL_STEPS, _TOTAL_STEPS, "Account key detached")
    return JobOutcome(
        success=True,
        exit_code=0,
        stdout=f"Account key {account_key_id} detached from {bucket_id[:16]}",
        extras={
            "bucket_id": bucket_id[:16],
            "account_key_id": account_key_id,
            "confirmed_detached": True,
            "alias_removed": alias_ok,
            "manual_cleanup_required": manual,
            "garage_stderr": "",
            "duration_seconds": _elapsed(started_at),
        },
    )


def _still_granted(kinfo: dict[str, Any], bucket_id: str) -> bool:
    """True if the key's read-back still shows any permission on the bucket.

    Grant-absent means the bucket is either gone from the key's ``buckets``
    list, or present with every permission false. ``bucket_id`` is the control
    plane's 16-char prefix; Garage's entries carry the full id, matched by prefix.
    """
    for entry in kinfo.get("buckets") or []:
        full_id = entry.get("id") or ""
        if not full_id.startswith(bucket_id):
            continue
        perms = entry.get("permissions") or {}
        return any(bool(perms.get(p)) for p in ("read", "write", "owner"))
    return False


def _failure(
    *,
    failure_reason: FailureReason,
    bucket_id: str,
    account_key_id: str,
    stderr: str,
    started_at: float,
) -> JobOutcome:
    return JobOutcome(
        success=False,
        exit_code=-1,
        stdout="",
        stderr=stderr,
        failure_reason=failure_reason,
        extras={
            "bucket_id": bucket_id[:16],
            "account_key_id": account_key_id,
            "confirmed_detached": False,
            "manual_cleanup_required": [],
            "garage_stderr": stderr,
            "duration_seconds": _elapsed(started_at),
        },
    )


def _elapsed(started_at: float) -> float:
    return round(time.monotonic() - started_at, 3)
