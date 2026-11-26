"""Readiness resolution: the four-state model and dependency checks (CORE-007).

``available`` / ``configured`` / ``enabled`` need no host I/O, so ``config
check`` can use them; only ``ready`` probes, via ``preconditions`` plus an
optional ``readiness`` probe. A requirement is met by a live capability at the
requested state, never by an id (I9).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from stormpulse.config import ConfigError
from stormpulse.integrations.evaluation import (
    IntegrationCallbackError,
    evaluate_callback,
    integration_enabled,
    integration_preconditions,
    parse_integration_config,
)
from stormpulse.integrations.registry import Integration, registered_integrations
from stormpulse.sdk import (
    CapabilityLiveness,
    CapabilityStatus,
    DependencyRequirement,
    ReadinessReport,
    ReadinessState,
)

# Host meta-capabilities and the set this Pulse version offers. Neither the
# command surface nor the external-state surface is offered yet, so both
# resolve "unmet" with an honest message (C14/I14).
HOST_CAPABILITIES: frozenset[str] = frozenset(
    {"pulse.integration.commands.v1", "pulse.integration.state.v1"}
)
OFFERED_HOST_CAPABILITIES: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class DependencyResult:
    """The outcome of resolving one ``DependencyRequirement``."""

    satisfied: bool
    reason: str | None = None
    repair: str | None = None


def _declared_capabilities(integ: Integration) -> tuple[str, ...]:
    return tuple(c.token for c in (integ.capabilities or ()))


def _capabilities_unknown(integ: Integration) -> tuple[CapabilityStatus, ...]:
    return tuple(
        CapabilityStatus(token, CapabilityLiveness.UNKNOWN)
        for token in _declared_capabilities(integ)
    )


def _capabilities_from_baseline(
    integ: Integration, baseline_reason: str | None
) -> tuple[CapabilityStatus, ...]:
    """Default capability liveness when no dedicated probe is declared: every
    capability is live iff the baseline host check passed, else unmet with the
    baseline reason. This is the single-source path (I8)."""
    if baseline_reason is None:
        return tuple(
            CapabilityStatus(token, CapabilityLiveness.LIVE)
            for token in _declared_capabilities(integ)
        )
    return tuple(
        CapabilityStatus(token, CapabilityLiveness.UNMET, reason=baseline_reason)
        for token in _declared_capabilities(integ)
    )


def _probe_capabilities(
    integ: Integration, parsed: Any
) -> tuple[CapabilityStatus, ...]:
    """The declared ``readiness`` probe, or the baseline when none is declared;
    a report that is not a tuple of well-formed ``CapabilityStatus`` is refused."""
    probe = integ.readiness
    caps = (
        evaluate_callback(integ.id, "readiness", lambda: probe(parsed))
        if probe is not None
        else _capabilities_from_baseline(integ, None)
    )
    if not isinstance(caps, tuple) or not all(_is_capability_report(c) for c in caps):
        raise IntegrationCallbackError(
            integ.id, "readiness", "expected capability reports"
        )
    return caps


def _is_capability_report(c: object) -> bool:
    return (
        isinstance(c, CapabilityStatus)
        and isinstance(c.token, str)
        and isinstance(c.liveness, CapabilityLiveness)
        and (c.reason is None or isinstance(c.reason, str))
        and (c.repair is None or isinstance(c.repair, str))
    )


def resolve_readiness(
    integ: Integration, raw: dict[str, object] | None, *, run_probe: bool
) -> ReadinessReport:
    """Derive one integration's readiness. ``run_probe=False`` stops at
    ``enabled`` and performs no host I/O (the ``config check`` path)."""
    if raw is None:
        return ReadinessReport(integ.id, ReadinessState.AVAILABLE)
    try:
        parsed = parse_integration_config(integ, raw)
    except (ConfigError, IntegrationCallbackError) as exc:
        return ReadinessReport(
            integ.id, ReadinessState.AVAILABLE, reason=f"config error: {exc}"
        )
    try:
        enabled = integration_enabled(integ, parsed)
    except (ConfigError, IntegrationCallbackError) as exc:
        return ReadinessReport(integ.id, ReadinessState.CONFIGURED, reason=str(exc))
    if not enabled:
        return ReadinessReport(
            integ.id, ReadinessState.CONFIGURED, reason="enabled = false"
        )
    if not run_probe:
        return ReadinessReport(
            integ.id,
            ReadinessState.ENABLED,
            capabilities=_capabilities_unknown(integ),
        )
    # Host-touching from here. Baseline liveness is the boot gate (single-sourced).
    try:
        baseline_reason = integration_preconditions(integ, parsed)
        if baseline_reason is not None:
            return ReadinessReport(
                integ.id,
                ReadinessState.ENABLED,
                capabilities=_capabilities_from_baseline(integ, baseline_reason),
                reason=baseline_reason,
            )
        caps = _probe_capabilities(integ, parsed)
    except (ConfigError, IntegrationCallbackError) as exc:
        return ReadinessReport(
            integ.id,
            ReadinessState.ENABLED,
            capabilities=_capabilities_unknown(integ),
            reason=str(exc),
        )
    if baseline_reason is None:
        return ReadinessReport(integ.id, ReadinessState.READY, capabilities=caps)
    return ReadinessReport(
        integ.id, ReadinessState.ENABLED, capabilities=caps, reason=baseline_reason
    )


def resolve_all(
    integrations_config: Mapping[str, dict[str, object]], *, run_probe: bool
) -> dict[str, ReadinessReport]:
    """Readiness for every registered integration, keyed by id."""
    return {
        integ.id: resolve_readiness(
            integ,
            dict(integrations_config[integ.id])
            if integ.id in integrations_config
            else None,
            run_probe=run_probe,
        )
        for integ in registered_integrations()
    }


def readiness_failed(report: ReadinessReport) -> bool:
    """Distinguish a failed check from absence or intentional disablement."""
    return report.state is ReadinessState.ENABLED or (
        report.reason is not None
        and report.state < ReadinessState.READY
        and not (
            report.state is ReadinessState.CONFIGURED
            and report.reason == "enabled = false"
        )
    )


def resolve_dependency(
    req: DependencyRequirement, readiness: Mapping[str, ReadinessReport]
) -> DependencyResult:
    """Resolve one dependency requirement against the readiness map (I9)."""
    report = readiness.get(req.id)
    if report is None:
        return DependencyResult(
            False,
            reason=f"required integration {req.id!r} is not present",
            repair=f"stormpulse {req.id} init",
        )
    if report.state < req.state:
        return DependencyResult(
            False,
            reason=(
                f"{req.id!r} is {report.state.name.lower()}, "
                f"requires {req.state.name.lower()}"
                + (f" ({report.reason})" if report.reason else "")
            ),
            repair=f"stormpulse integration doctor {req.id}",
        )
    if req.capability is not None:
        match = next(
            (c for c in report.capabilities if c.token == req.capability), None
        )
        if match is None:
            return DependencyResult(
                False,
                reason=f"{req.id!r} does not provide capability {req.capability!r}",
            )
        if match.liveness is not CapabilityLiveness.LIVE:
            return DependencyResult(
                False,
                reason=match.reason
                or f"capability {req.capability!r} is {match.liveness.value}",
                repair=match.repair,
            )
    return DependencyResult(True)


def resolve_host_capability(token: str) -> CapabilityStatus:
    """Resolve a required host-provided capability against what this Pulse version
    offers. Unknown or not-yet-offered tokens report an honest message (C14)."""
    if token in OFFERED_HOST_CAPABILITIES:
        return CapabilityStatus(token, CapabilityLiveness.LIVE)
    if token in HOST_CAPABILITIES:
        return CapabilityStatus(
            token,
            CapabilityLiveness.UNMET,
            reason="not offered by this Pulse version (arrives in a later phase)",
        )
    return CapabilityStatus(
        token, CapabilityLiveness.UNMET, reason=f"unknown host capability {token!r}"
    )


def capability_provider_conflicts(
    integrations: Iterable[Integration] | None = None,
) -> dict[str, str]:
    """Map each integration id that would lose a capability-provider collision to a
    reason. First declarer (registration order) wins; a later declarer of the same
    token is a boot refusal (I13, sibling of the enricher-parser disjointness rule).
    """
    owners: dict[str, str] = {}
    losers: dict[str, str] = {}
    for integ in registered_integrations() if integrations is None else integrations:
        for cap in integ.capabilities or ():
            owner = owners.setdefault(cap.token, integ.id)
            if owner != integ.id:
                losers[integ.id] = (
                    f"capability {cap.token!r} is already provided by {owner!r} "
                    f"(one provider per capability, CORE-007 readiness graph)"
                )
    return losers
