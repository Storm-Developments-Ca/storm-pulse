"""Handler for ``garage_get_key_buckets``: read-only ``GetKeyInfo``.

The control plane stores no key -> bucket links, so the per-key list and
revoke at-risk split come from this live read. ``owned_buckets`` is
owner-only; ``bucket_grants`` carries every grant's raw booleans so an
rw/ro attach reads as a grant, not ownership. A gone key (404) is empty.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from stormpulse.commands.jobs import JobHandler, JobOutcome, ProgressCallback
from stormpulse.garage import admin_api
from stormpulse.garage.config import GarageConfig
from stormpulse.protocol import FailureReason

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class GetKeyBucketsResult:
    """What ``garage_get_key_buckets`` returns under ``result``."""

    key_id: str
    owned_buckets: list[dict[str, str]]
    bucket_grants: list[dict[str, object]]
    garage_stderr: str
    duration_seconds: float


def make_get_key_buckets_handler(
    garage_config: GarageConfig,
    params: dict[str, str],
) -> JobHandler | None:
    """Build a JobHandler from runtime params. Required: ``key_id``."""
    if not params.get("key_id"):
        logger.error("garage_get_key_buckets missing required param: key_id")
        return None
    key_id = params["key_id"]

    async def handler(progress: ProgressCallback) -> JobOutcome:
        return await run_get_key_buckets(
            progress=progress,
            garage_config=garage_config,
            key_id=key_id,
        )

    return handler


async def run_get_key_buckets(
    progress: ProgressCallback,
    garage_config: GarageConfig,
    key_id: str,
) -> JobOutcome:
    """Return ``[{id, alias}]`` for every bucket the key owns."""
    started_at = time.monotonic()
    admin_url, admin_token = garage_config.admin_url, garage_config.admin_token
    if not (admin_url and admin_token):
        return _failure(
            failure_reason=FailureReason.ADMIN_API_UNCONFIGURED,
            key_id=key_id,
            stderr=(
                "Garage admin API not configured (admin_url + admin_token); set "
                "[garage] admin_url and admin_token_file."
            ),
            started_at=started_at,
        )

    await progress("starting", 0, 1, "Reading key buckets")
    kinfo, err = await asyncio.to_thread(
        admin_api.get_key_info,
        admin_url=admin_url,
        admin_token=admin_token,
        access_key_id=key_id,
    )
    if kinfo is None:
        if admin_api.is_not_found(err):
            return _success(key_id, owned=[], grants=[], started_at=started_at)
        return _failure(
            failure_reason=FailureReason.KEY_READ_FAILED,
            key_id=key_id,
            stderr=err,
            started_at=started_at,
        )

    owned: list[dict[str, str]] = []
    grants: list[dict[str, object]] = []
    for entry in kinfo.get("buckets") or []:
        full_id = entry.get("id") or ""
        if not full_id:
            continue
        perms = entry.get("permissions") or {}
        # Garage 2.4 lists a detached bucket with every permission false; 2.3 omitted it.
        if not any(perms.get(p) for p in ("read", "write", "owner")):
            continue
        aliases = entry.get("localAliases") or []
        alias = aliases[0] if aliases else ""
        grants.append(
            {
                "id": full_id,
                "alias": alias,
                "read": bool(perms.get("read")),
                "write": bool(perms.get("write")),
                "owner": bool(perms.get("owner")),
            }
        )
        if perms.get("owner"):
            owned.append({"id": full_id, "alias": alias})
    return _success(key_id, owned=owned, grants=grants, started_at=started_at)


def _success(
    key_id: str,
    *,
    owned: list[dict[str, str]],
    grants: list[dict[str, object]],
    started_at: float,
) -> JobOutcome:
    return JobOutcome(
        success=True,
        exit_code=0,
        stdout=f"Key {key_id} reaches {len(grants)} bucket(s), owns {len(owned)}",
        extras={
            "key_id": key_id,
            "owned_buckets": owned,
            "bucket_grants": grants,
            "garage_stderr": "",
            "duration_seconds": _elapsed(started_at),
        },
    )


def _failure(
    *,
    failure_reason: FailureReason,
    key_id: str,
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
            "key_id": key_id,
            "owned_buckets": [],
            "bucket_grants": [],
            "garage_stderr": stderr,
            "duration_seconds": _elapsed(started_at),
        },
    )


def _elapsed(started_at: float) -> float:
    return round(time.monotonic() - started_at, 3)
