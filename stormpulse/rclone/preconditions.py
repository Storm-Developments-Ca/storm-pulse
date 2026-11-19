"""Agent-start precondition: the configured rclone binary must execute.
Failure publishes the named reason ``rclone_unavailable`` as the
Integration's disabled_reason (CORE-005 decision 5). Never raises."""

from __future__ import annotations

import re
import subprocess

from stormpulse.rclone.config import RcloneConfig

_TIMEOUT_SECONDS = 15

# First line of ``rclone version``: "rclone v1.74.2" -> 1.74.2.
_VERSION_RE = re.compile(r"^rclone v(\d+\.\d+(?:\.\d+)?(?:[-+][\w.]+)?)")

# The version the last check read, or None. One per process, so the components
# hook reads it without I/O; stale after an rclone upgrade until the agent restarts.
_held_version: str | None = None


def held_version() -> str | None:
    """The rclone version the last precondition run parsed, None if it read none."""
    return _held_version


def _parse_version(stdout: str) -> str | None:
    match = _VERSION_RE.match(stdout.lstrip())
    return match.group(1) if match else None


def check_rclone_binary(config: RcloneConfig) -> str | None:
    """``rclone version`` must exit 0. Returns reason or None on pass.
    Also holds the parsed version; an unparseable one is held as None, never a failure."""
    global _held_version
    _held_version = None
    try:
        proc = subprocess.run(
            [config.binary_path, "version"],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SECONDS,
            shell=False,
        )
    except (FileNotFoundError, PermissionError, subprocess.TimeoutExpired):
        return "rclone_unavailable"
    if proc.returncode != 0:
        return "rclone_unavailable"
    _held_version = _parse_version(proc.stdout or "")
    return None


def run_preconditions(config: RcloneConfig) -> str | None:
    """Run all checks in order. Returns first failing reason or None."""
    return check_rclone_binary(config)
