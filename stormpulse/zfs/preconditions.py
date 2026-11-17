"""Agent-start gate (CORE-013 d2, d6): zpool runs, reports OpenZFS 2.3 or newer,
and its status argv succeeds as this user. The first failure is the
Integration's disabled reason (CORE-005 decision 5). Never raises."""

from __future__ import annotations

import re
import subprocess

from stormpulse.zfs.config import ZfsConfig
from stormpulse.zfs.zpool import run_zpool

_MIN_VERSION = (2, 3)
# Userland line only ("zfs-2.3.1-1"); "zfs-kmod-..." does not match.
_USERLAND = re.compile(r"^zfs-(\d+)\.(\d+)", re.MULTILINE)


def _version_reason(config: ZfsConfig) -> str | None:
    try:
        proc = run_zpool(config, "version")
    except (OSError, subprocess.TimeoutExpired):
        return "zpool_unavailable"
    if proc.returncode != 0:
        return "zpool_unavailable"
    match = _USERLAND.search(proc.stdout or "")
    if match is None or (int(match[1]), int(match[2])) < _MIN_VERSION:
        return "zfs_version_unsupported"
    return None


def _status_reason(config: ZfsConfig) -> str | None:
    """A user that may not read pools is disabled here, not on every poll."""
    try:
        proc = run_zpool(config, "status")
    except (OSError, subprocess.TimeoutExpired):
        return "zpool_status_failed"
    return "zpool_status_failed" if proc.returncode != 0 else None


def run_preconditions(config: ZfsConfig) -> str | None:
    """``version`` first, then the status argv once. First failing reason or None."""
    return _version_reason(config) or _status_reason(config)
