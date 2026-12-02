#!/usr/bin/env python3
"""Generate uniform Windows .cmd CLI wrappers under D:\\Apps\\WebSearchCrawl\\bin."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.env import (
    APP_ROOT,
    BIN_DIR,
    BROWSERS_DIR,
    CACHE_DIR,
    CONFIG_DIR,
    SRC_ROOT,
    STATE_DIR,
    VENV_DIR,
    find_agent_browser_js,
    find_anymd_js,
    find_context7_js,
    find_defuddle_js,
    find_ffmpeg,
    find_mcporter_js,
    find_node,
    find_open_websearch_js,
)


def _wrapper_text(exec_line: str) -> str:
    py_scripts = VENV_DIR / "Scripts"
    defaults = [
        ("PLAYWRIGHT_BROWSERS_PATH", str(BROWSERS_DIR / "playwright")),
        ("PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD", "1"),
        ("AGENT_REACH_STATE_DIR", str(STATE_DIR / "agent-reach-platforms")),
        ("MCPORTER_CONFIG", str(CONFIG_DIR / "mcporter.json")),
        ("PINCHTAB_CONFIG", str(CONFIG_DIR / "pinchtab.json")),
        ("BROWSER_LAYER_HOME", str(CACHE_DIR / "browser-layer")),
        ("CLOAKBROWSER_CACHE_DIR", str(BROWSERS_DIR / "cloakbrowser")),
        ("UV_CACHE_DIR", str(CACHE_DIR / "uv")),
        ("WSC_APP_ROOT", str(APP_ROOT)),
        ("WSC_SRC_ROOT", str(SRC_ROOT)),
    ]
    lines = [
        "@echo off",
        "setlocal",
        'set "PYTHONUTF8=1"',
        'set "PYTHONIOENCODING=utf-8"',
    ]
    for k, v in defaults:
        lines.append(f'if not defined {k} set "{k}={v}"')
    path_parts = [str(BIN_DIR), str(py_scripts)]
    ffmpeg_exe = find_ffmpeg()
    if ffmpeg_exe:
        ffmpeg_dir = str(Path(ffmpeg_exe).resolve().parent)
        if ffmpeg_dir not in path_parts:
            path_parts.append(ffmpeg_dir)
    lines.append(f'set "PATH={";".join(path_parts)};%PATH%"')
    lines.append(exec_line)
    lines.append("exit /b %ERRORLEVEL%")
    return "\r\n".join(lines) + "\r\n"


def install_wrappers() -> list[str]:
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (CONFIG_DIR / "src_root.txt").write_text(str(SRC_ROOT), encoding="utf-8")
    py_exe = VENV_DIR / "Scripts" / "python.exe"
    py_scripts = VENV_DIR / "Scripts"
    node_exe = Path(find_node() or r"C:\Program Files\nodejs\node.exe")
    uvx_exe = shutil.which("uvx") or "uvx"

    opencli_wrapper = SRC_ROOT / "scripts" / "opencli_wrapper.py"
    defuddle_entry = find_defuddle_js() or (
        APP_ROOT / "node-tools" / "node_modules" / "defuddle" / "dist" / "cli.js"
    )
    open_websearch_entry = find_open_websearch_js() or (
        APP_ROOT / "node-tools" / "node_modules" / "open-websearch" / "build" / "index.js"
    )
    agent_browser_entry = find_agent_browser_js() or (
        APP_ROOT / "node-tools" / "node_modules" / "agent-browser" / "bin" / "agent-browser.js"
    )
    context7_entry = find_context7_js() or (
        APP_ROOT / "node-tools" / "node_modules" / "@upstash" / "context7-mcp" / "dist" / "index.js"
    )
    targets: dict[str, str] = {
        "agent-reach.cmd": f'"{py_scripts / "agent-reach.exe"}" %*',
        "cloakbrowser.cmd": f'"{py_scripts / "cloakbrowser.exe"}" %*',
        "linkedin-login.cmd": f'"{uvx_exe}" mcp-server-linkedin@latest --login --no-auto-import %*',
        "crawl.cmd": f'"{py_exe}" "{SRC_ROOT / "crawl" / "crawl.py"}" %*',
        "browser-layer.cmd": f'"{py_exe}" "{SRC_ROOT / "browser" / "browser_layer.py"}" %*',
        "gh-recon.cmd": f'"{py_exe}" "{SRC_ROOT / "recon" / "gh_recon.py"}" %*',
        "github-mcp.cmd": f'"{py_exe}" -u "{SRC_ROOT / "scripts" / "github_mcp_wrapper.py"}" %*',
        "context7.cmd": f'"{node_exe}" "{context7_entry}" %*',
        "deepwiki-mcp.cmd": f'"{py_exe}" -u "{SRC_ROOT / "scripts" / "remote_mcp_stdio.py"}" https://mcp.deepwiki.com/mcp %*',
        "mcporter.cmd": f'"{node_exe}" "{find_mcporter_js() or (APP_ROOT / "node-tools" / "node_modules" / "mcporter" / "dist" / "cli.js")}" %*',
        "opencli.cmd": f'"{py_exe}" "{opencli_wrapper}" %*',
        **{
            f"{site}.cmd": f'"{py_exe}" "{opencli_wrapper}" {site} %*'
            for site in ("douyin", "zhihu", "weibo", "tiktok")
        },
        "anymd.cmd": f'"{node_exe}" "{find_anymd_js() or (APP_ROOT / "node-tools" / "node_modules" / "@sylphx" / "anymd" / "bin" / "anymd.js")}" %*',
        "defuddle.cmd": f'"{node_exe}" "{defuddle_entry}" %*',
        "open-websearch.cmd": f'"{node_exe}" "{open_websearch_entry}" %*',
        "agent-browser.cmd": f'"{node_exe}" "{agent_browser_entry}" %*',
        "twitter.cmd": f'"{py_exe}" "{SRC_ROOT / "scripts" / "twitter_wrapper.py"}" %*',
        "scrapling.cmd": f'"{py_scripts / "scrapling.exe"}" %*',
        "yt-dlp.cmd": f'"{py_scripts / "yt-dlp.exe"}" %*',
        "gallery-dl.cmd": f'"{py_scripts / "gallery-dl.exe"}" %*',
        "markitdown.cmd": f'"{py_scripts / "markitdown.exe"}" %*',
    }

    written: list[str] = []
    for name, cmdline in targets.items():
        dest = BIN_DIR / name
        with open(dest, "w", encoding="ascii", newline="") as fh:
            fh.write(_wrapper_text(cmdline))
        written.append(str(dest))
    return written


if __name__ == "__main__":
    for p in install_wrappers():
        print(p)
