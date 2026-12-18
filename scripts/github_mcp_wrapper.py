"""Safe runtime wrapper for the official Go github-mcp-server binary.

Resolves the GitHub token dynamically from environment variables or the active
``gh`` CLI keyring only inside the child process environment so credentials are
never stored in MCP config files or logged.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wsc.config import BIN_DIR, ensure_utf8_stdio
from wsc.net_guard import scrub_credentials

DEFAULT_TOOLSETS = "context,repos,issues,pull_requests,git,users"
_GH_FALLBACK_PATHS = (
    r"C:\Program Files\GitHub CLI\gh.exe",
    r"C:\Program Files (x86)\GitHub CLI\gh.exe",
)


def resolve_github_mcp_binary() -> Path:
    """Locate the D:-resident github-mcp-server binary."""
    override = os.environ.get("GITHUB_MCP_BIN", "").strip()
    if override:
        return Path(override)
    suffix = ".exe" if os.name == "nt" else ""
    return BIN_DIR / f"github-mcp-server{suffix}"


def _find_gh_cli() -> str | None:
    found = shutil.which("gh")
    if found:
        return found
    for candidate in _GH_FALLBACK_PATHS:
        if Path(candidate).is_file():
            return candidate
    return None


def resolve_github_token(env: dict[str, str] | None = None) -> str:
    """Resolve a GitHub token strictly in memory without writing or printing it."""
    source = env if env is not None else os.environ
    for key in ("GITHUB_PERSONAL_ACCESS_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        val = str(source.get(key, "") or "").strip()
        if val:
            return val
    gh_bin = _find_gh_cli()
    if not gh_bin:
        return ""
    try:
        proc = subprocess.run(
            [gh_bin, "auth", "token"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def build_command_args(argv: list[str] | None = None, env: dict[str, str] | None = None) -> list[str]:
    """Build sanitized CLI arguments defaulting to stdio + read-only + lean toolsets."""
    user_args = [a for a in (sys.argv[1:] if argv is None else argv) if a != "--enable-command-logging" and not a.startswith("--enable-command-logging=")]
    source = env if env is not None else os.environ

    subcommands = {"stdio", "http", "help", "completion", "generate-docs", "list-scopes"}
    has_subcommand = bool(user_args and user_args[0] in subcommands)
    if any(a in {"-v", "--version"} for a in user_args):
        return user_args
    stdio_flags = {"--app-id", "--app-installation-id", "--app-private-key-path", "--oauth-callback-port", "--oauth-client-id", "--oauth-client-secret", "--oauth-scopes"}
    if not has_subcommand and any(a in {"-h", "--help"} for a in user_args) and not any(a.split("=", 1)[0] in stdio_flags for a in user_args):
        return user_args

    args = list(user_args) if has_subcommand else ["stdio", *user_args]

    if not any(a == "--read-only" or a.startswith("--read-only=") for a in args):
        ro_flag = str(source.get("GITHUB_MCP_READ_ONLY", "1") or "1").strip().lower()
        if ro_flag not in {"0", "false", "no", "off"}:
            args.append("--read-only")

    if not any(a == "--toolsets" or a.startswith("--toolsets=") for a in args):
        toolsets = str(source.get("GITHUB_TOOLSETS", "") or "").strip() or DEFAULT_TOOLSETS
        args.extend(["--toolsets", toolsets])

    return args


def _shared_proxy() -> bool:
    """Recognize a direct mcp-proxy parent, including the Windows venv launcher."""
    try:
        parent = psutil.Process().parent()
        if parent and os.name == "nt" and os.path.normcase(parent.exe()) == os.path.normcase(sys.executable):
            parent = parent.parent()
        return bool(parent and parent.name().lower() in {"mcp-proxy", "mcp-proxy.exe"})
    except (psutil.Error, OSError):
        return False


def _legacy_discovery(line: bytes) -> bytes | None:
    """Advertise handshake-only stdio to a proxy sharing one catalog across eras."""
    try:
        msg = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or msg.get("method") != "server/discover":
        return None
    if type(msg.get("id")) not in (int, str):
        return None
    return json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                       "error": {"code": -32601, "message": "Method not found"}}).encode() + b"\n"


def _forward(source, child, client) -> None:
    # Read one bounded line only. All subsequent traffic, including pipelined
    # messages and opaque tool arguments, stays byte-for-byte unchanged.
    first = source.readline(65536)
    reply = _legacy_discovery(first) if first.endswith(b"\n") else None
    if reply:
        client.write(reply)
        client.flush()
    else:
        child.write(first)
        child.flush()
    while chunk := source.read1(65536):
        child.write(chunk)
        child.flush()


def _proxy_stdio(cmd: list[str], env: dict[str, str]) -> int:
    # Let GitHub register its own legacy tools and produce matching results.
    # A private input buffer avoids holding the interpreter stdin lock at exit.
    with subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE) as proc:
        assert proc.stdin is not None
        pipe = proc.stdin

        def forward() -> None:
            try:
                with pipe, os.fdopen(os.dup(sys.stdin.fileno()), "rb") as source:
                    _forward(source, pipe, sys.stdout.buffer)
            except OSError:
                return

        threading.Thread(target=forward, daemon=True).start()
        return proc.wait()


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    exe = resolve_github_mcp_binary()
    if not exe.is_file():
        sys.stderr.write(f"github-mcp-server binary missing: {exe}\n")
        return 1

    child_env = os.environ.copy()
    child_env.pop("GITHUB_ENABLE_COMMAND_LOGGING", None)
    token = resolve_github_token(child_env)
    if token:
        child_env["GITHUB_PERSONAL_ACCESS_TOKEN"] = token

    cmd = [str(exe), *build_command_args(argv, child_env)]
    try:
        if cmd[1] == "stdio" and _shared_proxy():
            return _proxy_stdio(cmd, child_env)
        proc = subprocess.run(cmd, env=child_env, check=False)
        return int(proc.returncode)
    except OSError as exc:
        sys.stderr.write(f"Failed to start github-mcp-server: {scrub_credentials(str(exc))}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
