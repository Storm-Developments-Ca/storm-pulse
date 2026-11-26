"""Deriving a deploy subject from a unit file (CORE-009 decision 11).

Framework, imports ``sdk`` only: authoring config is the wizard's job. The unit
file declares where its thing lives, so "found outside the root" is by the
node's own account (decision 5), not a typed guess. Pure: takes ``systemctl
show`` text, returns data.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from stormpulse.sdk import SdkDeploySubject

# Properties the derivation reads. Asked for by name so the parse is a fixed
# shape rather than whatever systemd's default output happens to include.
UNIT_PROPERTIES = ("FragmentPath", "WorkingDirectory", "ExecStart")


def parse_unit_properties(text: str) -> dict[str, str]:
    """``systemctl show`` key=value output into a plain mapping.

    Values may contain '=' (``ExecStart`` routinely does), so only the first
    separator splits. An absent property yields no key rather than an empty
    one, so a caller can tell "systemd said nothing" from "systemd said empty".
    """
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip():
            out[key.strip()] = value.strip()
    return out


def executable_path(exec_start: str) -> Path | None:
    """The absolute binary out of an ``ExecStart`` value, if there is one.

    systemd renders this two ways: the bare command line on a plain unit, and a
    ``{ path=/x ; argv[]=... }`` structure on others. Both are handled, and a
    relative or prefixed path (``-``, ``@``, ``!``) yields None rather than a
    guess: a wrong root would send the probe looking somewhere else entirely
    and report a confident absence about the wrong directory.
    """
    text = exec_start.strip()
    if not text:
        return None
    if "path=" in text:
        text = text.split("path=", 1)[1].split(";", 1)[0].strip()
    else:
        try:
            parts = shlex.split(text)
        except ValueError:
            return None
        if not parts:
            return None
        text = parts[0]
    text = text.lstrip("-@!+")
    if not text.startswith("/"):
        return None
    return Path(text)


def derive_subject(
    unit: str,
    properties: dict[str, str],
    search_roots: tuple[str, ...],
) -> SdkDeploySubject | None:
    """Propose a subject for ``unit``, or None when the unit does not say.

    ``expected_root`` is ``WorkingDirectory``, else ``ExecStart``'s directory.
    None on silence: an invented root probes cleanly where nothing was
    installed, which looks like working. ``search_roots`` is the operator's.
    """
    subject = unit.rsplit(".", 1)[0] if "." in unit else unit
    if not subject:
        return None

    root: Path | None = None
    working = properties.get("WorkingDirectory", "").strip()
    if working.startswith("/"):
        root = Path(working)
    else:
        binary = executable_path(properties.get("ExecStart", ""))
        if binary is not None:
            root = binary.parent

    # `/` is never an expected_root from either property: it would aim the
    # bounded walk at everything, the search decision 4 refuses.
    if root is None or root == Path("/"):
        return None

    # config.py requires expected_root inside a search root, so a root outside
    # all of them is dropped rather than written into a file that will not parse.
    if not any(root == Path(r) or Path(r) in root.parents for r in search_roots):
        return None

    return SdkDeploySubject(
        subject=subject,
        units=(unit,),
        expected_root=str(root),
        search_roots=tuple(search_roots),
    )
