"""Cross-platform path resolution, UTF-8 stdio hardening, and tool discovery."""

from __future__ import annotations

import contextlib
from functools import lru_cache
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

def _default_app_root() -> Path:
    env_val = (os.environ.get("WSC_APP_ROOT") or "").strip()
    if env_val:
        return Path(env_val)
    legacy_d = Path(r"D:\Apps\WebSearchCrawl")
    if legacy_d.exists():
        return legacy_d
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "WebSearchCrawl"
    return Path.home() / ".local" / "share" / "web-search-crawl"


SRC_ROOT = Path(os.environ.get("WSC_SRC_ROOT", str(Path(__file__).resolve().parents[1])))
APP_ROOT = _default_app_root()
VENV_DIR = APP_ROOT / "venv"
BIN_DIR = APP_ROOT / "bin"
CONFIG_DIR = APP_ROOT / "config"
STATE_DIR = APP_ROOT / "state"
CACHE_DIR = APP_ROOT / "cache"
LOGS_DIR = APP_ROOT / "logs"
WORK_DIR = APP_ROOT / "work"
BROWSERS_DIR = APP_ROOT / "browsers"
NODE_TOOLS_DIR = APP_ROOT / "node-tools"


def ensure_playwright_env() -> None:
    """Default PLAYWRIGHT_BROWSERS_PATH / CLOAKBROWSER_CACHE_DIR to D:-resident runtime dirs when present."""
    pw_dir = BROWSERS_DIR / "playwright"
    if pw_dir.is_dir():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(pw_dir))
    cb_dir = BROWSERS_DIR / "cloakbrowser"
    if cb_dir.is_dir() or BROWSERS_DIR.is_dir():
        os.environ.setdefault("CLOAKBROWSER_CACHE_DIR", str(cb_dir))
    os.environ.setdefault("PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD", "1")


def ensure_utf8_stdio() -> None:
    """Force UTF-8 on stdout/stderr so Unicode does not crash on Windows GBK consoles."""
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            with contextlib.suppress(Exception):
                reconf(encoding="utf-8", errors="replace")


def is_windows() -> bool:
    return os.name == "nt" or sys.platform == "win32"


def free_port(preferred: int | None = None, host: str = "127.0.0.1") -> int:
    """Return `preferred` if unbound on `host`, otherwise an OS-assigned ephemeral port."""
    if preferred is not None and 1 <= int(preferred) <= 65535:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            with contextlib.suppress(OSError):
                sock.bind((host, int(preferred)))
                return int(preferred)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def find_node() -> str | None:
    candidates = [
        os.environ.get("WSC_NODE_BIN"),
        shutil.which("node"),
        shutil.which("node.exe"),
        r"C:\Program Files\nodejs\node.exe",
        "/usr/local/bin/node",
        "/usr/bin/node",
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return str(Path(c))
    return None


def _find_node_pkg_bin(pkg_name: str, bin_name: str | None = None) -> str | None:
    pkg_dir = NODE_TOOLS_DIR / "node_modules" / Path(*pkg_name.split("/"))
    pkg_json = pkg_dir / "package.json"
    if not pkg_json.is_file():
        return None
    try:
        data = json.loads(pkg_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    bin_field = data.get("bin")
    rel: str | None = None
    if isinstance(bin_field, str):
        rel = bin_field
    elif isinstance(bin_field, dict):
        key = bin_name or pkg_name.split("/")[-1]
        rel = bin_field.get(key) or (next(iter(bin_field.values()), None) if bin_field else None)
    if not rel:
        return None
    target = (pkg_dir / rel).resolve()
    return str(target) if target.is_file() else None


def find_mcporter_js() -> str | None:
    env_path = os.environ.get("MCPORTER_BIN_JS")
    if env_path and Path(env_path).is_file():
        return str(Path(env_path))
    return _find_node_pkg_bin("mcporter", "mcporter")


def find_opencli_js() -> str | None:
    env_path = os.environ.get("OPENCLI_BIN_JS")
    if env_path and Path(env_path).is_file():
        return str(Path(env_path))
    return _find_node_pkg_bin("@jackwener/opencli", "opencli")


def find_anymd_js() -> str | None:
    env_path = os.environ.get("ANYMD_BIN_JS")
    if env_path and Path(env_path).is_file():
        return str(Path(env_path))
    return _find_node_pkg_bin("@sylphx/anymd", "anymd")


def _find_node_bin_with_env(env_var: str, pkg_name: str, bin_name: str | None = None) -> str | None:
    """Resolve an isolated node-tools CLI entry point with optional environment override."""
    env_path = os.environ.get(env_var)
    if env_path and Path(env_path).is_file():
        return str(Path(env_path))
    return _find_node_pkg_bin(pkg_name, bin_name)


def find_defuddle_js() -> str | None:
    """Locate the isolated defuddle CLI entry script."""
    return _find_node_bin_with_env("DEFUDDLE_BIN_JS", "defuddle", "defuddle")


def find_open_websearch_js() -> str | None:
    """Locate the isolated open-websearch MCP/CLI entry script."""
    return _find_node_bin_with_env("OPEN_WEBSEARCH_BIN_JS", "open-websearch", "open-websearch")


def find_agent_browser_js() -> str | None:
    """Locate the isolated agent-browser CLI entry script."""
    return _find_node_bin_with_env("AGENT_BROWSER_BIN_JS", "agent-browser", "agent-browser")


def find_context7_js() -> str | None:
    """Locate the isolated Context7 MCP CLI entry script."""
    return _find_node_bin_with_env("CONTEXT7_BIN_JS", "@upstash/context7-mcp", "context7-mcp")


def find_curl() -> str | None:
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    sys_curl = str(Path(sys_root) / "System32" / "curl.exe")
    candidates = [
        os.environ.get("WSC_CURL_BIN"),
        sys_curl if is_windows() else None,
        "/usr/bin/curl" if not is_windows() else None,
    ]
    if not is_windows():
        candidates.append(shutil.which("curl"))
    for c in candidates:
        if c and Path(c).is_file():
            return str(Path(c))
    return None


def find_ytdlp(center: str | Path | None = None) -> str | None:
    cands: list[str | Path | None] = []
    if center:
        cp = Path(center)
        cands.extend([
            cp / "venv" / "Scripts" / "yt-dlp.exe",
            cp / "venv" / "bin" / "yt-dlp",
            cp / "web-tools" / "python" / "bin" / "yt-dlp",
        ])
    cands.extend([
        VENV_DIR / "Scripts" / "yt-dlp.exe",
        VENV_DIR / "bin" / "yt-dlp",
        Path(sys.executable).resolve().parent / ("yt-dlp.exe" if is_windows() else "yt-dlp"),
    ])
    for c in cands:
        if c and Path(c).is_file():
            return str(Path(c))
    return None


def find_chrome() -> str | None:
    env_chrome = os.environ.get("WSC_CHROME_BIN") or os.environ.get("CHROME_BIN")
    if env_chrome and Path(env_chrome).is_file():
        return str(Path(env_chrome))
    if is_windows():
        local_app = os.environ.get("LOCALAPPDATA", "")
        win_cands = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe") if local_app else "",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
        ]
        for c in win_cands:
            if c and Path(c).is_file():
                return c
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "msedge"):
        hit = shutil.which(name)
        if hit:
            return hit
    return None


def find_fpchromium() -> str | None:
    env_fp = os.environ.get("FP_CHROMIUM_BIN")
    if env_fp and Path(env_fp).is_file():
        return str(Path(env_fp))
    roots = [
        BROWSERS_DIR / "fingerprint-chromium",
        SRC_ROOT / "browser" / "browsers",
    ]
    patterns = ("chrome.exe", "chromium.exe") if is_windows() else ("chrome", "chromium")
    for root in roots:
        if not root.is_dir():
            continue
        matches: list[Path] = []
        for pat in patterns:
            matches.extend(root.rglob(pat))
        matches = [m for m in matches if m.is_file()]
        if matches:
            # Prefer shortest path (main executable over nested helpers).
            matches.sort(key=lambda p: (len(p.parts), len(str(p))))
            return str(matches[0])
    return None


def find_ffmpeg() -> str | None:
    hit = shutil.which("ffmpeg")
    if hit and Path(hit).is_file():
        return hit
    if is_windows():
        for cand in (
            APP_ROOT.parent / "ffmpeg" / "bin" / "ffmpeg.exe",
            Path(r"D:\Apps\ffmpeg\bin\ffmpeg.exe"),
        ):
            if cand.is_file():
                return str(cand)
    return None


def wsl_distro() -> str:
    """Return configured WSL distro name (override via WSC_WSL_DISTRO)."""
    return (os.environ.get("WSC_WSL_DISTRO") or "Ubuntu-24.04").strip() or "Ubuntu-24.04"


@lru_cache(maxsize=4)
def _detect_wsl_user(distro: str) -> str:
    wsl = shutil.which("wsl.exe")
    if not wsl:
        return "user"
    try:
        cp = subprocess.run(
            [wsl, "-d", distro, "--", "whoami"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
        name = (cp.stdout or "").strip().splitlines()[0].strip() if cp.returncode == 0 and (cp.stdout or "").strip() else ""
        if name and all(ch.isalnum() or ch in ("_", "-", ".") for ch in name):
            return name
    except (OSError, subprocess.SubprocessError, IndexError):
        return "user"
    return "user"


def wsl_user(distro: str | None = None) -> str:
    """Return configured or dynamically detected WSL username (override via WSC_WSL_USER)."""
    override = (os.environ.get("WSC_WSL_USER") or "").strip()
    if override:
        return override
    return _detect_wsl_user(distro or wsl_distro())


def wsl_home_unc(distro: str | None = None, user: str | None = None) -> Path:
    """Return Windows UNC path to the active WSL user's home directory."""
    d = distro or wsl_distro()
    u = user or wsl_user(d)
    return Path(rf"\\wsl.localhost\{d}\home\{u}")


def wsl_home_posix(distro: str | None = None, user: str | None = None) -> str:
    """Return POSIX path to the active WSL user's home directory inside WSL."""
    u = user or wsl_user(distro)
    return f"/home/{u}"
