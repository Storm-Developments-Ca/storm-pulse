"""Handler for ``garage_object_state``: one object's Garage state (CORE-017 d6).

An unknown outcome is settled by this read, never by a retry. Exactly one of
``bucket_id``, ``key_id`` or ``key_name``. Absent is ``present: false``, not an
error; a name carried by several keys returns them all, ``ambiguous``, never a guess.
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

_KINDS = {"bucket_id": "bucket", "key_id": "key", "key_name": "key"}


@dataclass(frozen=True, slots=True)
class ObjectStateResult:
    """What ``garage_object_state`` returns under ``result``."""

    kind: str
    ref: str
    present: bool
    ambiguous: bool
    bucket: dict[str, Any] | None
    keys: list[dict[str, Any]]
    garage_stderr: str
    duration_seconds: float


def make_object_state_handler(
    garage_config: GarageConfig,
    params: dict[str, str],
) -> JobHandler | None:
    """Build a JobHandler; exactly one of ``bucket_id``, ``key_id``, ``key_name``."""
    given = [p for p in _KINDS if params.get(p)]
    if len(given) != 1:
        logger.error(
            "garage_object_state needs exactly one of bucket_id, key_id, key_name"
        )
        return None
    by, ref = given[0], params[given[0]]

    async def handler(progress: ProgressCallback) -> JobOutcome:
        return await run_object_state(progress, garage_config, by=by, ref=ref)

    return handler


async def run_object_state(
    progress: ProgressCallback,
    garage_config: GarageConfig,
    *,
    by: str,
    ref: str,
) -> JobOutcome:
    """Read the bucket, or every key the id or name names, as Garage holds it now."""
    started_at = time.monotonic()
    kind = _KINDS[by]
    url, token = garage_config.admin_url, garage_config.admin_token
    if not (url and token):
        err = "Garage admin API not configured (admin_url + admin_token)"
        return _end(kind, ref, started_at, FailureReason.ADMIN_API_UNCONFIGURED, err)

    await progress("starting", 0, 1, f"Reading {kind} state")
    read = _read_bucket if by == "bucket_id" else _read_keys
    found, reason, err = await read(url, token, by, ref)
    if reason is not None:
        return _end(kind, ref, started_at, reason, err)
    if by == "bucket_id":
        return _end(kind, ref, started_at, bucket=found[0] if found else None)
    return _end(kind, ref, started_at, keys=found)


# (what was found, why the read failed or None, Garage's error)
_Read = tuple[list[dict[str, Any]], FailureReason | None, str]


async def _read_bucket(url: str, token: str, by: str, ref: str) -> _Read:
    info, err = await asyncio.to_thread(
        admin_api.get_bucket_info, admin_url=url, admin_token=token, bucket_ref=ref
    )
    if info is None:
        failed = not admin_api.is_not_found(err)
        return [], FailureReason.BUCKET_READ_FAILED if failed else None, err
    return [_bucket_state(info)], None, ""


async def _read_keys(url: str, token: str, by: str, ref: str) -> _Read:
    """The key ``ref`` names, or every key carrying it as a name; one gone since
    it was listed is absent, like any other."""
    ids = [ref]
    if by == "key_name":
        listed, err = await asyncio.to_thread(
            admin_api.list_keys, admin_url=url, admin_token=token
        )
        if listed is None:
            return [], FailureReason.KEY_READ_FAILED, err
        ids = [k["id"] for k in listed if k.get("name") == ref and k.get("id")]
    keys: list[dict[str, Any]] = []
    for key_id in ids:
        kinfo, err = await asyncio.to_thread(
            admin_api.get_key_info,
            admin_url=url,
            admin_token=token,
            access_key_id=key_id,
        )
        if kinfo is not None:
            keys.append(_key_state(kinfo))
        elif not admin_api.is_not_found(err):
            return [], FailureReason.KEY_READ_FAILED, err
    return keys, None, ""


def _grant(perms: dict[str, Any] | None) -> dict[str, bool]:
    p = perms or {}
    return {f: bool(p.get(f)) for f in ("read", "write", "owner")}


def _bucket_state(info: dict[str, Any]) -> dict[str, Any]:
    quotas = info.get("quotas") or {}
    return {
        "id": info.get("id", ""),
        "global_aliases": info.get("globalAliases") or [],
        "bytes": int(info.get("bytes") or 0),
        "objects": int(info.get("objects") or 0),
        "quota_max_size": quotas.get("maxSize"),
        "quota_max_objects": quotas.get("maxObjects"),
        "keys": [
            {
                "key_id": k.get("accessKeyId", ""),
                "name": k.get("name", ""),
                "local_aliases": k.get("bucketLocalAliases") or [],
                **_grant(k.get("permissions")),
            }
            for k in info.get("keys") or []
        ],
    }


def _key_state(info: dict[str, Any]) -> dict[str, Any]:
    """Named fields only: a secret Garage might send back never rides out."""
    return {
        "key_id": info.get("accessKeyId", ""),
        "name": info.get("name", ""),
        "expired": bool(info.get("expired")),
        "create_bucket": bool((info.get("permissions") or {}).get("createBucket")),
        "buckets": [
            {
                "id": b.get("id", ""),
                "local_aliases": b.get("localAliases") or [],
                **_grant(b.get("permissions")),
            }
            for b in info.get("buckets") or []
        ],
    }


def _end(
    kind: str,
    ref: str,
    started_at: float,
    failure_reason: FailureReason | None = None,
    stderr: str = "",
    *,
    bucket: dict[str, Any] | None = None,
    keys: list[dict[str, Any]] | None = None,
) -> JobOutcome:
    keys = keys or []
    present = bucket is not None or bool(keys)
    return JobOutcome(
        success=failure_reason is None,
        exit_code=0 if failure_reason is None else -1,
        stdout="" if failure_reason else f"{kind} {ref}: present={present}",
        stderr=stderr,
        failure_reason=failure_reason,
        extras={
            "kind": kind,
            "ref": ref,
            "present": present,
            "ambiguous": len(keys) > 1,
            "bucket": bucket,
            "keys": keys,
            "garage_stderr": stderr,
            "duration_seconds": round(time.monotonic() - started_at, 3),
        },
    )
