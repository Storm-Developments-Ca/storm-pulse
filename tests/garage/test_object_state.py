"""Tests for stormpulse.garage.jobs.object_state (CORE-017 d6).

The truth read settles an unknown outcome: one bucket, one key by id, or every
key carrying a name. Absent is an answer, not an error; several keys on one
name come back as ambiguous candidates.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from stormpulse.commands.jobs import JobOutcome
from stormpulse.garage.commands import build_garage_specs
from stormpulse.garage.config import GarageConfig
from stormpulse.garage.jobs.object_state import (
    ObjectStateResult,
    make_object_state_handler,
    run_object_state,
)
from stormpulse.protocol import FailureReason

_MOD = "stormpulse.garage.jobs.object_state.admin_api"
_BUCKET = "b1" + "0" * 62
_NOT_FOUND = (None, "HTTP 404: NoSuchKey")
_SECRET = "canary-secret-must-not-ride-out"


def _config(*, configured: bool = True) -> GarageConfig:
    return GarageConfig(
        enabled=True,
        container_name="garaged",
        garage_binary="/garage",
        docker_binary="/usr/bin/docker",
        config_path=Path("/opt/garage/garage.toml"),
        admin_url="http://127.0.0.1:3903" if configured else "",
        admin_token="tok" if configured else "",
    )


async def _progress(*a: Any, **k: Any) -> None:
    return None


def _key_info(key_id: str, name: str) -> dict[str, Any]:
    return {
        "accessKeyId": key_id,
        "name": name,
        "secretAccessKey": _SECRET,
        "expired": False,
        "permissions": {"createBucket": True},
        "buckets": [
            {
                "id": _BUCKET,
                "localAliases": ["photos"],
                "permissions": {"read": True, "write": True, "owner": False},
            }
        ],
    }


class _Admin:
    """Garage as a dict: key id -> GetKeyInfo body; records every call."""

    def __init__(self, keys: dict[str, dict[str, Any]], *, bucket: Any = None):
        self.keys = keys
        self.bucket = bucket
        self.key_reads: list[str] = []
        self.lists = 0

    def list_keys(self, **kw: Any) -> tuple[list[dict[str, Any]] | None, str]:
        self.lists += 1
        return [{"id": k, "name": v["name"]} for k, v in self.keys.items()], ""

    def get_key_info(self, **kw: Any) -> tuple[dict[str, Any] | None, str]:
        self.key_reads.append(kw["access_key_id"])
        info = self.keys.get(kw["access_key_id"])
        return (info, "") if info else _NOT_FOUND

    def get_bucket_info(self, **kw: Any) -> tuple[dict[str, Any] | None, str]:
        return self.bucket


def _install(monkeypatch: pytest.MonkeyPatch, admin: _Admin) -> _Admin:
    for name in ("list_keys", "get_key_info", "get_bucket_info"):
        monkeypatch.setattr(f"{_MOD}.{name}", getattr(admin, name))
    return admin


async def _read(by: str, ref: str, *, config: GarageConfig | None = None) -> JobOutcome:
    return await run_object_state(_progress, config or _config(), by=by, ref=ref)


# --- bucket -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bucket_reads_its_state(monkeypatch: pytest.MonkeyPatch) -> None:
    info = {
        "id": _BUCKET,
        "globalAliases": ["photos-global"],
        "bytes": 2048,
        "objects": 3,
        "quotas": {"maxSize": 10**12, "maxObjects": None},
        "keys": [
            {
                "accessKeyId": "GKowner",
                "name": "owner-key",
                "bucketLocalAliases": ["photos"],
                "permissions": {"read": True, "write": True, "owner": True},
            }
        ],
    }
    _install(monkeypatch, _Admin({}, bucket=(info, "")))
    out = await _read("bucket_id", _BUCKET)
    assert out.success
    assert set(out.extras) == {f.name for f in dataclasses.fields(ObjectStateResult)}
    assert out.extras["kind"] == "bucket"
    assert out.extras["present"] is True
    assert out.extras["ambiguous"] is False
    assert out.extras["keys"] == []
    assert out.extras["bucket"] == {
        "id": _BUCKET,
        "global_aliases": ["photos-global"],
        "bytes": 2048,
        "objects": 3,
        "quota_max_size": 10**12,
        "quota_max_objects": None,
        "keys": [
            {
                "key_id": "GKowner",
                "name": "owner-key",
                "local_aliases": ["photos"],
                "read": True,
                "write": True,
                "owner": True,
            }
        ],
    }


@pytest.mark.asyncio
async def test_absent_bucket_is_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Admin({}, bucket=(None, "HTTP 404: NoSuchBucket")))
    out = await _read("bucket_id", _BUCKET)
    assert out.success
    assert out.failure_reason is None
    assert out.extras["present"] is False
    assert out.extras["bucket"] is None


@pytest.mark.asyncio
async def test_bucket_read_error_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Admin({}, bucket=(None, "HTTP 500: boom")))
    out = await _read("bucket_id", _BUCKET)
    assert not out.success
    assert out.failure_reason is FailureReason.BUCKET_READ_FAILED
    assert out.extras["garage_stderr"] == "HTTP 500: boom"


# --- key by id ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_key_by_id_reads_its_state(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _install(monkeypatch, _Admin({"GKone": _key_info("GKone", "acme")}))
    out = await _read("key_id", "GKone")
    assert out.success
    assert admin.lists == 0  # by id: no ListKeys walk
    assert out.extras["kind"] == "key"
    assert out.extras["present"] is True
    assert out.extras["ambiguous"] is False
    assert out.extras["keys"] == [
        {
            "key_id": "GKone",
            "name": "acme",
            "expired": False,
            "create_bucket": True,
            "buckets": [
                {
                    "id": _BUCKET,
                    "local_aliases": ["photos"],
                    "read": True,
                    "write": True,
                    "owner": False,
                }
            ],
        }
    ]
    assert _SECRET not in repr(out)


@pytest.mark.asyncio
async def test_absent_key_by_id_is_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Admin({}))
    out = await _read("key_id", "GKgone")
    assert out.success
    assert out.extras["present"] is False
    assert out.extras["keys"] == []


@pytest.mark.asyncio
async def test_key_read_error_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Admin({}))
    monkeypatch.setattr(f"{_MOD}.get_key_info", lambda **kw: (None, "timed out"))
    out = await _read("key_id", "GKone")
    assert not out.success
    assert out.failure_reason is FailureReason.KEY_READ_FAILED


# --- key by name: zero, one, two ---------------------------------------------------


@pytest.mark.asyncio
async def test_name_with_no_key_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _install(monkeypatch, _Admin({"GKother": _key_info("GKother", "acme-2")}))
    out = await _read("key_name", "acme")
    assert out.success
    assert out.extras["present"] is False
    assert out.extras["ambiguous"] is False
    assert out.extras["keys"] == []
    assert admin.key_reads == []  # a near-miss name is not read


@pytest.mark.asyncio
async def test_name_with_one_key_returns_it(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _install(
        monkeypatch,
        _Admin(
            {
                "GKone": _key_info("GKone", "acme"),
                "GKother": _key_info("GKother", "acme-2"),
            }
        ),
    )
    out = await _read("key_name", "acme")
    assert out.success
    assert admin.key_reads == ["GKone"]
    assert out.extras["present"] is True
    assert out.extras["ambiguous"] is False
    assert [k["key_id"] for k in out.extras["keys"]] == ["GKone"]
    assert _SECRET not in repr(out)


@pytest.mark.asyncio
async def test_name_on_two_keys_returns_both_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(
        monkeypatch,
        _Admin({"GKa": _key_info("GKa", "acme"), "GKb": _key_info("GKb", "acme")}),
    )
    out = await _read("key_name", "acme")
    assert out.success
    assert out.extras["present"] is True
    assert out.extras["ambiguous"] is True
    assert sorted(k["key_id"] for k in out.extras["keys"]) == ["GKa", "GKb"]


@pytest.mark.asyncio
async def test_key_gone_after_listing_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = _install(
        monkeypatch,
        _Admin({"GKa": _key_info("GKa", "acme"), "GKb": _key_info("GKb", "acme")}),
    )
    listed = admin.list_keys()
    del admin.keys["GKb"]
    monkeypatch.setattr(f"{_MOD}.list_keys", lambda **kw: listed)
    out = await _read("key_name", "acme")
    assert out.success
    assert out.extras["ambiguous"] is False
    assert [k["key_id"] for k in out.extras["keys"]] == ["GKa"]


@pytest.mark.asyncio
async def test_list_failure_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _install(monkeypatch, _Admin({"GKa": _key_info("GKa", "acme")}))
    monkeypatch.setattr(f"{_MOD}.list_keys", lambda **kw: (None, "HTTP 503"))
    out = await _read("key_name", "acme")
    assert not out.success
    assert out.failure_reason is FailureReason.KEY_READ_FAILED
    assert admin.key_reads == []


# --- params and spec ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_unconfigured_admin_fails_without_a_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = _install(monkeypatch, _Admin({"GKa": _key_info("GKa", "acme")}))
    out = await _read("key_id", "GKa", config=_config(configured=False))
    assert out.failure_reason is FailureReason.ADMIN_API_UNCONFIGURED
    assert admin.key_reads == []


@pytest.mark.asyncio
async def test_a_token_without_a_url_is_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = _install(monkeypatch, _Admin({"GKa": _key_info("GKa", "acme")}))
    config = dataclasses.replace(_config(), admin_url="")
    out = await _read("key_id", "GKa", config=config)
    assert out.failure_reason is FailureReason.ADMIN_API_UNCONFIGURED
    assert admin.key_reads == []


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"key_id": "GKa", "key_name": "acme"},
        {"bucket_id": _BUCKET, "key_id": "GKa"},
    ],
)
def test_factory_needs_exactly_one_ref(params: dict[str, str]) -> None:
    assert make_object_state_handler(_config(), params) is None


@pytest.mark.parametrize(
    "params",
    [{"bucket_id": _BUCKET}, {"key_id": "GKa"}, {"key_name": "acme"}],
)
def test_factory_takes_each_ref(params: dict[str, str]) -> None:
    assert make_object_state_handler(_config(), params) is not None


@pytest.mark.asyncio
async def test_handler_reads_by_the_param_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _Admin({"GKa": _key_info("GKa", "acme")}))
    handler = make_object_state_handler(_config(), {"key_name": "acme"})
    assert handler is not None
    out = await handler(_progress)
    assert out.extras["ref"] == "acme"
    assert [k["key_id"] for k in out.extras["keys"]] == ["GKa"]


def test_spec_is_read_only() -> None:
    spec = build_garage_specs(_config())["garage_object_state"]
    assert spec.read_only is True
    assert set(spec.params) == {"bucket_id", "key_id", "key_name"}
