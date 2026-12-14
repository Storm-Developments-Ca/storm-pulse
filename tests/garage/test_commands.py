"""Tests for stormpulse.garage.commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from stormpulse.commands.registry import ParamValidationError, validate_params
from stormpulse.garage.commands import build_garage_specs
from stormpulse.garage.config import GarageConfig
from stormpulse.garage.state import _BUCKET_ID_PARAMS, _KEY_ID_PARAMS


def _make_config() -> GarageConfig:
    return GarageConfig(
        enabled=True,
        container_name="garaged",
        garage_binary="/garage",
        docker_binary="/usr/bin/docker",
        config_path=Path("/opt/garage/garage.toml"),
    )


class TestBuildGarageCommands:
    def test_all_commands_present(self) -> None:
        cmds = build_garage_specs(_make_config())
        expected = {
            "garage_status",
            "garage_stats",
            "garage_bucket_list",
            "garage_bucket_info",
            "garage_key_list",
            "garage_bucket_create",
            "garage_bucket_delete",
            "garage_bucket_set_quota",
            "garage_bucket_cors_get",
            "garage_bucket_cors_set",
            "garage_bucket_cleanup_uploads",
            "garage_set_account_key_create_bucket",
            "garage_key_create",
            "garage_bucket_allow",
            "garage_bucket_allow_rw",
            "garage_bucket_allow_ro",
            "garage_bucket_deny",
            "garage_bucket_website_allow",
            "garage_bucket_website_deny",
            "garage_bucket_alias_global_add",
            "garage_bucket_alias_global_remove",
            "garage_bucket_alias_local_add",
            "garage_bucket_alias_local_remove",
            "garage_bucket_clear",
            "garage_provision_customer_bucket",
            "garage_provision_additional_key",
            "garage_provision_account_key",
            "garage_delete_provisioned_bucket",
            "garage_delete_key",
            "garage_detach_account_key",
            "garage_attach_account_key",
            "garage_enforce_account_key_tier",
            "garage_converge_account_key_rotation",
            "garage_snapshot_and_reap_account_key",
            "garage_get_key_buckets",
            "garage_get_bucket_owners",
            "garage_object_state",
            "garage_rotate_customer_key",
            "garage_walk_bucket_stats",
        }
        assert set(cmds.keys()) == expected

    def test_subprocess_specs_have_absolute_binary_paths(self) -> None:
        # CommandSpec.__post_init__ rejects a relative subprocess command[0], so
        # this is structural. Job specs carry a sentinel command, exempt by mode.
        cmds = build_garage_specs(_make_config())
        for name, spec in cmds.items():
            if spec.mode == "subprocess":
                assert spec.command[0].startswith("/"), (
                    f"{name} first arg must be absolute: {spec.command[0]}"
                )

    def test_all_commands_in_garage_group(self) -> None:
        cmds = build_garage_specs(_make_config())
        for name, cmd_def in cmds.items():
            assert cmd_def.group == "garage", f"{name} has wrong group: {cmd_def.group}"

    def test_destructive_commands_require_confirmation(self) -> None:
        cmds = build_garage_specs(_make_config())
        for name in (
            "garage_bucket_delete",
            "garage_delete_key",
            "garage_detach_account_key",
            "garage_attach_account_key",
            "garage_snapshot_and_reap_account_key",
            "garage_bucket_deny",
            "garage_bucket_website_deny",
            "garage_bucket_alias_global_remove",
            "garage_bucket_alias_local_remove",
        ):
            assert cmds[name].requires_confirmation is True, (
                f"{name} should require confirmation"
            )

    def test_read_only_commands_no_confirmation(self) -> None:
        cmds = build_garage_specs(_make_config())
        for name in (
            "garage_status",
            "garage_stats",
            "garage_bucket_list",
            "garage_bucket_info",
            "garage_key_list",
        ):
            assert cmds[name].requires_confirmation is False, (
                f"{name} should not require confirmation"
            )

    def test_key_create_is_sensitive(self) -> None:
        cmds = build_garage_specs(_make_config())
        assert cmds["garage_key_create"].sensitive_output is True

    def test_bucket_clear_is_sensitive(self) -> None:
        # Carries the bucket owner's S3 secret in params; result must be filtered too.
        cmds = build_garage_specs(_make_config())
        assert cmds["garage_bucket_clear"].sensitive_output is True

    def test_bucket_clear_is_long_running(self) -> None:
        cmds = build_garage_specs(_make_config())
        assert cmds["garage_bucket_clear"].long_running is True

    def test_set_quota_is_long_running_admin_api(self) -> None:
        # Applied via the Garage admin HTTP API (UpdateBucket), not a CLI
        # subprocess, so it rides the long-running JobManager path.
        cmds = build_garage_specs(_make_config())
        assert cmds["garage_bucket_set_quota"].long_running is True
        assert cmds["garage_bucket_set_quota"].command == ["garage_bucket_set_quota"]

    def test_cors_commands_are_admin_plane_jobs_without_secrets(self) -> None:
        # Both ride the admin token bound at build time: no S3 credential in params.
        cmds = build_garage_specs(_make_config())
        for name in ("garage_bucket_cors_get", "garage_bucket_cors_set"):
            spec = cmds[name]
            assert spec.long_running is True and spec.command == [name]
            assert not any(p.secret for p in spec.params.values()), name
            assert spec.sensitive_output is False
        assert cmds["garage_bucket_cors_get"].read_only is True
        assert cmds["garage_bucket_cors_set"].read_only is False
        assert set(cmds["garage_bucket_cors_set"].params) == {
            "bucket_id",
            "rules",
            "expected_rules",
        }

    def test_self_reconciling_flag_wiring(self) -> None:
        # The post-success refresh hook skips self_reconciling commands. Exactly the
        # two reconciliation-loop commands carry the flag; one-shot mutations (whose
        # success IS the "did it land" moment, incl. the credential kills) do not.
        cmds = build_garage_specs(_make_config())
        for name in (
            "garage_bucket_set_quota",
            "garage_converge_account_key_rotation",
        ):
            assert cmds[name].self_reconciling is True, (
                f"{name} should be self_reconciling"
            )
        for name in (
            "garage_delete_key",
            "garage_snapshot_and_reap_account_key",
            "garage_attach_account_key",
            "garage_detach_account_key",
            "garage_bucket_clear",
            "garage_enforce_account_key_tier",
        ):
            assert cmds[name].self_reconciling is False, (
                f"{name} is a one-shot action; it must stay hooked"
            )

    def test_hooked_commands_resource_id_params_are_resolvable(self) -> None:
        """Every resource-id param on a HOOKED garage command is wired into the
        post-mutation resolver, so its effect is re-read, not left to the walk.
        The resolver matches by an allowlist of param NAMES; this cross-checks it
        by convention: any ``*bucket_id`` / ``*key_id`` param must be covered.
        Aliases and new-resource names resolve to nothing by design. "Hooked" is
        read off the spec exactly as ``post_success_hook`` reads it (garage group,
        ``long_running``, not ``read_only`` or ``self_reconciling``), so a
        ``self_reconciling`` command like converge may carry an uncovered id.
        """
        cmds = build_garage_specs(_make_config())
        resolver_covered = set(_BUCKET_ID_PARAMS) | set(_KEY_ID_PARAMS)
        offenders: dict[str, list[str]] = {}
        for name, spec in cmds.items():
            hooked = (
                spec.group == "garage"
                and spec.long_running
                and not spec.read_only
                and not spec.self_reconciling
            )
            if not hooked:
                continue
            for param in spec.params:
                is_resource_id = param.endswith("bucket_id") or param.endswith("key_id")
                if is_resource_id and param not in resolver_covered:
                    offenders.setdefault(name, []).append(param)
        assert not offenders, (
            "Hooked garage command(s) carry resource-id params the post-mutation "
            "resolver does not match, so their effect would silently ride only the "
            "periodic walk. Add each param name to _BUCKET_ID_PARAMS or "
            f"_KEY_ID_PARAMS in stormpulse.garage.state: {offenders}"
        )

    def test_other_commands_not_sensitive(self) -> None:
        cmds = build_garage_specs(_make_config())
        sensitive_allowed = {
            "garage_key_create",
            "garage_bucket_clear",
            "garage_provision_customer_bucket",
            "garage_provision_additional_key",
            "garage_provision_account_key",
            "garage_rotate_customer_key",
            "garage_walk_bucket_stats",
        }
        for name, cmd_def in cmds.items():
            if name not in sensitive_allowed:
                assert cmd_def.sensitive_output is False, (
                    f"{name} should not be sensitive"
                )

    def test_custom_container_name(self) -> None:
        cfg = GarageConfig(
            enabled=True,
            container_name="my-garage",
            garage_binary="/opt/bin/garage",
            docker_binary="/usr/local/bin/docker",
            config_path=Path("/etc/garage.toml"),
        )
        cmds = build_garage_specs(cfg)
        status_cmd = cmds["garage_status"].command
        assert status_cmd[0] == "/usr/local/bin/docker"
        assert status_cmd[2] == "my-garage"
        assert status_cmd[3] == "/opt/bin/garage"

    def test_bucket_name_param_pattern(self) -> None:
        cmds = build_garage_specs(_make_config())
        param = cmds["garage_bucket_info"].params["bucket_name"]
        assert param.pattern == r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]"
        assert param.default is None

    def test_bucket_name_pattern_is_s3_strict(self) -> None:
        """S3-strict: 3-63 chars, lowercase alphanumeric + hyphens, alphanumeric ends.

        Matches Garage's validator so bad dashboard names fail before dispatch,
        not mid-orchestration. Also forbids leading hyphens (CLI-flag smuggling)
        and underscores/uppercase.
        """
        import re

        cmds = build_garage_specs(_make_config())
        pattern = cmds["garage_bucket_info"].params["bucket_name"].pattern
        assert pattern is not None
        # Flag-smuggling and S3-illegal names rejected.
        for bad in (
            "--help",
            "-c",
            "-h",
            "--rpc-host",  # flag smuggling
            "_provisioning_abc",  # leading underscore (S3 rejects)
            "with_underscore",  # any underscore (S3 rejects)
            "UpperCase",  # uppercase (S3 rejects)
            "a",  # too short (min 3)
            "ab",  # too short (min 3)
            "-leading",  # leading hyphen
            "trailing-",  # trailing hyphen
        ):
            assert re.fullmatch(pattern, bad) is None, f"pattern should reject {bad!r}"
        # Valid S3-strict bucket names accepted (display names, alias
        # references, and 16-char hex UUID prefixes).
        for good in (
            "media",
            "smattymatty-media",
            "obsidian",
            "0bucket",
            "provisioning-abc123",
            "5c8d6c0bb73f0770",  # 16-char UUID prefix
        ):
            assert re.fullmatch(pattern, good) is not None, (
                f"pattern should accept {good!r}"
            )

    def test_an_existing_bucket_may_carry_dots(self) -> None:
        """A bucket made over S3 can have dots in its name; a key, a clear and
        a walk must still reach it. Creating one stays S3-strict."""
        import re

        cmds = build_garage_specs(_make_config())
        for cmd_name, param in (
            ("garage_provision_additional_key", "local_alias"),
            ("garage_rotate_customer_key", "local_alias"),
            ("garage_detach_account_key", "local_alias"),
            ("garage_attach_account_key", "local_alias"),
            ("garage_bucket_clear", "bucket_name"),
            ("garage_walk_bucket_stats", "bucket_name"),
        ):
            pattern = cmds[cmd_name].params[param].pattern
            assert pattern is not None
            # "a..b" is a name Garage accepts, so the agent must reach it.
            for good in ("my.dotted.bucket", "media", "a.b", "a..b", "a" * 63):
                assert re.fullmatch(pattern, good), f"{cmd_name} refuses {good!r}"
            for bad in (".ab", "ab.", "Ab.c", "-a.b", "a_b.c", "a/b", "ab", "a" * 64):
                assert not re.fullmatch(pattern, bad), f"{cmd_name} takes {bad!r}"
        create = cmds["garage_bucket_create"].params["bucket_name"].pattern
        assert create is not None
        assert not re.fullmatch(create, "my.dotted.bucket")

    def test_bucket_id_pattern_accepts_full_and_truncated_garage_uuids(self) -> None:
        """``bucket_id`` is a Garage UUID: 64 hex chars, or the CLI's 16-char prefix.

        The ``garage_state`` snapshot carries the full form, so a bucket_id from
        the control plane arrives at full length. Match both.
        """
        import re

        cmds = build_garage_specs(_make_config())
        for cmd_name in (
            "garage_delete_provisioned_bucket",
            "garage_provision_additional_key",
            "garage_rotate_customer_key",
            "garage_bucket_set_quota",
            "garage_bucket_cors_get",
            "garage_bucket_cors_set",
        ):
            pattern = cmds[cmd_name].params["bucket_id"].pattern
            assert pattern is not None
            # Both Garage UUID forms accepted.
            for good in (
                "d05213985bdf79da",  # 16-char CLI prefix
                "d05213985bdf79da9fa8faed05f01e44c5344d2600736d8402b46755e7fb3980",  # 64-char internal
            ):
                assert re.fullmatch(pattern, good) is not None, (
                    f"{cmd_name}.bucket_id should accept {good!r}"
                )
            # Non-hex, uppercase, and out-of-range lengths rejected.
            for bad in (
                "",  # empty
                "abc",  # too short (min 16)
                "G" * 32,  # non-hex (uppercase/non-hex)
                "d05213985bdf79DA",  # uppercase hex
                "d05213985bdf79da-bad",  # contains hyphen
                "x" * 65,  # too long (max 64)
                "--help",  # flag smuggling
            ):
                assert re.fullmatch(pattern, bad) is None, (
                    f"{cmd_name}.bucket_id should reject {bad!r}"
                )

    def test_key_name_pattern_rejects_leading_hyphen(self) -> None:
        import re

        cmds = build_garage_specs(_make_config())
        pattern = cmds["garage_key_create"].params["key_name"].pattern
        assert pattern is not None
        for bad in ("--help", "-c"):
            assert re.fullmatch(pattern, bad) is None
        for good in ("usr-0-example-all", "key_admin"):
            assert re.fullmatch(pattern, good) is not None

    def test_walk_bucket_stats_prefix_accepts_real_s3_keys(self) -> None:
        """The stats-walk ``prefix`` is a real S3 prefix sent URL-encoded (no
        shell), so the old ``[A-Za-z0-9_\\-./]`` charset wrongly refused legal
        names (spaces, ``+``, parens, unicode). This is the only charset gate
        (the control plane checks structure), so it owns the invariants: empty
        is root, ends with '/', never starts with '/', and no control bytes
        (C0 ``\\x00-\\x1f``, DEL, C1 ``\\x7f-\\x9f``).
        """
        import re

        cmds = build_garage_specs(_make_config())
        pattern = cmds["garage_walk_bucket_stats"].params["prefix"].pattern
        assert pattern is not None
        # Real S3 prefixes the old pattern wrongly rejected.
        for good in (
            "",  # bucket root
            "Software Architecture/",  # space
            "Comptia Security+/",  # plus
            "Réseau (prod)/",  # parens + unicode
            "日本語/",  # non-ASCII
            "photos/2026/q2/",  # nested
        ):
            assert re.fullmatch(pattern, good) is not None, (
                f"prefix pattern should accept {good!r}"
            )
        # Structural invariants the agent enforces on its own.
        for bad in (
            "/leading",  # starts with '/'
            "no-trailing-slash",  # missing trailing '/'
            "/",  # bare slash (no first char before it)
            "bad\nname/",  # C0 control (newline)
            "\x00/",  # NUL
            "bad\x7fname/",  # DEL (pattern B excludes \x7f-\x9f)
        ):
            assert re.fullmatch(pattern, bad) is None, (
                f"prefix pattern should reject {bad!r}"
            )

    def test_bucket_allow_has_all_permission_flags(self) -> None:
        cmds = build_garage_specs(_make_config())
        cmd = cmds["garage_bucket_allow"].command
        assert "--read" in cmd
        assert "--write" in cmd
        assert "--owner" in cmd

    def test_bucket_allow_rw_has_correct_flags(self) -> None:
        cmds = build_garage_specs(_make_config())
        cmd = cmds["garage_bucket_allow_rw"].command
        assert "--read" in cmd
        assert "--write" in cmd
        assert "--owner" not in cmd

    def test_bucket_allow_ro_has_correct_flags(self) -> None:
        cmds = build_garage_specs(_make_config())
        cmd = cmds["garage_bucket_allow_ro"].command
        assert "--read" in cmd
        assert "--write" not in cmd
        assert "--owner" not in cmd

    def test_bucket_allow_variants_no_confirmation(self) -> None:
        cmds = build_garage_specs(_make_config())
        for name in (
            "garage_bucket_allow",
            "garage_bucket_allow_rw",
            "garage_bucket_allow_ro",
        ):
            assert cmds[name].requires_confirmation is False, (
                f"{name} should not require confirmation"
            )

    def test_bucket_deny_has_all_permission_flags(self) -> None:
        cmds = build_garage_specs(_make_config())
        deny_cmd = cmds["garage_bucket_deny"].command
        assert "--read" in deny_cmd
        assert "--write" in deny_cmd
        assert "--owner" in deny_cmd

    def test_alias_global_add_command_shape(self) -> None:
        cmds = build_garage_specs(_make_config())
        cmd = cmds["garage_bucket_alias_global_add"].command
        assert cmd[-3:] == ["alias", "{bucket_name}", "{new_alias}"]
        assert "--local" not in cmd
        params = cmds["garage_bucket_alias_global_add"].params
        assert set(params.keys()) == {"bucket_name", "new_alias"}

    def test_alias_global_remove_command_shape(self) -> None:
        cmds = build_garage_specs(_make_config())
        cmd = cmds["garage_bucket_alias_global_remove"].command
        assert cmd[-2:] == ["unalias", "{alias_name}"]
        assert "--local" not in cmd
        params = cmds["garage_bucket_alias_global_remove"].params
        assert set(params.keys()) == {"alias_name"}

    def test_alias_local_add_command_shape(self) -> None:
        cmds = build_garage_specs(_make_config())
        cmd = cmds["garage_bucket_alias_local_add"].command
        assert "alias" in cmd
        assert "--local" in cmd
        local_idx = cmd.index("--local")
        assert cmd[local_idx + 1] == "{key_id}"
        assert cmd[-2:] == ["{bucket_name}", "{new_alias}"]
        params = cmds["garage_bucket_alias_local_add"].params
        assert set(params.keys()) == {"key_id", "bucket_name", "new_alias"}

    def test_alias_local_remove_command_shape(self) -> None:
        cmds = build_garage_specs(_make_config())
        cmd = cmds["garage_bucket_alias_local_remove"].command
        assert "unalias" in cmd
        assert "--local" in cmd
        local_idx = cmd.index("--local")
        assert cmd[local_idx + 1] == "{key_id}"
        assert cmd[-1] == "{alias_name}"
        params = cmds["garage_bucket_alias_local_remove"].params
        assert set(params.keys()) == {"key_id", "alias_name"}


class TestBucketSnapshotSchema:
    """``bucket_snapshot`` is the reap command's ``snapshot`` fed back in."""

    _KEYS = {"old_key_id": "GKold", "new_key_id": "GKnew"}

    def _validate(self, snapshot: Any) -> dict[str, Any]:
        cmd = build_garage_specs(_make_config())["garage_converge_account_key_rotation"]
        return validate_params(cmd, {**self._KEYS, "bucket_snapshot": snapshot})

    def test_accepts_the_reap_shape(self) -> None:
        snapshot = [
            {"id": "ab" * 32, "alias": "vault", "perms": [True, False, True]},
            {"id": "0123456789abcdef", "alias": ""},
        ]
        assert self._validate(snapshot)["bucket_snapshot"] == snapshot

    def test_rejects_anything_but_a_list_of_bucket_records(self) -> None:
        for snapshot, fragment in [
            ({}, "$: expected array, got dict"),
            ("[]", "$: expected array, got str"),
            ([{"alias": "vault"}], "$[0]: missing required key 'id'"),
            ([{"id": "not-hex"}], "$[0].id: does not match pattern"),
            (
                [{"id": "0123456789abcdef", "owner": True}],
                "$[0]: unexpected key 'owner'",
            ),
            (
                [{"id": "0123456789abcdef", "perms": [1, 0, 1]}],
                "$[0].perms[0]: expected boolean",
            ),
        ]:
            with pytest.raises(ParamValidationError) as exc_info:
                self._validate(snapshot)
            assert fragment in str(exc_info.value), str(snapshot)


class TestCorsRulesSchema:
    """``rules`` and ``expected_rules`` carry Garage's rule shape, exactly its keys."""

    _LIVE = '[{"ID": "web", "MaxAgeSeconds": 3600, "AllowedOrigin": ["https://example.com"], "AllowedMethod": ["GET", "PUT"], "AllowedHeader": ["*"], "ExposeHeader": ["ETag"]}]'

    def _validate(self, rules: str, expected: str = "[]") -> dict[str, Any]:
        """The literals are the JSON text the dashboard sends; the socket layer
        has decoded it by the time ``validate_params`` sees the value."""
        cmd = build_garage_specs(_make_config())["garage_bucket_cors_set"]
        return validate_params(
            cmd,
            {
                "bucket_id": "ab" * 8,
                "rules": json.loads(rules),
                "expected_rules": json.loads(expected),
            },
        )

    def test_accepts_the_live_shape_on_both_params(self) -> None:
        merged = self._validate(self._LIVE, self._LIVE)
        assert merged["rules"] == merged["expected_rules"] == json.loads(self._LIVE)
        # Optional lists may be null or absent; [] clears.
        self._validate(
            '[{"AllowedOrigin": ["*"], "AllowedMethod": ["GET"], "ExposeHeader": null, "ID": null}]'
        )
        # `*` is a method to Garage's matcher, and a rule set over S3 may carry it.
        self._validate('[{"AllowedOrigin": ["*"], "AllowedMethod": ["*"]}]')
        self._validate("[]")

    def test_rejects_other_key_spellings_and_missing_required(self) -> None:
        for blob, fragment in [
            (
                '[{"AllowedOrigin": ["*"], "AllowedMethod": ["GET"], "allowedHeaders": ["*"]}]',
                "$[0]: unexpected key 'allowedHeaders'",
            ),
            (
                '[{"AllowedOrigin": ["*"]}]',
                "$[0]: missing required key 'AllowedMethod'",
            ),
            (
                '[{"AllowedMethod": ["GET"]}]',
                "$[0]: missing required key 'AllowedOrigin'",
            ),
            (
                '[{"AllowedOrigin": null, "AllowedMethod": ["GET"]}]',
                "$[0].AllowedOrigin: expected array, got null",
            ),
            (
                '[{"AllowedOrigin": ["*"], "AllowedMethod": ["PATCH"]}]',
                "$[0].AllowedMethod[0]: does not match pattern",
            ),
            (
                '[{"AllowedOrigin": ["*"], "AllowedMethod": ["GET"], "MaxAgeSeconds": -1}]',
                "$[0].MaxAgeSeconds: below min=0",
            ),
            (
                '{"AllowedOrigin": ["*"], "AllowedMethod": ["GET"]}',
                "$: expected array, got dict",
            ),
        ]:
            with pytest.raises(ParamValidationError) as exc_info:
                self._validate(blob)
            assert fragment in str(exc_info.value), blob
        with pytest.raises(ParamValidationError, match="'expected_rules'"):
            self._validate("[]", '[{"AllowedOrigin": ["*"]}]')
