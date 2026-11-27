"""The two events (CORE-014 d4, d5): each accepted login on the tick that reads
it, at any rating, and one ``ssh_logins`` rollup per hour. The rollup counts
sources and never names one."""

from __future__ import annotations

from stormpulse import events
from stormpulse.security_watch.sshd import AcceptedLogin, FailedAttempts

_SOURCE = "security_watch"
_ACCEPTED = "ssh_login_accepted"
_ROLLUP = "ssh_logins"

events.declare_event(
    _SOURCE, _ACCEPTED, {"rating", "user", "source_address", "fingerprint", "method"}
)
events.declare_event(
    _SOURCE,
    _ROLLUP,
    {"failed_attempts", "distinct_sources", "accepted_logins", "top_usernames"},
)


def emit_accepted(login: AcceptedLogin) -> int | None:
    """One login, sent at 1 as at 10 (d4); its event ``seq``. A password login
    has no fingerprint."""
    return events.emit(
        _ACCEPTED,
        source=_SOURCE,
        rating=login.rating,
        user=login.user,
        source_address=login.source_address,
        fingerprint=login.fingerprint,
        method=login.method,
    )


def emit_rollup(failed: FailedAttempts, accepted_logins: int) -> None:
    """One hour's counts, sent at zero too: silence means the agent is down."""
    events.emit(
        _ROLLUP,
        source=_SOURCE,
        failed_attempts=failed.attempts,
        distinct_sources=failed.distinct_sources,
        accepted_logins=accepted_logins,
        top_usernames=[
            {"username": name, "count": count} for name, count in failed.top_usernames()
        ],
    )
