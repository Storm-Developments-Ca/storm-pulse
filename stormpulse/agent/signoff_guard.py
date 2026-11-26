"""Dispatch-time seal recheck for verify/apply blocks (ADR CORE-004). Shared by single-command and sequence paths."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from stormpulse.commands.registry import SEALED_COMMANDS as SEALED_COMMANDS
from stormpulse.config import CommandSpec
from stormpulse.protocol import CommandResultPayload, FailureReason
from stormpulse.signoff import SignoffState


def is_blocked_by_seal(
    state: SignoffState,
    commands: Iterable[str],
) -> bool:
    """Return ``True`` when any of *commands* is a sealed hatch AND the agent is sealed."""
    return state.is_sealed() and bool(SEALED_COMMANDS & set(commands))


def needs_restart_to_load(
    state: SignoffState,
    registry: Mapping[str, CommandSpec],
    commands: Iterable[str],
) -> str | None:
    """Return the first hatch command that is unsealed but not yet loaded, else ``None``.

    The registry is built from boot-time seal state; the live recheck can only
    refuse (CORE-004). Unsealing a running agent leaves hatch commands absent
    until restart, so the caller asks for one instead of firing the whitelist
    alarm on the operator's own command.
    """
    if state.is_sealed():
        return None
    for name in commands:
        if name in SEALED_COMMANDS and name not in registry:
            return name
    return None


def sealed_refusal_result(
    request_id: str,
    command: str,
    cmd_def: CommandSpec | None,
) -> CommandResultPayload:
    """Build the structured failure the agent emits when refusing a sealed verify or apply block."""
    return CommandResultPayload.failed(
        request_id,
        command,
        cmd_def.group if cmd_def else "signoff",
        FailureReason.SIGNOFF_SEALED,
        "Sign-off is sealed on this agent. "
        "Unseal on the host (`stormpulse signoff unseal`) "
        "to re-enable verify-block and apply-block dispatch.",
    )


def restart_pending_result(
    request_id: str,
    command: str,
) -> CommandResultPayload:
    """Build the failure emitted when a now-unsealed hatch command is not yet loaded.

    Distinct from ``sealed_refusal_result`` (the agent is *unsealed* here) and
    from a whitelist rejection (the command is legitimate, just not yet in the
    boot-built registry). ``failure_reason=FailureReason.RESTART_REQUIRED`` keeps it out of
    the whitelist-violation security signal.
    """
    return CommandResultPayload.failed(
        request_id,
        command,
        "signoff",
        FailureReason.RESTART_REQUIRED,
        "Sign-off was unsealed after this agent started, so verify-block "
        "and apply-block dispatch are not loaded yet: the command whitelist "
        "is built once when the agent boots. Restart the agent to load this "
        "command (rootless: systemctl --user restart stormpulse.service). "
        "This is a pending restart, not a whitelist violation.",
    )
