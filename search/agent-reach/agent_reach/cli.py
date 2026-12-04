# -*- coding: utf-8 -*-
"""
Agent Reach CLI — installation, diagnosis, public search and structured reading.

Usage:
    agent-reach install --env=auto
    agent-reach doctor
    agent-reach configure twitter-cookies
    agent-reach setup
    agent-reach read https://example.com --format markdown
    agent-reach search github "Agent Reach"
"""

import contextlib
import argparse
import json
import os
import sys
import time

from agent_reach import __version__
from agent_reach.cli_arguments import parse_command_line as _parse_command_line
from agent_reach.cli_installers import (
    _detect_environment,
    _install_bili_deps,
    _install_mcporter,
    _install_mcporter_safe,
    _install_opencli_deps,
    _install_system_deps,
    _install_system_deps_dryrun,
    _install_system_deps_safe,
    _install_twitter_deps,
    _install_xiaoyuzhou_deps,
)
from agent_reach.cli_skills import (
    _cmd_uninstall,
    _install_skill,
    _uninstall_skill,
)
from agent_reach.cli_status import (
    _classify_github_response_error,
    _classify_update_error,
    _cmd_doctor,
    _is_newer_version,
    _update_error_text,
)

# Pinned to the 0.4.2 state — PyPI still only has 0.4.1 (upstream issue #10).
_RDT_GIT_SOURCE = "git+https://github.com/public-clis/rdt-cli.git@5e4fb3720d5c174e976cd425ccc3b879d52cac66"
# boss-agent-cli PRs #403-#407 are all merged into upstream master. Pin to a fixed
# upstream commit that contains strict CDP, JobItem.lid, job_card_browser(), and the
# throttle progress feedback. Never point the installer at a moving branch. Once an
# upstream release containing #403/#404/#406 ships, switch to a version specifier.
_BOSS_AGENT_CLI_PR_COMMIT = "4c991b77086a203173bf08a4cb64a23af6514fe6"
_BOSS_AGENT_CLI_SOURCE = (
    "git+https://github.com/can4hou6joeng4/boss-agent-cli.git@"
    + _BOSS_AGENT_CLI_PR_COMMIT
)
_MAX_CONFIGURE_VALUE_CHARS = 1024 * 1024
_SENSITIVE_CONFIG_KEYS = {
    "proxy",
    "github-token",
    "groq-key",
    "openai-key",
    "twitter-cookies",
    "xhs-cookies",
}


def _ensure_utf8_console():
    """Best-effort Windows console UTF-8 setup for CLI runtime only."""
    if sys.platform != "win32":
        return
    # Avoid interfering with pytest/captured streams.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    with contextlib.suppress(Exception):
        import io
        if hasattr(sys.stdout, "buffer"):
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "buffer"):
            sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


def _configure_logging(verbose: bool = False):
    """Suppress loguru output unless --verbose is set."""
    from loguru import logger
    logger.remove()  # Remove default stderr handler
    if verbose:
        logger.add(sys.stderr, level="INFO")


def main():
    _ensure_utf8_console()

    parser = argparse.ArgumentParser(
        prog="agent-reach",
        description="Give your AI Agent eyes to see the entire internet",
    )
    args = _parse_command_line(parser, __version__)

    # Suppress loguru noise unless --verbose
    _configure_logging(getattr(args, "verbose", False))

    if not args.command:
        parser.print_help()
        sys.exit(0)

    if args.command == "version":
        print(f"Agent Reach v{__version__}")
        sys.exit(0)

    from agent_reach.reading import cli as reading_cli

    if args.command in reading_cli.COMMANDS or (
        args.command == "doctor" and args.public
    ):
        sys.exit(reading_cli.run(args))
    elif args.command == "doctor":
        _cmd_doctor(args)
    elif args.command == "check-update":
        _cmd_check_update()
    elif args.command == "watch":
        _cmd_watch()
    elif args.command == "setup":
        _cmd_setup()
    elif args.command == "install":
        _cmd_install(args)
    elif args.command == "configure":
        _cmd_configure(args)
    elif args.command == "uninstall":
        _cmd_uninstall(args)
    elif args.command == "skill":
        _cmd_skill(args)
    elif args.command == "format":
        _cmd_format(args)
    elif args.command == "transcribe":
        _cmd_transcribe(args)


# ── Command handlers ────────────────────────────────


def _cmd_install(args):
    """One-shot deterministic installer."""
    import os

    from agent_reach.config import Config
    from agent_reach.doctor import check_all, format_report

    safe_mode = getattr(args, "safe", False) or not getattr(args, "system", False)
    dry_run = args.dry_run

    # Validate channel names before constructing config or changing the system.
    CHANNEL_INSTALLERS = {
        "twitter":     _install_twitter_deps,
        "xiaoyuzhou":  _install_xiaoyuzhou_deps,
        "xiaohongshu": _install_xhs_deps,
        "reddit":      _install_reddit_deps,
        "facebook":    _install_opencli_deps,
        "instagram":   _install_opencli_deps,
        "bilibili":    _install_bili_deps,
        "boss":        _install_boss_deps,
        "opencli":     _install_opencli_deps,  # cross-channel backend, desktop only
        # xueqiu: cookie-only, no install step
        # linkedin: manual setup, no auto-install
    }
    supported_channels = set(CHANNEL_INSTALLERS) | {"xueqiu", "linkedin"}
    raw_channels = [
        channel.strip().lower()
        for channel in args.channels.split(",")
        if channel.strip()
    ]
    unknown_channels = set(raw_channels) - supported_channels - {"all"}
    if unknown_channels:
        supported = ", ".join(sorted(supported_channels | {"all"}))
        unknown = ", ".join(sorted(unknown_channels))
        print(
            f"agent-reach install: error: unknown channel(s): {unknown}. "
            f"Supported: {supported}",
            file=sys.stderr,
        )
        raise SystemExit(2)

    if "all" in raw_channels:
        requested_channels = supported_channels
    else:
        requested_channels = set(raw_channels)

    config = Config(read_only=dry_run or safe_mode)
    print()
    print("Agent Reach Installer")
    print("=" * 40)

    if dry_run:
        print("DRY RUN — showing what would be done (no changes)")
        print()
    if safe_mode:
        print("SAFE MODE — skipping automatic system changes")
        print()

    # Only a real installation may create persistent directories.
    if not dry_run and not safe_mode:
        tools_dir = os.path.expanduser("~/.agent-reach/tools")
        os.makedirs(tools_dir, exist_ok=True)

    DESKTOP_ONLY_CHANNELS = {"opencli", "facebook", "instagram", "boss"}
    COOKIE_CHANNELS = {"twitter", "xueqiu", "bilibili", "xiaohongshu"}

    # Auto-detect environment
    env = args.env
    if env == "auto":
        env = _detect_environment()

    if env == "server":
        print("Environment: Server/VPS (auto-detected)")
    else:
        print("Environment: Local computer (auto-detected)")

    server_skipped_desktop_channels = set()
    if env == "server" and requested_channels:
        # Browser-session channels require a real desktop Chrome.
        server_skipped_desktop_channels = requested_channels & DESKTOP_ONLY_CHANNELS
        requested_channels -= server_skipped_desktop_channels

    # Apply explicit flags
    if args.proxy:
        if dry_run or safe_mode:
            mode = "dry-run" if dry_run else "safe"
            print(f"[{mode}] Would save network proxy")
        else:
            config.set("proxy", args.proxy)
            config.set("bilibili_proxy", args.proxy)  # legacy key
            print("✅ 代理已保存（Agent 访问受限网络时使用）")

    # ── Install core system dependencies (lightweight, always) ──
    print()
    core_install_ok = True
    if dry_run:
        _install_system_deps_dryrun()
    elif safe_mode:
        _install_system_deps_safe()
    else:
        core_install_ok = _install_system_deps() is not False

    # ── mcporter (for Exa search) ──
    print()
    if dry_run:
        print("[dry-run] Would install mcporter and configure Exa search")
    elif safe_mode:
        _install_mcporter_safe()
    else:
        core_install_ok = (_install_mcporter() is not False) and core_install_ok

    if server_skipped_desktop_channels:
        print()
        print("  -- 以下渠道需要桌面环境 + Chrome，服务器环境跳过："
              f"{', '.join(sorted(server_skipped_desktop_channels))}")

    # ── Install optional channels (only if --channels specified) ──
    if requested_channels and not dry_run and not safe_mode:
        print()
        print("Installing optional channels...")
        ran_installers = set()
        optional_install_ok = True
        for ch_name in sorted(requested_channels):
            installer = CHANNEL_INSTALLERS.get(ch_name)
            if installer and installer not in ran_installers:
                optional_install_ok = (
                    installer() is not False
                ) and optional_install_ok
                ran_installers.add(installer)
    else:
        optional_install_ok = True

    if requested_channels and dry_run:
        print()
        print(f"[dry-run] Would install optional channels: {', '.join(sorted(requested_channels))}")

    # ── Cookie setup (explicit only — install never reads browser credentials) ──
    needs_cookies = bool(requested_channels & COOKIE_CHANNELS)
    if env == "local" and needs_cookies and not dry_run:
        print()
        print("Cookie login is never read automatically.")
        print("Run only the platform command you intend to authorize:")
        for channel in sorted(requested_channels & COOKIE_CHANNELS):
            if channel == "twitter":
                print("  agent-reach configure twitter-cookies")
            elif channel == "xiaohongshu":
                print("  agent-reach configure xhs-cookies")
            else:
                print(
                    "  agent-reach configure --from-browser chrome "
                    f"--platform {channel}"
                )
    elif env == "local" and needs_cookies and dry_run:
        print()
        print("[dry-run] Cookie import remains explicit; install will not read a browser")

    # Environment-specific advice
    if env == "server":
        print()
        print("Tip: 部分平台对服务器 IP 有风控。")
        print("   Reddit 必须登录态（rdt-cli + Cookie，见 doctor 提示），中国大陆网络还需代理。")
        print("   保存代理供 Agent 使用：agent-reach configure proxy（隐藏输入）")
        print("   Cheap option: https://www.webshare.io ($1/month)")

    # Test channels
    if not dry_run:
        print()
        print("Testing channels...")
        results = check_all(config)
        ok = sum(1 for r in results.values() if r["status"] == "ok")
        total = len(results)

        # Final status
        print()
        print(format_report(results))
        print()

        if safe_mode:
            print(
                "Safe mode check complete. No changes were made. "
                f"{ok}/{total} channels active."
            )
        else:
            # ── Install agent skill ──
            skill_install_ok = _install_skill() is not False
            install_ok = (
                core_install_ok and optional_install_ok and skill_install_ok
            )

            if install_ok:
                print(f"Installation complete. {ok}/{total} channels active.")
            else:
                print(
                    "Installation incomplete: one or more requested "
                    f"steps failed. {ok}/{total} channels active."
                )

            if not requested_channels:
                # First install — hint about optional channels
                print()
                print("More channels available! Use --channels to install:")
                print("   agent-reach install --system --channels=twitter,xiaohongshu,reddit,facebook,instagram,...")
                print("   agent-reach install --system --channels=all  (install everything)")

            # Star reminder
            print()
            print("如果 Agent Reach 帮到了你，给个 Star 让更多人发现它吧：")
            print("   https://github.com/Panniantong/Agent-Reach")
            print("   只需一秒，对独立开发者意义很大。谢谢！")
            if not install_ok:
                raise SystemExit(1)
    else:
        print()
        print("Dry run complete. No changes were made.")


def _cmd_skill(args):
    """Manage agent skill registration."""
    if args.install:
        if not _install_skill():
            raise SystemExit(1)
    elif args.uninstall:
        _uninstall_skill()


def _cmd_format(args):
    """Clean and format platform API output from stdin."""
    import json
    import sys

    if args.platform == "xhs":
        from agent_reach.channels.xiaohongshu import format_xhs_result

        raw = sys.stdin.read().strip()
        if not raw:
            print("Error: no input on stdin", file=sys.stderr)
            sys.exit(1)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            print(f"Error: invalid JSON: {e}", file=sys.stderr)
            sys.exit(1)

        cleaned = format_xhs_result(data)
        print(json.dumps(cleaned, ensure_ascii=False, indent=2))


def _install_boss_deps():
    """Install the strict-CDP boss-agent-cli build required by the Boss channel.

    Upstream boss-agent-cli PRs #403-#407 are all merged into master; the source is
    pinned to a fixed upstream commit containing those five PRs. Force-installing is
    intentional: PyPI 1.18.0 exposes the ``boss`` executable but lacks the public
    strict-CDP APIs required by this channel.
    """
    import shutil
    import subprocess

    print("Setting up Boss直聘 (boss-agent-cli upstream pinned commit)...")
    for tool, args in [
        ("pipx", ["install", "--force", _BOSS_AGENT_CLI_SOURCE]),
        ("uv", ["tool", "install", "--force", _BOSS_AGENT_CLI_SOURCE]),
    ]:
        tool_cmd = shutil.which(tool)
        if not tool_cmd:
            continue
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            result = subprocess.run(
                [tool_cmd, *args],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
            if result.returncode == 0 and shutil.which("boss"):
                print("  ✅ boss-agent-cli installed from pinned upstream commit")
                print("  下一步：启动专用 Chrome，由用户手动登录 zhipin.com，再运行 agent-reach doctor")
                return True

    print("  [!]  boss-agent-cli install failed. Install pipx or uv, then retry:")
    print(f"       pipx install --force '{_BOSS_AGENT_CLI_SOURCE}'")
    return False


def _install_xhs_deps():
    """Set up XiaoHongShu — backend depends on environment.

    Desktop: OpenCLI (reuses the browser session, zero config).
    Server: xiaohongshu-mcp guide with an explicit Cookie-Editor export;
    we don't manage long-running services, so guide only.
    xhs-cli is no longer installed by default — upstream unmaintained
    since 2026-03; existing installs keep working as a fallback backend.
    """
    import shutil

    print("Setting up XiaoHongShu...")
    if _detect_environment() == "server":
        print("  服务器环境推荐 xiaohongshu-mcp：")
        print("    1. 下载 binary：https://github.com/xpzouying/xiaohongshu-mcp/releases")
        print("       （建议放到 ~/.agent-reach/tools/ 下）")
        print("    2. 启动服务（首次运行会下载约 150MB 浏览器，请等待完成）")
        print("    3. 用 Cookie-Editor 从 xiaohongshu.com 明确导出 Cookie")
        print("       agent-reach configure xhs-cookies（粘贴到隐藏输入提示）")
        print("    4. 接入：mcporter config add xiaohongshu http://localhost:18060/mcp --scope home")
        print("    5. 验证：agent-reach doctor")
        return False

    opencli_ok = _install_opencli_deps()
    xhs_ok = bool(shutil.which("xhs"))
    if xhs_ok:
        print("  ✅ 检测到存量 xhs-cli，将作为备选后端继续可用")
    return opencli_ok or xhs_ok


def _install_reddit_deps():
    """Set up Reddit — desktop prefers OpenCLI, rdt-cli for servers/legacy.

    No zero-config path exists (anonymous .json blocked, official API
    approval-gated since 2025-11) — every backend needs a logged-in session.
    """
    if _detect_environment() != "server":
        installed = _install_opencli_deps()
        print("  Reddit 走 OpenCLI（浏览器里登录过 reddit.com 即可用）")
        import shutil
        if shutil.which("rdt"):
            print("  ✅ 检测到存量 rdt-cli，将作为备选后端继续可用")
        return installed

    return _install_rdt_cli()


def _install_rdt_cli():
    """Install rdt-cli (pinned git source — PyPI lags upstream)."""
    import shutil
    import subprocess

    print("Setting up Reddit (rdt-cli)...")
    if shutil.which("rdt"):
        print("  ✅ rdt-cli already installed")
        return True
    for tool, args in [
        ("pipx", ["install", _RDT_GIT_SOURCE]),
        ("uv", ["tool", "install", "--from", _RDT_GIT_SOURCE, "rdt-cli"]),
    ]:
        tool_cmd = shutil.which(tool)
        if tool_cmd:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                result = subprocess.run(
                    [tool_cmd, *args], capture_output=True, encoding="utf-8",
                    errors="replace", timeout=120,
                )
                if result.returncode == 0 and shutil.which("rdt"):
                    print("  ✅ rdt-cli installed")
                    return True
    print(f"  [!]  rdt-cli install failed. Run: pipx install '{_RDT_GIT_SOURCE}'")
    return False



    # NOTE: xhs-cli is now optional, installed via --channels=xiaohongshu


def _read_configure_value(args) -> str:
    """Read one configure value without echoing secrets by default."""
    values = getattr(args, "value", None) or []
    if getattr(args, "read_stdin", False):
        try:
            value = sys.stdin.read(_MAX_CONFIGURE_VALUE_CHARS + 1)
        except OSError:
            print("Could not read configure value from stdin", file=sys.stderr)
            raise SystemExit(1) from None
        if len(value) > _MAX_CONFIGURE_VALUE_CHARS:
            print("Configure value exceeds the 1 MiB safety limit", file=sys.stderr)
            raise SystemExit(1)
        return value.rstrip("\r\n")

    if values:
        if getattr(args, "key", None) in _SENSITIVE_CONFIG_KEYS:
            print(
                "Warning: positional secrets are deprecated because shell history "
                "and process listings may expose them; omit the value for a hidden "
                "prompt or use --stdin.",
                file=sys.stderr,
            )
        return " ".join(values)

    try:
        interactive = bool(sys.stdin.isatty())
    except (AttributeError, OSError):
        interactive = False
    if not interactive:
        return ""

    import getpass

    try:
        return getpass.getpass(f"Value for {args.key}: ")
    except (EOFError, KeyboardInterrupt):
        print("Configure input cancelled", file=sys.stderr)
        raise SystemExit(1) from None


def _cmd_configure(args):
    """Set a config value and test it, or auto-extract from browser."""
    import shutil
    from typing import cast

    from agent_reach.config import Config

    config = Config()

    # ── Auto-extract from browser ──
    if args.from_browser:
        from agent_reach.cookie_extract import configure_from_browser

        browser = args.from_browser
        platform = "xhs" if args.platform == "xiaohongshu" else args.platform
        print(f"Extracting {args.platform} cookies from {browser}...")
        print()

        try:
            results = configure_from_browser(
                browser,
                config,
                platform=platform,
                profile=args.profile,
            )
        except ValueError as exc:
            from agent_reach.utils.text import scrub_url_credentials

            print(
                f"agent-reach configure: error: "
                f"{scrub_url_credentials(exc)}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None

        found_any = False
        for result in results:
            if hasattr(result, "platform"):
                result_platform = result.platform
                success = result.success
                message = result.message
                targets = getattr(result, "targets", ())
            else:
                legacy_result = cast(tuple[str, bool, str], result)
                result_platform, success, message = legacy_result
                targets = ()
            if success:
                print(f"  ✅ {result_platform}: {message}")
                if targets:
                    print(f"     写入：{', '.join(targets)}")
                found_any = True
            else:
                print(f"  -- {result_platform}: {message}")

        print()
        if found_any:
            print("✅ Cookies configured! Run `agent-reach doctor` to see updated status.")
        else:
            print(f"No cookies found. Make sure you're logged into the platforms in {browser}.")
            raise SystemExit(1)
        return

    # ── Manual configure ──
    if not args.key:
        print("Usage: agent-reach configure <key> [--stdin]")
        print("   Omit the value to enter it through a hidden prompt.")
        print(
            "   or: agent-reach configure --from-browser chrome "
            "--platform xueqiu"
        )
        return

    value = _read_configure_value(args)
    if not value:
        print(f"Missing value for {args.key}")
        raise SystemExit(1)

    if args.key == "proxy":
        # Generic network proxy for restricted environments. Nothing reads
        # this key at runtime — agents read it back and export HTTP(S)_PROXY
        # before invoking upstream tools (see docs/install.md). The legacy
        # bilibili_proxy key is kept in sync for older configs.
        config.set("proxy", value)
        config.set("bilibili_proxy", value)
        print("✅ 代理已保存（供 Agent 在访问 Reddit/Twitter 等需要代理的网络时设置 HTTP_PROXY/HTTPS_PROXY）")
        print("  Note: B站走 bili-cli，国内网络无需代理。")

    elif args.key == "twitter-cookies":
        # Accept two formats:
        # 1. auth_token ct0 (two separate values)
        # 2. Full cookie header string: "auth_token=xxx; ct0=yyy; ..."
        auth_token, ct0 = _parse_twitter_cookie_input(value)

        if auth_token and ct0:
            config.set("twitter_auth_token", auth_token)
            config.set("twitter_ct0", ct0)

            print("✅ Twitter cookies 已保存到 ~/.agent-reach/config.yaml")
            if getattr(args, "sync_legacy_twitter", False):
                from agent_reach.cookie_extract import (
                    _sync_bird_env,
                    _sync_xfetch_session,
                )

                legacy_results = (
                    (
                        "~/.config/xfetch/session.json",
                        _sync_xfetch_session(auth_token, ct0),
                    ),
                    (
                        "~/.config/bird/credentials.env",
                        _sync_bird_env(auth_token, ct0),
                    ),
                )
                for path, success in legacy_results:
                    outcome = "written" if success else "failed"
                    print(f"  {outcome}: {path}")
                if all(success for _, success in legacy_results):
                    print("  Legacy copies written successfully.")

            print(
                "  凭据未实时验证：不会执行 `twitter status`，因为上游在"
                "验证失败时会自动读取浏览器 Cookie。"
            )
            if not shutil.which("twitter"):
                print(
                    "  [!] twitter-cli 未安装。运行：pipx install twitter-cli"
                )
            else:
                print(
                    "  注意：独立 `twitter` 命令不会读取 Agent Reach 配置；"
                    "直接使用时需显式设置 TWITTER_AUTH_TOKEN/TWITTER_CT0。"
                )
        else:
            print("[X] Could not find auth_token and ct0 in your input.")
            print("   Run `agent-reach configure twitter-cookies` and paste either:")
            print("   1. AUTH_TOKEN and CT0 separated by whitespace")
            print("   2. A Cookie-Editor Header String")
            print("   For automation, pass the same value through --stdin.")
            raise SystemExit(1)

    elif args.key == "youtube-cookies":
        config.set("youtube_cookies_from", value)
        print(f"✅ YouTube cookie source configured: {value}")
        print("   yt-dlp will use cookies from this browser for age-restricted/member videos.")

    elif args.key == "xhs-cookies":
        if not _configure_xhs_cookies(value):
            raise SystemExit(1)

    elif args.key == "github-token":
        config.set("github_token", value)
        print("✅ GitHub token configured!")

    elif args.key == "groq-key":
        config.set("groq_api_key", value)
        print("✅ Groq key configured!")

    elif args.key == "openai-key":
        config.set("openai_api_key", value)
        print("✅ OpenAI key configured!")


def _cmd_transcribe(args):
    """Transcribe a URL or local audio file via an explicitly selected provider."""
    from pathlib import Path

    from agent_reach.transcribe import TranscribeError, transcribe
    from agent_reach.utils.text import scrub_url_credentials

    try:
        text = transcribe(
            args.source,
            provider=args.provider,
            allow_provider_fallback=getattr(
                args,
                "allow_provider_fallback",
                False,
            ),
        )
    except TranscribeError as e:
        print(f"❌ {scrub_url_credentials(e)}")
        sys.exit(1)

    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
        print(f"✅ Transcript written to {args.output}")
    else:
        print(text)


def _parse_twitter_cookie_input(value: str):
    """Parse Twitter cookie input from either separate values or a cookie header."""
    auth_token = None
    ct0 = None

    if "auth_token=" in value and "ct0=" in value:
        # Full cookie string — parse it.
        for part in value.replace(";", " ").split():
            if part.startswith("auth_token="):
                auth_token = part.split("=", 1)[1]
            elif part.startswith("ct0="):
                ct0 = part.split("=", 1)[1]
    elif len(value.split()) == 2 and "=" not in value:
        # Two separate values: AUTH_TOKEN CT0.
        parts = value.split()
        auth_token = parts[0]
        ct0 = parts[1]

    return auth_token, ct0


def _configure_xhs_cookies(value) -> bool:
    """Import cookies into xiaohongshu-mcp Docker container.

    Accepts two formats:
    1. Cookie-Editor JSON export (array of cookie objects)
    2. Header String: "name1=value1; name2=value2; ..."

    The xiaohongshu-mcp container stores cookies at $COOKIES_PATH
    (default: /app/data/cookies.json or cookies.json in workdir).
    Format: JSON array of {name, value, domain, path, expires, httpOnly, secure, sameSite}.
    """
    import json
    import os
    import shutil
    import subprocess

    value = value.strip()
    if not value:
        print("[X] Missing cookie value.")
        print("   Run `agent-reach configure xhs-cookies` and paste the Cookie-Editor export.")
        print("   For automation, pass the same value through --stdin.")
        return False

    # Detect format and parse
    cookies_json = None

    # Try JSON format first (Cookie-Editor JSON export)
    if value.startswith("["):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list) and parsed:
                from agent_reach.utils.url import domain_matches

                valid_cookies = []
                ignored_domains = 0
                ignored_invalid = 0
                for cookie in parsed:
                    if (
                        not isinstance(cookie, dict)
                        or not isinstance(cookie.get("name"), str)
                        or not cookie["name"]
                        or not isinstance(cookie.get("value"), str)
                    ):
                        ignored_invalid += 1
                        continue
                    if not domain_matches(
                        cookie.get("domain", ""),
                        "xiaohongshu.com",
                    ):
                        ignored_domains += 1
                        continue
                    valid_cookies.append(cookie)

                if ignored_domains:
                    print(
                        f"  [!] 已忽略 {ignored_domains} 个非 "
                        "xiaohongshu.com 域 Cookie"
                    )
                if ignored_invalid:
                    print(
                        f"  [!] 已忽略 {ignored_invalid} 个格式无效的 Cookie"
                    )
                if not valid_cookies:
                    print(
                        "[X] Cookie-Editor JSON 中没有有效的 "
                        "xiaohongshu.com 域 Cookie"
                    )
                    return False
                cookies_json = json.dumps(valid_cookies)
                print(
                    f"  Parsed {len(valid_cookies)} "
                    "xiaohongshu.com cookies from JSON format"
                )
            else:
                print("[X] Empty or invalid JSON array")
                return False
        except json.JSONDecodeError as e:
            print(f"[X] Invalid JSON: {e}")
            return False

    # Header String format: "key1=val1; key2=val2; ..."
    if cookies_json is None and "=" in value:
        cookies = []
        for part in value.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            name, val = part.split("=", 1)
            name = name.strip()
            val = val.strip()
            if name:
                cookies.append({
                    "name": name,
                    "value": val,
                    "domain": ".xiaohongshu.com",
                    "path": "/",
                    "expires": -1,
                    "size": len(name) + len(val),
                    "httpOnly": False,
                    "secure": False,
                    "session": True,
                    "sameSite": "Lax",
                })
        if cookies:
            cookies_json = json.dumps(cookies)
            print(f"  Parsed {len(cookies)} cookies from Header String format")
        else:
            print("[X] Could not parse any cookies from input")
            return False

    if not cookies_json:
        print("[X] Could not parse cookies. Accepted formats:")
        print('   1. JSON array: \'[{"name":"x","value":"y","domain":".xiaohongshu.com",...}]\'')
        print('   2. Header String: "key1=val1; key2=val2; ..."')
        return False

    # Find the container
    docker = shutil.which("docker")
    if not docker:
        # No Docker - write to a local file for manual import.
        from agent_reach.utils.paths import (
            PrivatePathError,
            atomic_write_private_text,
            home_dir,
        )

        cookie_path = home_dir() / ".agent-reach" / "xhs-cookies.json"
        try:
            atomic_write_private_text(cookie_path, cookies_json)
        except (OSError, PrivatePathError) as exc:
            print(f"[X] Could not save cookies safely: {exc}")
            return False
        print(f"  Cookies saved to {cookie_path}")
        print("  Docker not found. Copy manually:")
        print(f"  docker cp {cookie_path} xiaohongshu-mcp:/app/data/cookies.json")
        return True

    # Check if xiaohongshu-mcp container is running
    try:
        result = subprocess.run(
            [docker, "ps", "--filter", "name=xiaohongshu-mcp", "--format", "{{.Names}}"],
            capture_output=True, encoding="utf-8", timeout=5,
        )
        container_name = result.stdout.strip()
        if not container_name:
            print("[X] xiaohongshu-mcp container is not running.")
            print("   Start it first:")
            print("   docker run -d --name xiaohongshu-mcp -p 18060:18060 xpzouying/xiaohongshu-mcp")
            return False
    except Exception as e:
        print(f"[X] Could not check Docker: {e}")
        return False

    # Find the cookies path inside the container
    try:
        result = subprocess.run(
            [docker, "exec", container_name, "printenv", "COOKIES_PATH"],
            capture_output=True, encoding="utf-8", timeout=5,
        )
        cookie_path_in_container = result.stdout.strip()
        if not cookie_path_in_container:
            cookie_path_in_container = "/app/cookies.json"  # fallback: absolute path in workdir
    except Exception:
        cookie_path_in_container = "/app/cookies.json"

    # Write cookies into the container
    tmp_path = None
    try:
        # Write to temp file then docker cp
        import tempfile
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            f.write(cookies_json)
            tmp_path = f.name

        result = subprocess.run(
            [docker, "cp", tmp_path, f"{container_name}:{cookie_path_in_container}"],
            capture_output=True, encoding="utf-8", timeout=10,
        )

        if result.returncode != 0:
            print(f"[X] Failed to copy cookies: {result.stderr}")
            return False

        print(f"✅ Cookies written to {container_name}:{cookie_path_in_container}")
        # Restart container so it reloads cookies from disk
        print("  Restarting container to reload cookies...", end=" ", flush=True)
        try:
            restart = subprocess.run(
                [docker, "restart", container_name],
                capture_output=True, encoding="utf-8", timeout=30,
            )
            if restart.returncode != 0:
                detail = (
                    (restart.stderr or "").strip()[:200]
                    or f"exit {restart.returncode}"
                )
                print(f"\n  [!] Could not restart container: {detail}")
                print(f"  Restart manually: docker restart {container_name}")
                return False
            print("done")
        except Exception as e:
            print(f"\n  [!] Could not restart container: {e}")
            print(f"  Restart manually: docker restart {container_name}")
            return False
    except Exception as e:
        print(f"[X] Failed to write cookies: {e}")
        return False
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                _ignored = None  # intentional best-effort fallback
            except OSError as e:
                print(f"  [!] Could not remove temporary cookie file: {e}")

    # Verify login status via mcporter
    mcporter = shutil.which("mcporter")
    if mcporter:
        print("  Verifying login status...", end=" ")
        try:
            result = subprocess.run(
                [mcporter, "call", "xiaohongshu.check_login_status()"],
                capture_output=True, encoding="utf-8", errors="replace", timeout=15,
            )
            if "已登录" in result.stdout or "logged" in result.stdout.lower():
                print("✅ Login verified!")
            else:
                print("[!] Login check returned unexpected result:")
                print(f"  {result.stdout.strip()[:200]}")
                print("  Cookies were written but login might not be valid. Try fresh cookies.")
        except Exception as e:
            print(f"[!] Could not verify: {e}")
    else:
        print("  (mcporter not found, skipping verification)")
    return True


def _cmd_setup():
    import getpass

    from agent_reach.config import Config

    config = Config()
    print()
    print("Agent Reach Setup")
    print("=" * 40)
    print()

    # Step 1: Exa (via mcporter, no API key required)
    import shutil
    import subprocess

    print("【推荐】全网搜索 — Exa（通过 mcporter）")
    print("  免费，无需 API Key")

    if not shutil.which("mcporter"):
        print("  当前状态: -- mcporter 未安装")
        print("  安装：npm install -g mcporter")
        print("  然后：mcporter config add exa https://mcp.exa.ai/mcp --scope home")
        print()
    else:
        try:
            from agent_reach.channels.mcporter import (
                McporterConfigError,
                configured_server_names,
            )

            r = subprocess.run(
                ["mcporter", "config", "list", "--json"],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if r.returncode != 0:
                raise McporterConfigError("mcporter 配置查询失败")
            if "exa" in configured_server_names(r.stdout):
                print("  当前状态: ✅ 已配置")
            else:
                print("  当前状态: -- 未配置")
                setup_now = input("  现在自动配置 Exa 吗？[Y/n]: ").strip().lower()
                if setup_now in ("", "y", "yes"):
                    add_r = subprocess.run(
                        [
                            "mcporter",
                            "config",
                            "add",
                            "exa",
                            "https://mcp.exa.ai/mcp",
                            "--scope",
                            "home",
                        ],
                        capture_output=True, encoding="utf-8", errors="replace", timeout=10,
                    )
                    if add_r.returncode == 0:
                        print("  ✅ Exa 已配置")
                    else:
                        print("  [!] 自动配置失败，请手动执行：")
                        print("     mcporter config add exa https://mcp.exa.ai/mcp --scope home")
        except Exception:
            print("  [!] 无法检查 Exa 配置，请手动执行：")
            print("     mcporter config add exa https://mcp.exa.ai/mcp --scope home")
        print()

    # Step 2: GitHub token
    print("【可选】GitHub Token — 提高 API 限额")
    print("  无 token: 60 次/小时 | 有 token: 5000 次/小时")
    print("  获取: https://github.com/settings/tokens (无需任何权限)")
    current = config.get("github_token")
    if current:
        print("  当前状态: ✅ 已配置")
    else:
        key = getpass.getpass("  GITHUB_TOKEN (回车跳过): ").strip()
        if key:
            config.set("github_token", key)
            print("  ✅ GitHub API 已提升至 5000 次/小时！")
        else:
            print("  跳过。公开 API 也能用")
    print()

    # Step 3: Reddit — rdt-cli
    print("【信息】Reddit — 必须登录态（无零配置路径）。桌面推荐 OpenCLI；或 rdt-cli：")
    print(f"  安装：pipx install '{_RDT_GIT_SOURCE}'")
    print("  然后运行：rdt login（需先在浏览器登录 reddit.com）")
    print()

    # Step 4: Groq (Whisper)
    print("【可选】Groq API — 视频无字幕时的语音转文字")
    print("  免费额度，注册: https://console.groq.com")
    current = config.get("groq_api_key")
    if current:
        print("  当前状态: ✅ 已配置")
    else:
        key = getpass.getpass("  GROQ_API_KEY (回车跳过): ").strip()
        if key:
            config.set("groq_api_key", key)
            print("  ✅ 语音转文字已开启！")
        else:
            print("  跳过")
    print()

    # Summary
    print("=" * 40)
    print(f"✅ 配置已保存到 {config.config_path}")
    print("运行 agent-reach doctor 查看完整状态")
    print()


def _github_get_with_retry(url, timeout=10, retries=3, sleeper=time.sleep):
    """GET GitHub API with retry/backoff and basic error classification."""
    import requests

    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, timeout=timeout)
        except requests.exceptions.RequestException as exc:
            if attempt >= retries:
                return None, _classify_update_error(exc), attempt
            sleeper(2 ** (attempt - 1))
            continue

        err_kind = _classify_github_response_error(resp)
        if err_kind in ("rate_limit", "server_error"):
            if attempt >= retries:
                return None, err_kind, attempt
            delay = 2 ** (attempt - 1)
            retry_after = resp.headers.get("Retry-After")
            if err_kind == "rate_limit" and retry_after:
                with contextlib.suppress(Exception):
                    delay = max(delay, float(retry_after))
            sleeper(delay)
            continue

        return resp, None, attempt

    return None, "unknown", retries


#: Full update = package + upstream tools + skill. The one-liner walks an
#: agent through all three (docs/update.md); bare pip only updates the package.
_UPDATE_INSTRUCTIONS = (
    "更新方式（推荐，复制这句话给你的 AI Agent，会完整更新本体+上游工具+skill）：\n"
    "  帮我更新 Agent Reach：https://raw.githubusercontent.com/Panniantong/agent-reach/main/docs/update.md\n"
    "仅更新本体（不含上游工具和 skill）：\n"
    "  pip install --upgrade https://github.com/Panniantong/agent-reach/archive/main.zip"
)


def _cmd_check_update():
    """Check for newer versions on GitHub."""
    from agent_reach import __version__

    print(f"当前版本: v{__version__}")
    release_url = "https://api.github.com/repos/Panniantong/Agent-Reach/releases/latest"
    commit_url = "https://api.github.com/repos/Panniantong/Agent-Reach/commits/main"

    # Fetch latest release with retry/backoff.
    resp, err, attempts = _github_get_with_retry(release_url, timeout=10, retries=3)
    if err:
        print(f"[!] 无法检查更新（{_update_error_text(err)}，已重试 {attempts} 次）")
        return "error"

    if resp.status_code == 200:
        data = resp.json()
        latest = data.get("tag_name", "").lstrip("v")
        body = data.get("body", "")

        if latest and _is_newer_version(latest, __version__):
            print(f"最新版本: v{latest} ← 有更新！")
            if body:
                print()
                print("更新内容：")
                # Show first 20 lines of release notes
                for line in body.strip().split("\n")[:20]:
                    print(f"  {line}")
            print()
            print(_UPDATE_INSTRUCTIONS)
            return "update_available"
        print("✅ 已是最新版本")
        return "up_to_date"

    release_err = _classify_github_response_error(resp)
    if release_err == "rate_limit":
        print("[!] 无法检查更新（GitHub API 速率限制，请稍后重试）")
        return "error"

    # No releases yet, fall back to latest main commit.
    resp2, err2, attempts2 = _github_get_with_retry(commit_url, timeout=10, retries=2)
    if err2:
        print(f"[!] 无法检查更新（{_update_error_text(err2)}，已重试 {attempts + attempts2} 次）")
        return "error"
    if resp2.status_code == 200:
        commit = resp2.json()
        sha = commit.get("sha", "")[:7]
        msg = commit.get("commit", {}).get("message", "").split("\n")[0]
        date = commit.get("commit", {}).get("committer", {}).get("date", "")[:10]
        print(f"最新提交: {sha} ({date}) {msg}")
        print()
        print(_UPDATE_INSTRUCTIONS)
        return "unknown"

    commit_err = _classify_github_response_error(resp2)
    if commit_err == "rate_limit":
        print("[!] 无法检查更新（GitHub API 速率限制，请稍后重试）")
        return "error"

    print(f"[!] 无法检查更新（GitHub 返回 {resp2.status_code}）")
    return "error"


def _cmd_watch():
    """Quick health check + update check, designed for scheduled tasks.

    Only outputs problems. If everything is fine, outputs a single line.
    """
    from agent_reach import __version__
    from agent_reach.config import Config
    from agent_reach.doctor import check_all

    config = Config(read_only=True)
    issues = []

    # Check channels
    results = check_all(config)
    ok = sum(1 for r in results.values() if r["status"] == "ok")
    total = len(results)

    # Find broken channels (were working, now broken)
    for key, r in results.items():
        if r["status"] in ("off", "error"):
            issues.append(f"[X] {r['name']}：{r['message']}")
        elif r["status"] == "warn":
            issues.append(f"[!] {r['name']}：{r['message']}")

    # Check for updates
    update_available = False
    new_version = ""
    release_body = ""
    resp, err, _attempts = _github_get_with_retry(
        "https://api.github.com/repos/Panniantong/Agent-Reach/releases/latest",
        timeout=10,
        retries=2,
    )
    if not err and resp and resp.status_code == 200:
        data = resp.json()
        latest = data.get("tag_name", "").lstrip("v")
        if latest and _is_newer_version(latest, __version__):
            update_available = True
            new_version = latest
            release_body = data.get("body", "")

    # Output
    if not issues and not update_available:
        print(f"Agent Reach: 全部正常 ({ok}/{total} 渠道可用，v{__version__} 已是最新)")
        return

    print("Agent Reach 监控报告")
    print("=" * 40)
    print(f"版本: v{__version__}  |  渠道: {ok}/{total}")

    if issues:
        print()
        for issue in issues:
            print(f"  {issue}")

    if update_available:
        print()
        print(f"新版本可用: v{new_version}")
        if release_body:
            for line in release_body.strip().split("\n")[:10]:
                print(f"    {line}")
        print("  更新（一句话发给 Agent 即可完整更新）：")
        print("    帮我更新 Agent Reach：https://raw.githubusercontent.com/Panniantong/agent-reach/main/docs/update.md")


if __name__ == "__main__":
    main()
