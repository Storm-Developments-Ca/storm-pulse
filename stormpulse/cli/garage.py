"""CLI handler for ``stormpulse garage`` subcommand group."""

from __future__ import annotations

import argparse
import logging
import sys
from functools import partial
from pathlib import Path

from stormpulse.init.files import default_config_path

logger = logging.getLogger("stormpulse")

_DEFAULT_CONFIG = default_config_path()


def cmd_garage_init(args: argparse.Namespace) -> None:
    from stormpulse.garage.init import run_garage_init
    from stormpulse.init import InitError

    try:
        run_garage_init(
            Path(args.config),
            garage_config_override=args.garage_config,
            force=args.force,
        )
    except InitError as exc:
        logger.error("%s", exc)
        sys.exit(1)


def cmd_garage_writes(args: argparse.Namespace) -> None:
    import shutil

    from stormpulse.config import ConfigError, load_config
    from stormpulse.garage.config import parse_garage_config
    from stormpulse.garage.writes_table import watch

    try:
        raw = load_config(Path(args.config)).integrations.get("garage")
        config = parse_garage_config(raw) if raw is not None else None
    except ConfigError as exc:
        logger.error("config invalid: %s", exc)
        sys.exit(1)
    if config is None:
        logger.error("no [garage] section in %s", args.config)
        sys.exit(1)
    width = shutil.get_terminal_size(fallback=(120, 24)).columns
    try:
        watch(
            config,
            every=args.loop,
            out=sys.stdout,
            width=width,
            storage=args.storage,
            deletes=args.deletes,
        )
    except KeyboardInterrupt:
        pass


def _seconds(raw: str) -> float:
    value = float(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be more than 0 seconds")
    return value


def add_garage_subparser(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Add the ``garage`` subcommand group with nested subcommands."""
    garage_parser = subparsers.add_parser(
        "garage",
        help="Garage S3 node management",
    )
    garage_parser.set_defaults(
        func=lambda _args: garage_parser.exit(1, garage_parser.format_help())
    )
    garage_sub = garage_parser.add_subparsers(dest="garage_command")

    # --- garage init ---
    init_parser = garage_sub.add_parser(
        "init",
        help="detect and configure Garage integration",
    )
    init_parser.add_argument(
        "--config",
        default=_DEFAULT_CONFIG,
        help=f"path to stormpulse.toml (default: {_DEFAULT_CONFIG})",
    )
    init_parser.add_argument(
        "--garage-config",
        default=None,
        help="path to Garage config file (overrides auto-detection)",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing [garage] section",
    )
    init_parser.set_defaults(func=cmd_garage_init)

    # --- garage writes ---
    from stormpulse.garage.writes_table import LEGEND

    writes_parser = garage_sub.add_parser(
        "writes",
        help="print writes readings: S3 write service, disks, queues",
        epilog=LEGEND,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    writes_parser.add_argument(
        "--config",
        default=_DEFAULT_CONFIG,
        help=f"path to stormpulse.toml (default: {_DEFAULT_CONFIG})",
    )
    writes_parser.add_argument(
        "--loop",
        type=_seconds,
        default=None,
        metavar="N",
        help="print a reading every N seconds until interrupted",
    )
    view = writes_parser.add_mutually_exclusive_group()
    view.add_argument(
        "--storage",
        action="store_true",
        help="print per-storage IO (writes, reads, MB/s, latency) instead of the queues",
    )
    view.add_argument(
        "--deletes",
        action="store_true",
        help="print the delete rate and what it costs (GC todo and resync growth)",
    )
    writes_parser.set_defaults(func=cmd_garage_writes)

    # --- garage investigate ---
    from stormpulse.cli.investigate import (
        add_investigate_args,
        cmd_integration_investigate,
    )

    investigate_parser = garage_sub.add_parser(
        "investigate",
        help="run a garage diagnostic case file (bare = list investigations)",
    )
    add_investigate_args(investigate_parser)
    investigate_parser.set_defaults(func=partial(cmd_integration_investigate, "garage"))
