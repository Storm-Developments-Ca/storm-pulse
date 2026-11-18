"""Function 22: one owner for outbound frames.

No ``.send(`` attribute call in stormpulse/ outside the outbox module, whatever
the receiver is named, so every frame leaves through ``outbox.send``. The owner
is excluded by path; elsewhere only ``outbox.send`` on the imported module passes.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "stormpulse"
OWNER = Path("stormpulse/agent/outbox.py")


def check_one_outbox(root: Path = ROOT) -> list[str]:
    """Return violation strings; empty list means clean."""
    violations: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parent)
        if rel == OWNER:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        violations.extend(
            f"{rel}:{lineno} calls .send( outside the outbox: "
            "use outbox.send(ws, envelope)"
            for lineno in _stray_sends(tree)
        )
    return violations


def _stray_sends(tree: ast.Module) -> list[int]:
    imported = _imports_outbox(tree)
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "send"
        and not (imported and _named_outbox(node.func.value))
    ]


def _imports_outbox(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "stormpulse.agent"
        and any(a.name == "outbox" and a.asname is None for a in node.names)
        for node in tree.body
    )


def _named_outbox(receiver: ast.expr) -> bool:
    return isinstance(receiver, ast.Name) and receiver.id == "outbox"
