"""The only place this package builds a zpool argv or runs zpool. Two verbs,
read-only (CORE-013 d6): ``status`` to read, ``version`` for the 2.3 gate."""

from __future__ import annotations

import subprocess
from typing import Literal

from stormpulse.zfs.config import ZfsConfig

Verb = Literal["status", "version"]

# --json-int: without it ZFS prints counts as rounded strings ("1K").
_VERB_ARGS: dict[Verb, tuple[str, ...]] = {
    "status": ("status", "-j", "--json-int"),
    "version": ("version",),
}
VERBS: tuple[Verb, ...] = tuple(_VERB_ARGS)

_TIMEOUT_SECONDS = 15


def zpool_argv(config: ZfsConfig, verb: Verb) -> list[str]:
    """The one argv builder: the configured binary, then the verb's fixed args."""
    return [config.zpool_binary, *_VERB_ARGS[verb]]


def run_zpool(config: ZfsConfig, verb: Verb) -> subprocess.CompletedProcess[str]:
    """Run one verb, no shell. Raises OSError or TimeoutExpired; the caller decides."""
    return subprocess.run(
        zpool_argv(config, verb),
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_SECONDS,
        shell=False,
        check=False,
    )
