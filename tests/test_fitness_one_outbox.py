"""Function 22 (one owner for outbound frames) catches each drift it exists for."""

from __future__ import annotations

from pathlib import Path

from fitness.one_outbox import check_one_outbox

_IMPORT = "from stormpulse.agent import outbox\n"


def _tree(tmp_path: Path, name: str, source: str) -> Path:
    pkg = tmp_path / "stormpulse"
    (pkg / "agent").mkdir(parents=True, exist_ok=True)
    (pkg / name).write_text(source, encoding="utf-8")
    return pkg


def test_live_agent_is_clean() -> None:
    assert check_one_outbox() == []


def test_a_socket_send_fails_naming_the_line(tmp_path: Path) -> None:
    root = _tree(tmp_path, "mod.py", "async def f(ws, e):\n    await ws.send(e)\n")
    assert check_one_outbox(root) == [
        "stormpulse/mod.py:2 calls .send( outside the outbox: "
        "use outbox.send(ws, envelope)"
    ]


def test_a_renamed_socket_fails(tmp_path: Path) -> None:
    root = _tree(tmp_path, "mod.py", "async def f(conn, e):\n    await conn.send(e)\n")
    assert len(check_one_outbox(root)) == 1


def test_a_socket_held_on_an_object_fails(tmp_path: Path) -> None:
    source = "async def f(self, e):\n    await self.ws.send(e)\n"
    assert len(check_one_outbox(_tree(tmp_path, "mod.py", source))) == 1


def test_a_send_in_a_subpackage_fails_naming_its_path(tmp_path: Path) -> None:
    root = _tree(
        tmp_path, "agent/mod.py", "async def f(ws, e):\n    await ws.send(e)\n"
    )
    assert check_one_outbox(root) == [
        "stormpulse/agent/mod.py:2 calls .send( outside the outbox: "
        "use outbox.send(ws, envelope)"
    ]


def test_outbox_send_passes(tmp_path: Path) -> None:
    source = _IMPORT + "async def f(ws, e):\n    await outbox.send(ws, e)\n"
    assert check_one_outbox(_tree(tmp_path, "mod.py", source)) == []


def test_importing_the_outbox_does_not_excuse_a_socket_send(tmp_path: Path) -> None:
    source = _IMPORT + "async def f(ws, e):\n    await ws.send(e)\n"
    assert len(check_one_outbox(_tree(tmp_path, "mod.py", source))) == 1


def test_a_socket_named_outbox_fails_without_the_import(tmp_path: Path) -> None:
    send = "async def f(outbox, e):\n    await outbox.send(e)\n"
    assert len(check_one_outbox(_tree(tmp_path, "mod.py", send))) == 1
    aliased = "from stormpulse.agent import outbox as box\n" + send
    assert len(check_one_outbox(_tree(tmp_path, "mod.py", aliased))) == 1
    foreign = "from elsewhere import outbox\n" + send
    assert len(check_one_outbox(_tree(tmp_path, "mod.py", foreign))) == 1


def test_the_owner_is_excluded_by_path(tmp_path: Path) -> None:
    source = "async def send(ws, e):\n    await ws.send(e.to_json())\n"
    assert check_one_outbox(_tree(tmp_path, "agent/outbox.py", source)) == []
    assert len(check_one_outbox(_tree(tmp_path, "outbox.py", source))) == 1
