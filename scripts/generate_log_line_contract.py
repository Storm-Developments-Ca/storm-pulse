"""Write ``log-line-contract.json`` from the declared log-line shapes.

Run `make log-line-contract` after changing a parser; another repo vendors the
output. Kept out of ``wire-contract.json``, whose digest gates a destructive-sweep
refusal. Always exits 0: the test suite owns the drift check.
"""

from __future__ import annotations

import sys
from pathlib import Path

from stormpulse.logging.wire_shape import render_log_line_contract

LOG_LINE_CONTRACT_PATH = (
    Path(__file__).resolve().parent.parent / "log-line-contract.json"
)


def main() -> int:
    rendered = render_log_line_contract()
    previous = (
        LOG_LINE_CONTRACT_PATH.read_text(encoding="utf-8")
        if LOG_LINE_CONTRACT_PATH.is_file()
        else None
    )
    if previous == rendered:
        print(f"{LOG_LINE_CONTRACT_PATH.name} is up to date.", file=sys.stderr)
        return 0

    LOG_LINE_CONTRACT_PATH.write_text(rendered, encoding="utf-8")
    verb = "Wrote" if previous is None else "Updated"
    print(
        f"{verb} {LOG_LINE_CONTRACT_PATH.name}. Review the diff: it is a change "
        "to a published contract, and a consumer in another repo asserts "
        "against it.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
