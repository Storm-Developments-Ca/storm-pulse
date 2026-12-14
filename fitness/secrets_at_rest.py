"""Function 23: secrets never at rest (CORE-017 d5). A log call or file write in
stormpulse/ fails when an argument names a secret-bearing value: a name or key
like ``secret`` or ``token``, or a whole answer (``payload``, ``envelope``,
``result``, ``params``) bare or serialized; ``payload.command`` names one field."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "stormpulse"

# A location (``admin_token_file``) names where a secret lives, not the secret.
SECRET = re.compile(
    r"^(?!.*_(?:file|path|dir)$).*(?:secret|password|passphrase|private_key|token|credential)",
    re.IGNORECASE,
)
WHOLE = re.compile(
    r"(?:payload|envelope|answer|result|params|stdout)s?$", re.IGNORECASE
)
LOGGERS = ("log", "logger", "logging")
LOG_LEVELS = frozenset(
    {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
)
WRITES = frozenset(
    {"write_text", "write_bytes", "write", "writelines", "dump"}
    | {"atomic_write", "atomic_write_bytes", "atomic_write_or_remove"}
)
SERIALIZERS = frozenset(
    {"to_json", "to_dict", "asdict", "dumps", "repr", "str", "vars", "canonical_json"}
)
TERMINALS = frozenset({"stdout", "stderr"})


def check_secrets_at_rest(root: Path = ROOT) -> list[str]:
    """Return violation strings; empty list means clean."""
    violations: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parent)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        violations.extend(
            f"{rel}:{lineno} {sink} names {named!r}: a secret is delivered, "
            "never logged or written to disk"
            for lineno, sink, named in _leaks(tree)
        )
    return violations


def _leaks(tree: ast.Module) -> Iterator[tuple[int, str, str]]:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        sink = _sink(node.func)
        if sink is None:
            continue
        for arg in [*node.args, *(k.value for k in node.keywords)]:
            named = _secret_in(arg) or _whole(arg)
            if named:
                yield node.lineno, sink, named
                break


def _sink(func: ast.expr) -> str | None:
    """``log`` for a level call on a logger-named receiver, ``write`` for a file write."""
    name = _ident(func)
    if isinstance(func, ast.Attribute) and name in LOG_LEVELS:
        receiver = _ident(func.value)
        named_a_logger = receiver and receiver.lower().endswith(LOGGERS)
        return "log" if named_a_logger else None
    if name not in WRITES:
        return None
    # A terminal is not at rest: ``sys.stdout.write`` prints, it stores nothing.
    if isinstance(func, ast.Attribute) and _ident(func.value) in TERMINALS:
        return None
    return "write"


def _secret_in(arg: ast.expr) -> str | None:
    """The first secret-shaped identifier, subscript key or ``.get`` key in ``arg``."""
    for node in ast.walk(arg):
        for name in _names(node):
            if SECRET.search(name):
                return name
    return None


def _names(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Name | ast.Attribute):
        yield _ident(node) or ""
    elif isinstance(node, ast.Subscript):
        yield from _str_constant(node.slice)
    elif isinstance(node, ast.Call) and _ident(node.func) == "get" and node.args:
        yield from _str_constant(node.args[0])


def _str_constant(node: ast.expr) -> Iterator[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value


def _whole(arg: ast.expr) -> str | None:
    """A whole answer passed bare, in an f-string, or through a serializer."""
    if isinstance(arg, ast.JoinedStr):
        parts = [p.value for p in arg.values if isinstance(p, ast.FormattedValue)]
        return _first_whole(parts)
    if isinstance(arg, ast.Call):
        if _ident(arg.func) not in SERIALIZERS:
            return None
        inner = list(arg.args)
        if isinstance(arg.func, ast.Attribute):
            inner.append(arg.func.value)  # ``envelope.to_json()``
        return _first_whole(inner)
    name = _ident(arg)
    return name if name and WHOLE.search(name) else None


def _first_whole(args: list[ast.expr]) -> str | None:
    return next((n for a in args if (n := _whole(a))), None)


def _ident(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None
