"""The CORE-007 external-adapter declaration surface: construction guards and the
canonical command_specs_digest (the hash a control-plane allow rule binds to, so
its stability and its sensitivity both matter)."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import get_type_hints

import pytest

from stormpulse.config.commands import CommandSpec, ParamDef
from stormpulse.sdk import (
    SdkCommandSpec,
    SdkComponent,
    SdkIntegration,
    SdkJobOutcome,
    SdkParamDef,
    SdkProgress,
    command_specs_digest,
)


async def _noop(_progress: SdkProgress) -> SdkJobOutcome:  # a stand-in job body
    return SdkJobOutcome(success=True)


def _job(
    name: str, *, timeout: int = 30, params: dict[str, SdkParamDef] | None = None
) -> SdkCommandSpec:
    return SdkCommandSpec(
        group="buckets_gate",
        command=[name],
        timeout=timeout,
        mode="job",
        handler=lambda _params: _noop,
        params=params or {},
    )


# ---------------------------------------------------------------------------
# Construction guards mirror the internal contract
# ---------------------------------------------------------------------------


def test_param_requires_a_validator() -> None:
    with pytest.raises(ValueError):
        SdkParamDef(placeholder="x", default=None)


def test_schema_needs_max_bytes_and_excludes_pattern() -> None:
    shape = {"type": "array", "items": {"type": "string"}}
    with pytest.raises(ValueError, match="schema needs max_bytes"):
        SdkParamDef(placeholder="x", default=None, pattern=".*", schema=shape)
    SdkParamDef(placeholder="x", default=None, max_bytes=16, schema=shape)


def test_schema_does_not_move_the_digest() -> None:
    """A sealed grant's digest is bound to the validator literal; ``schema`` is
    outside it, so declaring one on a released adapter moves no digest."""
    shape = {"type": "array", "items": {"type": "string"}}
    plain = _job(
        "one", params={"x": SdkParamDef(placeholder="x", default=None, max_bytes=16)}
    )
    shaped = _job(
        "one",
        params={
            "x": SdkParamDef(placeholder="x", default=None, max_bytes=16, schema=shape)
        },
    )
    assert command_specs_digest({"one": plain}) == command_specs_digest({"one": shaped})


def test_credential_shaped_name_requires_secret() -> None:
    with pytest.raises(ValueError):
        SdkParamDef(placeholder="api_token", default=None, max_bytes=16)
    # secret=True lifts the guard
    SdkParamDef(placeholder="api_token", default=None, max_bytes=16, secret=True)


def test_job_requires_handler() -> None:
    with pytest.raises(ValueError):
        SdkCommandSpec(group="g", command=["j"], timeout=5, mode="job")


def test_non_job_must_not_carry_handler() -> None:
    with pytest.raises(ValueError):
        SdkCommandSpec(
            group="g",
            command=["/usr/bin/true"],
            timeout=5,
            mode="subprocess",
            handler=lambda _p: _noop,
        )


def test_subprocess_needs_absolute_argv0() -> None:
    with pytest.raises(ValueError):
        SdkCommandSpec(group="g", command=["true"], timeout=5, mode="subprocess")


@dataclass(frozen=True, slots=True)
class _Figures:
    count: int


def test_result_is_a_dataclass_on_a_job_only() -> None:
    """CORE-011 d9: an adapter declares its job's figures the way a built-in
    does, and the declaration moves no digest (it binds no allow rule)."""
    declared = SdkCommandSpec(
        group="buckets_gate",
        command=["j"],
        timeout=5,
        mode="job",
        handler=lambda _p: _noop,
        result=_Figures,
    )
    assert declared.result is _Figures
    assert command_specs_digest({"j": declared}) == command_specs_digest(
        {"j": _job("j", timeout=5)}
    )
    with pytest.raises(ValueError, match="result must be a dataclass on a 'job'"):
        SdkCommandSpec(
            group="g",
            command=["/bin/true"],
            timeout=5,
            mode="subprocess",
            result=_Figures,
        )
    with pytest.raises(ValueError, match="result must be a dataclass"):
        SdkCommandSpec(
            group="g",
            command=["j"],
            timeout=5,
            mode="job",
            handler=lambda _p: _noop,
            result=int,
        )


# ---------------------------------------------------------------------------
# command_specs_digest: stable, order-independent, semantically sensitive
# ---------------------------------------------------------------------------


def test_digest_is_deterministic_and_order_independent() -> None:
    a = {"one": _job("one"), "two": _job("two")}
    b = {"two": _job("two"), "one": _job("one")}  # insertion order flipped
    assert command_specs_digest(a) == command_specs_digest(b)
    assert command_specs_digest(a).startswith("sha256:")


def test_digest_ignores_handler_identity_and_description() -> None:
    base = _job("one")
    other_handler = SdkCommandSpec(
        group="buckets_gate",
        command=["one"],
        timeout=30,
        mode="job",
        handler=lambda _p: _noop,
        description="a different description",
    )
    assert command_specs_digest({"one": base}) == command_specs_digest(
        {"one": other_handler}
    )


def test_digest_is_sensitive_to_semantic_change() -> None:
    base = command_specs_digest({"one": _job("one", timeout=30)})
    assert base != command_specs_digest({"one": _job("one", timeout=31)})
    assert base != command_specs_digest(
        {
            "one": _job(
                "one",
                params={"p": SdkParamDef(placeholder="p", default=None, max_bytes=10)},
            )
        }
    )


def test_digest_bytes_are_frozen_against_a_recorded_value() -> None:
    """A sealed grant in the field is pinned to these exact bytes.

    A ``command_contributor`` grant binds to ``command_specs_digest``; changed
    output silently stops every sealed adapter's commands. Captured before
    ``canonical_digest`` was extracted (CORE-008 decision 3).
    """
    specs = {
        "demo_status": SdkCommandSpec(
            group="demo",
            command=["/usr/bin/true"],
            timeout=30,
            description="cosmetic, excluded from the digest",
            params={
                "zzz": SdkParamDef(placeholder="{zzz}", default="d", pattern="^a$"),
                "aaa": SdkParamDef(placeholder="{aaa}", default=None, max_bytes=16),
            },
        ),
        "demo_apply": SdkCommandSpec(
            group="demo",
            command=["/usr/bin/false"],
            timeout=5,
            requires_confirmation=True,
            sensitive_output=True,
            read_only=True,
            self_reconciling=True,
        ),
    }
    assert command_specs_digest(specs) == (
        "sha256:bb8a62c393f4fe7d173c90b512a50f149f9f756344076d683776a13f341e49e3"
    )
    assert command_specs_digest({}) == (
        "sha256:4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
    )


def test_integration_core_is_declarable() -> None:
    integ = SdkIntegration(
        id="buckets_gate",
        parse_config=lambda section: section,
        enabled=lambda cfg: True,
        specs=lambda cfg: {
            "buckets_gate_apply_policy": _job("buckets_gate_apply_policy")
        },
    )
    assert integ.id == "buckets_gate"
    assert integ.specs is not None
    assert integ.components is None  # opt-in, like every other capability


def test_components_hook_takes_config_and_state() -> None:
    """SDK_API 2: an adapter names what it fronts, versioned, from its config and
    the latest state blob (CORE-011 d7). ``digest`` is explicit, ``""`` where the
    component has none."""
    integ = SdkIntegration(
        id="buckets_gate",
        parse_config=lambda section: section,
        enabled=lambda cfg: True,
        components=lambda cfg, state: (SdkComponent("buckets-gate", cfg["v"], ""),),
    )
    assert integ.components is not None
    assert integ.components({"v": "0.4.1"}, None) == (
        SdkComponent(name="buckets-gate", version="0.4.1", digest=""),
    )


def test_schema_refuses_pattern_even_when_max_bytes_is_present() -> None:
    # The blob is capped, decoded, then shaped: a regex on the raw text is the
    # wrong tool and must not slip through beside a satisfied max_bytes.
    shape = {"type": "array", "items": {"type": "string"}}
    with pytest.raises(ValueError, match="excludes pattern"):
        SdkParamDef(
            placeholder="x", default=None, pattern=".*", max_bytes=16, schema=shape
        )


def test_canonical_digest_refuses_nan_and_escapes_non_ascii() -> None:
    from stormpulse.sdk.declaration import canonical_digest, canonical_json

    assert canonical_json({"b": 1, "a": "é"}) == '{"a":"\\u00e9","b":1}'
    with pytest.raises(ValueError):
        canonical_digest({"x": float("nan")})


def test_sdk_param_def_mirrors_param_def_field_for_field() -> None:
    # The docstring promises parity; this holds it. A field added, renamed,
    # reordered or retyped on one side fails here until the other follows.
    def shape(cls: type) -> list[tuple[str, object]]:
        hints = get_type_hints(cls)
        return [(f.name, hints[f.name]) for f in fields(cls)]

    assert shape(SdkParamDef) == shape(ParamDef)


def test_sdk_command_spec_mirrors_command_spec_field_for_field() -> None:
    # Names, order and defaults; ``handler`` and ``params`` carry the SDK's own
    # types by design. A field added to one spec fails here until the other follows.

    # Host-only, marked on the field: the translator sets ``authorize``, a group's
    # builder the CORE-017 clocks. The set is pinned so a mark cannot drift in.
    host_only = {f.name for f in fields(CommandSpec) if f.metadata.get("host_only")}
    assert host_only == {"authorize", "queue_expiry_s", "wall_clock_s", "settle_by"}

    def shape(cls: type) -> list[tuple[str, object]]:
        return [(f.name, f.default) for f in fields(cls) if f.name not in host_only]

    assert shape(SdkCommandSpec) == shape(CommandSpec)
    assert not host_only & {f.name for f in fields(SdkCommandSpec)}


# ---------------------------------------------------------------------------
# A job may ask to run again (CORE-012): the outcome's ask and the spec's window
# ---------------------------------------------------------------------------


def _windowed(window: int | None, *, mode: str = "job") -> SdkCommandSpec:
    return SdkCommandSpec(
        group="demo",
        command=["j"] if mode == "job" else ["/bin/true"],
        timeout=5,
        mode=mode,  # type: ignore[arg-type]
        handler=(lambda _p: _noop) if mode == "job" else None,
        retry_window_s=window,
    )


def test_a_retry_window_is_one_to_six_hundred_seconds_on_a_job_only() -> None:
    assert _windowed(None).retry_window_s is None
    assert _windowed(1).retry_window_s == 1
    assert _windowed(600).retry_window_s == 600
    for bad in (0, 601, -5, True, 1.5):
        with pytest.raises(ValueError, match="retry_window_s must be 1..600"):
            _windowed(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="retry_window_s must be 1..600"):
        _windowed(30, mode="subprocess")


def test_a_retry_window_enters_the_digest_only_when_set() -> None:
    """An unset window leaves every released digest byte-identical (the
    frozen-bytes test above holds that); a set one is a grant-moving change."""
    unset = command_specs_digest({"j": _windowed(None)})
    assert unset != command_specs_digest({"j": _windowed(30)})
    assert command_specs_digest({"j": _windowed(30)}) != command_specs_digest(
        {"j": _windowed(31)}
    )


def test_an_outcome_asks_to_run_again_only_on_a_failure() -> None:
    asked = SdkJobOutcome(success=False, stderr="not ready", retry_after_s=5)
    assert asked.retry_after_s == 5
    assert SdkJobOutcome(success=False).retry_after_s is None
    with pytest.raises(ValueError, match="a success cannot ask to run again"):
        SdkJobOutcome(success=True, retry_after_s=5)
    for bad in (0, -1, True, 2.5):
        with pytest.raises(ValueError, match="retry_after_s must be"):
            SdkJobOutcome(success=False, retry_after_s=bad)  # type: ignore[arg-type]
