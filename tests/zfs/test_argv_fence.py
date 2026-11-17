"""CORE-013 d6: zpool runs two verbs, ``status`` and ``version``, and no other.
Pinned twice: every argv the package can build, and the source, so a second
builder or a second subprocess call cannot sneak in beside the fenced one."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import stormpulse.zfs
from stormpulse.zfs.config import parse_zfs_config
from stormpulse.zfs.zpool import VERBS, zpool_argv

_ALLOWED = {"status", "version"}
_PACKAGE = Path(stormpulse.zfs.__file__).parent


def test_every_argv_starts_with_the_binary_and_an_allowed_verb() -> None:
    config = parse_zfs_config({"enabled": True, "zpool_binary": "/opt/zfs/zpool"})
    argvs = [zpool_argv(config, verb) for verb in VERBS]
    assert {argv[1] for argv in argvs} == _ALLOWED
    for argv in argvs:
        assert argv[0] == "/opt/zfs/zpool"
        assert argv[1] in _ALLOWED


def test_status_argv_asks_for_integer_json() -> None:
    argv = zpool_argv(parse_zfs_config({"enabled": True}), "status")
    assert argv == ["/usr/sbin/zpool", "status", "-j", "--json-int"]


def test_an_unlisted_verb_cannot_be_built() -> None:
    with pytest.raises(KeyError):
        zpool_argv(parse_zfs_config({"enabled": True}), "clear")  # type: ignore[arg-type]


_SPAWNERS = {"run", "Popen", "call", "check_call", "check_output"}


def _spawns(tree: ast.Module) -> list[ast.Call]:
    """Every ``subprocess.<spawner>(...)`` call in one module."""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _SPAWNERS
        and getattr(node.func.value, "id", "") == "subprocess"
    ]


def test_one_builder_one_spawn_and_the_spawn_takes_its_argv() -> None:
    trees = {
        p.name: ast.parse(p.read_text(encoding="utf-8"))
        for p in sorted(_PACKAGE.rglob("*.py"))
    }
    builders = [
        node.name
        for tree in trees.values()
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name.endswith("_argv")
    ]
    assert builders == ["zpool_argv"]
    spawns = {name: len(_spawns(tree)) for name, tree in trees.items() if _spawns(tree)}
    assert spawns == {"zpool.py": 1}
    (spawn,) = _spawns(trees["zpool.py"])
    argv = spawn.args[0]
    assert isinstance(argv, ast.Call) and getattr(argv.func, "id", "") == "zpool_argv"
