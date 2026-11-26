"""Handler for ``garage_snapshot_and_reap_account_key``: leak-rotate steps 1+2.

Snapshot the old key's owned buckets (GetKeyInfo) before anything destructive,
then DeleteKey outright: a live compromised key keeps ``allow_create_bucket``,
so a per-bucket deny is too slow. The control plane feeds the snapshot to
``garage_converge_account_key_rotation``. Already gone (404): empty snapshot,
no-op success.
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


_TOTAL_STEPS = 2


@dataclass(frozen=True, slots=True)
class SnapshotAndReapAccountKeyResult:
    """What ``garage_snapshot_and_reap_account_key`` returns under ``result``."""

    old_key_id: str
    reaped: bool
    snapshot: list[dict[str, str]]
    garage_stderr: str
    duration_seconds: float


def make_snapshot_and_reap_account_key_handler(
    garage_config: GarageConfig,
    params: dict[str, str],
) -> JobHandler | None:
    """Build a JobHandler from runtime params. Required: ``old_key_id``."""
    if not params.get("old_key_id"):
        logger.error("garage_snapshot_and_reap_account_key missing old_key_id")
        return None
    old_key_id = params["old_key_id"]

    async def handler(progress: ProgressCallback) -> JobOutcome:
        return await run_snapshot_and_reap_account_key(
            progress=progress,
            garage_config=garage_config,
            old_key_id=old_key_id,
        )

    return handler


def _owned_snapshot(kinfo: dict[str, Any]) -> list[dict[str, Any]]:
    """``[{"id", "alias", "perms": [read, write, owner]}]`` for every bucket the
    key has any grant on.

    Per-tier: a leak-rotate must carry the compromised key's
    rw/ro attaches to the replacement, not only the buckets it owns, so the
    snapshot captures every grant and its tier (the convergence pass grants at
    that tier).
    """
    snapshot: list[dict[str, Any]] = []
    for entry in kinfo.get("buckets") or []:
        full_id = entry.get("id") or ""
        perms = entry.get("permissions") or {}
        read = bool(perms.get("read"))
        write = bool(perms.get("write"))
        owner = bool(perms.get("owner"))
        if not (full_id and (read or write or owner)):
            continue
        aliases = entry.get("localAliases") or []
        snapshot.append(
            {
                "id": full_id,
                "alias": aliases[0] if aliases else "",
                "perms": [read, write, owner],
            }
        )
    return snapshot


async def run_snapshot_and_reap_account_key(
    progress: ProgressCallback,
    garage_config: GarageConfig,
    old_key_id: str,
) -> JobOutcome:
    """Snapshot the key's owned buckets, then delete the key object."""
    started_at = time.monotonic()
    admin_url, admin_token = garage_config.admin_url, garage_config.admin_token
    if not (admin_url and admin_token):
        return _failure(
            failure_reason=FailureReason.ADMIN_API_UNCONFIGURED,
            old_key_id=old_key_id,
            stderr=(
                "Garage admin API not configured (admin_url + admin_token); set "
                "[garage] admin_url and admin_token_file."
            ),
            started_at=started_at,
        )

    # ---- Step 1: snapshot (before anything destructive) ----
    await progress("starting", 0, _TOTAL_STEPS, "Snapshotting owned buckets")
    kinfo, kerr = await asyncio.to_thread(
        admin_api.get_key_info,
        admin_url=admin_url,
        admin_token=admin_token,
        access_key_id=old_key_id,
    )
    if kinfo is None:
        if admin_api.is_not_found(kerr):
            # Already gone: empty snapshot, nothing to reap. Fallback to
            # manual re-claim is the account's path (no snapshot to converge).
            return _success(old_key_id, snapshot=[], started_at=started_at)
        return _failure(
            failure_reason=FailureReason.SNAPSHOT_READ_FAILED,
            old_key_id=old_key_id,
            stderr=kerr,
            started_at=started_at,
        )
    snapshot = _owned_snapshot(kinfo)

    # ---- Step 2: reap the key object now ----
    await progress("running", 1, _TOTAL_STEPS, "Deleting compromised key")
    ok, err = await asyncio.to_thread(
        admin_api.delete_key,
        admin_url=admin_url,
        admin_token=admin_token,
        access_key_id=old_key_id,
    )
    if not (ok or admin_api.is_not_found(err)):
        # The kill did not land: do NOT certify gone. The caller retries the whole
        # snapshot-and-reap (re-snapshot is idempotent).
        return _failure(
            failure_reason=FailureReason.REAP_FAILED,
            old_key_id=old_key_id,
            stderr=err,
            started_at=started_at,
        )

    return _success(old_key_id, snapshot=snapshot, started_at=started_at)


def _success(
    old_key_id: str,
    *,
    snapshot: list[dict[str, str]],
    started_at: float,
) -> JobOutcome:
    return JobOutcome(
        success=True,
        exit_code=0,
        stdout=f"Snapshotted {len(snapshot)} bucket(s) and reaped {old_key_id}",
        extras={
            "old_key_id": old_key_id,
            "reaped": True,
            "snapshot": snapshot,
            "garage_stderr": "",
            "duration_seconds": _elapsed(started_at),
        },
    )


def _failure(
    *,
    failure_reason: FailureReason,
    old_key_id: str,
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
            "old_key_id": old_key_id,
            "reaped": False,
            "snapshot": [],
            "garage_stderr": stderr,
            "duration_seconds": _elapsed(started_at),
        },
    )


def _elapsed(started_at: float) -> float:
    return round(time.monotonic() - started_at, 3)
