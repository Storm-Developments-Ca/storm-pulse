"""Tests for rclone config parsing and the binary precondition."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from stormpulse.agent.integrations_runtime import (
    IntegrationRuntime,
    integration_components,
)
from stormpulse.config import ConfigError
from stormpulse.protocol import Component
from stormpulse.rclone import preconditions
from stormpulse.rclone.config import parse_rclone_config
from stormpulse.rclone.integration import RCLONE_INTEGRATION


def test_parse_minimal_config_uses_default_binary() -> None:
    config = parse_rclone_config({"enabled": True})
    assert config.enabled is True
    assert config.binary_path == "/usr/bin/rclone"


def test_parse_binary_path_override() -> None:
    config = parse_rclone_config({"enabled": True, "binary_path": "/opt/bin/rclone"})
    assert config.binary_path == "/opt/bin/rclone"


def test_parse_rejects_relative_binary_path() -> None:
    with pytest.raises(ConfigError):
        parse_rclone_config({"enabled": True, "binary_path": "rclone"})


def test_parse_requires_enabled() -> None:
    with pytest.raises(ConfigError):
        parse_rclone_config({})


def test_precondition_missing_binary_names_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_missing(*args: Any, **kwargs: Any) -> None:
        raise FileNotFoundError("/usr/bin/rclone")

    monkeypatch.setattr("stormpulse.rclone.preconditions.subprocess.run", raise_missing)
    config = parse_rclone_config({"enabled": True})
    assert preconditions.run_preconditions(config) == "rclone_unavailable"


def test_precondition_nonzero_exit_names_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args, returncode=1, stdout="", stderr=""
        )

    monkeypatch.setattr("stormpulse.rclone.preconditions.subprocess.run", fake_run)
    config = parse_rclone_config({"enabled": True})
    assert preconditions.run_preconditions(config) == "rclone_unavailable"


def test_precondition_passes_on_clean_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args, returncode=0, stdout="rclone v1.74.2", stderr=""
        )

    monkeypatch.setattr("stormpulse.rclone.preconditions.subprocess.run", fake_run)
    config = parse_rclone_config({"enabled": True})
    assert preconditions.run_preconditions(config) is None


# The version the precondition holds for the components hook (CORE-011 d7)


@pytest.fixture(autouse=True)
def _no_held_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """The held version is process-global; each test starts with none and leaks none."""
    monkeypatch.setattr(preconditions, "_held_version", None)


def _version_run(stdout: str, returncode: int = 0) -> Any:
    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args, returncode=returncode, stdout=stdout, stderr=""
        )

    return fake_run


def _rclone_runtime(config: Any) -> IntegrationRuntime:
    return IntegrationRuntime(
        id="rclone",
        status="live",
        disabled_reason=None,
        config=config,
        descriptor=RCLONE_INTEGRATION,
        state=None,
    )


def test_passing_check_declares_the_parsed_version_on_the_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = "rclone v1.74.2\n- os/version: debian 13.1 (64 bit)\n- go/version: go1.24.4\n"
    monkeypatch.setattr(
        "stormpulse.rclone.preconditions.subprocess.run", _version_run(out)
    )
    config = parse_rclone_config({"enabled": True})
    assert preconditions.run_preconditions(config) is None

    def no_subprocess(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the components hook ran a subprocess")

    monkeypatch.setattr("stormpulse.rclone.preconditions.subprocess.run", no_subprocess)
    assert integration_components({"rclone": _rclone_runtime(config)}) == [
        Component("rclone", "1.74.2", "")
    ]


def test_components_declare_nothing_before_any_check() -> None:
    """Runs right after a test that held a version: the hook must not see their leftovers."""
    config = parse_rclone_config({"enabled": True})
    assert RCLONE_INTEGRATION.components is not None
    assert RCLONE_INTEGRATION.components(config, None) == ()


@pytest.mark.parametrize("stdout", ["", "rclone version unknown", "v1.74.2"])
def test_unparseable_version_passes_and_declares_nothing(
    monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    config = parse_rclone_config({"enabled": True})
    monkeypatch.setattr(
        "stormpulse.rclone.preconditions.subprocess.run",
        _version_run("rclone v1.74.2"),
    )
    preconditions.run_preconditions(config)
    monkeypatch.setattr(
        "stormpulse.rclone.preconditions.subprocess.run", _version_run(stdout)
    )
    assert preconditions.run_preconditions(config) is None
    assert RCLONE_INTEGRATION.components is not None
    assert RCLONE_INTEGRATION.components(config, None) == ()


def test_failed_check_drops_a_previously_held_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = parse_rclone_config({"enabled": True})
    monkeypatch.setattr(
        "stormpulse.rclone.preconditions.subprocess.run",
        _version_run("rclone v1.74.2"),
    )
    preconditions.run_preconditions(config)
    monkeypatch.setattr(
        "stormpulse.rclone.preconditions.subprocess.run",
        _version_run("rclone v1.74.2", returncode=1),
    )
    assert preconditions.run_preconditions(config) == "rclone_unavailable"
    assert preconditions.held_version() is None


@pytest.mark.parametrize(
    ("stdout", "declared"),
    [
        # A pre-release keeps its suffix: the inventory names what is installed.
        (
            "rclone v1.69.0-beta.8380.6c7a1e2\n- os/arch: linux/amd64\n",
            "1.69.0-beta.8380.6c7a1e2",
        ),
        ("\nrclone v1.74.2\n", "1.74.2"),
        # Only a first line naming rclone counts; a version later in the text is not it.
        ("NOTICE: rclone v9.9.9 is available\nrclone v1.74.2\n", None),
    ],
)
def test_the_first_line_alone_names_the_version(
    monkeypatch: pytest.MonkeyPatch, stdout: str, declared: str | None
) -> None:
    monkeypatch.setattr(
        "stormpulse.rclone.preconditions.subprocess.run", _version_run(stdout)
    )
    config = parse_rclone_config({"enabled": True})
    assert preconditions.run_preconditions(config) is None
    assert preconditions.held_version() == declared
