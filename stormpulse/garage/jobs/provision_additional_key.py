"""Handler for ``garage_provision_additional_key``: add an rw/ro key to a bucket.

Create key, allow permissions, attach local alias, via the admin HTTP API.
Rollback runs in reverse and never touches the bucket. The bucket ref is the
16-char ``garage_bucket_id`` prefix; the admin client resolves the full id.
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
from stormpulse.garage.jobs import (
    RollbackStatus,
    create_key_miss,
    final_reason,
    key_left_by_name,
)
from stormpulse.garage.tiers import TIER_PERMS
from stormpulse.protocol import FailureReason

logger = logging.getLogger(__name__)


_TOTAL_STEPS = 3


# Here the ``all`` tier mints an owner key onto a bucket whose owner slot is
# free - the claim-admin path for an adopted bucket. rw/ro remain non-owner
# tiered keys added to a bucket that already has one.


@dataclass(frozen=True, slots=True)
class ProvisionAdditionalKeyResult:
    """What ``garage_provision_additional_key`` returns under ``result``."""

    new_key_id: str | None
    key_tier: str
    step_completed: str | None
    step_failed: str | None
    rollback_status: str
    manual_cleanup_required: list[dict[str, str]]
    garage_stderr: str
    duration_seconds: float
    new_secret: str | None = None
    new_key_name: str | None = None


def make_provision_additional_key_handler(
    garage_config: GarageConfig,
    params: dict[str, str],
) -> JobHandler | None:
    """Build a JobHandler from runtime params.

    Required params: ``new_key_name``, ``bucket_id``, ``local_alias``,
    ``key_tier`` (one of ``rw``, ``ro``). Returns ``None`` if any are
    missing or ``key_tier`` is invalid.
    """
    required = ("new_key_name", "bucket_id", "local_alias", "key_tier")
    if not all(params.get(k) for k in required):
        logger.error(
            "garage_provision_additional_key missing required params: %s",
            [k for k in required if not params.get(k)],
        )
        return None
    if params["key_tier"] not in TIER_PERMS:
        logger.error(
            "garage_provision_additional_key invalid key_tier: %s",
            params["key_tier"],
        )
        return None

    new_key_name = params["new_key_name"]
    bucket_id = params["bucket_id"]
    local_alias = params["local_alias"]
    key_tier = params["key_tier"]

    async def handler(progress: ProgressCallback) -> JobOutcome:
        return await run_provision_additional_key(
            progress=progress,
            garage_config=garage_config,
            new_key_name=new_key_name,
            bucket_id=bucket_id,
            local_alias=local_alias,
            key_tier=key_tier,
        )

    return handler


@dataclass
class _AdditionalKeyState:
    """What's been created so far, for rollback."""

    bucket_id: str
    local_alias: str
    key_tier: str
    new_key_id: str | None = None
    perms_granted: bool = False
    step_completed: str | None = None


async def run_provision_additional_key(
    progress: ProgressCallback,
    garage_config: GarageConfig,
    new_key_name: str,
    bucket_id: str,
    local_alias: str,
    key_tier: str,
) -> JobOutcome:
    """Create a new tiered key, grant it permissions on the bucket, and
    attach a local alias. Three steps with atomic rollback.
    """
    started_at = time.monotonic()
    state = _AdditionalKeyState(
        bucket_id=bucket_id,
        local_alias=local_alias,
        key_tier=key_tier,
    )

    if key_tier not in TIER_PERMS:
        # Defensive: handler factory rejects this, but enforce here too.
        return _failure(
            failure_reason=FailureReason.INVALID_KEY_TIER,
            step_failed=None,
            state=state,
            stderr=f"key_tier must be one of {tuple(TIER_PERMS)}, got {key_tier!r}",
            started_at=started_at,
            rollback_status=RollbackStatus.NOT_REQUIRED,
            extras_extra={},
        )

    admin_url, admin_token = garage_config.admin_url, garage_config.admin_token
    if not (admin_url and admin_token):
        # Fail loud: a migrated operation never silently no-ops.
        return _failure(
            failure_reason=FailureReason.ADMIN_API_UNCONFIGURED,
            step_failed=None,
            state=state,
            stderr=(
                "Garage admin API not configured (admin_url + admin_token); set "
                "[garage] admin_url and admin_token_file."
            ),
            started_at=started_at,
            rollback_status=RollbackStatus.NOT_REQUIRED,
            extras_extra={},
        )

    read, write, owner = TIER_PERMS[key_tier]
    new_secret: str | None = None

    # ---- Step 1: CreateKey ----
    await progress(
        "starting",
        0,
        _TOTAL_STEPS,
        "Creating new key",
        object=new_key_name,
        step="new_key_create",
    )
    info, err = await asyncio.to_thread(
        admin_api.create_key,
        admin_url=admin_url,
        admin_token=admin_token,
        name=new_key_name,
    )
    if info is None:
        miss = create_key_miss(err, new_key_name, FailureReason.NEW_KEY_CREATE_FAILED)
        return _failure(
            failure_reason=miss.reason,
            step_failed="new_key_create",
            state=state,
            stderr=err,
            started_at=started_at,
            rollback_status=miss.rollback_status,
            extras_extra=miss.extras(),
        )
    new_key_id = info.get("accessKeyId") or ""
    new_secret = info.get("secretAccessKey") or ""
    if not new_key_id:
        # The key was created but the response didn't identify it; we can't
        # roll it back without its id, so flag it for manual cleanup.
        return _failure(
            failure_reason=FailureReason.NEW_KEY_CREATE_FAILED,
            step_failed="new_key_create",
            state=state,
            stderr="CreateKey response missing accessKeyId",
            started_at=started_at,
            rollback_status=RollbackStatus.PARTIAL,
            extras_extra={"manual_cleanup_required": key_left_by_name(new_key_name)},
        )
    state.new_key_id = new_key_id
    state.step_completed = "new_key_create"

    # ---- Step 2: AllowBucketKey ----
    await progress("running", 1, _TOTAL_STEPS, f"Granting {key_tier} permissions")
    ok, err = await asyncio.to_thread(
        admin_api.allow_bucket_key,
        admin_url=admin_url,
        admin_token=admin_token,
        bucket_ref=bucket_id,
        access_key_id=new_key_id,
        read=read,
        write=write,
        owner=owner,
    )
    if not ok:
        rollback = await _rollback(garage_config, state)
        return _failure(
            failure_reason=FailureReason.NEW_KEY_PERMISSION_GRANT_FAILED,
            step_failed="new_key_permission_grant",
            state=state,
            stderr=err,
            started_at=started_at,
            rollback_status=rollback.status,
            extras_extra={"manual_cleanup_required": rollback.manual_cleanup},
        )
    state.perms_granted = True
    state.step_completed = "new_key_permission_grant"

    # ---- Step 3: AddBucketAlias (local variant) ----
    await progress("running", 2, _TOTAL_STEPS, "Attaching local alias")
    ok, err = await asyncio.to_thread(
        admin_api.add_bucket_alias_local,
        admin_url=admin_url,
        admin_token=admin_token,
        bucket_ref=bucket_id,
        access_key_id=new_key_id,
        local_alias=local_alias,
    )
    if not ok:
        rollback = await _rollback(garage_config, state)
        return _failure(
            failure_reason=FailureReason.NEW_KEY_ALIAS_ATTACH_FAILED,
            step_failed="new_key_alias_attach",
            state=state,
            stderr=err,
            started_at=started_at,
            rollback_status=rollback.status,
            extras_extra={"manual_cleanup_required": rollback.manual_cleanup},
        )
    state.step_completed = "new_key_alias_attach"

    # ---- Success ----
    await progress("finalizing", _TOTAL_STEPS, _TOTAL_STEPS, "Provisioning complete")
    return JobOutcome(
        success=True,
        exit_code=0,
        stdout=f"New {key_tier} key: {new_key_id}",
        extras={
            "new_key_id": new_key_id,
            "new_secret": new_secret,
            "new_key_name": new_key_name,
            "key_tier": key_tier,
            "step_completed": state.step_completed,
            "step_failed": None,
            "rollback_status": RollbackStatus.NOT_REQUIRED.value,
            "manual_cleanup_required": [],
            "garage_stderr": "",
            "duration_seconds": _elapsed(started_at),
        },
    )


@dataclass(frozen=True)
class _RollbackResult:
    status: RollbackStatus
    manual_cleanup: list[dict[str, Any]]


async def _rollback(
    garage_config: GarageConfig,
    state: _AdditionalKeyState,
) -> _RollbackResult:
    """Reverse-order cleanup, halting on first failure: revoke, then delete key.

    The bucket is never touched. No alias-detach phase: alias attach is the
    last forward step, so it either never happened or needs no rollback.
    """
    manual: list[dict[str, Any]] = []
    admin_url, admin_token = garage_config.admin_url, garage_config.admin_token
    read, write, owner = TIER_PERMS[state.key_tier]

    # 1. Revoke permissions
    if state.perms_granted and state.new_key_id is not None:
        ok, _err = await asyncio.to_thread(
            admin_api.deny_bucket_key,
            admin_url=admin_url,
            admin_token=admin_token,
            bucket_ref=state.bucket_id,
            access_key_id=state.new_key_id,
            read=read,
            write=write,
            owner=owner,
        )
        if not ok:
            manual.extend(
                _remaining_after_perm_halt(state, read=read, write=write, owner=owner)
            )
            return _RollbackResult(status=RollbackStatus.PARTIAL, manual_cleanup=manual)

    # 2. Delete new key
    if state.new_key_id is not None:
        ok, _err = await asyncio.to_thread(
            admin_api.delete_key,
            admin_url=admin_url,
            admin_token=admin_token,
            access_key_id=state.new_key_id,
        )
        if not ok:
            manual.append({"type": "key", "id": state.new_key_id})
            return _RollbackResult(status=RollbackStatus.PARTIAL, manual_cleanup=manual)

    return _RollbackResult(status=RollbackStatus.COMPLETE, manual_cleanup=[])


def _remaining_after_perm_halt(
    state: _AdditionalKeyState,
    *,
    read: bool,
    write: bool,
    owner: bool,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if state.new_key_id is not None:
        if state.perms_granted:
            items.append(
                {
                    "type": "permission_grant",
                    "key_id": state.new_key_id,
                    "permissions": {"read": read, "write": write, "owner": owner},
                }
            )
        items.append({"type": "key", "id": state.new_key_id})
    return items


def _failure(
    *,
    failure_reason: FailureReason,
    step_failed: str | None,
    state: _AdditionalKeyState,
    stderr: str,
    started_at: float,
    rollback_status: RollbackStatus,
    extras_extra: dict[str, Any],
) -> JobOutcome:
    extras: dict[str, Any] = {
        "new_key_id": state.new_key_id,
        "key_tier": state.key_tier,
        "step_completed": state.step_completed,
        "step_failed": step_failed,
        "rollback_status": rollback_status.value,
        "manual_cleanup_required": [],
        "garage_stderr": stderr,
        "duration_seconds": _elapsed(started_at),
    }
    extras.update(extras_extra)
    return JobOutcome(
        success=False,
        exit_code=-1,
        stdout="",
        stderr=stderr,
        failure_reason=final_reason(failure_reason, rollback_status),
        extras=extras,
    )


def _elapsed(started_at: float) -> float:
    return round(time.monotonic() - started_at, 3)
