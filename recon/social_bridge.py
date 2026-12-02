"""Read-only bridges to mcporter (Exa), @jackwener/opencli, twitter-cli, and openserp."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
from typing import Any

from core.env import BIN_DIR, CONFIG_DIR, SRC_ROOT, VENV_DIR, find_mcporter_js, find_node, find_opencli_js
from core.net_guard import scrub_credentials
from core.subproc import BoundedSubprocessError, run_bounded


def _node_env() -> dict[str, str]:
    # Pass minimal required env variables rather than exposing ambient credentials blindly.
    keep_keys = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP", "USERPROFILE", "HOME")
    env = {k: os.environ[k] for k in keep_keys if k in os.environ}
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    cfg = CONFIG_DIR / "mcporter.json"
    if cfg.is_file():
        env["MCPORTER_CONFIG"] = str(cfg)
    return env


def run_mcporter(args: list[str], *, timeout: float = 25.0) -> dict[str, Any]:
    node = find_node()
    js = find_mcporter_js()
    if not node or not js:
        return {"ok": False, "error": "mcporter or node not found"}
    try:
        rc, out_b, err_b = run_bounded([node, js, *args], env=_node_env(), timeout=timeout)
        txt = scrub_credentials(out_b.decode("utf-8", "replace").strip())
        err = scrub_credentials(err_b.decode("utf-8", "replace").strip())
        try:
            data = json.loads(txt)
        except ValueError:
            data = txt
        return {"ok": rc == 0, "returncode": rc, "data": data, "stderr": err[:500]}
    except BoundedSubprocessError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.kind}: {exc}")}


def _opencli_env() -> dict[str, str]:
    env = _node_env()
    for k in ("LOCALAPPDATA", "APPDATA"):
        if k in os.environ:
            env[k] = os.environ[k]
    for k, v in os.environ.items():
        if k.startswith("WSC_OPENCLI_"):
            env[k] = v
    return env


def run_opencli(args: list[str], *, timeout: float = 45.0) -> dict[str, Any]:
    py_exe = str(VENV_DIR / "Scripts" / "python.exe")
    wrapper = str(SRC_ROOT / "scripts" / "opencli_wrapper.py")
    if not Path(py_exe).is_file() or not Path(wrapper).is_file():
        return {"ok": False, "error": "opencli wrapper or venv python not found"}
    try:
        rc, out_b, err_b = run_bounded([py_exe, wrapper, *args], env=_opencli_env(), timeout=timeout)
        return {
            "ok": rc == 0,
            "returncode": rc,
            "stdout": scrub_credentials(out_b.decode("utf-8", "replace").strip())[:20000],
            "stderr": scrub_credentials(err_b.decode("utf-8", "replace").strip())[:500],
        }
    except BoundedSubprocessError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.kind}: {exc}")}


def run_twitter(args: list[str], *, timeout: float = 25.0) -> dict[str, Any]:
    py_exe = str(VENV_DIR / "Scripts" / "python.exe")
    wrapper = str(SRC_ROOT / "scripts" / "twitter_wrapper.py")
    if not Path(py_exe).is_file() or not Path(wrapper).is_file():
        return {"ok": False, "error": "twitter wrapper or venv python not found"}
    try:
        rc, out_b, err_b = run_bounded([py_exe, wrapper, *args], timeout=timeout)
        txt = scrub_credentials(out_b.decode("utf-8", "replace").strip())
        err = scrub_credentials(err_b.decode("utf-8", "replace").strip())
        try:
            data = json.loads(txt)
        except ValueError:
            data = txt
        return {"ok": rc == 0, "returncode": rc, "data": data, "stderr": err[:500]}
    except BoundedSubprocessError as exc:
        return {"ok": False, "error": scrub_credentials(f"{exc.kind}: {exc}")}


def _first_existing_exe(names: tuple[tuple[str, str, str], ...]) -> dict[str, str | None]:
    """Resolve CLI executables or wrappers across PATH and BIN_DIR."""
    scripts_dir = Path(__import__("sys").executable).resolve().parent
    resolved: dict[str, str | None] = {}
    for key, cmd, fallback in names:
        candidate = shutil.which(cmd) or str(scripts_dir / fallback if cmd == "twitter" else BIN_DIR / fallback)
        resolved[key] = candidate if candidate and Path(candidate).is_file() else None
    return resolved


def bridge_status() -> dict[str, Any]:
    from core.env import (
        find_agent_browser_js,
        find_context7_js,
        find_defuddle_js,
        find_open_websearch_js,
    )

    node = find_node()
    node_entries = {
        "mcporter": find_mcporter_js(),
        "opencli": find_opencli_js(),
        "defuddle": find_defuddle_js(),
        "open_websearch": find_open_websearch_js(),
        "agent_browser": find_agent_browser_js(),
        "context7": find_context7_js(),
    }
    exe_paths = _first_existing_exe((
        ("twitter_cli", "twitter", "twitter.exe"),
        ("openserp", "openserp", "openserp.exe"),
        ("ddgs_cli", "ddgs", "ddgs.exe"),
        ("pinchtab_cli", "pinchtab", "pinchtab.exe"),
        ("github_mcp_exe", "github-mcp-server", "github-mcp-server.exe"),
        ("bili_cli", "bili", "bili.exe"),
        ("boss_cli", "boss", "boss.exe"),
        ("xhs_cli", "xhs", "xhs.exe"),
    ))
    wrapper_cmds = {
        key: str(BIN_DIR / fname) if (BIN_DIR / fname).is_file() else None
        for key, fname in (
            ("douyin_cmd", "douyin.cmd"),
            ("zhihu_cmd", "zhihu.cmd"),
            ("weibo_cmd", "weibo.cmd"),
            ("tiktok_cmd", "tiktok.cmd"),
            ("github_mcp_cmd", "github-mcp.cmd"),
            ("context7_cmd", "context7.cmd"),
            ("deepwiki_mcp_cmd", "deepwiki-mcp.cmd"),
        )
    }
    return {
        "node": node,
        **{k: v if v and Path(v).is_file() else None for k, v in node_entries.items()},
        **exe_paths,
        **wrapper_cmds,
    }
