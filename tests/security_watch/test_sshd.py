"""sshd's journal, read and rated. The fixtures are captures: ``journalctl -o json``
from Debian 12 (OpenSSH 9.2, ``sshd``) and 13 (10.0, ``sshd-session``), one real
login or probe each, unedited. Documentation addresses bound to lo and a throwaway
user and key made them: this repo is public."""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from stormpulse.security_watch.config import parse_security_watch_config
from stormpulse.security_watch.sshd import (
    SSHD_IDENTIFIERS,
    AcceptedLogin,
    AuthFailure,
    FailedAttempts,
    parse_line,
)

CAPTURES = Path(__file__).parent / "captures"
VERSIONS = {"openssh-9.2": "sshd", "openssh-10.0": "sshd-session"}
FINGERPRINTS = {
    "openssh-9.2": "SHA256:/M88qFxC5WbaCpon/gi9wlzCSwHUDz8Mof0UHozfLng",
    "openssh-10.0": "SHA256:Gl4t6/SjS1D0IGgDxSK1Wc2PG/ck1hQLo3OQx72Ur30",
}
_KEY = "fingerprint"
# Scenario: (method, user, source, fingerprint) per accepted login.
ACCEPTED: dict[str, tuple[str, str, str, str | None]] = {
    "accepted_publickey": ("publickey", "deploy", "203.0.113.10", _KEY),
    "accepted_publickey_ipv6": ("publickey", "deploy", "2001:db8::10", _KEY),
    "accepted_password": ("password", "deploy", "203.0.113.11", None),
    "accepted_keyboard_interactive": (
        "keyboard-interactive/pam",
        "deploy",
        "203.0.113.12",
        None,
    ),
}
# Scenario: the one failed connection's (user, source); None is no attempt.
FAILED: dict[str, tuple[str, str] | None] = {
    "failed_password": ("deploy", "203.0.113.20"),
    "failed_password_ipv6": ("root", "2001:db8::10"),
    "invalid_user_password": ("admin", "203.0.113.21"),
    "invalid_user_no_password": ("oracle", "203.0.113.22"),
    "too_many_failures": ("deploy", "203.0.113.23"),
    "failed_keyboard_interactive_invalid_user": ("ubuntu", "203.0.113.24"),
    "banner_scan_keyscan": None,
    "banner_scan_banner_only": None,
}
CASES = [(v, s) for v in VERSIONS for s in sorted({*ACCEPTED, *FAILED})]
_NONE: frozenset[Any] = frozenset()


def lines(version: str, scenario: str) -> list[str]:
    return (CAPTURES / version / f"{scenario}.jsonl").read_text().splitlines()


def parse(
    raw: list[str], known: frozenset[Any] = _NONE
) -> tuple[list[AcceptedLogin], list[AuthFailure], int]:
    """Each record as the reader takes it: logins, failures, and how many were skipped."""
    out = [parse_line(x, known) for x in raw]
    accepted = [p for p in out if isinstance(p, AcceptedLogin)]
    failures = [p for p in out if isinstance(p, AuthFailure)]
    return accepted, failures, out.count(None)


def tally_of(failures: Iterable[AuthFailure]) -> FailedAttempts:
    tally = FailedAttempts()
    for failure in failures:
        tally.observe(failure)
    return tally


def record(message: Any, *, ident: str = "sshd", uid: str = "0", pid: str = "7") -> str:
    return json.dumps(
        {"SYSLOG_IDENTIFIER": ident, "_UID": uid, "_PID": pid, "MESSAGE": message}
    )


def test_every_capture_is_a_named_scenario_from_its_version_s_identifier() -> None:
    for version, ident in VERSIONS.items():
        files = sorted(p.stem for p in (CAPTURES / version).glob("*.jsonl"))
        assert files == sorted({*ACCEPTED, *FAILED})
        idents = {
            json.loads(x)["SYSLOG_IDENTIFIER"] for s in files for x in lines(version, s)
        }
        assert idents == {ident}
    assert set(VERSIONS.values()) == set(SSHD_IDENTIFIERS)


@pytest.mark.parametrize(("version", "scenario"), CASES)
def test_a_capture_parses_to_its_logins_and_failed_connections(
    version: str, scenario: str
) -> None:
    accepted, failures, _ = parse(lines(version, scenario))
    want_accepted = []
    if scenario in ACCEPTED:
        method, user, source, fp = ACCEPTED[scenario]
        want_accepted = [
            (method, user, source, FINGERPRINTS[version] if fp else None, 10)
        ]
    got = [
        (a.method, a.user, a.source_address, a.fingerprint, a.rating) for a in accepted
    ]
    assert got == want_accepted

    tally = tally_of(failures)
    one = FAILED.get(scenario)
    assert tally.attempts == (1 if one else 0)
    assert tally.top_usernames() == (((one[0], 1),) if one else ())
    assert {f.connection[1] for f in failures} == ({one[1]} if one else set())


@pytest.mark.parametrize(("version", "scenario"), CASES)
def test_every_other_sshd_line_is_skipped_and_counted(
    version: str, scenario: str
) -> None:
    """pam, disconnect, banner-scan and preauth lines: read, not an attempt, not raised."""
    raw = lines(version, scenario)
    read = ("Accepted ", "Failed ", "Invalid user ")
    other = [x for x in raw if not json.loads(x)["MESSAGE"].startswith(read)]
    accepted, failures, skipped = parse(raw)
    assert skipped == len(other)
    assert skipped + len(accepted) + len(failures) == len(raw)


def test_a_connection_counts_once_however_many_lines_it_logs() -> None:
    """too_many_failures logs six Failed lines; the invalid user, Invalid then Failed."""
    for version in VERSIONS:
        for scenario, lines_logged in (
            ("too_many_failures", 6),
            ("invalid_user_password", 2),
        ):
            _, failures, _ = parse(lines(version, scenario))
            assert len(failures) == lines_logged
            assert tally_of(failures).attempts == 1


def test_an_hour_of_both_versions_rolls_up_to_counts_and_five_names() -> None:
    tally = FailedAttempts()
    accepted = 0
    for version, scenario in CASES:
        logins, failures, _ = parse(lines(version, scenario))
        for failure in failures:
            tally.observe(failure)
        accepted += len(logins)
    assert (tally.attempts, tally.distinct_sources, accepted) == (12, 6, 8)
    assert tally.top_usernames() == (
        ("deploy", 4),
        ("admin", 2),
        ("oracle", 2),
        ("root", 2),
        ("ubuntu", 2),
    )


def test_top_usernames_keeps_five_by_count_then_name() -> None:
    names = ["f", "e", "d", "c", "b", "a", "a"]
    tally = tally_of(
        AuthFailure((str(i), "203.0.113.9", "22"), n) for i, n in enumerate(names)
    )
    assert tally.top_usernames() == (("a", 2), ("b", 1), ("c", 1), ("d", 1), ("e", 1))


def test_a_reused_pid_on_a_new_source_port_is_a_second_connection() -> None:
    raw = [
        record("Invalid user admin from 203.0.113.9 port 40001"),
        record("Invalid user admin from 203.0.113.9 port 40002"),
    ]
    tally = tally_of(parse(raw)[1])
    assert (tally.attempts, tally.distinct_sources) == (2, 1)


def test_a_reused_source_port_from_a_new_pid_is_a_second_connection() -> None:
    raw = [
        record("Invalid user admin from 203.0.113.9 port 40001", pid="10"),
        record("Invalid user admin from 203.0.113.9 port 40001", pid="11"),
    ]
    tally = tally_of(parse(raw)[1])
    assert tally.attempts == 2


@pytest.mark.parametrize(
    ("known", "rating"),
    [
        ({"203.0.113.10"}, 1),
        ({"::ffff:203.0.113.10"}, 1),
        ({"203.0.113.11", "2001:db8::10"}, 10),
        (set(), 10),
    ],
)
def test_an_accepted_login_rates_1_only_from_a_known_address(
    known: set[str], rating: int
) -> None:
    config = parse_security_watch_config(
        {"enabled": True, "ssh_logins": True, "known_ips": sorted(known)}
    )
    raw = lines("openssh-10.0", "accepted_publickey")
    (login,), _, _ = parse(raw, config.known_ips)
    assert login.rating == rating


def test_a_mapped_source_folds_before_it_is_rated_and_sent() -> None:
    raw = [record("Accepted password for deploy from ::ffff:203.0.113.10 port 2 ssh2")]
    known = frozenset({ipaddress.ip_address("203.0.113.10")})
    (login,), _, _ = parse(raw, known)
    assert (login.source_address, login.rating) == ("203.0.113.10", 1)


def test_ipv6_known_address_rates_1() -> None:
    raw = lines("openssh-9.2", "accepted_publickey_ipv6")
    known = frozenset({ipaddress.ip_address("2001:db8:0::10")})
    (login,), _, _ = parse(raw, known)
    assert login.rating == 1


def test_an_accepted_login_from_an_unparseable_source_is_still_a_10() -> None:
    """A missed 10 is the breach: an odd address keeps its text and its rating."""
    raw = [
        record(
            "Accepted publickey for deploy from UNKNOWN port 65535 ssh2: ED25519 SHA256:x"
        )
    ]
    (login,), _, _ = parse(raw, frozenset())
    assert (login.source_address, login.rating, login.fingerprint) == (
        "UNKNOWN",
        10,
        "SHA256:x",
    )


def test_a_certificate_login_carries_the_user_key_fingerprint() -> None:
    raw = [
        record(
            "Accepted publickey for deploy from 203.0.113.10 port 51000 ssh2: "
            "ED25519-CERT SHA256:userkey ID ci from 198.51.100.4 port 22 (serial 7) CA ED25519 SHA256:cakey"
        )
    ]
    (login,), _, _ = parse(raw, frozenset())
    assert (login.user, login.source_address, login.fingerprint) == (
        "deploy",
        "203.0.113.10",
        "SHA256:userkey",
    )


def test_an_attacker_s_username_cannot_choose_the_source_address() -> None:
    raw = [
        record("Invalid user x from 198.51.100.7 port 1 from 203.0.113.9 port 40001"),
        record("Invalid user  from 203.0.113.9 port 40002"),
    ]
    _, failures, _ = parse(raw)
    assert [(f.user, f.connection[1]) for f in failures] == [
        ("x from 198.51.100.7 port 1", "203.0.113.9"),
        ("", "203.0.113.9"),
    ]


def test_a_message_that_is_not_utf8_still_counts_its_attempt() -> None:
    raw = [record(list(b"Invalid user r\xf6ot from 203.0.113.9 port 40001"))]
    _, (failure,), _ = parse(raw)
    assert failure.user == "r�ot"


@pytest.mark.parametrize(
    "line",
    [
        record("Accepted password for root from 203.0.113.9 port 1 ssh2", uid="1000"),
        record(
            "Accepted password for root from 203.0.113.9 port 1 ssh2", ident="logger"
        ),
        json.dumps(
            {
                "SYSLOG_IDENTIFIER": "sshd",
                "_PID": "7",
                "MESSAGE": "Accepted password for root from 203.0.113.9 port 1 ssh2",
            }
        ),
        record(None),
        record([300, 301]),
        json.dumps(["not", "a", "record"]),
        "not json {",
        "",
    ],
    ids=[
        "not-root",
        "other-identifier",
        "no-uid",
        "no-message",
        "bad-bytes",
        "list",
        "garbage",
        "empty",
    ],
)
def test_a_record_that_is_not_sshd_s_own_is_skipped_never_raised(line: str) -> None:
    assert parse_line(line, _NONE) is None


def test_a_lone_failed_invalid_user_line_names_the_user() -> None:
    """An hour can split a connection: its ``Failed ... invalid user`` line may be
    the first the new hour sees. The rollup must name ``admin``, not the prefix."""
    raw = [
        record(
            "Failed password for invalid user admin from 203.0.113.9 port 40001 ssh2"
        )
    ]
    tally = tally_of(parse(raw)[1])
    assert tally.top_usernames() == (("admin", 1),)


def test_a_failed_username_leaves_cut_to_32_characters() -> None:
    long_name = "x" * 31 + "yz"
    raw = [record(f"Invalid user {long_name} from 203.0.113.9 port 40001")]
    tally = tally_of(parse(raw)[1])
    assert tally.top_usernames() == (("x" * 31 + "y", 1),)


def test_a_mapped_and_plain_source_count_as_one() -> None:
    raw = [
        record("Invalid user admin from ::ffff:203.0.113.9 port 40001", pid="10"),
        record("Invalid user admin from 203.0.113.9 port 40002", pid="11"),
    ]
    tally = tally_of(parse(raw)[1])
    assert (tally.attempts, tally.distinct_sources) == (2, 1)
