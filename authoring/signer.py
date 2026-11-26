"""Signs integration packages for the agent's public-key-only trust store.

Digest, payload, manifest and signature bytes all come from the agent's own
``stormpulse.integrations.external`` functions: a copy would drift and sign
bytes the agent rejects. Stdlib and ``cryptography`` only (CORE-001).
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from stormpulse.integrations.external import digest as d
from stormpulse.integrations.external import layout, manifest, trust
from stormpulse.integrations.external.model import DetachedSignatureV1


class SigningError(Exception):
    """Bad manifest, key mismatch, or an already-signed tree."""


def generate_private_key() -> Ed25519PrivateKey:
    """A fresh Ed25519 signing key."""
    return Ed25519PrivateKey.generate()


def load_private_key(pem: bytes) -> Ed25519PrivateKey:
    """Load an Ed25519 private key from unencrypted PEM."""
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except ValueError as exc:
        raise SigningError(f"unreadable PEM private key: {exc}") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise SigningError("key is not an Ed25519 private key")
    return key


def private_pem(private_key: Ed25519PrivateKey) -> bytes:
    """Serialize a private key to unencrypted PKCS8 PEM."""
    return private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def public_pem(private_key: Ed25519PrivateKey) -> bytes:
    """The public half as PEM, for ``stormpulse integration publisher add``."""
    return private_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def fingerprint_of(public_key: Ed25519PublicKey) -> str:
    """``sha256:`` plus SHA-256 of the raw key, derived as the agent's trust store does."""
    raw = public_key.public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def sign_tree(source: Path, private_key: Ed25519PrivateKey) -> DetachedSignatureV1:
    """Digest ``source`` and sign its payload.

    Refuses a manifest naming another publisher: operators approve keys, not packages.
    """
    scan = d.scan_and_hash(source)
    if scan.manifest_bytes is None:
        raise SigningError(f"no {d.MANIFEST_NAME} at the package root")
    parsed = manifest.parse_manifest(scan.manifest_bytes)
    fingerprint = fingerprint_of(private_key.public_key())
    if parsed.publisher_fingerprint != fingerprint:
        raise SigningError(
            f"manifest declares publisher {parsed.publisher_fingerprint} but the "
            f"signing key is {fingerprint}"
        )
    payload = trust.signed_payload(
        scan.package_digest, parsed.integration_id, parsed.version
    )
    signature_bytes = private_key.sign(payload)
    return DetachedSignatureV1(
        publisher_fingerprint=fingerprint,
        package_digest=scan.package_digest,
        signature_b64=base64.b64encode(signature_bytes).decode("ascii"),
    )


def signature_bytes(signature: DetachedSignatureV1) -> bytes:
    """The ``.sig`` file bytes, in the agent's canonical JSON and field names."""
    return layout.canonical_json(dataclasses.asdict(signature))


def write_signed_package(
    source: Path, dest: Path, private_key: Ed25519PrivateKey
) -> Path:
    """Copy unsigned ``source`` to ``dest`` with a detached signature beside it."""
    if (source / d.SIGNATURE_NAME).exists():
        raise SigningError(
            f"{d.SIGNATURE_NAME} already present in source; sign an unsigned tree"
        )
    signature = sign_tree(source, private_key)
    d.copy_tree(source, dest)
    layout.atomic_write(dest / d.SIGNATURE_NAME, signature_bytes(signature))
    return dest
