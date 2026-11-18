"""Function 21: every SdkIntegration field reaches the runtime or is host-only (CORE-007).

Translates Function 19's probe adapter with every field set, and fails when a
field set on the SDK side is missing or empty on the Integration field of the
same name. Values are wrapped on the way across, so the check is set, never equal.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Sized
from pathlib import Path
from typing import Any

from fitness.external_fence import Tripwires, persist_grant, probe
from stormpulse.agent.external_adapters import _translate
from stormpulse.integrations import Integration
from stormpulse.sdk import Capability, SdkEventSource, SdkIntegration

# Driven by the CLI alone, with no runtime counterpart. This set only shrinks.
HOST_ONLY = frozenset({"wizard"})

# The data fields; probe() already sets id and every Callable field.
_DATA: dict[str, Any] = {
    "capabilities": (Capability(token="probe"),),
    "event_source": SdkEventSource(
        source="probe", kinds={"probe": ("detail",)}, spool_dir="/nonexistent/probe"
    ),
}


def check_sdk_translation() -> list[str]:
    """Return violation strings; empty list means clean."""
    sdk, grant = probe(Tripwires())
    sdk = dataclasses.replace(sdk, **_DATA)
    with tempfile.TemporaryDirectory(prefix="fitness-translate-") as tmp:
        persist_grant(Path(tmp), grant)
        integ = _translate(sdk, grant, Path(tmp))

    names = {f.name for f in dataclasses.fields(SdkIntegration)}
    runtime = {f.name for f in dataclasses.fields(Integration)}
    violations: list[str] = []
    for name in sorted(names - HOST_ONLY):
        if _unset(getattr(sdk, name, None)):
            violations.append(f"probe leaves SdkIntegration.{name} unset; set it")
        elif _unset(getattr(integ, name, None)):
            violations.append(
                f"SdkIntegration.{name} is not carried into Integration.{name}: "
                "carry it in _translate or name it in HOST_ONLY"
            )
    for name in sorted(HOST_ONLY):
        if name not in names:
            violations.append(f"HOST_ONLY names {name!r}, not an SdkIntegration field")
        elif name in runtime:
            violations.append(f"HOST_ONLY names {name!r}, but Integration has it")
    return violations


def _unset(value: object) -> bool:
    return value is None or (isinstance(value, Sized) and len(value) == 0)
