"""Thin `agent-reach` CLI delegating search/read/doctor directly to `wsc`."""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = str(Path(__file__).resolve().parents[3])
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from wsc.cli import main as wsc_main


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "read":
        args[0] = "fetch"
    return wsc_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
