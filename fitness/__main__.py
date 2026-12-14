"""Fitness harness: Functions 2-23, never fail-fast; baseline.txt suppresses by match.
CORE-001 defines 1-4 (1 is ``lint-imports``), CORE-005 5-6, CORE-007 7-8, CORE-008 9;
10-11 guard what readers are told; 12 CI runs `make check`; 13-14 the seal and the
signing key; 15 one JSON encoder; 16 every event declared; 17 no faked host identity;
18 cursors; 19 grant fence; 20 per-step reseal; 21 SDK fields; 22 one outbox; 23 no
secret at rest."""

from __future__ import annotations

import sys
from pathlib import Path

from fitness.ci_workflow import check_ci_workflow
from fitness.cursor_contract import check_cursor_contract
from fitness.dependency_allowlist import check_dependencies
from fitness.event_registry import check_event_registry
from fitness.external_fence import check_external_fence
from fitness.external_loader_p1 import check_external_loader_no_execution
from fitness.hatch_reseal import check_hatch_rechecks_seal
from fitness.integration_contract import check_integration_contract
from fitness.merge_fence import check_merge_fence
from fitness.no_fake_os import check_no_fake_os
from fitness.no_listener import check_no_listener
from fitness.no_shell import check_no_shell
from fitness.no_signing_key import check_no_signing_key
from fitness.one_encoder import check_one_encoder
from fitness.one_outbox import check_one_outbox
from fitness.private_imports import check_private_imports
from fitness.sdk_translation import check_sdk_translation
from fitness.secrets_at_rest import check_secrets_at_rest
from fitness.self_contained_docs import check_self_contained_docs
from fitness.shell_hatches import check_shell_hatches_sealed
from fitness.wire_contract import check_wire_contract
from fitness.wizard_sdk_p2 import check_wizard_sdk

BASELINE_PATH = Path(__file__).resolve().parent / "baseline.txt"


def load_baseline() -> set[str]:
    if not BASELINE_PATH.is_file():
        return set()
    return {
        line.strip()
        for line in BASELINE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def stale_baseline(baseline: set[str], seen: set[str]) -> list[str]:
    """Baseline lines no check reported: a suppression outliving its violation."""
    return [f"stale baseline entry: {line}" for line in sorted(baseline - seen)]


def main() -> int:
    baseline = load_baseline()
    findings: list[tuple[str, list[str]]] = []
    seen: set[str] = set()
    total = 0
    for label, check in [
        ("Function 2 - no cross-boundary private imports", check_private_imports),
        ("Function 3 - no shell=True", check_no_shell),
        ("Function 4 - runtime dependency allowlist", check_dependencies),
        ("Function 5 - integration contract", check_integration_contract),
        ("Function 6 - merge-primitive fence", check_merge_fence),
        (
            "Function 7 - external loader no-execution",
            check_external_loader_no_execution,
        ),
        ("Function 8 - wizard SDK purity and topology", check_wizard_sdk),
        ("Function 9 - declared wire shape", check_wire_contract),
        ("Function 10 - no listening socket", check_no_listener),
        (
            "Function 11 - docs and comments stand on their own",
            check_self_contained_docs,
        ),
        ("Function 12 - CI runs make check", check_ci_workflow),
        ("Function 13 - every shell hatch ships sealed", check_shell_hatches_sealed),
        ("Function 14 - no publisher signing key in the agent", check_no_signing_key),
        ("Function 15 - one canonical JSON encoder", check_one_encoder),
        ("Function 16 - every emitted event is declared", check_event_registry),
        ("Function 17 - tests run as the real user", check_no_fake_os),
        ("Function 18 - every tailer under the cursor contract", check_cursor_contract),
        (
            "Function 19 - every external seam answers to the current grant",
            check_external_fence,
        ),
        (
            "Function 20 - every hatch execution rechecks the seal",
            check_hatch_rechecks_seal,
        ),
        (
            "Function 21 - every SDK field reaches the runtime or is host-only",
            check_sdk_translation,
        ),
        ("Function 22 - one owner for outbound frames", check_one_outbox),
        ("Function 23 - secrets never at rest", check_secrets_at_rest),
    ]:
        violations = check()
        seen.update(violations)
        violations = [v for v in violations if v not in baseline]
        findings.append((label, violations))
        total += len(violations)
    stale = stale_baseline(baseline, seen)
    findings.append(("Baseline - every line still names a live violation", stale))
    total += len(stale)

    if total == 0:
        print("Fitness: all checks passed.", file=sys.stderr)
        return 0

    print(f"Fitness: {total} violation(s).", file=sys.stderr)
    for label, violations in findings:
        if not violations:
            print(f"\n  [PASS] {label}", file=sys.stderr)
            continue
        print(f"\n  [FAIL] {label} - {len(violations)} violation(s):", file=sys.stderr)
        for v in violations:
            print(f"    {v}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
