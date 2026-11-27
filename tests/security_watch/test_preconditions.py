"""[security_watch] config, the boot gate, and how bootstrap and config check
report each outcome. Documentation addresses only: this repo is public."""

from __future__ import annotations

import argparse
import ipaddress
import re
import subprocess
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from stormpulse.agent.bootstrap import build_agent_dependencies
from stormpulse.cli import config_check
from stormpulse.config import ConfigError
from stormpulse.security_watch.config import parse_security_watch_config
from stormpulse.security_watch.preconditions import run_preconditions
from tests.helpers import build_config

_EXAMPLE = Path(__file__).parents[2] / "config" / "stormpulse.example.toml"
_ON = {"enabled": True, "ssh_logins": True}


def _fake_journalctl(
    monkeypatch: pytest.MonkeyPatch, *, rc: int = 0, raises: BaseException | None = None
) -> list[list[str]]:
    """Stand in for journalctl; returns the argvs it was called with."""
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert kwargs["shell"] is False
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(argv, rc, "", "")

    monkeypatch.setattr(
        "stormpulse.security_watch.preconditions.subprocess.run", fake_run
    )
    return calls


def _runtime(tmp_path: Path, table: dict[str, object] | None) -> Any:
    raw: dict[str, dict[str, object]] = {"zfs": {"enabled": False}}
    if table is not None:
        raw["security_watch"] = table
    deps = build_agent_dependencies(
        build_config(tmp_path, integrations=raw),
        signoff_sealed=False,
        log_position_store=None,
    )
    return deps.integrations


def _example_table() -> dict[str, Any]:
    """The commented [security_watch] block of the example config, uncommented."""
    text = _EXAMPLE.read_text()
    block = re.search(r"^# \[security_watch\]\n((?:# \S.*\n)+)", text, re.MULTILINE)
    assert block is not None
    body = "".join(line[2:] + "\n" for line in block[0].splitlines())
    return tomllib.loads(body)["security_watch"]


def test_the_example_block_parses_uncommented() -> None:
    parsed = parse_security_watch_config(_example_table())
    assert (parsed.enabled, parsed.ssh_logins) == (True, True)
    assert parsed.known_ips == {
        ipaddress.ip_address("203.0.113.10"),
        ipaddress.ip_address("2001:db8::10"),
    }


def test_known_ips_defaults_empty_and_mapped_ipv6_folds_to_ipv4() -> None:
    assert parse_security_watch_config(dict(_ON)).known_ips == frozenset()
    parsed = parse_security_watch_config({**_ON, "known_ips": ["::ffff:203.0.113.7"]})
    assert parsed.known_ips == {ipaddress.ip_address("203.0.113.7")}


@pytest.mark.parametrize(
    "bad", ["203.0.113.0/24", "203.0.113.256", "bastion.example.net", "", 7]
)
def test_a_bad_known_ip_is_a_config_error_naming_the_section(bad: object) -> None:
    table = {**_ON, "known_ips": ["203.0.113.10", bad]}
    with pytest.raises(ConfigError, match=r"'known_ips\[1\]' in \[security_watch\]"):
        parse_security_watch_config(table)


@pytest.mark.parametrize(
    "table",
    [
        {"ssh_logins": True},
        {"enabled": True},
        {**_ON, "known_ips": "203.0.113.10"},
    ],
)
def test_missing_switch_or_a_non_list_is_refused(table: dict[str, object]) -> None:
    with pytest.raises(ConfigError, match=r"\[security_watch\]"):
        parse_security_watch_config(table)


def test_readable_journal_passes_on_one_system_journal_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_journalctl(monkeypatch)
    assert run_preconditions(parse_security_watch_config(dict(_ON))) is None
    assert len(calls) == 1
    assert calls[0][0] == "journalctl" and "--system" in calls[0]


def test_unreadable_journal_is_its_own_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_journalctl(monkeypatch, rc=1)
    reason = run_preconditions(parse_security_watch_config(dict(_ON)))
    assert reason == "journal_unreadable"


@pytest.mark.parametrize(
    "error",
    [FileNotFoundError("journalctl"), subprocess.TimeoutExpired("journalctl", 15)],
)
def test_journalctl_that_cannot_run_is_unavailable_not_raised(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    _fake_journalctl(monkeypatch, raises=error)
    reason = run_preconditions(parse_security_watch_config(dict(_ON)))
    assert reason == "journalctl_unavailable"


def test_bootstrap_unreadable_journal_disables_this_integration_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_journalctl(monkeypatch, rc=1)
    runtimes = _runtime(tmp_path, dict(_ON))
    sw = runtimes["security_watch"]
    assert (sw.status, sw.disabled_reason) == ("disabled_error", "journal_unreadable")
    assert runtimes["zfs"].status == "disabled_choice"


def test_bootstrap_readable_journal_is_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _fake_journalctl(monkeypatch)
    sw = _runtime(tmp_path, dict(_ON))["security_watch"]
    assert (sw.status, sw.disabled_reason) == ("live", None)


def test_bootstrap_bad_address_disables_it_without_probing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _fake_journalctl(monkeypatch)
    runtimes = _runtime(tmp_path, {**_ON, "known_ips": ["203.0.113.0/24"]})
    sw = runtimes["security_watch"]
    assert sw.status == "disabled_error" and "[security_watch]" in sw.disabled_reason
    assert runtimes["zfs"].status == "disabled_choice"
    assert calls == []


@pytest.mark.parametrize(
    "table",
    [{"enabled": False, "ssh_logins": True}, {"enabled": True, "ssh_logins": False}],
)
def test_bootstrap_with_no_watcher_on_is_a_choice_and_never_probes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, table: dict[str, object]
) -> None:
    calls = _fake_journalctl(monkeypatch)
    assert _runtime(tmp_path, table)["security_watch"].status == "disabled_choice"
    assert calls == []


def test_config_without_the_section_has_no_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _fake_journalctl(monkeypatch)
    assert "security_watch" not in _runtime(tmp_path, None)
    assert calls == []


def _config_check(tmp_path: Path, table: dict[str, object]) -> None:
    config = replace(build_config(tmp_path), integrations={"security_watch": table})
    with (
        patch("stormpulse.config.load_config", return_value=config),
        patch.object(type(config), "validate_paths"),
        patch.object(
            config_check, "_load_external_reporting_failures", return_value=frozenset()
        ),
    ):
        config_check.cmd_config_check(argparse.Namespace(config=tmp_path / "c.toml"))


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        (None, "[security_watch] config OK, enabled"),
        (
            {**_ON, "known_ips": ["bastion.example.net"]},
            "[security_watch] disabled_error (config): 'known_ips[0]' in "
            "[security_watch] must be one IP address",
        ),
    ],
)
def test_config_check_accepts_the_example_and_names_a_bad_address(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    table: dict[str, object] | None,
    expected: str,
) -> None:
    calls = _fake_journalctl(monkeypatch)
    _config_check(tmp_path, _example_table() if table is None else table)
    assert expected in capsys.readouterr().out
    assert calls == []
