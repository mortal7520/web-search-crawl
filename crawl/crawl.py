"""Thin CLI shim keeping `crawl.cmd` wired to WebSearchCrawl v4.0 (`wsc.cli`)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from wsc.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
