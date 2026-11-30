"""Validation patterns and param factories shared by the garage command specs.

Declaring a validated param in one place is the security win: a wrong-pattern
bucket name is unconstructable rather than a copy that drifted.
"""

from __future__ import annotations

from stormpulse.config import ParamDef

# S3-strict bucket name, as Garage's bucket-create validator enforces:
# 3-63 chars, lowercase alphanumeric + hyphens, alphanumeric at both ends.
# No underscores at all (see provision_bucket.py's throwaway-alias comment).
BUCKET_NAME_PATTERN = r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]"
# A bucket that already exists may have been made over S3. This is the length,
# alphabet and ends of Garage's own is_valid_bucket_name, dots included; what
# Garage refuses beyond that (an IP address, xn--, -s3alias) cannot exist.
EXISTING_BUCKET_NAME_PATTERN = r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]"
# Garage bucket UUID: full form is 64 hex, the CLI also accepts a 16-char
# prefix. The dashboard sends the full form from garage_state. Match both.
BUCKET_ID_PATTERN = r"[a-f0-9]{16,64}"
# Key names are not S3-bucket-shaped; Garage allows underscores and mixed case.
KEY_NAME_PATTERN = r"[a-zA-Z0-9_][a-zA-Z0-9_-]*"
KEY_ID_PATTERN = r"[a-zA-Z0-9]+"
DOCUMENT_PATTERN = r"[a-zA-Z0-9._/-]+"


# ----- Param factories for the high-frequency, always-required shapes -----
# Declared once so the pattern cannot drift across sites. One-off params stay
# inline as ParamDef, showing pattern and default at the spec site.


def bucket_name_param(description: str) -> ParamDef:
    """A required S3-strict bucket-name / global-alias param."""
    return ParamDef(
        placeholder="bucket_name",
        default=None,
        pattern=BUCKET_NAME_PATTERN,
        description=description,
    )


def key_id_param(description: str) -> ParamDef:
    """A required Garage access-key id param."""
    return ParamDef(
        placeholder="key_id",
        default=None,
        pattern=KEY_ID_PATTERN,
        description=description,
    )


def bucket_id_param(description: str) -> ParamDef:
    """A required Garage bucket UUID param (16 or 64 hex chars)."""
    return ParamDef(
        placeholder="bucket_id",
        default=None,
        pattern=BUCKET_ID_PATTERN,
        description=description,
    )


def existing_bucket_name_param(description: str) -> ParamDef:
    """A required param naming a bucket that already exists: dots allowed."""
    return ParamDef(
        placeholder="bucket_name",
        default=None,
        pattern=EXISTING_BUCKET_NAME_PATTERN,
        description=description,
    )


def local_alias_param(description: str) -> ParamDef:
    """A required local-alias param: an existing bucket's name, key-scoped."""
    return ParamDef(
        placeholder="local_alias",
        default=None,
        pattern=EXISTING_BUCKET_NAME_PATTERN,
        description=description,
    )


def s3_credential_params(access_key_description: str) -> dict[str, ParamDef]:
    """The S3 endpoint + SigV4 credential quartet shared by clear and walk."""
    return {
        "s3_endpoint": ParamDef(
            placeholder="s3_endpoint",
            default=None,
            pattern=r"^https?://[a-zA-Z0-9.-]+(:[0-9]+)?$",
            description="Garage S3 endpoint URL (no path/query)",
        ),
        "region": ParamDef(
            placeholder="region",
            default=None,
            pattern=r"[a-zA-Z0-9_-]+",
            description="S3 region for SigV4 signing",
        ),
        "access_key_id": ParamDef(
            placeholder="access_key_id",
            default=None,
            pattern=KEY_ID_PATTERN,
            description=access_key_description,
        ),
        "secret_access_key": ParamDef(
            placeholder="secret_access_key",
            default=None,
            pattern=r".+",
            description="Customer S3 secret. Held in agent process memory only for the job's lifetime.",
            secret=True,
        ),
    }
