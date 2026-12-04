"""Build the Agent Reach subcommands and validate command-line option combinations."""

import argparse


def parse_command_line(parser: argparse.ArgumentParser, version: str) -> argparse.Namespace:
    parser.add_argument("-v", "--verbose", action="store_true", help="Show debug logs")
    parser.add_argument("--version", action="version", version=f"Agent Reach v{version}")
    sub = parser.add_subparsers(dest="command", help="Available commands")

    # ── setup ──
    sub.add_parser("setup", help="Interactive configuration wizard")

    # ── install ──
    p_install = sub.add_parser("install", help="One-shot installer with flags")
    p_install.add_argument("--env", choices=["local", "server", "auto"], default="auto",
                           help="Environment: local, server, or auto-detect")
    p_install.add_argument("--proxy", default="",
                           help="Network proxy saved for agents to export as HTTP(S)_PROXY "
                                "in restricted networks (http://user:pass@ip:port)")
    install_mode = p_install.add_mutually_exclusive_group()
    install_mode.add_argument(
        "--system",
        action="store_true",
        help="Explicitly allow system dependency, global tool, config, and skill installation",
    )
    install_mode.add_argument(
        "--safe",
        action="store_true",
        help="Safe check-only mode (default; retained for compatibility)",
    )
    p_install.add_argument("--dry-run", action="store_true",
                           help="Show what would be done without making any changes")
    p_install.add_argument("--channels", default="",
                           help="Comma-separated optional channels to install "
                                "(twitter,xiaoyuzhou,xueqiu,xiaohongshu,"
                                "reddit,facebook,instagram,bilibili,linkedin,boss,all)")

    # ── configure ──
    p_conf = sub.add_parser("configure", help="Set a config value or auto-extract from browser")
    p_conf.add_argument("key", nargs="?", default=None,
                        choices=["proxy", "github-token", "groq-key", "openai-key",
                                 "twitter-cookies", "youtube-cookies",
                                 "xhs-cookies"],
                        help="What to configure (omit if using --from-browser)")
    p_conf.add_argument("value", nargs="*", help="The value(s) to set")
    p_conf.add_argument(
        "--stdin",
        dest="read_stdin",
        action="store_true",
        help="Read the value from stdin instead of exposing it in process arguments",
    )
    p_conf.add_argument("--from-browser", metavar="BROWSER",
                        choices=["chrome", "firefox", "edge", "brave", "opera"],
                        help="Extract cookies for one explicitly selected platform")
    p_conf.add_argument(
        "--platform",
        choices=["twitter", "xiaohongshu", "bilibili", "xueqiu"],
        help="Platform to import (required with --from-browser)",
    )
    p_conf.add_argument(
        "--profile",
        help="Exact browser profile; a missing profile fails instead of falling back",
    )
    p_conf.add_argument(
        "--sync-legacy-twitter",
        action="store_true",
        help="With twitter-cookies, also write legacy xfetch/bird credential files",
    )

    # ── doctor ──
    p_doctor = sub.add_parser("doctor", help="Check platform availability")
    p_doctor.add_argument("--json", action="store_true",
                          help="Output machine-readable JSON instead of the text report")
    p_doctor.add_argument("--public", action="store_true",
                          help="Inspect public reader capabilities without account/config inspection")
    from agent_reach.reading import cli as reading_cli
    reading_cli.add_doctor_options(p_doctor)
    reading_cli.add_commands(sub, include_doctor=False)

    # ── uninstall ──
    p_uninstall = sub.add_parser("uninstall", help="Remove all Agent Reach config, tokens, and skill files")
    p_uninstall.add_argument("--dry-run", action="store_true",
                             help="Show what would be removed without making any changes")
    p_uninstall.add_argument("--keep-config", action="store_true",
                             help="Remove skill files only, keep ~/.agent-reach/ config and tokens")

    # ── skill ──
    p_skill = sub.add_parser("skill", help="Manage agent skill registration")
    p_skill_group = p_skill.add_mutually_exclusive_group(required=True)
    p_skill_group.add_argument("--install", action="store_true",
                               help="Install SKILL.md to agent skill directories")
    p_skill_group.add_argument("--uninstall", action="store_true",
                               help="Remove SKILL.md from agent skill directories")

    # ── format ──
    p_format = sub.add_parser("format", help="Clean and format platform API output")
    p_format.add_argument("platform", choices=["xhs"], help="Platform to format (xhs)")

    # ── check-update ──
    # ── transcribe ──
    p_tr = sub.add_parser("transcribe", help="Transcribe a URL or local audio file (Whisper via Groq/OpenAI)")
    p_tr.add_argument("source", help="Audio/video URL or local file path")
    p_tr.add_argument("--provider", choices=["auto", "groq", "openai"], default="auto",
                      help="Transcription provider (default: first configured provider)")
    p_tr.add_argument(
        "--allow-provider-fallback",
        action="store_true",
        help=(
            "With --provider auto, allow sending audio to the next "
            "configured provider after a failure"
        ),
    )
    p_tr.add_argument("-o", "--output", default=None,
                      help="Write transcript to a file instead of stdout")

    sub.add_parser("check-update", help="Check for new versions and changes")

    # ── watch ──
    sub.add_parser("watch", help="Quick health check + update check (for scheduled tasks)")

    # ── version ──
    sub.add_parser("version", help="Show version")

    args = parser.parse_args()

    if args.command == "doctor" and (args.live or args.only) and not args.public:
        p_doctor.error("--live/--only require --public")

    if args.command == "configure" and args.from_browser:
        if args.read_stdin:
            p_conf.error("--stdin cannot be combined with --from-browser")
        if not args.platform:
            p_conf.error("--platform is required with --from-browser")
        manual_keys = {
            "twitter": "twitter-cookies",
            "xiaohongshu": "xhs-cookies",
        }
        if args.platform in manual_keys:
            p_conf.error(
                f"{args.platform} requires Cookie-Editor export; use "
                f"`agent-reach configure {manual_keys[args.platform]} ...`"
            )
        if args.profile and args.from_browser not in {"chrome", "edge", "brave"}:
            p_conf.error(
                "--profile is supported only for Chrome/Edge/Brave"
            )
        if args.sync_legacy_twitter:
            p_conf.error("--sync-legacy-twitter is only valid with twitter-cookies")
    elif args.command == "configure":
        if args.read_stdin and args.value:
            p_conf.error("--stdin cannot be combined with a positional value")
        if args.read_stdin and not args.key:
            p_conf.error("--stdin requires a configure key")
        if args.profile or args.platform:
            p_conf.error("--platform/--profile require --from-browser")
        if args.sync_legacy_twitter and args.key != "twitter-cookies":
            p_conf.error("--sync-legacy-twitter is only valid with twitter-cookies")

    if (
        args.command == "transcribe"
        and args.allow_provider_fallback
        and args.provider != "auto"
    ):
        p_tr.error("--allow-provider-fallback requires --provider auto")
    return args
