"""``stormpulse security_watch init`` (CORE-014 d6): write [security_watch],
offer this SSH session's address as known, and print the one root command when
this user cannot read the journal. It never runs that command."""

from __future__ import annotations

import grp
import ipaddress
import os
import pwd
import re
import sys
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Literal

from stormpulse.config import ConfigError
from stormpulse.init import InitError
from stormpulse.init.files import require_writable_config, write_file
from stormpulse.init.prompts import prompt_confirm
from stormpulse.security_watch.config import (
    SecurityWatchConfig,
    parse_security_watch_config,
)
from stormpulse.security_watch.preconditions import run_preconditions

SessionIp = Literal["ask", "add", "skip"]

_SECTION = "security_watch"
_HEADER = f"[{_SECTION}]"
_READER_GROUPS = ("systemd-journal", "adm")
_GRANT_GROUP = "systemd-journal"


def session_address(environ: Mapping[str, str]) -> str | None:
    """The client half of ``SSH_CONNECTION`` ("client port server port"), or None."""
    fields = environ.get("SSH_CONNECTION", "").split()
    if len(fields) != 4:
        return None
    try:
        return _canonical(fields[0])
    except ValueError:
        return None


def _canonical(ip: str) -> str:
    """The form the agent compares: IPv4-mapped IPv6 folded, IPv6 compressed."""
    address = ipaddress.ip_address(ip)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return str(address)


def render_section(known_ips: list[str]) -> str:
    """The [security_watch] table from canonical addresses, validated by the
    parser the agent boots with before anything is written."""
    quoted = ", ".join(f'"{ip}"' for ip in known_ips)
    block = f"\n{_HEADER}\nenabled = true\nssh_logins = true\nknown_ips = [{quoted}]\n"
    try:
        parse_security_watch_config(tomllib.loads(block)[_SECTION])
    except (ConfigError, tomllib.TOMLDecodeError) as exc:
        raise InitError(f"Refusing to write [{_SECTION}]: {exc}") from exc
    return block


def remove_section(text: str) -> str:
    """Drop [security_watch] up to the next table header."""
    result: list[str] = []
    inside = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped == _HEADER:
            inside = True
            continue
        if inside and re.match(r"^\[", stripped):
            inside = False
        if not inside:
            result.append(line)
    return "".join(result)


def _has_section(text: str) -> bool:
    try:
        return _SECTION in tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise InitError(f"Config is not valid TOML: {exc}") from exc


def listed_in_reader_group(
    user: str, primary_gid: int, group_db: Iterable[grp.struct_group]
) -> bool:
    """True when the group database already lets ``user`` read the journal."""
    return any(
        group.gr_name in _READER_GROUPS
        and (user in group.gr_mem or group.gr_gid == primary_gid)
        for group in group_db
    )


def check_journal_access(
    user: pwd.struct_passwd, group_db: Iterable[grp.struct_group]
) -> None:
    """Raise with the fix when this user cannot read the system journal."""
    # The agent's own boot gate; its argv reads nothing from the config.
    reason = run_preconditions(SecurityWatchConfig(enabled=True, ssh_logins=True))
    if reason is None:
        return
    if reason == "journalctl_unavailable":
        raise InitError(
            "journalctl did not run. security_watch reads sshd's lines from "
            "systemd's journal, so this host cannot use it."
        )
    name = user.pw_name
    if listed_in_reader_group(name, user.pw_gid, group_db):
        raise InitError(
            f"{name} is in a journal reader group, but this session started before "
            "that. Log in again and re-run this command."
        )
    raise InitError(
        f"{name} cannot read the system journal, where sshd logs. Nothing was written.\n"
        "  Run this in another shell, then log in again and re-run this command:\n"
        f"    sudo usermod -aG {_GRANT_GROUP} {name}"
    )


def _resolve_known_ips(
    flags: list[str], session_ip: SessionIp, environ: Mapping[str, str]
) -> list[str]:
    addresses: list[str] = []
    for ip in flags:
        try:
            addresses.append(_canonical(ip))
        except ValueError:
            raise InitError(f"--known-ip {ip!r} is not an IP address.") from None
    session = session_address(environ)
    if session is None:
        if session_ip == "add":
            raise InitError(
                "--add-session-ip: SSH_CONNECTION is unset, so this shell has no "
                "session address to add."
            )
        if session_ip == "ask":
            print(
                "  SSH_CONNECTION is unset: this shell did not arrive over SSH, "
                "so there is no session address to offer. Use --known-ip to name one.",
                file=sys.stderr,
            )
    elif session_ip == "add" or (
        session_ip == "ask"
        and prompt_confirm(
            f"Add {session} (this session's address, the client half of "
            "SSH_CONNECTION) to known_ips? Its logins rate 1 instead of 10"
        )
    ):
        addresses.append(session)
    return list(dict.fromkeys(addresses))


def run_security_watch_init(
    config_path: Path,
    *,
    known_ips: list[str],
    session_ip: SessionIp = "ask",
    force: bool = False,
    environ: Mapping[str, str] = os.environ,
    group_db: Iterable[grp.struct_group] | None = None,
) -> None:
    """Public entry point. Writes nothing unless every check passes.
    ``group_db`` defaults to this host's group database."""
    require_writable_config(config_path)
    try:
        text = config_path.read_text("utf-8")
    except OSError as exc:
        raise InitError(f"Cannot read {config_path}: {exc}") from exc
    if _has_section(text) and not force:
        raise InitError(
            f"[{_SECTION}] section already exists in {config_path}. "
            "Use --force to overwrite."
        )
    check_journal_access(
        pwd.getpwuid(os.geteuid()), grp.getgrall() if group_db is None else group_db
    )

    block = render_section(_resolve_known_ips(known_ips, session_ip, environ))
    new_text = remove_section(text).rstrip("\n") + "\n" + block
    _has_section(new_text)  # the whole file still parses, or nothing is written
    write_file(
        config_path, new_text.encode("utf-8"), config_path.stat().st_mode & 0o777
    )
    print(
        f"\n  [{_SECTION}] section written to {config_path}\n"
        "  Restart the agent to start watching:\n"
        "    systemctl --user restart stormpulse",
        file=sys.stderr,
    )
