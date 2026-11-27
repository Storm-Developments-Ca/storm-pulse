"""Agent-start gate (CORE-014 d3): this user reads the system journal, where
sshd's lines land, through its group and never as root. The first failure is
the Integration's disabled reason (CORE-005 decision 5). Never raises, never
escalates."""

from __future__ import annotations

import subprocess

from stormpulse.security_watch.config import SecurityWatchConfig

# --system opens only the system journal's files: with none readable, journalctl
# exits 1 ("No journal files were opened due to insufficient permissions").
_ACCESS_ARGV = ("journalctl", "--system", "--quiet", "--lines=0", "--no-pager")
_TIMEOUT_SECONDS = 15


def run_preconditions(config: SecurityWatchConfig) -> str | None:
    """``journalctl_unavailable`` when it cannot run, ``journal_unreadable`` when
    this user may not open the system journal, else None."""
    try:
        proc = subprocess.run(
            list(_ACCESS_ARGV),
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SECONDS,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "journalctl_unavailable"
    return "journal_unreadable" if proc.returncode != 0 else None
