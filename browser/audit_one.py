#!/usr/bin/env python3
"""Isolated single-engine consistency audit (avoids asyncio loop cross-contamination)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_HERE_NORM = os.path.normcase(os.path.abspath(os.path.dirname(__file__)))
_ROOT_STR = str(ROOT)
sys.path[:] = [_ROOT_STR] + [
    p for p in sys.path
    if os.path.normcase(os.path.abspath(p or ".")) != _HERE_NORM and p != _ROOT_STR
]

from browser.browser_layer import consistency_report, launch  # noqa: E402
from core.env import ensure_utf8_stdio  # noqa: E402
from core.net_guard import install_playwright_route_guard, scrub_credentials, validate_public_url  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    args = argv if argv is not None else sys.argv[1:]
    eng = args[0] if len(args) > 0 else "best"
    url = args[1] if len(args) > 1 else "https://example.com/"
    proxy = args[2] if len(args) > 2 and args[2] != "-" else None

    try:
        safe_url, _ = validate_public_url(url, allow_private=False)
        b = launch(eng, proxy=proxy, headless=True, profile=f"audit-{eng}", fresh=True)
        try:
            pg = b.new_page()
            try:
                install_playwright_route_guard(pg, allow_private=False)
                pg.goto(safe_url, wait_until="domcontentloaded", timeout=70000)
                pg.wait_for_timeout(2500)
                validate_public_url(str(pg.url or safe_url), allow_private=False)
                rep = consistency_report(pg)
                print(json.dumps(rep, ensure_ascii=False, indent=2))
            finally:
                pg.close()
        finally:
            b.close()
        return 0
    except Exception as exc:
        print(json.dumps({"error": scrub_credentials(f"{type(exc).__name__}: {str(exc)[:200]}")}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
