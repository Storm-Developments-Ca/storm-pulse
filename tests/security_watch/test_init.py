"""``stormpulse security_watch init``: the table it writes, the session address
it offers, and the one root command it prints but never runs. Documentation
addresses and a made-up user only: this repo is public."""

from __future__ import annotations

import grp
import os
import pwd
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

import stormpulse.cli as cli
from stormpulse.init import InitError
from stormpulse.security_watch import init
from stormpulse.security_watch.config import parse_security_watch_config

_SESSION = {"SSH_CONNECTION": "203.0.113.7 50122 198.51.100.2 22"}
_EXISTING = '[agent]\nname = "box"\n\n[zfs]\nenabled = false\n'


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "stormpulse.toml"
    path.write_text(_EXISTING)
    path.chmod(0o600)
    return path


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The boot gate's journalctl, readable unless a test says otherwise."""
    state: dict[str, Any] = {"rc": 0, "raises": None, "calls": 0}

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        state["calls"] += 1
        if state["raises"] is not None:
            raise state["raises"]
        return subprocess.CompletedProcess(argv, state["rc"], "", "")

    monkeypatch.setattr(
        "stormpulse.security_watch.preconditions.subprocess.run", fake_run
    )
    return state


_ME = pwd.getpwuid(os.geteuid())


class Keys:
    """Keypresses fed to the prompt, and every prompt shown."""

    def __init__(self) -> None:
        self.queue: list[str] = []
        self.shown: list[str] = []

    def append(self, key: str) -> None:
        self.queue.append(key)

    def __call__(self, message: str) -> str:
        self.shown.append(message)
        if not self.queue:
            raise AssertionError(f"unexpected prompt: {message}")
        return self.queue.pop(0)


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Keys:
    keys = Keys()
    monkeypatch.setattr("builtins.input", keys)
    return keys


def _table(path: Path) -> dict[str, Any]:
    raw = tomllib.loads(path.read_text())
    parse_security_watch_config(raw["security_watch"])
    return raw["security_watch"]


def _run(
    path: Path,
    *,
    env: dict[str, str],
    group_db: list[grp.struct_group] | None = None,
    **kwargs: Any,
) -> None:
    kwargs.setdefault("known_ips", [])
    init.run_security_watch_init(path, environ=env, group_db=group_db or [], **kwargs)


class TestSessionAddress:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("203.0.113.7 50122 198.51.100.2 22", "203.0.113.7"),
            ("2001:db8::7 50122 2001:db8::2 22", "2001:db8::7"),
            ("::ffff:203.0.113.7 50122 ::ffff:198.51.100.2 22", "203.0.113.7"),
            ("203.0.113.7 50122 198.51.100.2", None),
            ("not-an-address 50122 198.51.100.2 22", None),
            ("", None),
        ],
    )
    def test_client_half_of_ssh_connection(
        self, value: str, expected: str | None
    ) -> None:
        assert init.session_address({"SSH_CONNECTION": value}) == expected

    def test_unset_is_none(self) -> None:
        assert init.session_address({}) is None


class TestTheTable:
    def test_one_keypress_adds_the_session_address(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        answers.append("")
        _run(config, env=_SESSION)
        assert _table(config) == {
            "enabled": True,
            "ssh_logins": True,
            "known_ips": ["203.0.113.7"],
        }
        assert len(answers.shown) == 1
        assert "SSH_CONNECTION" in answers.shown[0]

    def test_declining_leaves_known_ips_empty(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        answers.append("n")
        _run(config, env=_SESSION)
        assert _table(config)["known_ips"] == []

    def test_unset_says_so_and_never_prompts(
        self,
        config: Path,
        journal: dict[str, Any],
        answers: Keys,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _run(config, env={}, known_ips=["2001:db8::10"])
        assert "SSH_CONNECTION is unset" in capsys.readouterr().err
        assert _table(config)["known_ips"] == ["2001:db8::10"]

    def test_flags_write_the_same_bytes_with_no_prompt(
        self,
        tmp_path: Path,
        journal: dict[str, Any],
        answers: Keys,
    ) -> None:
        asked = tmp_path / "asked.toml"
        flagged = tmp_path / "flagged.toml"
        for path in (asked, flagged):
            path.write_text(_EXISTING)
        answers.append("y")
        _run(asked, env=_SESSION, known_ips=["198.51.100.9"])
        _run(flagged, env=_SESSION, known_ips=["198.51.100.9"], session_ip="add")
        assert flagged.read_bytes() == asked.read_bytes()
        assert len(answers.shown) == 1
        assert _table(flagged)["known_ips"] == ["198.51.100.9", "203.0.113.7"]

    def test_skip_never_prompts(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        _run(config, env=_SESSION, session_ip="skip")
        assert _table(config)["known_ips"] == []

    def test_add_without_a_session_refuses_and_writes_nothing(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        with pytest.raises(InitError, match="--add-session-ip"):
            _run(config, env={}, session_ip="add")
        assert config.read_text() == _EXISTING

    def test_addresses_are_canonical_and_listed_once(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        _run(
            config,
            env=_SESSION,
            known_ips=["2001:DB8::0:10", "::ffff:203.0.113.7"],
            session_ip="add",
        )
        assert _table(config)["known_ips"] == ["2001:db8::10", "203.0.113.7"]

    def test_bad_flag_refuses_before_any_prompt(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        with pytest.raises(
            InitError, match=r"--known-ip '203\.0\.113\.0/24' is not an IP address"
        ):
            _run(config, env=_SESSION, known_ips=["203.0.113.10", "203.0.113.0/24"])
        assert config.read_text() == _EXISTING

    def test_other_tables_and_file_mode_survive(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        _run(config, env={}, session_ip="skip")
        raw = tomllib.loads(config.read_text())
        assert raw["agent"] == {"name": "box"}
        assert raw["zfs"] == {"enabled": False}
        assert os.stat(config).st_mode & 0o777 == 0o600

    def test_file_without_trailing_newline(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        config.write_text('[agent]\nname = "box"')
        _run(config, env={}, session_ip="skip")
        assert tomllib.loads(config.read_text())["agent"] == {"name": "box"}


class TestExistingSection:
    def test_refused_without_force(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        before = _EXISTING + "\n[security_watch]\nenabled = false\nssh_logins = false\n"
        config.write_text(before)
        with pytest.raises(InitError, match="--force"):
            _run(config, env={}, session_ip="skip")
        assert config.read_text() == before

    def test_force_replaces_it_and_keeps_what_follows(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        config.write_text(
            '[agent]\nname = "box"\n\n[security_watch]\nenabled = false\n'
            'ssh_logins = false\nknown_ips = ["198.51.100.1"]\n\n[zfs]\nenabled = false\n'
        )
        _run(config, env={}, known_ips=["203.0.113.10"], force=True)
        raw = tomllib.loads(config.read_text())
        assert raw["security_watch"]["known_ips"] == ["203.0.113.10"]
        assert raw["security_watch"]["enabled"] is True
        assert raw["zfs"] == {"enabled": False}
        assert config.read_text().count("[security_watch]") == 1
        assert config.read_text() == (
            '[agent]\nname = "box"\n\n[zfs]\nenabled = false\n\n[security_watch]\n'
            'enabled = true\nssh_logins = true\nknown_ips = ["203.0.113.10"]\n'
        )

    def test_force_at_the_end_leaves_one_blank_line(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        config.write_text(_EXISTING + "\n[security_watch]\nenabled = false\n\n\n")
        _run(config, env={}, session_ip="skip", force=True)
        assert config.read_text() == (
            _EXISTING + "\n[security_watch]\nenabled = true\nssh_logins = true\n"
            "known_ips = []\n"
        )

    def test_force_over_an_inline_table_writes_nothing(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        before = (
            "security_watch = { enabled = false, ssh_logins = false }\n" + _EXISTING
        )
        config.write_text(before)
        with pytest.raises(InitError, match="not valid TOML"):
            _run(config, env={}, session_ip="skip", force=True)
        assert config.read_text() == before

    def test_broken_toml_is_refused(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        config.write_text("[agent\n")
        with pytest.raises(InitError, match="not valid TOML"):
            _run(config, env={}, session_ip="skip")
        assert config.read_text() == "[agent\n"


class TestJournalAccess:
    def _refusal(
        self, config: Path, group_db: list[grp.struct_group] | None = None
    ) -> str:
        with pytest.raises(InitError) as refused:
            _run(config, env=_SESSION, group_db=group_db)
        assert config.read_text() == _EXISTING
        return str(refused.value)

    def test_outside_the_group_prints_exactly_one_root_command(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        journal["rc"] = 1
        message = self._refusal(config)
        root_lines = [ln.strip() for ln in message.splitlines() if "sudo" in ln]
        assert root_lines == [f"sudo usermod -aG systemd-journal {_ME.pw_name}"]
        assert answers.shown == []

    def test_the_command_is_printed_never_run(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        journal["rc"] = 1
        self._refusal(config)
        assert journal["calls"] == 1  # only the read-only probe ran

    def test_in_the_group_but_not_this_session(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        journal["rc"] = 1
        group = grp.struct_group(("systemd-journal", "x", 190, ["alice", _ME.pw_name]))
        message = self._refusal(config, [group])
        assert "sudo" not in message
        assert "Log in again" in message

    def test_no_journalctl_names_the_reason_without_a_root_command(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        journal["raises"] = FileNotFoundError("journalctl")
        message = self._refusal(config)
        assert "journalctl did not run" in message
        assert "sudo" not in message


class TestReaderGroup:
    @pytest.mark.parametrize(
        ("group", "expected"),
        [
            (("systemd-journal", "x", 190, ["alice", "deploy"]), True),
            (("adm", "x", 4, ["deploy"]), True),
            (("systemd-journal", "x", 1500, []), True),  # the primary group
            (("systemd-journal", "x", 190, ["alice"]), False),
            (("docker", "x", 1500, ["deploy"]), False),
        ],
    )
    def test_membership(self, group: tuple[Any, ...], expected: bool) -> None:
        listed = init.listed_in_reader_group("deploy", 1500, [grp.struct_group(group)])
        assert listed is expected


class TestCommandLine:
    def _dispatch(self, argv: list[str]) -> None:
        args = cli.build_parser().parse_args(argv)
        args.func(args)

    def test_flags_reach_the_writer(
        self,
        config: Path,
        journal: dict[str, Any],
        answers: Keys,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SSH_CONNECTION", _SESSION["SSH_CONNECTION"])
        self._dispatch(
            [
                "security_watch",
                "init",
                "--config",
                str(config),
                "--known-ip",
                "198.51.100.9",
                "--known-ip",
                "2001:db8::10",
                "--skip-session-ip",
            ]
        )
        assert _table(config)["known_ips"] == ["198.51.100.9", "2001:db8::10"]

    def test_add_session_flag(
        self,
        config: Path,
        journal: dict[str, Any],
        answers: Keys,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SSH_CONNECTION", _SESSION["SSH_CONNECTION"])
        self._dispatch(
            ["security_watch", "init", "--config", str(config), "--add-session-ip"]
        )
        assert _table(config)["known_ips"] == ["203.0.113.7"]

    def test_session_flags_are_exclusive(self) -> None:
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(
                ["security_watch", "init", "--add-session-ip", "--skip-session-ip"]
            )

    def test_refusal_exits_non_zero(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        journal["rc"] = 1
        with pytest.raises(SystemExit) as exited:
            self._dispatch(["security_watch", "init", "--config", str(config)])
        assert exited.value.code == 1
        assert config.read_text() == _EXISTING

    def test_force_flag(
        self, config: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        config.write_text(_EXISTING + "\n[security_watch]\nenabled = false\n")
        self._dispatch(
            [
                "security_watch",
                "init",
                "--config",
                str(config),
                "--skip-session-ip",
                "--force",
            ]
        )
        assert _table(config)["enabled"] is True


class TestNothingBrokenIsWritten:
    @pytest.mark.parametrize(
        "known",
        [
            ['203.0.113.7", "bastion.example.net'],  # a second, bad entry
            ['203.0.113.7"]\nenabled = false\n#'],  # a duplicated key
        ],
        ids=["bad-entry", "broken-toml"],
    )
    def test_the_table_is_parsed_before_it_is_returned(self, known: list[str]) -> None:
        with pytest.raises(InitError, match=r"Refusing to write \[security_watch\]"):
            init.render_section(known)

    def test_a_config_that_cannot_be_read_is_refused_unprobed(
        self, tmp_path: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        path = tmp_path / "stormpulse.toml"
        path.mkdir()  # unreadable as a file, for root too
        with pytest.raises(InitError, match="Cannot read"):
            _run(path, env=_SESSION)
        assert (journal["calls"], answers.shown) == (0, [])

    def test_an_unwritable_config_dir_is_refused_first(
        self, tmp_path: Path, journal: dict[str, Any], answers: Keys
    ) -> None:
        path = tmp_path / "missing" / "stormpulse.toml"
        with pytest.raises(InitError, match="Cannot write"):
            _run(path, env=_SESSION)
        assert not path.parent.exists()
        assert (journal["calls"], answers.shown) == (0, [])
