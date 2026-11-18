"""Function 21 (every SDK field reaches the runtime or is host-only) catches each drift."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any

import pytest

from fitness import sdk_translation
from fitness.sdk_translation import check_sdk_translation
from stormpulse.agent.external_adapters import _translate as real
from stormpulse.sdk import SdkIntegration


def test_live_translation_is_clean() -> None:
    assert check_sdk_translation() == []


@pytest.mark.parametrize("field", ["event_source", "capabilities", "components"])
def test_a_field_translate_drops_is_named(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    def dropping(*args: Any) -> Any:
        dropped: dict[str, Any] = {field: None}
        return dataclasses.replace(real(*args), **dropped)

    monkeypatch.setattr(sdk_translation, "_translate", dropping)
    assert check_sdk_translation() == [
        f"SdkIntegration.{field} is not carried into Integration.{field}: "
        "carry it in _translate or name it in HOST_ONLY"
    ]


@pytest.mark.parametrize(
    "field",
    [
        "id",
        "parse_config",
        "enabled",
        "preconditions",
        "specs",
        "readiness",
        "deploy_subjects",
    ],
)
def test_every_carried_field_is_checked(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    # With the three above, all ten carried fields: none slips past the check.
    def dropping(*args: Any) -> Any:
        dropped: dict[str, Any] = {field: None}
        return dataclasses.replace(real(*args), **dropped)

    monkeypatch.setattr(sdk_translation, "_translate", dropping)
    assert len(check_sdk_translation()) == 1


def test_an_empty_carried_value_counts_as_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def emptied(*args: Any) -> Any:
        return dataclasses.replace(real(*args), capabilities=())

    monkeypatch.setattr(sdk_translation, "_translate", emptied)
    assert len(check_sdk_translation()) == 1


def test_a_new_field_the_probe_leaves_unset_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @dataclasses.dataclass(frozen=True, slots=True)
    class Wider(SdkIntegration):
        newfield: Callable[[Any], Any] | None = None

    monkeypatch.setattr(sdk_translation, "SdkIntegration", Wider)
    assert check_sdk_translation() == [
        "probe leaves SdkIntegration.newfield unset; set it"
    ]


def test_host_only_names_a_real_sdk_field_with_no_runtime_twin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sdk_translation, "HOST_ONLY", frozenset({"wizard", "gone", "event_source"})
    )
    assert check_sdk_translation() == [
        "HOST_ONLY names 'event_source', but Integration has it",
        "HOST_ONLY names 'gone', not an SdkIntegration field",
    ]
