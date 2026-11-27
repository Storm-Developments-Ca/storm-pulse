"""CLI handler for ``stormpulse security_watch`` subcommand group."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from stormpulse.init.files import default_config_path

logger = logging.getLogger("stormpulse")

_DEFAULT_CONFIG = default_config_path()


def cmd_security_watch_init(args: argparse.Namespace) -> None:
    from stormpulse.init import InitError
    from stormpulse.security_watch.init import run_security_watch_init

    try:
        run_security_watch_init(
            Path(args.config),
            known_ips=args.known_ip,
            session_ip=args.session_ip,
            force=args.force,
        )
    except InitError as exc:
        logger.error("%s", exc)
        sys.exit(1)


def add_security_watch_subparser(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Add the ``security_watch`` subcommand group with nested subcommands."""
    parser = subparsers.add_parser(
        "security_watch",
        help="SSH login watch, read from sshd's journal",
    )
    parser.set_defaults(func=lambda _args: parser.exit(1, parser.format_help()))
    sub = parser.add_subparsers(dest="security_watch_command")

    init_parser = sub.add_parser(
        "init",
        help="write [security_watch] and check journal access",
    )
    init_parser.add_argument(
        "--config",
        default=_DEFAULT_CONFIG,
        help=f"path to stormpulse.toml (default: {_DEFAULT_CONFIG})",
    )
    init_parser.add_argument(
        "--known-ip",
        action="append",
        default=[],
        metavar="ADDR",
        help="an address whose logins rate 1 instead of 10 (repeatable)",
    )
    session = init_parser.add_mutually_exclusive_group()
    session.add_argument(
        "--add-session-ip",
        dest="session_ip",
        action="store_const",
        const="add",
        help="add this SSH session's address to known_ips without asking",
    )
    session.add_argument(
        "--skip-session-ip",
        dest="session_ip",
        action="store_const",
        const="skip",
        help="never offer this SSH session's address (no prompt)",
    )
    init_parser.set_defaults(session_ip="ask")
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing [security_watch] section",
    )
    init_parser.set_defaults(func=cmd_security_watch_init)
