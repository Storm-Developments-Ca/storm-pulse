"""Release-side signing for private integrations (CORE-007).

Kept outside ``stormpulse/`` so no private key ever ships in the agent wheel
(Fitness Function 14). Sign a package with ``python -m authoring sign``.
"""

from __future__ import annotations

from authoring.signer import (
    SigningError,
    fingerprint_of,
    generate_private_key,
    load_private_key,
    private_pem,
    public_pem,
    sign_tree,
    signature_bytes,
    write_signed_package,
)

__all__ = [
    "SigningError",
    "fingerprint_of",
    "generate_private_key",
    "load_private_key",
    "private_pem",
    "public_pem",
    "sign_tree",
    "signature_bytes",
    "write_signed_package",
]
