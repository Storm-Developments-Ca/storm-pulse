"""The declared log-line contract agrees with what the parsers actually emit.

Fitness function for the cross-repo contract: a consumer reading a key no
parser emits fails silently with both suites green. Each test compares a
DECLARATION to a real parser run; on failure fix whichever is wrong, never the
assertion.
"""

from __future__ import annotations

import pytest

from stormpulse.logging.parsers import PARSERS
from stormpulse.logging.wire_shape import (
    DECLARED,
    GOLDEN_LINES,
    SHIPPER_ADDED,
    build_log_line_contract,
    emitted_fields,
)

_VARIANTS = [
    (parser, variant)
    for parser, variants in sorted(DECLARED.items())
    for variant in sorted(variants)
]


@pytest.mark.parametrize(("parser", "variant"), _VARIANTS)
def test_declared_fields_match_the_parser_output(parser: str, variant: str) -> None:
    """The contract says what the code does, proven by running the code."""
    line = GOLDEN_LINES[parser][variant]
    result = PARSERS[parser](line)
    assert result is not None, (
        f"the golden line for {parser}/{variant} no longer parses. The sample "
        f"is a captured real shape; if the parser legitimately stopped "
        f"accepting it, replace the sample in the same commit."
    )
    assert set(result) == set(DECLARED[parser][variant]), (
        f"{parser}/{variant} emits {sorted(set(result))} but declares "
        f"{sorted(DECLARED[parser][variant])}. A consumer in another repo "
        f"asserts against the declaration, so this drift is invisible to it "
        f"until something silently stops working. Regenerate with "
        f"`make log-line-contract` after fixing."
    )


def test_every_parser_is_declared() -> None:
    """A new parser joins the contract in the commit that adds it."""
    assert set(PARSERS) == set(DECLARED), (
        f"parsers without a declaration: {sorted(set(PARSERS) - set(DECLARED))}; "
        f"declarations without a parser: {sorted(set(DECLARED) - set(PARSERS))}"
    )


def test_golden_lines_cover_every_declared_variant() -> None:
    """A declaration with no golden line is unproven, which is the state this
    whole mechanism exists to make impossible."""
    for parser, variants in DECLARED.items():
        assert set(variants) == set(GOLDEN_LINES.get(parser, {})), (
            f"{parser}: declared variants {sorted(variants)} vs golden lines "
            f"{sorted(GOLDEN_LINES.get(parser, {}))}"
        )


def test_shipper_added_fields_name_a_real_parser() -> None:
    assert set(SHIPPER_ADDED) <= set(PARSERS)


def test_caddy_json_emits_bucket_and_s3_op() -> None:
    """A consumer meters per-bucket egress from `bucket` alone.

    The access row carried only `path` until 2026-10-08, and the meter
    attributed nothing for months while both suites stayed green. Pinned as a
    fact, so dropping either field fails here before any consumer goes quiet.
    """
    assert "bucket" in emitted_fields("caddy_json")
    assert "s3_op" in emitted_fields("caddy_json")
    row = PARSERS["caddy_json"](GOLDEN_LINES["caddy_json"]["access"])
    assert row is not None
    assert row["bucket"] == "bucket"
    assert row["s3_op"] == ""


@pytest.mark.parametrize("parser", ["garage_s3", "caddy_json"])
def test_access_rows_carry_peer_ip_and_s3_op_never_the_path(parser: str) -> None:
    """Minimised at the source (CORE-011 decision 10): the operation rides,
    the request path and the legacy address name do not."""
    fields = emitted_fields(parser)
    assert {"peer_ip", "s3_op"} <= fields
    assert not {"path", "client_ip"} & fields


def test_the_artifact_shape_is_stable() -> None:
    """Consumers index `parsers -> <name> -> variants` and `shipper_added`."""
    art = build_log_line_contract()
    assert art["schema"] == 1
    caddy = art["parsers"]["caddy_json"]
    assert set(caddy) == {"variants", "shipper_added", "all_fields"}
    assert "access" in caddy["variants"]
    assert art["parsers"]["garage_s3"]["shipper_added"] == ["bucket_id"]
    # The precomputed union is what a consumer asserts against, so it must
    # actually contain the shipper half rather than only the parser's own keys.
    assert "bucket_id" in art["parsers"]["garage_s3"]["all_fields"]
    assert (
        art["parsers"]["garage_s3"]["variants"]["admin"]
        == (art["parsers"]["garage_s3"]["variants"]["request"])
    )
    assert "bucket" in art["parsers"]["caddy_json"]["all_fields"]
