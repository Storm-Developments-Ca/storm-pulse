"""Assemble registry, factories, log shippers from Config. Anything fs-touching or ``ConfigError``-raising lives here, not in ``Agent.__init__``."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, cast

import stormpulse.agent.integrations_manifest  # noqa: F401  (registers in-tree Integrations)
from stormpulse.agent.external_adapters import load_and_register_external
from stormpulse.agent.integrations_runtime import (
    STATUS_DISABLED_CHOICE,
    STATUS_DISABLED_ERROR,
    STATUS_LIVE,
    IntegrationRuntime,
)
from stormpulse.commands import build_registry
from stormpulse.config import CommandSpec, Config, ConfigError
from stormpulse.integrations import (
    Integration,
    integration_command_specs,
    registered_integrations,
)
from stormpulse.integrations.evaluation import (
    IntegrationCallbackError,
    evaluate_callback,
    integration_enabled,
    integration_preconditions,
    parse_integration_config,
)
from stormpulse.integrations.readiness import capability_provider_conflicts
from stormpulse.logging import (
    DockerTailer,
    JournaldTailer,
    LogPositionStore,
    LogShipper,
    LogTailer,
    StreamingDockerTailer,
)
from stormpulse.logging.reader import LogReader
from stormpulse.sdk import command_specs_digest

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AgentDependencies:
    """Per-process runtime built once at startup. ``integrations`` carries one IntegrationRuntime per configured Integration (CORE-005)."""

    registry: dict[str, CommandSpec]
    shippers: dict[str, LogShipper]
    # Readers holding a subprocess open, closed at shutdown.
    streaming_tailers: list[StreamingDockerTailer | JournaldTailer]
    integrations: dict[str, IntegrationRuntime]


def _resolve_integration(
    integ: Integration,
    raw: dict[str, object],
    commands: dict[str, CommandSpec],
    external_ids: frozenset[str] = frozenset(),
) -> IntegrationRuntime:
    """Parse, gate, and (if live) register one Integration's commands. Every failure
    here soft-disables THIS integration with a wire-visible reason; the agent and
    all siblings stay up (CORE-005 decision 5, the fatal/soft line).

    ``external_ids`` names the sealed external adapters; a command-name clash
    between one of those and an already-registered (built-in) command quarantines
    the whole external package - built-ins always win (CORE-007 D6)."""
    try:
        parsed = parse_integration_config(integ, raw)
    except (ConfigError, IntegrationCallbackError) as exc:
        return IntegrationRuntime(
            integ.id, STATUS_DISABLED_ERROR, str(exc), None, integ
        )
    try:
        if not integration_enabled(integ, parsed):
            return IntegrationRuntime(
                integ.id, STATUS_DISABLED_CHOICE, None, parsed, integ
            )
        reason = integration_preconditions(integ, parsed)
    except (ConfigError, IntegrationCallbackError) as exc:
        return IntegrationRuntime(
            integ.id, STATUS_DISABLED_ERROR, str(exc), parsed, integ
        )
    if reason is not None:
        return IntegrationRuntime(
            integ.id, STATUS_DISABLED_ERROR, reason, parsed, integ
        )
    try:
        integ_specs = evaluate_callback(
            integ.id,
            "command registration",
            lambda: integration_command_specs(integ, parsed),
        )
        digest, fenced = evaluate_callback(
            integ.id, "command permissions", lambda: _command_receipt(integ, parsed)
        )
    except (ConfigError, IntegrationCallbackError) as exc:
        return IntegrationRuntime(
            integ.id,
            STATUS_DISABLED_ERROR,
            str(exc),
            parsed,
            integ,
        )
    # Contract invariant: an Integration's specs carry group == id. The group is
    # how dispatch resolves a command back to its owning Integration.
    for name, spec in integ_specs.items():
        if spec.group != integ.id:
            return IntegrationRuntime(
                integ.id,
                STATUS_DISABLED_ERROR,
                f"command {name!r} declares group {spec.group!r}; an "
                f"Integration's commands must carry group == id ({integ.id!r})",
                parsed,
                integ,
            )
    if integ.id in external_ids:
        clash = sorted(set(integ_specs) & set(commands))
        if clash:
            return IntegrationRuntime(
                integ.id,
                STATUS_DISABLED_ERROR,
                f"command name(s) {clash} collide with a built-in; the external "
                "package is quarantined (built-ins win, CORE-007 D6)",
                parsed,
                integ,
            )
    commands.update(integ_specs)
    return IntegrationRuntime(
        integ.id,
        STATUS_LIVE,
        None,
        parsed,
        integ,
        command_specs_digest=digest,
        commands_fenced=fenced,
    )


def _command_receipt(integ: Integration, parsed: Any) -> tuple[str, str | None]:
    """The digest a grant pins and why commands are fenced (CORE-011 d4): the
    external gate's own receipt, or the digest over in-tree ``specs`` alone, never
    the synthesized refresh; ``""`` for an Integration that contributes none."""
    if integ.command_gate is not None:
        return integ.command_gate(parsed)
    if integ.specs is None:
        return "", None
    # CommandSpec carries every field the digest reads, so an in-tree surface
    # hashes to the bytes its SDK twin would (pinned by test_integrations).
    return command_specs_digest(cast(Any, integ.specs(parsed))), None


def build_agent_dependencies(
    config: Config,
    *,
    signoff_sealed: bool,
    log_position_store: LogPositionStore | None,
) -> AgentDependencies:
    """Assemble the registry, log shippers, and one runtime per configured
    Integration - a loop over the registered set, never by name (CORE-005)."""
    commands = dict(config.commands)
    # Load, translate, and register any sealed external adapters (CORE-007)
    # before the setup loop, so id/command collisions resolve with built-ins
    # already present (built-ins win). No sealed grants => a no-op.
    external_ids = load_and_register_external(config.storage.db_path.parent)
    integrations: dict[str, IntegrationRuntime] = {}
    # First declarer of an enricher parser wins (registration order); a later
    # CONFIGURED declarer is refused at boot - the fork path where CI never ran.
    enricher_losers: dict[str, str] = {}
    parser_owners: dict[str, str] = {}
    for integ in registered_integrations():
        for parser in integ.log_enrichers or {}:
            owner = parser_owners.setdefault(parser, integ.id)
            if owner != integ.id:
                enricher_losers[integ.id] = (
                    f"log enricher for parser {parser!r} is already declared by "
                    f"{owner!r} (CORE-005 decision 13: parser keys are disjoint)"
                )
    # One provider per capability token: a later declarer of a token a built-in
    # already provides is a boot refusal (readiness graph, CORE-007).
    capability_losers = capability_provider_conflicts()
    for integ in registered_integrations():
        raw = config.integrations.get(integ.id)
        if raw is None:
            if integ.id in enricher_losers:
                logger.warning(
                    "Integration %r: %s. Not configured here; first declarer wins.",
                    integ.id,
                    enricher_losers[integ.id],
                )
            continue
        reason = enricher_losers.get(integ.id) or capability_losers.get(integ.id)
        runtime = (
            IntegrationRuntime(integ.id, STATUS_DISABLED_ERROR, reason, None, integ)
            if reason is not None
            else _resolve_integration(integ, raw, commands, external_ids)
        )
        integrations[integ.id] = runtime
        if runtime.status == STATUS_DISABLED_ERROR:
            logger.warning(
                "Integration %r disabled (error): %s. The agent and other "
                "integrations stay up; fix and restart to re-enable.",
                runtime.id,
                runtime.disabled_reason,
            )
        elif runtime.status == STATUS_DISABLED_CHOICE:
            logger.info("Integration %r present but disabled by config.", runtime.id)
        else:
            logger.info("Integration %r live.", runtime.id)

    registry = build_registry(
        commands,
        config.agent.disabled_commands,
        signoff_sealed=signoff_sealed,
    )

    shippers: dict[str, LogShipper] = {}
    streaming_tailers: list[StreamingDockerTailer | JournaldTailer] = []
    if log_position_store is not None:
        for group in config.log_groups:
            if not group.enabled:
                continue
            tailer: LogReader
            if group.source_type == "docker_stream":
                streaming = StreamingDockerTailer(group, log_position_store)
                streaming_tailers.append(streaming)
                tailer = streaming
            elif group.source_type == "docker":
                tailer = DockerTailer(group, log_position_store)
            elif group.source_type == "journald":
                journal = JournaldTailer(group, log_position_store)
                streaming_tailers.append(journal)
                tailer = journal
            else:
                tailer = LogTailer(group, log_position_store)
            shippers[group.name] = LogShipper(group, tailer)

    return AgentDependencies(
        registry=registry,
        shippers=shippers,
        streaming_tailers=streaming_tailers,
        integrations=integrations,
    )
