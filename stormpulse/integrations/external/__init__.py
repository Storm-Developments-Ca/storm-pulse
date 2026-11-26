"""External integration loader (CORE-007).

Inspection, publisher trust, package identity, immutable install and
diagnostics for operator-sealed integrations. Only ``loader.py`` executes
package code. Framework layer (CORE-000): stdlib plus ``cryptography``.
"""

from __future__ import annotations

from stormpulse.integrations.external.doctor import doctor_packages
from stormpulse.integrations.external.inspection import inspect_package
from stormpulse.integrations.external.install import install_package
from stormpulse.integrations.external.ledger import list_receipts
from stormpulse.integrations.external.trust import (
    add_publisher,
    list_publishers,
    revoke_publisher,
)

__all__ = [
    "add_publisher",
    "doctor_packages",
    "inspect_package",
    "install_package",
    "list_publishers",
    "list_receipts",
    "revoke_publisher",
]
