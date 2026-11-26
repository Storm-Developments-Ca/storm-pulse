"""Mutation evidence: each security guard is load-bearing.

Each guard here is removed and the property must break. Structural guards are
proven elsewhere: T05 ``test_digest`` (paired, by design), T15
``test_no_execution`` and ``fitness/external_loader_p1.py``, T21
``test_install``, T23 ``test_crash_matrix``, T29 ``test_startup_isolation``,
T32 ``test_no_execution.test_fence_catches_each_forbidden_primitive``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from stormpulse.integrations.external import digest as d
from stormpulse.integrations.external import install, trust
from stormpulse.integrations.external.model import FailureCode, PackageError
from tests.integrations.external._helpers import (
    approve as _approve,
)
from tests.integrations.external._helpers import (
    keypair as _keypair,
)
from tests.integrations.external._helpers import (
    make_package as _make_package,
)
from tests.integrations.external._helpers import (
    state_dir as _state,
)


def test_t03_content_fold_is_load_bearing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two trees identical except one file's bytes (same length). With the content
    # fold intact they must differ; neutralize the per-file content hash and they
    # collide, proving the fold is what makes content changes visible.
    left = tmp_path / "left"
    right = tmp_path / "right"
    for root, body in ((left, b"AAAA"), (right, b"BBBB")):
        root.mkdir()
        (root / d.MANIFEST_NAME).write_bytes(
            b'schema_version = 1\n[integration]\nid = "x"\n'
        )
        (root / "f.txt").write_bytes(body)

    assert d.scan_and_hash(left).package_digest != d.scan_and_hash(right).package_digest

    def blind(fd: int, rel: str, already_total: int) -> tuple[bytes, int]:
        data = os.read(fd, d.MAX_FILE_BYTES)  # consume and keep the real size
        return b"\x00" * 32, len(data)

    monkeypatch.setattr(d, "_hash_capped", blind)
    assert d.scan_and_hash(left).package_digest == d.scan_and_hash(right).package_digest


def test_t12_signature_verify_is_load_bearing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Approved fingerprint and right digest, signed by a DIFFERENT key: only the
    # crypto check rejects it (F6). Neutralized, the forgery installs.
    approved_private, approved_fingerprint = _keypair()
    attacker_private, _ = _keypair()
    state = _state(tmp_path)
    _approve(state, tmp_path, approved_private)
    src = tmp_path / "src"
    package_digest = _make_package(
        src, attacker_private, approved_fingerprint
    )  # forged signer

    with pytest.raises(PackageError) as excinfo:
        install.commit_install(src, state_dir=state, agent_id="a")
    assert excinfo.value.code is FailureCode.F6

    monkeypatch.setattr(trust, "verify_signature", lambda *a, **k: True)
    receipt = install.commit_install(src, state_dir=state, agent_id="a")
    assert receipt.package_digest == package_digest
