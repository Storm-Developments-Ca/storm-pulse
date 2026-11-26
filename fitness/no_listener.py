"""Function 10: the agent never listens on a port.

A published claim, so it holds by mechanism. Refuses server-side socket calls
(``bind``, ``listen``, ``serve_forever``, ``create_server``, ...) matched by
attribute name on any receiver, and imports of accept-only modules. Blunt on
purpose: an ordinary ``bind`` goes in the baseline file.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "stormpulse"

# Attribute names that only appear when something is accepting connections.
LISTENING_CALLS = frozenset(
    {
        "bind",
        "listen",
        "serve_forever",
        "create_server",
        "start_server",
        "create_unix_server",
    }
)

# Modules that exist to accept connections. An import is enough to fail:
# there is no legitimate reason for the agent to hold one.
LISTENING_MODULES = frozenset(
    {
        "socketserver",
        "http.server",
        "wsgiref",
        "xmlrpc.server",
    }
)


def _module_violation(node: ast.AST, rel: Path) -> str | None:
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name in LISTENING_MODULES:
                return f"{rel}:{node.lineno} imports {alias.name}"
    if isinstance(node, ast.ImportFrom) and node.module in LISTENING_MODULES:
        return f"{rel}:{node.lineno} imports from {node.module}"
    return None


def check_no_listener() -> list[str]:
    """Return violation strings; empty list means clean."""
    violations: list[str] = []
    for path in sorted(ROOT.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        rel = path.relative_to(ROOT.parent)
        for node in ast.walk(tree):
            found = _module_violation(node, rel)
            if found is not None:
                violations.append(found)
                continue
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else (func.id if isinstance(func, ast.Name) else None)
            )
            if name in LISTENING_CALLS:
                violations.append(
                    f"{rel}:{node.lineno} calls {name}(), which accepts connections"
                )
    return violations
