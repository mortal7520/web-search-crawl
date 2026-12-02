#!/usr/bin/env python3
"""Wrapper for twitter-cli that injects saved Agent-Reach X credentials when absent."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AR_ROOT = ROOT / "search" / "agent-reach"
for p in (str(ROOT), str(AR_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from core.env import VENV_DIR, ensure_utf8_stdio  # noqa: E402


def _build_env() -> dict[str, str]:
    env = dict(os.environ)
    with contextlib.suppress(Exception):
        from agent_reach.channels.twitter import twitter_cli_child_env
        from agent_reach.config import Config

        env.update(twitter_cli_child_env(Config()))
    return env


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    args = sys.argv[1:] if argv is None else argv
    twitter_exe = VENV_DIR / "Scripts" / "twitter.exe"
    proc = subprocess.run([str(twitter_exe), *args], env=_build_env())
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
