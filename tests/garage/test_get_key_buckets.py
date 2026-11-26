"""Tests for stormpulse.garage.jobs.get_key_buckets.

Read-only: return the buckets an account key owns. Powers the per-key bucket
list and the revoke at-risk split, since the control plane stores no
key->bucket link.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from stormpulse.commands.jobs import JobOutcome
from stormpulse.garage.config import GarageConfig
from stormpulse.garage.jobs.get_key_buckets import (
    make_get_key_buckets_handler,
    run_get_key_buckets,
)

_KEY = "GKaccountkey00000"
_B1 = "b1" + "0" * 62
_B2 = "b2" + "0" * 62


def _make_config(*, configured: bool = True) -> GarageConfig:
    return GarageConfig(
        enabled=True,
        container_name="garaged",
        garage_binary="/garage",
        docker_binary="/usr/bin/docker",
        config_path=Path("/opt/garage/garage.toml"),
        admin_url="http://127.0.0.1:3903" if configured else "",
        admin_token="tok" if configured else "",
    )


class _Progress:
    async def __call__(self, *a: Any, **k: Any) -> None:
        return None


def _bucket(full_id, *, owner, read=None, write=None, aliases=()):
    return {
        "id": full_id,
        "permissions": {
            "read": owner if read is None else read,
            "write": owner if write is None else write,
            "owner": owner,
        },
        "localAliases": list(aliases),
    }


class _FakeAdmin:
    def __init__(self, key_info):
        self.key_info = key_info

    def get_key_info(self, **kw) -> tuple[dict[str, Any] | None, str]:
        return self.key_info


def _install(monkeypatch, key_info):
    fake = _FakeAdmin(key_info)
    monkeypatch.setattr(
        "stormpulse.garage.jobs.get_key_buckets.admin_api.get_key_info",
        fake.get_key_info,
    )
    return fake


async def _run(*, config=None) -> JobOutcome:
    return await run_get_key_buckets(
        progress=_Progress(),
        garage_config=config or _make_config(),
        key_id=_KEY,
    )


@pytest.mark.asyncio
async def test_returns_owned_buckets(monkeypatch):
    _install(
        monkeypatch,
        (
            {
                "buckets": [
                    _bucket(_B1, owner=True, aliases=["vault"]),
                    _bucket(
                        _B2, owner=False
                    ),  # not owned -> excluded from owned_buckets
                ]
            },
            "",
        ),
    )
    outcome = await _run()
    assert outcome.success is True
    assert outcome.extras["owned_buckets"] == [{"id": _B1, "alias": "vault"}]


@pytest.mark.asyncio
async def test_bucket_grants_carry_every_grant_with_permissions(monkeypatch):
    # An rw attach is a grant, not ownership: absent from
    # owned_buckets, present in bucket_grants with its raw booleans.
    _install(
        monkeypatch,
        (
            {
                "buckets": [
                    _bucket(_B1, owner=True, aliases=["vault"]),
                    _bucket(
                        _B2, owner=False, read=True, write=True, aliases=["storage"]
                    ),
                ]
            },
            "",
        ),
    )
    outcome = await _run()
    assert outcome.success is True
    assert outcome.extras["owned_buckets"] == [{"id": _B1, "alias": "vault"}]
    assert outcome.extras["bucket_grants"] == [
        {"id": _B1, "alias": "vault", "read": True, "write": True, "owner": True},
        {"id": _B2, "alias": "storage", "read": True, "write": True, "owner": False},
    ]


@pytest.mark.asyncio
async def test_a_bucket_with_every_permission_false_is_no_grant(monkeypatch):
    # Garage 2.4 lists a detached bucket with read/write/owner all false where
    # 2.3 omitted it; a consumer reading tiers must never see it as attached.
    _install(
        monkeypatch,
        (
            {
                "buckets": [
                    _bucket(_B1, owner=True, aliases=["vault"]),
                    _bucket(
                        _B2, owner=False, read=False, write=False, aliases=["gone"]
                    ),
                ]
            },
            "",
        ),
    )
    outcome = await _run()
    assert outcome.success is True
    assert [g["id"] for g in outcome.extras["bucket_grants"]] == [_B1]


@pytest.mark.asyncio
async def test_key_gone_empty(monkeypatch):
    _install(monkeypatch, (None, "HTTP 404: NoSuchKey"))
    outcome = await _run()
    assert outcome.success is True
    assert outcome.extras["owned_buckets"] == []
    assert outcome.extras["bucket_grants"] == []


@pytest.mark.asyncio
async def test_transient_failure(monkeypatch):
    _install(monkeypatch, (None, "HTTP 503: unavailable"))
    outcome = await _run()
    assert outcome.success is False
    assert outcome.failure_reason == "key_read_failed"


@pytest.mark.asyncio
async def test_unconfigured_fails(monkeypatch):
    _install(monkeypatch, ({"buckets": []}, ""))
    outcome = await _run(config=_make_config(configured=False))
    assert outcome.success is False
    assert outcome.failure_reason == "admin_api_unconfigured"


def test_factory_requires_key_id():
    cfg = _make_config()
    assert make_get_key_buckets_handler(cfg, {}) is None
    assert make_get_key_buckets_handler(cfg, {"key_id": _KEY}) is not None
