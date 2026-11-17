"""The zpool boundary against a real child process: a shell script stands in for
zpool, so the spawn's own arguments (argv as a list, no shell, text, captured
output, a timeout) are what the test sees, not a fake ``subprocess.run``."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from stormpulse.zfs import zpool
from stormpulse.zfs.config import parse_zfs_config
from stormpulse.zfs.preconditions import run_preconditions
from stormpulse.zfs.state_reader import ZfsStateReader
from tests.zfs.test_captures import load_capture


def _script(tmp_path: Path, body: str) -> str:
    path = tmp_path / "zpool"
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _fake_zpool(tmp_path: Path) -> str:
    """Answers the two fenced argvs exactly, and refuses anything else with 64."""
    doc = tmp_path / "status.json"
    doc.write_text(json.dumps(load_capture("two_pools")), encoding="utf-8")
    return _script(
        tmp_path,
        "[ \"$*\" = version ] && { printf 'zfs-2.3.1-1\\nzfs-kmod-2.3.1-1\\n'; exit 0; }\n"
        f"[ \"$*\" = 'status -j --json-int' ] && {{ cat '{doc}'; exit 0; }}\n"
        "exit 64",
    )


def test_the_gate_passes_against_a_real_zpool_process(tmp_path: Path) -> None:
    config = parse_zfs_config({"enabled": True, "zpool_binary": _fake_zpool(tmp_path)})
    assert run_preconditions(config) is None


def test_a_fresh_read_parses_a_real_zpool_process(tmp_path: Path) -> None:
    config = parse_zfs_config({"enabled": True, "zpool_binary": _fake_zpool(tmp_path)})
    state = ZfsStateReader().collect_fresh(config)
    assert state is not None
    assert [p.name for p in state.pools] == ["backup", "tank"]


def test_a_hung_zpool_is_cut_off_not_waited_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``zpool status`` can block on a suspended pool. The spawn's timeout ends it;
    shortened here so the test does not wait the real 15 s."""
    monkeypatch.setattr(zpool, "_TIMEOUT_SECONDS", 0.3)
    hung = _script(tmp_path, "exec sleep 30")
    config = parse_zfs_config({"enabled": True, "zpool_binary": hung})
    started = time.monotonic()
    assert ZfsStateReader().collect_fresh(config) is None
    assert run_preconditions(config) == "zpool_unavailable"
    assert time.monotonic() - started < 10
