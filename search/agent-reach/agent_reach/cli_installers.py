"""System, platform, and optional tool installation helpers for Agent Reach."""

import contextlib
import os


def _install_system_deps():
    """Install system dependencies through an existing OS package manager."""
    import platform
    import shutil
    import subprocess

    print("Checking system dependencies...")

    gh_installed = bool(shutil.which("gh"))
    node_installed = bool(shutil.which("node") and shutil.which("npm"))

    if gh_installed:
        print("  ✅ gh CLI already installed")
    if node_installed:
        print("  ✅ Node.js already installed")

    missing_labels = []
    if not gh_installed:
        missing_labels.append("gh CLI")
    if not node_installed:
        missing_labels.append("Node.js")
    system_install_ok = not missing_labels

    os_type = platform.system().lower()
    if missing_labels and os_type == "linux":
        apt_get = shutil.which("apt-get")
        if not apt_get:
            system_install_ok = False
            print(
                "  [!]  Missing system dependencies: "
                f"{', '.join(missing_labels)}. apt-get is not available; "
                "install them manually."
            )
        else:
            packages = []
            if not gh_installed:
                packages.append("gh")
            if not node_installed:
                packages.extend(("nodejs", "npm"))
            print(f"  Installing {', '.join(missing_labels)} with apt-get...")
            try:
                update_result = subprocess.run(
                    [apt_get, "update", "-qq"],
                    capture_output=True,
                    timeout=120,
                )
                if update_result.returncode != 0:
                    system_install_ok = False
                    print(
                        "  [!]  apt-get update failed; no packages were installed."
                    )
                else:
                    install_result = subprocess.run(
                        [apt_get, "install", "-y", "-qq", *packages],
                        capture_output=True,
                        timeout=180,
                    )
                    if install_result.returncode == 0:
                        system_install_ok = True
                        print(
                            "  ✅ Installed with apt-get: "
                            f"{', '.join(missing_labels)}"
                        )
                    else:
                        system_install_ok = False
                        print(
                            "  [!]  apt-get install failed for: "
                            f"{', '.join(missing_labels)}"
                        )
            except (OSError, subprocess.TimeoutExpired):
                system_install_ok = False
                print(
                    "  [!]  apt-get failed for: "
                    f"{', '.join(missing_labels)}"
                )
    elif missing_labels and os_type == "darwin":
        brew = shutil.which("brew")
        if not brew:
            system_install_ok = False
            print(
                "  [!]  Missing system dependencies: "
                f"{', '.join(missing_labels)}. Homebrew is not available; "
                "install them manually."
            )
        else:
            system_install_ok = True
            brew_packages = []
            if not gh_installed:
                brew_packages.append(("gh", "gh CLI"))
            if not node_installed:
                brew_packages.append(("node", "Node.js"))
            for package, label in brew_packages:
                print(f"  Installing {label} with Homebrew...")
                try:
                    undici_result = subprocess.run(
                        [brew, "install", package],
                        capture_output=True,
                        timeout=180,
                    )
                    if undici_result.returncode == 0:
                        print(f"  ✅ {label} installed")
                    else:
                        system_install_ok = False
                        print(f"  [!]  {label} install failed")
                except (OSError, subprocess.TimeoutExpired):
                    system_install_ok = False
                    print(f"  [!]  {label} install failed")
    elif missing_labels:
        system_install_ok = False
        print(
            "  [!]  Missing system dependencies: "
            f"{', '.join(missing_labels)}. Install them manually."
        )

    # ── undici (proxy support for Node.js fetch) ──
    npm_cmd = shutil.which("npm")
    if npm_cmd:
        try:
            npm_root_result = subprocess.run(
                [npm_cmd, "root", "-g"],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            npm_root_result = None

        if npm_root_result is None or npm_root_result.returncode != 0:
            print(
                "  -- Could not inspect global npm packages; "
                "skipping optional undici install"
            )
        else:
            npm_root = npm_root_result.stdout.strip()
            undici_path = (
                os.path.join(npm_root, "undici", "index.js")
                if npm_root
                else ""
            )
            if os.path.exists(undici_path):
                print("  ✅ undici already installed (Node.js proxy support)")
            else:
                try:
                    result = subprocess.run(
                        [npm_cmd, "install", "-g", "undici"],
                        capture_output=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=60,
                    )
                    if result.returncode == 0:
                        print("  ✅ undici installed (Node.js proxy support)")
                    else:
                        print(
                            "  -- undici install failed "
                            "(optional — may not work behind proxies)"
                        )
                except (OSError, subprocess.TimeoutExpired):
                    print(
                        "  -- undici install failed "
                        "(optional — may not work behind proxies)"
                    )

    # ── yt-dlp JS runtime config (YouTube requires external JS runtime) ──
    if shutil.which("deno"):
        print("  ✅ yt-dlp can use the installed Deno JS runtime")
    elif shutil.which("node"):
        from agent_reach.channels.youtube import (
            _JS_RUNTIMES_SUPPORTED_FROM,
            _parse_ytdlp_version,
        )
        from agent_reach.utils.paths import (
            PrivatePathError,
            atomic_write_private_text,
            get_ytdlp_config_path,
            read_small_text_no_follow,
        )

        ytdlp_cmd = shutil.which("yt-dlp")
        installed_version = None
        if ytdlp_cmd:
            try:
                version_result = subprocess.run(
                    [ytdlp_cmd, "--version"],
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                if version_result.returncode == 0:
                    installed_version = _parse_ytdlp_version(
                        version_result.stdout.strip()
                    )
            except (OSError, subprocess.TimeoutExpired):
                installed_version = None

        if (
            installed_version is None
            or installed_version < _JS_RUNTIMES_SUPPORTED_FROM
        ):
            print(
                "  -- 未写入 yt-dlp JS runtime 配置：yt-dlp 缺失、过旧或"
                "版本无法确认。先升级：python -m pip install -U "
                '"yt-dlp[default]"'
            )
        else:
            ytdlp_config = get_ytdlp_config_path()
            try:
                existing_config = read_small_text_no_follow(
                    ytdlp_config,
                    max_bytes=1024 * 1024,
                )
                if (
                    existing_config is not None
                    and "--js-runtimes" in existing_config
                ):
                    print("  ✅ yt-dlp JS runtime already configured")
                else:
                    existing_config = existing_config or ""
                    separator = (
                        ""
                        if not existing_config
                        or existing_config.endswith(("\n", "\r"))
                        else "\n"
                    )
                    atomic_write_private_text(
                        ytdlp_config,
                        existing_config
                        + separator
                        + "--js-runtimes node\n",
                    )
                    print(
                        "  ✅ yt-dlp configured to use Node.js as JS runtime "
                        "(YouTube)"
                    )
            except (OSError, UnicodeError, ValueError, PrivatePathError):
                print(
                    "  -- Could not configure yt-dlp JS runtime "
                    "(YouTube may not work)"
                )

    # NOTE: twitter-cli, xiaoyuzhou, xhs-cli etc. are optional.
    # They are installed via --channels flag, not here.
    # See CHANNEL_INSTALLERS in _cmd_install().
    return system_install_ok


def _install_xiaoyuzhou_deps():
    """Install Xiaoyuzhou podcast transcription script."""
    import shutil

    from agent_reach.config import Config
    from agent_reach.utils.paths import PrivatePathError, atomic_write_private_text

    config = Config()
    print("Setting up Xiaoyuzhou podcast transcription...")

    tools_dir = os.path.expanduser("~/.agent-reach/tools/xiaoyuzhou")
    script_dst = os.path.join(tools_dir, "transcribe.sh")

    script_src = os.path.join(
        os.path.dirname(__file__),
        "scripts",
        "transcribe_xiaoyuzhou.sh",
    )
    script_ok = False
    if os.path.isfile(script_src):
        existed = os.path.isfile(script_dst)
        try:
            with open(script_src, encoding="utf-8") as source:
                script_text = source.read()
            atomic_write_private_text(script_dst, script_text)
            os.chmod(script_dst, 0o700)
            action = "updated" if existed else "installed"
            print(f"  ✅ Xiaoyuzhou transcription script {action}")
            script_ok = True
        except (OSError, UnicodeError, PrivatePathError) as exc:
            print(f"  [!]  Failed to install script: {exc}")
    else:
        print("  [!]  Script source not found in package")

    # Check ffmpeg
    ffmpeg_ok = bool(shutil.which("ffmpeg"))
    if ffmpeg_ok:
        print("  ✅ ffmpeg available")
    else:
        print("  -- ffmpeg not found. Install: apt install -y ffmpeg (or brew install ffmpeg)")

    # Check GROQ_API_KEY
    has_key = bool(os.environ.get("GROQ_API_KEY")) or bool(config.get("groq_api_key"))
    if has_key:
        print("  ✅ Groq API key configured")
    else:
        print("  -- Groq API key not set. Get free key at https://console.groq.com")
        print("     Then run: agent-reach configure groq-key（隐藏输入）")
    return script_ok and ffmpeg_ok


def _install_twitter_deps():
    """Install twitter-cli for Twitter search + timeline."""
    import shutil
    import subprocess

    print("Setting up Twitter (twitter-cli)...")
    if shutil.which("twitter"):
        print("  ✅ twitter-cli already installed")
        return True
    for tool, args in [
        ("pipx", ["install", "twitter-cli"]),
        ("uv", ["tool", "install", "twitter-cli"]),
    ]:
        tool_cmd = shutil.which(tool)
        if tool_cmd:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                result = subprocess.run(
                    [tool_cmd, *args], capture_output=True, encoding="utf-8",
                    errors="replace", timeout=120,
                )
                if result.returncode == 0 and shutil.which("twitter"):
                    print("  ✅ twitter-cli installed")
                    return True
    print("  [!]  twitter-cli install failed. Run: pipx install twitter-cli")
    return False


def _install_opencli_deps():
    """Install OpenCLI — cross-platform backend riding the user's Chrome session.

    Desktop-only. The npm package installs automatically; the Chrome
    extension CANNOT be installed programmatically (Chrome security model),
    so we print a one-click guide instead.
    """
    import shutil
    import subprocess

    from agent_reach.backends import (
        OPENCLI_EXTENSION_URL,
        OPENCLI_PACKAGE,
        opencli_status,
        opencli_summary,
    )

    print("Setting up OpenCLI (browser-session backend, desktop only)...")
    st = opencli_status()
    if st.installed and not st.broken:
        print(f"  ✅ {opencli_summary(st)}")
        if not st.ready:
            print(f"  {st.hint}")
        return True

    npm_cmd = shutil.which("npm")
    if not npm_cmd:
        print("  [!]  OpenCLI requires Node.js ≥ 20. Install Node first:")
        print("       https://nodejs.org  （或 brew install node）")
        return False

    try:
        install_result = subprocess.run(
            [npm_cmd, "install", "-g", OPENCLI_PACKAGE],
            capture_output=True, encoding="utf-8", errors="replace", timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired):
        install_result = None

    st = opencli_status()
    if (
        install_result is not None
        and install_result.returncode == 0
        and st.installed
        and not st.broken
    ):
        print("  ✅ OpenCLI installed")
        print("  最后一步（必须手动，Chrome 安全限制）：安装浏览器扩展")
        print(f"    1. 打开 {OPENCLI_EXTENSION_URL}")
        print("    2. 点「添加至 Chrome」")
        print("    3. 运行 `opencli doctor` 验证连接")
        return True
    else:
        print(f"  [!]  OpenCLI install failed. Run: npm install -g {OPENCLI_PACKAGE}")
        return False


def _install_bili_deps():
    """Install bili-cli for Bilibili hot/rank/search."""
    import shutil
    import subprocess

    print("Setting up Bilibili (bili-cli)...")
    if shutil.which("bili"):
        print("  ✅ bili-cli already installed")
        return True
    for tool, args in [
        ("pipx", ["install", "bilibili-cli"]),
        ("uv", ["tool", "install", "bilibili-cli"]),
    ]:
        tool_cmd = shutil.which(tool)
        if tool_cmd:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                result = subprocess.run(
                    [tool_cmd, *args], capture_output=True, encoding="utf-8",
                    errors="replace", timeout=120,
                )
                if result.returncode == 0 and shutil.which("bili"):
                    print("  ✅ bili-cli installed")
                    return True
    print("  [!]  bili-cli install failed. Run: pipx install bilibili-cli")
    return False


def _install_system_deps_safe():
    """Safe mode: check what's installed, print instructions for what's missing."""
    import shutil

    print("Checking system dependencies (safe mode — no auto-install)...")

    deps = [
        ("gh", ["gh"], "GitHub CLI", "https://cli.github.com — or: apt install gh / brew install gh"),
        ("node", ["node", "npm"], "Node.js", "https://nodejs.org — or: apt install nodejs npm"),
    ]

    missing = []
    for name, binaries, label, install_hint in deps:
        found = all(shutil.which(b) for b in binaries)
        if found:
            print(f"  ✅ {label} already installed")
        else:
            print(f"  -- {label} not found")
            missing.append((label, install_hint))

    if missing:
        print()
        print("  To install missing dependencies manually:")
        for label, hint in missing:
            print(f"    {label}: {hint}")
    else:
        print("  All system dependencies are installed!")


def _install_system_deps_dryrun():
    """Dry-run: just show what would be checked/installed."""
    import shutil

    print("[dry-run] System dependency check:")

    checks = [
        ("gh CLI", ["gh"], "apt-get install gh / brew install gh"),
        (
            "Node.js",
            ["node", "npm"],
            "apt-get install nodejs npm / brew install node",
        ),
    ]

    for label, binaries, method in checks:
        found = all(shutil.which(b) for b in binaries)
        if found:
            print(f"  ✅ {label}: already installed, skip")
        else:
            print(f"  {label}: would install via: {method}")


def _install_mcporter():
    """Install mcporter and configure Exa search."""
    import shutil
    import subprocess

    print("Setting up mcporter (search backend)...")

    mcporter_cmd = shutil.which("mcporter")
    if mcporter_cmd:
        print("  ✅ mcporter already installed")
    else:
        npm_cmd = shutil.which("npm")
        if not npm_cmd:
            print("  [!]  mcporter requires Node.js. Install Node.js first:")
            print("     https://nodejs.org/")
            return False
        try:
            install_result = subprocess.run(
                [npm_cmd, "install", "-g", "mcporter"],
                capture_output=True, encoding="utf-8", errors="replace", timeout=120,
            )
            mcporter_cmd = shutil.which("mcporter")
            if install_result.returncode == 0 and mcporter_cmd:
                print("  ✅ mcporter installed")
            else:
                print("  [X] mcporter install failed. Retry: npm install -g mcporter (check network/timeout), or try: npx mcporter@latest list")
                return False
        except (OSError, subprocess.TimeoutExpired) as e:
            print(f"  [X] mcporter install failed: {e}")
            return False

    # Configure Exa MCP (free, no key needed)
    try:
        from agent_reach.channels.mcporter import (
            McporterConfigError,
            configured_server_names,
        )

        r = subprocess.run(
            [mcporter_cmd, "config", "list", "--json"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if r.returncode != 0:
            raise McporterConfigError("mcporter 配置查询失败")
        server_names = configured_server_names(r.stdout)
        if "exa" not in server_names:
            add_result = subprocess.run(
                [
                    mcporter_cmd,
                    "config",
                    "add",
                    "exa",
                    "https://mcp.exa.ai/mcp",
                    "--scope",
                    "home",
                ],
                capture_output=True, encoding="utf-8", errors="replace", timeout=10,
            )
            if add_result.returncode == 0:
                print("  ✅ Exa search configured (free, no API key needed)")
                return True
            else:
                print(
                    "  [!]  Could not configure Exa. Run manually: "
                    "mcporter config add exa https://mcp.exa.ai/mcp --scope home"
                )
                return False
        else:
            print("  ✅ Exa search already configured")
            return True
    except Exception:
        print("  [!]  Could not configure Exa. Run manually: mcporter config add exa https://mcp.exa.ai/mcp --scope home")
        return False


def _install_mcporter_safe():
    """Safe mode: check mcporter status, print instructions."""
    import shutil

    print("Checking mcporter (safe mode)...")

    if shutil.which("mcporter"):
        print("  ✅ mcporter already installed")
        print("  To configure Exa search: mcporter config add exa https://mcp.exa.ai/mcp --scope home")
    else:
        print("  -- mcporter not installed")
        print("  To install: npm install -g mcporter")
        print("  Then configure Exa: mcporter config add exa https://mcp.exa.ai/mcp --scope home")


def _detect_environment():
    """Auto-detect if running on local computer or server."""
    import os

    # Check common server indicators
    indicators = 0

    # SSH session
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT"):
        indicators += 2

    # Docker / container
    if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
        indicators += 2

    # No display (headless)
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        indicators += 1

    # Cloud VM identifiers
    for cloud_file in ["/sys/hypervisor/uuid", "/sys/class/dmi/id/product_name"]:
        if os.path.exists(cloud_file):
            with contextlib.suppress(Exception):
                with open(cloud_file) as f:
                    content = f.read().lower()
                if any(x in content for x in ["amazon", "google", "microsoft", "digitalocean", "linode", "vultr", "hetzner"]):
                    indicators += 2

    # systemd-detect-virt
    with contextlib.suppress(Exception):
        import subprocess
        result = subprocess.run(["systemd-detect-virt"], capture_output=True, encoding="utf-8", errors="replace", timeout=3)
        if result.returncode == 0 and result.stdout.strip() != "none":
            indicators += 1

    return "server" if indicators >= 2 else "local"
