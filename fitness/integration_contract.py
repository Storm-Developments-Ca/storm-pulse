"""Function 5: the Integration contract (CORE-005 governance): required core
fields, first-party command contribution (decision 8), disjoint log-enricher
parser keys (decision 13), and components or a reason for none (decision 15).
The runtime sibling of Fn4's static dependency fence.

CORE-007 amends decision 8: a command contributor is first-party OR a sealed
external adapter holding a ``command_contributor`` grant. Only built-ins register
here (the runtime loader does not run), so this asserts first-party for all it
sees; an adapter's commands are gated at load by its grant."""

from __future__ import annotations

from typing import Any

import stormpulse.agent.integrations_manifest  # noqa: F401  (registers Integrations)
from stormpulse.integrations import registered_integrations


def _about(integ: Any, what: str) -> str:
    """One violation line, always naming the Integration it is about."""
    return f"Integration {integ.id!r}: {what}"


def _components_violations(integ: Any) -> list[str]:
    """CORE-005 decision 15: declare components or say why not, never both.
    Release Integrations only: a locally loaded adapter is never refused."""
    declares = integ.components is not None
    opts_out = bool(integ.no_components_reason)
    if declares and opts_out:
        return [
            _about(integ, "sets both components and no_components_reason; pick one")
        ]
    if not declares and not opts_out:
        return [
            _about(
                integ,
                "declares no components and gives no no_components_reason "
                "(CORE-005 decision 15: declare what it runs, or say why not)",
            )
        ]
    return []


def check_integration_contract() -> list[str]:
    """Return violation strings; empty list means clean."""
    violations: list[str] = []
    enricher_owners: dict[str, str] = {}
    for integ in registered_integrations():
        if not isinstance(integ.id, str) or not integ.id:
            violations.append(
                f"Integration with a non-empty string id required, got {integ.id!r}"
            )
        if not callable(integ.parse_config):
            violations.append(_about(integ, "parse_config must be callable"))
        if not callable(integ.enabled):
            violations.append(_about(integ, "enabled must be callable"))
        if integ.specs is not None:
            module = getattr(integ.specs, "__module__", "")
            if not module.startswith("stormpulse"):
                violations.append(
                    _about(
                        integ,
                        f"contributes commands from non-first-party module {module!r} "
                        "(CORE-005 decision 8 / CORE-007: a built-in contributor is "
                        "first-party; an external one is gated by its "
                        "command_contributor grant at load)",
                    )
                )
        if (integ.specs is not None or integ.collect_state is not None) and (
            integ.declared_config is None
        ):
            violations.append(
                _about(
                    integ,
                    "contributes commands but declares no declared_config, so the "
                    "wire contract cannot list them without a host (CORE-008: every "
                    "accepted command is declared)",
                )
            )
        if integ.collect_state is not None and integ.wire_shape is None:
            violations.append(
                _about(
                    integ,
                    "collects state but declares no wire_shape, so its blob "
                    "would ship outside the wire contract (CORE-008: every "
                    "emitted shape is declared)",
                )
            )
        if integ.in_release_catalog:
            violations.extend(_components_violations(integ))
        for parser in integ.log_enrichers or {}:
            owner = enricher_owners.setdefault(parser, integ.id)
            if owner != integ.id:
                violations.append(
                    f"Integrations {owner!r} and {integ.id!r} both declare a "
                    f"log enricher for parser {parser!r} (CORE-005 decision 13: "
                    "parser keys are disjoint)"
                )
    return violations
