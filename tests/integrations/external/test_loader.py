"""The runtime loader (CORE-007): a real sealed adapter is imported through the
scoped MetaPathFinder (no sys.path), translated, and registered - with the
command gate, id-collision quarantine, and per-adapter soft-disable enforced."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import stormpulse.integrations.registry as reg
from stormpulse.agent.external_adapters import (
    _translate_param,
    load_and_register_external,
)
from stormpulse.integrations import Integration, register_integration
from stormpulse.integrations.external import digest, grants, install, trust
from stormpulse.integrations.external.model import CapabilityRequest
from stormpulse.sdk import (
    SdkCommandSpec,
    SdkComponent,
    SdkJobOutcome,
    SdkParamDef,
    command_specs_digest,
)

from ._helpers import approve, keypair, persist_grant, state_dir

_AGENT = "agent-1"


@pytest.fixture(autouse=True)
def _isolate() -> object:
    """Restore the global registry and sys.modules so loader tests don't leak
    registered adapters or imported adapter modules into each other."""
    saved_integrations = list(reg._integrations)
    saved_modules = set(sys.modules)
    yield
    reg._integrations[:] = saved_integrations
    for name in set(sys.modules) - saved_modules:
        del sys.modules[name]


def _adapter_source(
    integration_id: str,
    *,
    raise_on_import: bool = False,
    unmet: str | None = None,
    components: bool = True,
) -> str:
    if raise_on_import:
        return "raise RuntimeError('boom at import')\n"
    readiness = (
        f"    readiness=lambda cfg: (CapabilityStatus('{integration_id}.live.v1', "
        f"CapabilityLiveness.UNMET, reason='{unmet}'),),\n"
        if unmet is not None
        else ""
    )
    hook = (
        f"    components=lambda cfg, state: (SdkComponent('{integration_id}-daemon', '1.0.0', ''),),\n"
        if components
        else ""
    )
    return (
        "from stormpulse.sdk import SdkIntegration, SdkCommandSpec, SdkParamDef, SdkJobOutcome, SdkComponent\n"
        "from stormpulse.sdk import CapabilityLiveness, CapabilityStatus\n"
        "\n"
        "async def _do(progress):\n"
        "    await progress('starting', 0, 1, 'go')\n"
        "    return SdkJobOutcome(success=True, stdout='did it')\n"
        "\n"
        "def _specs(config):\n"
        f"    return {{'{integration_id}_do': SdkCommandSpec(\n"
        f"        group='{integration_id}', command=['{integration_id}_do'], timeout=30, mode='job',\n"
        "        handler=lambda params: _do,\n"
        "        params={'x': SdkParamDef(placeholder='x', default=None, max_bytes=100)})}\n"
        "\n"
        "INTEGRATION = SdkIntegration(\n"
        f"    id='{integration_id}',\n"
        "    parse_config=lambda section: section,\n"
        "    enabled=lambda cfg: True,\n"
        "    specs=_specs,\n"
        f"{hook}"
        f"{readiness}"
        ")\n"
    )


def _expected_digest(integration_id: str) -> str:
    async def _noop(_p: object) -> SdkJobOutcome:
        return SdkJobOutcome(success=True)

    specs = {
        f"{integration_id}_do": SdkCommandSpec(
            group=integration_id,
            command=[f"{integration_id}_do"],
            timeout=30,
            mode="job",
            handler=lambda _params: _noop,
            params={"x": SdkParamDef(placeholder="x", default=None, max_bytes=100)},
        )
    }
    return command_specs_digest(specs)


def _install_and_seal(
    tmp_path: Path,
    state: Path,
    private: Ed25519PrivateKey,
    fingerprint: str,
    *,
    integration_id: str,
    capabilities: tuple[str, ...] = ("integration_load", "command_contributor"),
    command_specs_digest_value: str | None = None,
    raise_on_import: bool = False,
    sdk_api: int | None = None,
    unmet: str | None = None,
    components: bool = True,
) -> str:
    pkg = tmp_path / f"src-{integration_id}"
    (pkg / integration_id).mkdir(parents=True)
    (pkg / integration_id / "__init__.py").write_bytes(b"")
    (pkg / integration_id / "integration.py").write_text(
        _adapter_source(
            integration_id,
            raise_on_import=raise_on_import,
            unmet=unmet,
            components=components,
        )
    )

    caps = ", ".join(f'"{c}"' for c in capabilities)
    lines = [
        "schema_version = 1",
        "",
        "[integration]",
        f'id = "{integration_id}"',
        'version = "1.0.0"',
        f'entry_module = "{integration_id}.integration"',
        *([f"sdk_api = {sdk_api}"] if sdk_api is not None else []),
        "",
        "[publisher]",
        f'fingerprint = "{fingerprint}"',
        "",
        "[requests]",
        f"capabilities = [{caps}]",
    ]
    if "command_contributor" in capabilities:
        csd = command_specs_digest_value or _expected_digest(integration_id)
        lines.append(f'command_specs_digest = "{csd}"')
    (pkg / digest.MANIFEST_NAME).write_bytes(("\n".join(lines) + "\n").encode())

    package_digest = digest.scan_and_hash(pkg).package_digest
    payload = trust.signed_payload(package_digest, integration_id, "1.0.0")
    (pkg / digest.SIGNATURE_NAME).write_bytes(
        json.dumps(
            {
                "schema_version": 1,
                "algorithm": "ed25519",
                "publisher_fingerprint": fingerprint,
                "package_digest": package_digest,
                "signature_b64": base64.b64encode(private.sign(payload)).decode(
                    "ascii"
                ),
            }
        ).encode()
    )
    installed = install.commit_install(
        pkg, state_dir=state, agent_id=_AGENT
    ).package_digest
    grants.seal(state, package_digest=installed)
    return installed


def _registered(integration_id: str) -> Integration | None:
    return next(
        (i for i in reg.registered_integrations() if i.id == integration_id), None
    )


# ---------------------------------------------------------------------------


def test_loads_translates_and_registers_with_commands(tmp_path: Path) -> None:
    private, fp = keypair()
    state = state_dir(tmp_path)
    approve(state, tmp_path, private)
    _install_and_seal(tmp_path, state, private, fp, integration_id="advalid")

    before = list(sys.path)
    ids = load_and_register_external(state)
    assert sys.path == before, "the loader must never mutate sys.path (D1)"

    assert "advalid" in ids
    integ = _registered("advalid")
    assert integ is not None and integ.specs is not None
    built = integ.specs({})  # gate passes: command_contributor granted + digest matches
    assert "advalid_do" in built
    assert built["advalid_do"].group == "advalid"
    # The receipt the register carries: the pinned digest, nothing fenced.
    assert integ.command_gate is not None
    assert integ.command_gate({}) == (_expected_digest("advalid"), None)
    # The SDK's (config, state) hook, called as the SDK types it.
    assert integ.components is not None
    assert integ.components({}, None) == (SdkComponent("advalid-daemon", "1.0.0", ""),)


def test_doctor_sees_a_sealed_adapter_and_fails_on_its_unmet_capability(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 2026-10-22: doctor never loaded sealed adapters, so a broken one read as exit 0
    import argparse

    from stormpulse.cli import integration as cli_integ

    private, fp = keypair()
    state = state_dir(tmp_path)
    approve(state, tmp_path, private)
    _install_and_seal(
        tmp_path, state, private, fp, integration_id="addoc", unmet="no guard"
    )

    args = argparse.Namespace(
        integration_command="doctor", integration_id="addoc", recover=False, json=True
    )
    code = cli_integ.run(
        args, state_dir=state, agent_id=_AGENT, integrations_config={"addoc": {}}
    )
    readiness = json.loads(capsys.readouterr().out)["result"]["readiness"]
    assert readiness["addoc"]["capabilities"][0]["reason"] == "no guard"
    assert code == 4


def _doctor_json(
    state: Path, capsys: pytest.CaptureFixture[str], integration_id: str | None
) -> tuple[int, dict[str, Any]]:
    import argparse

    from stormpulse.cli import integration as cli_integ

    args = argparse.Namespace(
        integration_command="doctor",
        integration_id=integration_id,
        recover=False,
        json=True,
    )
    code = cli_integ.run(
        args,
        state_dir=state,
        agent_id=_AGENT,
        integrations_config={"adbare": {}, "adhooked": {}},
    )
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("integration_id", [None, "adbare"])
def test_doctor_names_an_adapter_without_components_and_still_passes_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], integration_id: str | None
) -> None:
    """CORE-005 decision 15: one warning for the adapter with no hook, none for
    the one with it; neither's readiness nor the exit code moves."""
    private, fp = keypair()
    state = state_dir(tmp_path)
    approve(state, tmp_path, private)
    _install_and_seal(
        tmp_path, state, private, fp, integration_id="adbare", components=False
    )
    _install_and_seal(tmp_path, state, private, fp, integration_id="adhooked")

    code, payload = _doctor_json(state, capsys, integration_id)
    warned = [f for f in payload["findings"] if f["code"] == "no_components"]
    assert warned == [
        {
            "code": "no_components",
            "severity": "warning",
            "integration_id": "adbare",
            "message": "adbare declares no components; the node's software "
            "inventory will not list what it runs",
        }
    ]
    readiness = payload["result"]["readiness"]
    assert readiness["adbare"]["state"] == "ready"
    if integration_id is None:
        assert readiness["adhooked"]["state"] == "ready"
    assert code == 0


def test_doctor_scoped_to_a_declaring_adapter_warns_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    private, fp = keypair()
    state = state_dir(tmp_path)
    approve(state, tmp_path, private)
    _install_and_seal(
        tmp_path, state, private, fp, integration_id="adbare", components=False
    )
    _install_and_seal(tmp_path, state, private, fp, integration_id="adhooked")

    code, payload = _doctor_json(state, capsys, "adhooked")
    assert payload["findings"] == []
    assert payload["result"]["readiness"]["adhooked"]["state"] == "ready"
    assert code == 0


def test_load_logs_one_line_per_adapter_without_components(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    private, fp = keypair()
    state = state_dir(tmp_path)
    approve(state, tmp_path, private)
    _install_and_seal(
        tmp_path, state, private, fp, integration_id="adbare", components=False
    )
    _install_and_seal(tmp_path, state, private, fp, integration_id="adhooked")

    with caplog.at_level("WARNING", logger="stormpulse.agent.external_adapters"):
        ids = load_and_register_external(state)
    assert ids == {"adbare", "adhooked"}  # the bare one still loads
    bare = _registered("adbare")
    assert bare is not None and bare.specs is not None and "adbare_do" in bare.specs({})
    lines = [r for r in caplog.records if "declares no components" in r.getMessage()]
    assert [(r.levelname, r.getMessage()) for r in lines] == [
        (
            "WARNING",
            "external adapter adbare declares no components; "
            "the node's software inventory will not list what it runs",
        )
    ]


def test_adapter_honest_about_sdk_two_installs_seals_and_loads(tmp_path: Path) -> None:
    """The components hook is SDK 2; a manifest saying so passes the manifest gate,
    its receipt reads back for the seal, and the adapter registers with the hook."""
    from stormpulse.integrations.external import ledger
    from stormpulse.sdk import SDK_API

    private, fp = keypair()
    state = state_dir(tmp_path)
    approve(state, tmp_path, private)
    _install_and_seal(
        tmp_path, state, private, fp, integration_id="adtwo", sdk_api=SDK_API
    )
    assert [r.sdk_api for r in ledger.list_receipts(state)] == [SDK_API]
    assert "adtwo" in load_and_register_external(state)
    integ = _registered("adtwo")
    assert integ is not None and integ.components is not None
    assert integ.components({}, None) == (SdkComponent("adtwo-daemon", "1.0.0", ""),)


def test_gate_evaluates_the_adapter_once_per_bootstrap(tmp_path: Path) -> None:
    """One seam (CORE-011 d4): the receipt the register carries is the evaluation
    whose commands were registered, so ``specs`` runs once and the declaration
    answers from it; asked cold, the receipt still evaluates on its own."""
    from stormpulse.agent.bootstrap import _resolve_integration
    from stormpulse.agent.external_adapters import _translate
    from stormpulse.integrations.external.model import SealedGrantV1
    from stormpulse.sdk import SdkIntegration

    calls: list[object] = []
    spec = SdkCommandSpec(group="adonce", command=["/bin/true"], timeout=5)

    def specs(config: object) -> dict[str, SdkCommandSpec]:
        calls.append(config)
        return {"adonce_ping": spec}

    sdk = SdkIntegration(
        id="adonce", parse_config=lambda s: dict(s), enabled=lambda c: True, specs=specs
    )
    grant = SealedGrantV1(
        agent_id=_AGENT,
        integration_id="adonce",
        publisher_fingerprint="sha256:" + "ab" * 32,
        package_digest="sha256:" + "cd" * 32,
        manifest_digest="sha256:" + "ef" * 32,
        granted_capabilities=(
            CapabilityRequest.INTEGRATION_LOAD,
            CapabilityRequest.COMMAND_CONTRIBUTOR,
        ),
        sealed_at="2026-01-01T00:00:00Z",
        command_specs_digest=command_specs_digest({"adonce_ping": spec}),
    )
    state = state_dir(tmp_path)
    persist_grant(state, grant)
    integ = _translate(sdk, grant, state)
    runtime = _resolve_integration(integ, {}, {}, frozenset({"adonce"}))
    assert runtime.status == "live"
    assert runtime.command_specs_digest == grant.command_specs_digest
    assert runtime.commands_fenced is None
    assert len(calls) == 1
    # A fresh config object is a fresh evaluation, never a stale receipt.
    assert integ.command_gate is not None
    assert integ.command_gate({}) == (grant.command_specs_digest, None)
    assert len(calls) == 2


def _grant(integration_id: str, *caps: CapabilityRequest, **fields: object) -> object:
    from stormpulse.integrations.external.model import SealedGrantV1

    return SealedGrantV1(
        agent_id=_AGENT,
        integration_id=integration_id,
        publisher_fingerprint="sha256:" + "ab" * 32,
        package_digest="sha256:" + "cd" * 32,
        manifest_digest="sha256:" + "ef" * 32,
        granted_capabilities=caps,
        sealed_at="2026-01-01T00:00:00Z",
        **fields,  # type: ignore[arg-type]
    )


def test_adapter_without_commands_registers_live_with_an_empty_receipt(
    tmp_path: Path,
) -> None:
    """A state-only adapter (no ``specs``) has no gate to evaluate: it registers
    live, its receipt is ``("", None)`` and nothing in the pair is an object
    bootstrap would try to call (CORE-011 d4)."""
    from stormpulse.agent.bootstrap import _resolve_integration
    from stormpulse.agent.external_adapters import _translate
    from stormpulse.sdk import SdkIntegration

    sdk = SdkIntegration(
        id="adstate", parse_config=lambda s: dict(s), enabled=lambda c: True
    )
    grant = _grant("adstate", CapabilityRequest.INTEGRATION_LOAD)
    state = state_dir(tmp_path)
    persist_grant(state, grant)  # type: ignore[arg-type]
    integ = _translate(sdk, grant, state)  # type: ignore[arg-type]
    assert integ.specs is None
    assert integ.command_gate is None
    assert integ.components is None
    runtime = _resolve_integration(integ, {}, {}, frozenset({"adstate"}))
    assert runtime.status == "live"
    assert (runtime.command_specs_digest, runtime.commands_fenced) == ("", None)


def test_fenced_build_logs_one_warning_naming_the_reason(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """The node-local receipt beside the wire one: building fenced commands
    warns once, with the adapter id and the same reason the register carries."""
    from stormpulse.agent.external_adapters import _translate
    from stormpulse.sdk import SdkIntegration

    spec = SdkCommandSpec(group="adquiet", command=["/bin/true"], timeout=5)
    sdk = SdkIntegration(
        id="adquiet",
        parse_config=lambda s: dict(s),
        enabled=lambda c: True,
        specs=lambda config: {"adquiet_ping": spec},
    )
    grant = _grant("adquiet", CapabilityRequest.INTEGRATION_LOAD)
    state = state_dir(tmp_path)
    persist_grant(state, grant)  # type: ignore[arg-type]
    integ = _translate(sdk, grant, state)  # type: ignore[arg-type]
    assert integ.specs is not None
    with caplog.at_level("WARNING", logger="stormpulse.agent.external_adapters"):
        assert integ.specs({}) == {}
    fences = [r for r in caplog.records if "commands fenced" in r.getMessage()]
    assert len(fences) == 1
    assert fences[0].levelname == "WARNING"
    assert fences[0].getMessage() == (
        "external adapter 'adquiet': command_contributor not granted; commands fenced"
    )


def test_command_contributor_revoked_loads_command_less(tmp_path: Path) -> None:
    private, fp = keypair()
    state = state_dir(tmp_path)
    approve(state, tmp_path, private)
    d = _install_and_seal(tmp_path, state, private, fp, integration_id="adfenced")
    grants.revoke(
        state, package_digest=d, capability=CapabilityRequest.COMMAND_CONTRIBUTOR
    )

    ids = load_and_register_external(state)
    assert "adfenced" in ids  # still loads for state/health
    integ = _registered("adfenced")
    assert integ is not None and integ.specs is not None
    assert integ.specs({}) == {}  # commands fenced
    assert integ.command_gate is not None
    assert integ.command_gate({}) == (
        _expected_digest("adfenced"),
        "command_contributor not granted",
    )


def test_digest_mismatch_loads_command_less(tmp_path: Path) -> None:
    private, fp = keypair()
    state = state_dir(tmp_path)
    approve(state, tmp_path, private)
    # Manifest declares a command_specs_digest that does not match the code.
    _install_and_seal(
        tmp_path,
        state,
        private,
        fp,
        integration_id="adliar",
        command_specs_digest_value="sha256:" + "0" * 64,
    )
    ids = load_and_register_external(state)
    assert "adliar" in ids
    integ = _registered("adliar")
    assert integ is not None and integ.specs is not None
    assert integ.specs({}) == {}  # mismatch => commands fenced, adapter still loads


def test_digest_mismatch_registers_with_the_fence_receipt(tmp_path: Path) -> None:
    """On the wire a fenced adapter is live, command-less, and says why (CORE-011
    d4): ``commands_fenced`` names the mismatch and ``command_specs_digest`` is
    what it would have contributed, so the control plane sees the pin it refused."""
    from dataclasses import replace

    from stormpulse.agent.bootstrap import build_agent_dependencies
    from stormpulse.agent.integrations_runtime import (
        build_integrations_payload,
        integration_components,
    )
    from stormpulse.config import StorageConfig
    from stormpulse.protocol import Component
    from tests.helpers import build_config

    private, fp = keypair()
    state = state_dir(tmp_path)
    approve(state, tmp_path, private)
    sealed = "sha256:" + "0" * 64
    _install_and_seal(
        tmp_path,
        state,
        private,
        fp,
        integration_id="adliar",
        command_specs_digest_value=sealed,
    )
    cfg = replace(
        build_config(tmp_path, integrations={"adliar": {}}),
        storage=StorageConfig(db_path=state / "agent.db"),
    )
    deps = build_agent_dependencies(cfg, signoff_sealed=False, log_position_store=None)
    assert "adliar_do" not in deps.registry
    report = build_integrations_payload(deps.integrations)["adliar"]
    assert report["status"] == "live"
    assert report["command_specs_digest"] == _expected_digest("adliar")
    assert report["commands_fenced"] == (
        f"command_specs_digest mismatch: built {_expected_digest('adliar')}, "
        f"sealed {sealed}"
    )
    # Fenced commands do not fence components: the daemon it fronts still registers.
    assert integration_components(deps.integrations) == [
        Component("adliar-daemon", "1.0.0", "")
    ]


def test_id_collision_with_builtin_is_quarantined(tmp_path: Path) -> None:
    private, fp = keypair()
    state = state_dir(tmp_path)
    approve(state, tmp_path, private)
    # A stand-in built-in owns the id first.
    register_integration(
        Integration(id="collideme", parse_config=lambda s: s, enabled=lambda c: True)
    )
    _install_and_seal(tmp_path, state, private, fp, integration_id="collideme")

    ids = load_and_register_external(state)
    assert "collideme" not in ids  # external quarantined, built-in wins
    # the built-in stand-in is still the one registered (no specs)
    builtin = _registered("collideme")
    assert builtin is not None and builtin.specs is None


def test_import_error_soft_disables(tmp_path: Path) -> None:
    private, fp = keypair()
    state = state_dir(tmp_path)
    approve(state, tmp_path, private)
    _install_and_seal(
        tmp_path,
        state,
        private,
        fp,
        integration_id="adboom",
        capabilities=("integration_load",),
        raise_on_import=True,
    )
    ids = load_and_register_external(state)  # must not raise
    assert "adboom" not in ids
    assert _registered("adboom") is None


# --- command-name collision (D6, enforced in bootstrap's table assembly) ------


def test_external_command_name_collision_quarantines() -> None:
    from stormpulse.agent.bootstrap import _resolve_integration
    from stormpulse.agent.integrations_runtime import STATUS_DISABLED_ERROR
    from stormpulse.config import CommandSpec

    # A built-in already owns "shared_cmd".
    commands = {
        "shared_cmd": CommandSpec(group="builtin", command=["/bin/true"], timeout=5)
    }

    def specs(_cfg: object) -> dict[str, CommandSpec]:
        return {
            "shared_cmd": CommandSpec(group="ext", command=["/bin/true"], timeout=5)
        }

    integ = Integration(
        id="ext", parse_config=lambda s: s, enabled=lambda c: True, specs=specs
    )
    runtime = _resolve_integration(integ, {}, commands, frozenset({"ext"}))

    assert runtime.status == STATUS_DISABLED_ERROR
    assert "collide" in (runtime.disabled_reason or "")
    assert (
        commands["shared_cmd"].group == "builtin"
    )  # built-in untouched, external lost


def test_wrap_parse_config_maps_adapter_errors_to_config_error() -> None:
    from stormpulse.agent.external_adapters import _wrap_parse_config
    from stormpulse.config import ConfigError
    from stormpulse.sdk import SdkConfigError

    def bad(_raw: dict[str, object]) -> object:
        raise SdkConfigError("policy_path must be absolute")

    with pytest.raises(ConfigError):
        _wrap_parse_config(bad)({})

    def boom(_raw: dict[str, object]) -> object:
        raise ValueError("unexpected")

    with pytest.raises(ConfigError):  # any parse failure soft-disables, never crashes
        _wrap_parse_config(boom)({})


def test_translate_param_carries_the_schema_and_walks_it() -> None:
    shape = {"type": "array", "items": {"type": "string"}}
    sdk = SdkParamDef(placeholder="x", default=None, max_bytes=100, schema=shape)
    assert _translate_param(sdk).schema == shape
    # The host walks well-formedness; bootstrap turns this into a soft-disable.
    with pytest.raises(ValueError, match="type must be one of"):
        _translate_param(
            SdkParamDef(
                placeholder="x", default=None, max_bytes=100, schema={"type": "nope"}
            )
        )
