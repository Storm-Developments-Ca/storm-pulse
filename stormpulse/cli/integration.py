"""CLI for the P1 external integration loader.

Local operator surface: inspect, install, list, doctor, and publisher
management. Never runs package code. Structural/trust failures map to the exit
codes below; ``--json`` emits one canonical object and never leaks an absolute
source path (``PackageError.path`` is package-relative by contract).
"""

from __future__ import annotations

import argparse
import socket
import sys
from pathlib import Path
from typing import Any

from stormpulse.integrations import (
    components_undeclared,
    components_undeclared_message,
    registered_integrations,
)
from stormpulse.integrations.external import (
    doctor,
    grants,
    inspection,
    install,
    ledger,
    trust,
)
from stormpulse.integrations.external.model import (
    CapabilityRequest,
    FailureCode,
    Finding,
    InspectionReport,
    PackageError,
    PublisherRecordV1,
    SealedGrantV1,
    Severity,
)
from stormpulse.sdk.declaration import canonical_json

_EXIT_BY_CODE = {
    FailureCode.F1: 3,
    FailureCode.F2: 3,
    FailureCode.F3: 3,
    FailureCode.F4: 3,
    FailureCode.F5: 4,
    FailureCode.F6: 4,
    FailureCode.F7: 4,
    FailureCode.F8: 2,
    FailureCode.F9: 5,
    FailureCode.F10: 5,
    FailureCode.F11: 5,
    FailureCode.F12: 1,
    FailureCode.F13: 1,
    FailureCode.F14: 1,
    FailureCode.F15: 1,
}


def add_integration_subparser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "integration", help="manage external integration packages"
    )
    parser.set_defaults(func=cmd_integration)
    sub = parser.add_subparsers(dest="integration_command")

    inspect_parser = sub.add_parser(
        "inspect", help="inspect a package without executing it"
    )
    inspect_parser.add_argument("source")
    _add_common(inspect_parser)

    install_parser = sub.add_parser(
        "install", help="install a signed package immutably"
    )
    install_parser.add_argument("source")
    _add_common(install_parser)

    _add_common(sub.add_parser("list", help="list install receipts"))

    seal_parser = sub.add_parser(
        "seal", help="grant execution authority to an installed digest"
    )
    seal_parser.add_argument("package_digest")
    seal_parser.add_argument("--confirm-hostname")
    _add_common(seal_parser)

    grant_revoke_parser = sub.add_parser(
        "revoke", help="fence one capability on a sealed grant"
    )
    grant_revoke_parser.add_argument("package_digest")
    grant_revoke_parser.add_argument(
        "--capability", required=True, choices=[c.value for c in CapabilityRequest]
    )
    grant_revoke_parser.add_argument("--confirm-hostname")
    _add_common(grant_revoke_parser)

    rollback_parser = sub.add_parser(
        "rollback", help="re-activate a previously sealed digest"
    )
    rollback_parser.add_argument("integration_id")
    rollback_parser.add_argument("package_digest")
    rollback_parser.add_argument("--confirm-hostname")
    _add_common(rollback_parser)

    _add_common(sub.add_parser("grants", help="list sealed grants"))

    init_parser = sub.add_parser("init", help="run a sealed adapter's setup wizard")
    init_parser.add_argument("integration_id")
    _add_common(init_parser)

    # `doctor` diagnoses installed P1 package integrity AND reports the P2 readiness
    # graph (available/configured/enabled/ready + live capabilities; host probes run
    # here, never under `config check`), plus any interrupted wizard apply. --recover
    # restores the pre-apply state of an interrupted apply from its durable journal.
    doctor_parser = sub.add_parser(
        "doctor", help="diagnose installed and readiness state"
    )
    doctor_parser.add_argument("integration_id", nargs="?")
    doctor_parser.add_argument(
        "--recover",
        action="store_true",
        help="recover an interrupted wizard apply from its journal",
    )
    _add_common(doctor_parser)

    publisher_parser = sub.add_parser(
        "publisher", help="manage approved publisher keys"
    )
    # required: a bare `integration publisher` is a usage error, not a crash. The
    # top-level subparser stays optional on purpose (custom usage in cmd_integration).
    publisher_sub = publisher_parser.add_subparsers(
        dest="publisher_command", required=True
    )

    add_parser = publisher_sub.add_parser("add", help="approve a publisher key")
    add_parser.add_argument("key_file")
    add_parser.add_argument("--label", required=True)
    add_parser.add_argument("--confirm-hostname")
    _add_common(add_parser)

    _add_common(publisher_sub.add_parser("list", help="list approved publishers"))

    revoke_parser = publisher_sub.add_parser(_REVOKE, help="revoke a publisher")
    revoke_parser.add_argument("fingerprint")
    revoke_parser.add_argument("--confirm-hostname")
    _add_common(revoke_parser)


def _add_common(parser: argparse.ArgumentParser) -> None:
    from stormpulse.init.files import default_config_path

    parser.add_argument("--config", default=str(default_config_path()))
    parser.add_argument("--json", action="store_true")


def cmd_integration(args: argparse.Namespace) -> None:
    from stormpulse.config import ConfigError, load_config

    if args.integration_command is None:
        _usage()
        sys.exit(2)
    # Defense: a subcommand group reached without a leaf (so no --config default
    # was applied) is a usage error, never an AttributeError crash.
    config_path = getattr(args, "config", None)
    if config_path is None:
        _usage()
        sys.exit(2)
    try:
        config = load_config(Path(config_path))
    except ConfigError as exc:
        print(f"config invalid: {exc}", file=sys.stderr)
        sys.exit(1)
    # `init` runs the sealed adapter's wizard: it needs the full config + path,
    # and it executes adapter code (through the loader), so it lives outside run().
    if args.integration_command == "init":
        _cmd_init(args, config, Path(config_path))
        return
    sys.exit(
        run(
            args,
            state_dir=config.storage.db_path.parent,
            agent_id=config.agent.id,
            integrations_config=config.integrations,
        )
    )


def _cmd_init(args: argparse.Namespace, config: object, config_path: Path) -> None:
    """Load a sealed adapter by id (through the loader, the one sanctioned
    executor) and drive its setup wizard. No `importlib` here - Fn7 holds."""
    from stormpulse.cli.wizard_run import drive_wizard
    from stormpulse.integrations.external import loader
    from stormpulse.sdk import InitContext

    state_dir = config.storage.db_path.parent  # type: ignore[attr-defined]
    integration_id = args.integration_id
    try:
        loaded = loader.load_one_sealed_adapter(state_dir, integration_id)
    except Exception as exc:  # noqa: BLE001 - report, don't traceback
        print(f"cannot load sealed adapter {integration_id!r}: {exc}", file=sys.stderr)
        sys.exit(5)
    if loaded is None:
        print(
            f"no sealed adapter {integration_id!r} on this agent; install and seal it first",
            file=sys.stderr,
        )
        sys.exit(4)
    wizard = loaded.integration.wizard
    if wizard is None:
        print(
            f"adapter {integration_id!r} declares no init wizard; configure its "
            f"[{integration_id}] section in stormpulse.toml by hand",
            file=sys.stderr,
        )
        sys.exit(2)

    context = InitContext(mode="user", config_path=str(config_path))
    drive_wizard(
        wizard,
        context,
        config=config,
        config_path=config_path,
        label=integration_id,
    )


def run(
    args: argparse.Namespace,
    *,
    state_dir: Path,
    agent_id: str,
    integrations_config: dict[str, dict[str, object]] | None = None,
) -> int:
    """Execute the operation and return the process exit code (never raises)."""
    try:
        return _dispatch(args, state_dir, agent_id, integrations_config or {})
    except PackageError as exc:
        _emit_error(args, exc)
        return _EXIT_BY_CODE.get(exc.code, 1)
    except BrokenPipeError:
        return 0


# Spelled in two parsers and the dispatch, so named once.
_REVOKE = "revoke"
_DOCTOR = "doctor"


def _dispatch(
    args: argparse.Namespace,
    state_dir: Path,
    agent_id: str,
    integrations_config: dict[str, dict[str, object]],
) -> int:
    command = args.integration_command
    if command == "inspect":
        report = inspection.inspect_package(Path(args.source), state_dir)
        _emit(args, command, _report_dict(report), list(report.findings))
        return 0
    if command == "install":
        receipt = install.commit_install(
            Path(args.source), state_dir=state_dir, agent_id=agent_id
        )
        _emit(args, command, ledger.to_dict(receipt), [])
        return 0
    if command == "list":
        receipts = ledger.list_receipts(state_dir)
        _emit(args, "list", {"receipts": [ledger.to_dict(r) for r in receipts]}, [])
        return 0
    if command == "seal":
        _require_hostname(args)
        grant = grants.seal(state_dir, package_digest=args.package_digest)
        _emit(args, "seal", _grant_dict(grant), [])
        return 0
    if command == _REVOKE:
        _require_hostname(args)
        grant = grants.revoke(
            state_dir,
            package_digest=args.package_digest,
            capability=CapabilityRequest(args.capability),
        )
        _emit(args, _REVOKE, _grant_dict(grant), [])
        return 0
    if command == "rollback":
        _require_hostname(args)
        grant = grants.rollback(
            state_dir,
            integration_id=args.integration_id,
            package_digest=args.package_digest,
        )
        _emit(args, command, _grant_dict(grant), [])
        return 0
    if command == "grants":
        sealed = grants.list_grants(state_dir)
        _emit(args, "grants", {"grants": [_grant_dict(g) for g in sealed]}, [])
        return 0
    if command == _DOCTOR:
        return _doctor(args, state_dir, integrations_config)
    if command == "publisher":
        return _publisher(args, state_dir)
    _usage()
    return 2


def _doctor(
    args: argparse.Namespace,
    state_dir: Path,
    integrations_config: dict[str, dict[str, object]],
) -> int:
    """Diagnose installed P1 package integrity AND report the P2 readiness graph,
    plus any interrupted wizard apply. With --recover, restore the pre-apply state
    from the durable journal. Exit is the most severe of the two: 5 for a P1 package
    error, 4 for an enabled integration that is not ready or reports a capability
    that is not live, else 0. Sealed external adapters load exactly as boot loads them."""
    import stormpulse.agent.integrations_manifest  # noqa: F401  (registers Integrations)
    from stormpulse.agent.external_adapters import load_and_register_external
    from stormpulse.integrations.readiness import readiness_failed, resolve_all
    from stormpulse.sdk import CapabilityLiveness, ReadinessReport, ReadinessState
    from stormpulse.wizard import read_pending, recover

    # Scan before importing: an import as root can write __pycache__ into the tree.
    findings = doctor.doctor_packages(state_dir, args.integration_id)
    load_and_register_external(state_dir)
    findings += _undeclared_components(args.integration_id)
    reports = resolve_all(integrations_config, run_probe=True)
    if args.integration_id is not None:
        reports = {k: v for k, v in reports.items() if k == args.integration_id}
        # A named id doctor cannot see is a failure, never an empty pass (alpha, 2026-10-23).
        reports.setdefault(
            args.integration_id,
            ReadinessReport(
                args.integration_id,
                ReadinessState.AVAILABLE,
                reason="not registered on this agent: no built-in and no sealed adapter loaded",
            ),
        )
    pending = read_pending(state_dir)
    recovery = recover(state_dir) if getattr(args, "recover", False) else None

    _emit_doctor(args, findings, reports, pending, recovery)

    p1_exit = 5 if any(f.severity is Severity.ERROR for f in findings) else 0
    # A READY integration may still report an unmet capability (I8/C4); doctor fails on it.
    unmet = any(
        c.liveness is CapabilityLiveness.UNMET
        for r in reports.values()
        for c in r.capabilities
    )
    readiness_exit = (
        4 if unmet or any(readiness_failed(r) for r in reports.values()) else 0
    )
    return max(p1_exit, readiness_exit)


def _undeclared_components(integration_id: str | None) -> list[Finding]:
    """A loaded external adapter with no components hook: a warning, never a
    refusal, so it moves no exit code (CORE-005 decision 15)."""
    return [
        Finding(
            code="no_components",
            severity=Severity.WARNING,
            integration_id=integ.id,
            message=components_undeclared_message(integ.id),
        )
        for integ in registered_integrations()
        if components_undeclared(integ) and integration_id in (None, integ.id)
    ]


def _emit_doctor(
    args: argparse.Namespace,
    findings: list[Finding],
    reports: dict[str, Any],
    pending: list[Any] | None,
    recovery: Any,
) -> None:
    readiness = {
        integ_id: {
            "state": report.state.name.lower(),
            "reason": report.reason,
            "capabilities": [
                {"token": c.token, "liveness": c.liveness.value, "reason": c.reason}
                for c in report.capabilities
            ],
        }
        for integ_id, report in sorted(reports.items())
    }
    if getattr(args, "json", False):
        result: dict[str, object] = {
            "readiness": readiness,
            "journal_pending": len(pending) if pending is not None else 0,
            "recovered": list(recovery.recovered) if recovery is not None else None,
            "manual": list(recovery.manual) if recovery is not None else None,
        }
        payload = {
            "ok": True,
            "operation": _DOCTOR,
            "schema_version": 1,
            "result": result,
            "findings": [_finding_dict(f) for f in findings],
        }
        print(canonical_json(payload))
        return
    print("doctor: ok")
    for finding in findings:
        print(
            f"  [{finding.severity.value}] {finding.code}: {finding.message}",
            file=sys.stderr,
        )
    print("readiness:")
    for integ_id, report in sorted(reports.items()):
        suffix = f" - {report.reason}" if report.reason else ""
        print(f"  [{report.state.name.lower()}] {integ_id}{suffix}")
        for cap in report.capabilities:
            cap_suffix = f" - {cap.reason}" if cap.reason else ""
            print(f"      {cap.token}: {cap.liveness.value}{cap_suffix}")
    if pending is not None:
        print(
            f"  wizard journal: an interrupted apply is pending ({len(pending)} step(s)); "
            "re-run with --recover to restore the pre-apply state",
            file=sys.stderr,
        )
    if recovery is not None:
        print(
            f"  recovered: {', '.join(recovery.recovered) or 'nothing'}",
            file=sys.stderr,
        )
        if recovery.manual:
            print(
                f"  needs manual review: {', '.join(recovery.manual)}", file=sys.stderr
            )


def _publisher(args: argparse.Namespace, state_dir: Path) -> int:
    command = args.publisher_command
    if command == "add":
        _require_hostname(args)
        record = trust.add_publisher(state_dir, Path(args.key_file), args.label)
        _emit(args, "publisher_add", _publisher_dict(record), [])
        return 0
    if command == "list":
        records = trust.list_publishers(state_dir)
        _emit(
            args,
            "publisher_list",
            {"publishers": [_publisher_dict(r) for r in records]},
            [],
        )
        return 0
    if command == _REVOKE:
        _require_hostname(args)
        record = trust.revoke_publisher(state_dir, args.fingerprint)
        _emit(args, "publisher_revoke", _publisher_dict(record), [])
        return 0
    _usage()
    return 2


def _require_hostname(args: argparse.Namespace) -> None:
    expected = socket.gethostname()
    if getattr(args, "confirm_hostname", None) != expected:
        raise PackageError(
            FailureCode.F8, f"pass --confirm-hostname {expected} to confirm this host"
        )


def _emit(
    args: argparse.Namespace,
    operation: str,
    result: dict[str, object] | None,
    findings: list[Finding],
) -> None:
    if getattr(args, "json", False):
        payload = {
            "ok": True,
            "operation": operation,
            "schema_version": 1,
            "result": result,
            "findings": [_finding_dict(f) for f in findings],
        }
        print(canonical_json(payload))
    else:
        print(f"{operation}: ok")
        if result is not None:
            for key, value in sorted(result.items()):
                print(f"  {key}: {value}")
        for finding in findings:
            print(
                f"  [{finding.severity.value}] {finding.code}: {finding.message}",
                file=sys.stderr,
            )


def _emit_error(args: argparse.Namespace, exc: PackageError) -> None:
    finding: dict[str, object] = {
        "code": exc.code.value,
        "severity": "error",
        "message": exc.message,
    }
    if exc.path is not None:
        finding["path"] = exc.path
    if getattr(args, "json", False):
        payload = {
            "ok": False,
            "operation": getattr(args, "integration_command", None),
            "schema_version": 1,
            "result": None,
            "findings": [finding],
        }
        print(canonical_json(payload))
    else:
        message = f"{exc.code.value}: {exc.message}"
        if exc.path is not None:
            message += f" ({exc.path})"
        print(message, file=sys.stderr)


def _finding_dict(finding: Finding) -> dict[str, object]:
    result: dict[str, object] = {
        "code": finding.code,
        "severity": finding.severity.value,
        "message": finding.message,
    }
    if finding.integration_id is not None:
        result["integration_id"] = finding.integration_id
    if finding.package_digest is not None:
        result["package_digest"] = finding.package_digest
    if finding.path is not None:
        result["path"] = finding.path
    return result


def _report_dict(report: InspectionReport) -> dict[str, object]:
    manifest = report.manifest
    return {
        "package_digest": report.package_digest,
        "manifest_digest": report.manifest_digest,
        "signature_fingerprint": report.signature_fingerprint,
        "trust_status": report.trust_status.value,
        "signature_status": report.signature_status.value,
        "file_count": report.file_count,
        "total_bytes": report.total_bytes,
        "integration_id": manifest.integration_id if manifest is not None else None,
        "version": manifest.version if manifest is not None else None,
        "requested_capabilities": [c.value for c in manifest.requested_capabilities]
        if manifest is not None
        else [],
        "executable_code_loaded": report.executable_code_loaded,
    }


def _grant_dict(grant: SealedGrantV1) -> dict[str, object]:
    return {
        "integration_id": grant.integration_id,
        "package_digest": grant.package_digest,
        "granted_capabilities": [c.value for c in grant.granted_capabilities],
        "revoked_capabilities": [c.value for c in grant.revoked_capabilities],
        "sealed_at": grant.sealed_at,
        "revoked_at": grant.revoked_at,
    }


def _publisher_dict(record: PublisherRecordV1) -> dict[str, object]:
    return {
        "fingerprint": record.fingerprint,
        "label": record.label,
        "algorithm": record.algorithm,
        "added_at": record.added_at,
        "revoked_at": record.revoked_at,
    }


def _usage() -> None:
    print(
        "Usage: stormpulse integration "
        "<inspect|install|list|seal|revoke|rollback|grants|doctor|publisher> ...",
        file=sys.stderr,
    )
