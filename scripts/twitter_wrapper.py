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

from wsc.config import VENV_DIR, ensure_utf8_stdio  # noqa: E402


def _build_env() -> dict[str, str]:
    env = dict(os.environ)
    if env.get("TWITTER_AUTH_TOKEN") and env.get("TWITTER_CT0"):
        return env
    cfg_path = Path.home() / ".agent-reach" / "config.yaml"
    if cfg_path.is_file():
        with contextlib.suppress(Exception):
            import yaml

            data = yaml.safe_load(cfg_path.read_text(encoding="utf-8", errors="replace")) or {}
            if isinstance(data, dict):
                if tok := str(data.get("twitter_auth_token") or "").strip():
                    env.setdefault("TWITTER_AUTH_TOKEN", tok)
                if ct0 := str(data.get("twitter_ct0") or "").strip():
                    env.setdefault("TWITTER_CT0", ct0)
    return env


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    args = sys.argv[1:] if argv is None else argv
    twitter_exe = VENV_DIR / ("Scripts" if os.name == "nt" else "bin") / ("twitter.exe" if os.name == "nt" else "twitter")
    proc = subprocess.run([str(twitter_exe), *args], env=_build_env())
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
