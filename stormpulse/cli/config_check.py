"""CLI handler for ``stormpulse config check`` (CORE-005 decisions 5, 7).

Validates TOML without booting: bad core config exits 1 (``stormpulse update``
gates on it); each Integration section is reported as boot would resolve it.
Live preconditions are skipped. Sealed adapters (CORE-007) load exactly as at
boot, so their sections resolve the same; loading writes nothing.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from stormpulse.init.files import default_config_path

# The loader soft-disables a broken adapter via these loggers. The CLI has no
# logging config, so without a handler the reason, the point of the pre-flight,
# would vanish.
_LOADER_LOGGERS = (
    "stormpulse.agent.external_adapters",
    "stormpulse.integrations.external.loader",
)


def cmd_config_check(args: argparse.Namespace) -> None:
    import stormpulse.agent.integrations_manifest  # noqa: F401  (registers Integrations)
    from stormpulse.config import ConfigError, load_config
    from stormpulse.integrations import registered_integrations
    from stormpulse.integrations.evaluation import (
        IntegrationCallbackError,
        integration_enabled,
        parse_integration_config,
    )

    path = Path(args.config)
    try:
        config = load_config(path)
    except ConfigError as exc:
        print(f"FATAL: core config invalid: {exc}", file=sys.stderr)
        sys.exit(1)
    try:
        config.validate_paths()
    except ConfigError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        sys.exit(1)

    print(f"Core config OK: {path}")

    # Same state dir, same call as ``build_agent_dependencies``: the pre-flight
    # resolves external sections the way boot will, not the way it guesses.
    external_ids = _load_external_reporting_failures(config.storage.db_path.parent)

    known = {integ.id for integ in registered_integrations()}
    for integ in registered_integrations():
        raw = config.integrations.get(integ.id)
        if raw is None:
            continue
        origin = " (external adapter, sealed grant)" if integ.id in external_ids else ""
        try:
            ic = parse_integration_config(integ, raw)
            enabled = integration_enabled(integ, ic)
        except (ConfigError, IntegrationCallbackError) as exc:
            print(
                f"  [{integ.id}] disabled_error (config): {exc}{origin}. Other integrations can continue."
            )
            continue
        if not enabled:
            print(f"  [{integ.id}] disabled_choice (enabled = false){origin}")
            continue
        print(
            f"  [{integ.id}] config OK, enabled{origin} "
            "(preconditions run at boot, not here)"
        )

    for key in config.integrations:
        if key not in known:
            print(
                f"  [{key}] unknown section: no built-in and no sealed external "
                "adapter claims it; it will be ignored at boot"
            )


def _load_external_reporting_failures(state_dir: Path) -> frozenset[str]:
    """Run the external loader with its soft-disable warnings printed inline,
    indented like every other line of the report, then detach the handler."""
    from stormpulse.agent.external_adapters import load_and_register_external

    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(logging.WARNING)
    handler.setFormatter(logging.Formatter("  %(message)s"))
    loggers = [logging.getLogger(name) for name in _LOADER_LOGGERS]
    saved_levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.addHandler(handler)
        if lg.level == logging.NOTSET or lg.level > logging.WARNING:
            lg.setLevel(logging.WARNING)
    try:
        return load_and_register_external(state_dir)
    finally:
        for lg, level in zip(loggers, saved_levels, strict=True):
            lg.removeHandler(handler)
            lg.setLevel(level)


def add_config_subparser(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    default_config = default_config_path()
    parser = subparsers.add_parser(
        "config",
        help="validate configuration without booting",
    )
    parser.set_defaults(func=lambda _args: parser.exit(1, parser.format_help()))
    sub = parser.add_subparsers(dest="config_command")
    check_parser = sub.add_parser(
        "check",
        help="validate the TOML and report each integration's status",
    )
    check_parser.add_argument(
        "config",
        nargs="?",
        default=default_config,
        help=f"path to config file (default: {default_config})",
    )
    check_parser.set_defaults(func=cmd_config_check)
