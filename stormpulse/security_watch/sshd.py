"""sshd's journal records, typed and rated on the box (CORE-014 d3-d5). A record
this cannot read is skipped, never raised: one odd line must not blind the
watcher to the next accepted login."""

from __future__ import annotations

import ipaddress
import json
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from stormpulse.security_watch.config import Address

# OpenSSH 9.8+ logs each connection as sshd-session; older releases as sshd.
# Matched on the identifier, never the unit: ssh.service, sshd.service or a socket.
SSHD_IDENTIFIERS = ("sshd", "sshd-session")

RATING_KNOWN = 1
RATING_SOMEONE_IS_IN = 10
TOP_USERNAMES = 5
# Linux caps an account name at 32; a longer attempt is cut, never sent whole.
USERNAME_MAX = 32

# The account is local (no spaces), so the first " from " ends it. Anything after
# the key, such as a certificate's ID and CA, is not read.
_ACCEPTED = re.compile(
    r"Accepted (?P<method>\S+) for (?P<user>.+?) from (?P<addr>\S+) port \d+"
    r"(?: ssh2(?:: \S+ (?P<fp>\S+))?)?(?: .*)?"
)
# Attacker-chosen names may hold spaces or " from ": the address is read from the end.
_FAILED = re.compile(
    r"Failed \S+ for (?:invalid user )?(?P<user>.*) from (?P<addr>\S+) port (?P<port>\d+) ssh2"
)
_INVALID = re.compile(
    r"Invalid user (?P<user>.*) from (?P<addr>\S+) port (?P<port>\d+)"
)

Connection = tuple[str, str, str]  # pid, source address, source port


@dataclass(frozen=True, slots=True)
class AcceptedLogin:
    """One ``Accepted`` line: someone is in. ``fingerprint`` is None unless a key was used."""

    user: str
    source_address: str
    method: str
    fingerprint: str | None
    rating: int


@dataclass(frozen=True, slots=True)
class AuthFailure:
    """One ``Failed <method>`` or ``Invalid user`` line, and the connection that logged it."""

    connection: Connection
    user: str


@dataclass(frozen=True, slots=True)
class SshdBatch:
    accepted: tuple[AcceptedLogin, ...]
    failures: tuple[AuthFailure, ...]
    skipped: int


def _address(text: str) -> tuple[str, Address | None]:
    """The address as printed, normalised when it parses; IPv4-mapped folds to IPv4."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return text, None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address), address


def _message(line: str) -> tuple[str, str] | None:
    """(pid, MESSAGE) of one record sshd's root monitor wrote, else None. Any user
    may log as ``sshd``; only root's records are sshd's own."""
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("_UID") != "0":
        return None
    if record.get("SYSLOG_IDENTIFIER") not in SSHD_IDENTIFIERS:
        return None
    message = record.get("MESSAGE")
    # journalctl prints a message that is not UTF-8 as a list of byte values.
    if isinstance(message, list) and all(isinstance(b, int) for b in message):
        message = bytes(b & 0xFF for b in message).decode("utf-8", "replace")
    if not isinstance(message, str):
        return None
    pid = record.get("_PID")
    return (pid if isinstance(pid, str) else ""), message


def _accepted(match: re.Match[str], known_ips: frozenset[Address]) -> AcceptedLogin:
    source, address = _address(match["addr"])
    known = address is not None and address in known_ips
    return AcceptedLogin(
        user=match["user"],
        source_address=source,
        method=match["method"],
        fingerprint=match["fp"],
        rating=RATING_KNOWN if known else RATING_SOMEONE_IS_IN,
    )


def parse_line(
    line: str, known_ips: frozenset[Address]
) -> AcceptedLogin | AuthFailure | None:
    """One ``journalctl -o json`` record: an accepted login rated 10, or 1 from
    ``known_ips``; an auth failure; or None for anything else."""
    read = _message(line)
    if read is None:
        return None
    pid, message = read
    if match := _ACCEPTED.fullmatch(message):
        return _accepted(match, known_ips)
    if match := _FAILED.fullmatch(message) or _INVALID.fullmatch(message):
        source, _ = _address(match["addr"])
        return AuthFailure((pid, source, match["port"]), match["user"][:USERNAME_MAX])
    return None


def read_records(lines: Iterable[str], known_ips: frozenset[Address]) -> SshdBatch:
    """``parse_line`` over many records; whatever it cannot read is ``skipped``."""
    accepted: list[AcceptedLogin] = []
    failures: list[AuthFailure] = []
    skipped = 0
    for line in lines:
        parsed = parse_line(line, known_ips)
        if isinstance(parsed, AcceptedLogin):
            accepted.append(parsed)
        elif isinstance(parsed, AuthFailure):
            failures.append(parsed)
        else:
            skipped += 1
    return SshdBatch(tuple(accepted), tuple(failures), skipped)


class FailedAttempts:
    """Failed connections in one window: a connection counts once however
    many lines it logs. Addresses stay in memory; only their count is read out."""

    def __init__(self) -> None:
        self._user_by_connection: dict[Connection, str] = {}

    def observe(self, failures: Iterable[AuthFailure]) -> None:
        for failure in failures:
            self._user_by_connection.setdefault(failure.connection, failure.user)

    @property
    def attempts(self) -> int:
        return len(self._user_by_connection)

    @property
    def distinct_sources(self) -> int:
        return len({source for _, source, _ in self._user_by_connection})

    def top_usernames(self) -> tuple[tuple[str, int], ...]:
        """The most-tried names, at most five, by count then name."""
        counts = Counter(self._user_by_connection.values())
        ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        return tuple(ranked[:TOP_USERNAMES])
