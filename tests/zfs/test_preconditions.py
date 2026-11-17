"""[zfs] config, the boot gate, and how bootstrap reports each outcome."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from stormpulse.agent.bootstrap import build_agent_dependencies
from stormpulse.config import ConfigError
from stormpulse.zfs.config import parse_zfs_config
from stormpulse.zfs.preconditions import run_preconditions
from tests.helpers import build_config

_V23 = "zfs-2.3.1-1\nzfs-kmod-2.3.1-1\n"


def _fake_zpool(
    monkeypatch: pytest.MonkeyPatch,
    *,
    version: str = _V23,
    version_rc: int = 0,
    status_rc: int = 0,
) -> list[list[str]]:
    """Stand in for zpool; returns the argvs it was called with, in order."""
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if argv[1] == "version":
            return subprocess.CompletedProcess(argv, version_rc, version, "")
        return subprocess.CompletedProcess(argv, status_rc, '{"pools":{}}', "")

    monkeypatch.setattr("stormpulse.zfs.zpool.subprocess.run", fake_run)
    return calls


def _zfs_runtime(tmp_path: Path, table: dict[str, object] | None) -> Any:
    raw = {} if table is None else {"zfs": table}
    deps = build_agent_dependencies(
        build_config(tmp_path, integrations=raw),
        signoff_sealed=False,
        log_position_store=None,
    )
    return deps.integrations.get("zfs")


def test_parse_defaults_and_override() -> None:
    assert parse_zfs_config({"enabled": True}).zpool_binary == "/usr/sbin/zpool"
    parsed = parse_zfs_config({"enabled": False, "zpool_binary": "/sbin/zpool"})
    assert (parsed.enabled, parsed.zpool_binary) == (False, "/sbin/zpool")


@pytest.mark.parametrize("table", [{}, {"enabled": True, "zpool_binary": "zpool"}])
def test_parse_refuses_missing_enabled_or_relative_binary(
    table: dict[str, object],
) -> None:
    with pytest.raises(ConfigError):
        parse_zfs_config(table)


def test_passing_gate_runs_version_then_status_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_zpool(monkeypatch)
    assert run_preconditions(parse_zfs_config({"enabled": True})) is None
    assert [argv[1] for argv in calls] == ["version", "status"]


@pytest.mark.parametrize(
    "version",
    ["zfs-2.2.7-1\nzfs-kmod-2.3.1-1\n", "zfs-1.9-1\n", "zfs-kmod-2.3.1-1\n", ""],
)
def test_below_2_3_or_unparseable_version_is_unsupported(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    calls = _fake_zpool(monkeypatch, version=version)
    reason = run_preconditions(parse_zfs_config({"enabled": True}))
    assert reason == "zfs_version_unsupported"
    assert [argv[1] for argv in calls] == ["version"]


def test_newer_major_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_zpool(monkeypatch, version="zfs-3.0.0-1\n")
    assert run_preconditions(parse_zfs_config({"enabled": True})) is None


def test_userland_line_is_found_after_the_kmod_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``zpool version`` line order is not verified; the gate reads any line."""
    _fake_zpool(monkeypatch, version="zfs-kmod-2.3.1-1\nzfs-2.3.1-1\n")
    assert run_preconditions(parse_zfs_config({"enabled": True})) is None


def test_version_timeout_is_unavailable_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hang(argv: list[str], **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(argv, 15)

    monkeypatch.setattr("stormpulse.zfs.zpool.subprocess.run", hang)
    assert run_preconditions(parse_zfs_config({"enabled": True})) == "zpool_unavailable"


def test_status_permission_denied_at_boot_is_status_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "status":
            raise PermissionError(argv[0])
        return subprocess.CompletedProcess(argv, 0, _V23, "")

    monkeypatch.setattr("stormpulse.zfs.zpool.subprocess.run", fake_run)
    reason = run_preconditions(parse_zfs_config({"enabled": True}))
    assert reason == "zpool_status_failed"


def test_missing_binary_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_missing(*args: Any, **kwargs: Any) -> None:
        raise FileNotFoundError("/usr/sbin/zpool")

    monkeypatch.setattr("stormpulse.zfs.zpool.subprocess.run", raise_missing)
    reason = run_preconditions(parse_zfs_config({"enabled": True}))
    assert reason == "zpool_unavailable"


def test_failing_version_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_zpool(monkeypatch, version_rc=1)
    reason = run_preconditions(parse_zfs_config({"enabled": True}))
    assert reason == "zpool_unavailable"


def test_status_refused_at_boot_is_its_own_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_zpool(monkeypatch, status_rc=1)
    reason = run_preconditions(parse_zfs_config({"enabled": True}))
    assert reason == "zpool_status_failed"


def test_status_timeout_at_boot_is_status_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "status":
            raise subprocess.TimeoutExpired(argv, 15)
        return subprocess.CompletedProcess(argv, 0, _V23, "")

    monkeypatch.setattr("stormpulse.zfs.zpool.subprocess.run", fake_run)
    reason = run_preconditions(parse_zfs_config({"enabled": True}))
    assert reason == "zpool_status_failed"


def test_config_without_zfs_reports_no_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _fake_zpool(monkeypatch)
    assert _zfs_runtime(tmp_path, None) is None
    assert calls == []


@pytest.mark.parametrize(
    ("fake", "reason"),
    [
        ({"version": "zfs-2.2.7-1\n"}, "zfs_version_unsupported"),
        ({"status_rc": 2}, "zpool_status_failed"),
    ],
)
def test_bootstrap_reports_gate_failure_as_disabled_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake: dict[str, Any],
    reason: str,
) -> None:
    _fake_zpool(monkeypatch, **fake)
    runtime = _zfs_runtime(tmp_path, {"enabled": True})
    assert (runtime.status, runtime.disabled_reason) == ("disabled_error", reason)


def test_bootstrap_passing_gate_is_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_zpool(monkeypatch)
    runtime = _zfs_runtime(tmp_path, {"enabled": True})
    assert (runtime.status, runtime.disabled_reason) == ("live", None)


def test_bootstrap_disabled_by_choice_never_runs_zpool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _fake_zpool(monkeypatch)
    runtime = _zfs_runtime(tmp_path, {"enabled": False})
    assert runtime.status == "disabled_choice"
    assert calls == []
