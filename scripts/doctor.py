#!/usr/bin/env python3
"""Unified 5-layer health diagnostics for Windows WebSearchCrawl stack."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tomllib
import winreg
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.env import (
    APP_ROOT,
    BIN_DIR,
    BROWSERS_DIR,
    CONFIG_DIR,
    SRC_ROOT,
    VENV_DIR,
    ensure_utf8_stdio,
    find_agent_browser_js,
    find_anymd_js,
    find_chrome,
    find_context7_js,
    find_defuddle_js,
    find_ffmpeg,
    find_fpchromium,
    find_mcporter_js,
    find_node,
    find_open_websearch_js,
    find_opencli_js,
    find_ytdlp,
    wsl_home_posix,
    wsl_home_unc,
)

ensure_utf8_stdio()
PY_EXE = str(VENV_DIR / "Scripts" / "python.exe")
SENTINEL_BEGIN = "<!-- BEGIN web-search-crawl-default -->"
SENTINEL_END = "<!-- END web-search-crawl-default -->"


def _run_json_cmd(cmd: list[str], timeout: float = 30.0) -> tuple[bool, Any]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(SRC_ROOT),
        )
        data = json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}
        return proc.returncode == 0, data
    except Exception as exc:
        return False, {"error": f"{type(exc).__name__}: {exc}"}


def _check_mcp_and_skills() -> dict[str, Any]:
    home = Path.home()
    out: dict[str, Any] = {}
    required_mcps = {"agent-reach", "crawl-kit", "github", "context7", "deepwiki"}

    agy_path = home / ".gemini" / "config" / "mcp_config.json"
    try:
        agy_data = json.loads(agy_path.read_text(encoding="utf-8"))
        agy_srv = agy_data.get("mcpServers", {})
        out["agy_mcp"] = {"ok": required_mcps.issubset(agy_srv), "servers": sorted(agy_srv)}
    except Exception as exc:
        out["agy_mcp"] = {"ok": False, "error": str(exc)}

    codex_path = home / ".codex" / "config.toml"
    try:
        codex_data = tomllib.loads(codex_path.read_text(encoding="utf-8"))
        cx_srv = codex_data.get("mcp_servers", {})
        out["codex_mcp"] = {"ok": required_mcps.issubset(cx_srv), "servers": sorted(cx_srv)}
    except Exception as exc:
        out["codex_mcp"] = {"ok": False, "error": str(exc)}

    claude_path = home / ".claude.json"
    try:
        claude_data = json.loads(claude_path.read_text(encoding="utf-8"))
        cl_srv = claude_data.get("mcpServers", {})
        out["claude_mcp"] = {"ok": required_mcps.issubset(cl_srv), "servers": sorted(cl_srv)}
    except Exception as exc:
        out["claude_mcp"] = {"ok": False, "error": str(exc)}

    if not (SRC_ROOT / "skill" / "SKILL.md").is_file():
        out["skills"] = {"ok": True, "mode": "pruned_minimal_agents_md", "detail": {}}
    else:
        skills = {}
        for label, p in [
            ("agy", home / ".gemini" / "config" / "skills" / "web-search-crawl" / "SKILL.md"),
            ("codex", home / ".codex" / "skills" / "web-search-crawl" / "SKILL.md"),
            ("claude", home / ".claude" / "skills" / "web-search-crawl" / "SKILL.md"),
        ]:
            skills[label] = p.is_file()
        out["skills"] = {"ok": all(skills.values()), "detail": skills}

    target_norm = os.path.normcase(os.path.normpath(str(BIN_DIR)))
    in_path = False
    pt_cfg_expected = CONFIG_DIR / "pinchtab.json"
    pt_reg_ok = False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            val, _ = winreg.QueryValueEx(key, "Path")
            parts = [p.strip().strip('"') for p in str(val).split(";") if p.strip()]
            in_path = any(os.path.normcase(os.path.normpath(p)) == target_norm for p in parts)
            try:
                pt_val, _ = winreg.QueryValueEx(key, "PINCHTAB_CONFIG")
                pt_reg_ok = os.path.normcase(os.path.normpath(str(pt_val))) == os.path.normcase(
                    os.path.normpath(str(pt_cfg_expected))
                )
            except FileNotFoundError:
                pt_reg_ok = False
    except OSError:
        in_path = False
    out["user_path"] = {"ok": in_path, "bin_dir": str(BIN_DIR)}
    out["pinchtab_config"] = {
        "ok": pt_cfg_expected.is_file() and pt_reg_ok,
        "config_file": str(pt_cfg_expected),
        "registry_ok": pt_reg_ok,
    }
    return out


def _check_default_first_rules() -> dict[str, Any]:
    home = Path.home()
    wsl_home = wsl_home_unc()
    surfaces: dict[str, Any] = {}

    # 1. AGY always-on plugin + config.json enable flag
    plugin_dir = home / ".gemini" / "config" / "plugins" / "web-search-crawl-default"
    cfg_path = home / ".gemini" / "config" / "config.json"
    try:
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        enabled = cfg_data.get("plugins", {}).get("web-search-crawl-default", {}).get("enabled") is True
        plugin_ok = (plugin_dir / "plugin.json").is_file() and (plugin_dir / "rules" / "AGENTS.md").is_file() and enabled
        surfaces["agy_plugin"] = {"ok": plugin_ok, "enabled": enabled}
    except Exception as exc:
        surfaces["agy_plugin"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 2-7. Sentinel-wrapped default-first rules across all Windows & WSL agents
    md_targets: list[tuple[str, Path, bool]] = [
        ("win_codex", home / ".codex" / "AGENTS.md", True),
        ("win_claude", home / ".claude" / "CLAUDE.md", True),
        ("workspace", SRC_ROOT.parent / "AGENTS.md", True),
        ("wsl_dsh", wsl_home / ".dsh" / "AGENTS.md", False),
        ("wsl_claude", wsl_home / ".claude" / "CLAUDE.md", False),
        ("wsl_codex", wsl_home / ".codex" / "AGENTS.md", False),
    ]
    for label, path, required in md_targets:
        try:
            txt = path.read_text(encoding="utf-8") if path.is_file() else ""
            c_begin = txt.count(SENTINEL_BEGIN)
            c_end = txt.count(SENTINEL_END)
            surfaces[label] = {
                "ok": c_begin == 1 and c_end == 1,
                "sentinel_count": c_begin,
                "required": required,
            }
        except OSError as exc:
            surfaces[label] = {"ok": False, "required": required, "error": f"{type(exc).__name__}: {exc}"}

    req_ok = surfaces["agy_plugin"].get("ok") and all(
        surfaces[k].get("ok") for k in ("win_codex", "win_claude", "workspace")
    )
    all_ok = bool(req_ok and all(surfaces[k].get("ok") for k in ("wsl_dsh", "wsl_claude", "wsl_codex")))
    return {"ok": all_ok, "required_ok": bool(req_ok), "surfaces": surfaces}


def _check_wsl_posix_venv() -> dict[str, Any]:
    venv_dir = wsl_home_unc() / ".cache" / "wsc-wsl-venv"
    try:
        cfg_ok = (venv_dir / "pyvenv.cfg").is_file()
        pytest_ok = (venv_dir / "bin" / "pytest").is_file()
        return {"ok": cfg_ok and pytest_ok, "venv": f"{wsl_home_posix()}/.cache/wsc-wsl-venv", "pytest": pytest_ok}
    except OSError as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def collect_doctor(*, offline: bool = False) -> dict[str, Any]:
    try:
        import core.envelope as _env
        import core.locking as _lck
        import core.net_guard as _ng
        import core.subproc as _sp
        l0_ok = all([
            callable(_ng.validate_public_url),
            callable(_sp.run_bounded),
            callable(_lck.file_lock),
            callable(_env.dumps_json),
        ])
        l0_err = ""
    except Exception as exc:
        l0_ok = False
        l0_err = f"{type(exc).__name__}: {exc}"

    try:
        from agent_reach.reading import platforms as ar_platforms, search_registry as ar_reg
        platform_count = len(ar_reg.PLATFORMS)
        new_protos = [p for p in ("huggingface", "bing-cn", "pubmed", "wikidata") if p in ar_reg.PLATFORMS]
        ar_import_ok = callable(ar_platforms.search_all)
        ar_err = ""
    except Exception as exc:
        platform_count = 0
        new_protos = []
        ar_import_ok = False
        ar_err = f"{type(exc).__name__}: {exc}"

    try:
        reg_proc = subprocess.run(
            [PY_EXE, str(SRC_ROOT / "search" / "agent-reach" / "tools" / "sync_registry.py"), "--check"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        reg_sync_ok = reg_proc.returncode == 0
    except Exception:
        reg_sync_ok = False

    crawl_ok, crawl_data = _run_json_cmd([PY_EXE, str(SRC_ROOT / "crawl" / "crawl.py"), "doctor"])
    bl_ok, bl_data = _run_json_cmd([PY_EXE, str(SRC_ROOT / "browser" / "browser_layer.py"), "engines", "--json"])

    if offline:
        gh_ok, gh_data = True, {"token_state": "offline_skipped", "probe": {"offline": True}}
    else:
        gh_ok, gh_data = _run_json_cmd([PY_EXE, str(SRC_ROOT / "recon" / "gh_recon.py"), "doctor"], timeout=35.0)

    try:
        from recon.social_bridge import bridge_status
        bridges = bridge_status()
    except Exception as exc:
        bridges = {"error": f"{type(exc).__name__}: {exc}"}

    expected_wrappers = [
        "agent-reach.cmd", "cloakbrowser.cmd", "linkedin-login.cmd", "crawl.cmd", "browser-layer.cmd", "gh-recon.cmd",
        "github-mcp.cmd", "github-mcp-server.exe", "context7.cmd", "deepwiki-mcp.cmd",
        "mcporter.cmd", "opencli.cmd", "douyin.cmd", "zhihu.cmd", "weibo.cmd", "tiktok.cmd",
        "anymd.cmd", "defuddle.cmd", "open-websearch.cmd", "agent-browser.cmd", "twitter.cmd",
        "scrapling.cmd", "yt-dlp.cmd", "gallery-dl.cmd", "markitdown.cmd", "openserp.exe",
        "ddgs.exe", "pinchtab.exe", "bili.exe", "boss.exe", "xhs.exe",
    ]
    wrappers_present = {w: (BIN_DIR / w).is_file() for w in expected_wrappers}

    l5 = _check_mcp_and_skills()
    rules = _check_default_first_rules()
    wsl_venv = _check_wsl_posix_venv()

    v3_ok, v3_info = False, {}
    try:
        from wsc.governance.boundary_guard import run_boundary_audit
        from wsc.registry import get_registry

        st_map = get_registry().statuses()
        b_rep = run_boundary_audit()
        active_ids = sorted(k for k, v in st_map.items() if v.get("state") == "ACTIVE")
        detached_ids = sorted(k for k, v in st_map.items() if v.get("state") == "DETACHED")
        v3_ok = bool(b_rep.get("ok") and len(active_ids) >= 10)
        v3_info = {
            "ok": v3_ok,
            "active_capsules": len(active_ids),
            "detached_capsules": detached_ids,
            "boundary_ok": bool(b_rep.get("ok")),
            "max_capsule_loc": max((v.get("loc", 0) for v in st_map.values()), default=0),
        }
    except Exception as exc:
        v3_info = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # CloakBrowser is the active primary engine; all core browser engines must be ready.
    req_browser_engines = ("best", "cloakbrowser", "fingerprint-chromium", "patchright", "camoufox", "pydoll", "zendriver", "cdp")
    engines_map = bl_data.get("engines", {}) if isinstance(bl_data, dict) else {}
    bl_req_ok = bool(bl_ok and all((engines_map.get(k) or {}).get("ok") for k in req_browser_engines))

    req_bridges = (
        "node", "mcporter", "opencli", "openserp", "defuddle", "open_websearch",
        "agent_browser", "context7", "github_mcp_exe", "ddgs_cli", "pinchtab_cli",
    )
    overall_ok = all([
        l0_ok,
        platform_count == 59 and reg_sync_ok and ar_import_ok,
        crawl_ok and all((v or {}).get("ok") for v in (crawl_data or {}).values()),
        bl_req_ok,
        gh_ok and all(bool(bridges.get(k)) for k in req_bridges),
        all(wrappers_present.values()),
        l5["agy_mcp"]["ok"] and l5["codex_mcp"]["ok"] and l5["claude_mcp"]["ok"] and l5["skills"]["ok"] and l5["user_path"]["ok"] and l5["pinchtab_config"]["ok"],
        rules["required_ok"],
        wsl_venv["ok"],
        v3_ok,
    ])

    return {
        "ok": overall_ok,
        "offline": offline,
        "paths": {
            "src_root": str(SRC_ROOT),
            "app_root": str(APP_ROOT),
            "venv": str(VENV_DIR),
            "fpchromium": find_fpchromium() or "missing",
            "chrome": find_chrome() or "missing",
            "anymd": find_anymd_js() or "missing",
            "defuddle": find_defuddle_js() or "missing",
            "open_websearch": find_open_websearch_js() or "missing",
            "agent_browser": find_agent_browser_js() or "missing",
            "context7": find_context7_js() or "missing",
            "github_mcp": str(BIN_DIR / "github-mcp-server.exe") if (BIN_DIR / "github-mcp-server.exe").is_file() else "missing",
            "mcporter": find_mcporter_js() or "missing",
            "opencli": find_opencli_js() or "missing",
            "pinchtab_cfg": str(CONFIG_DIR / "pinchtab.json"),
            "yt_dlp": find_ytdlp() or "missing",
            "ffmpeg": find_ffmpeg() or "missing",
            "node": find_node() or "missing",
            "mcporter_cfg": str(CONFIG_DIR / "mcporter.json"),
            "pw_browsers": str(BROWSERS_DIR / "playwright"),
            "cloakbrowser_cache": str(BROWSERS_DIR / "cloakbrowser"),
        },
        "layer0_core": {"ok": l0_ok, **({"error": l0_err} if l0_err else {})},
        "v3_microkernel": v3_info,
        "layer1_agent_reach": {
            "platforms": platform_count,
            "registry_sync_ok": reg_sync_ok,
            "new_protocols": new_protos,
            **({"error": ar_err} if ar_err else {}),
        },
        "layer2_crawl": crawl_data,
        "layer3_browser": bl_data,
        "layer4_recon": {
            "gh_token_state": gh_data.get("token_state") if isinstance(gh_data, dict) else "unknown",
            "gh_probe": gh_data.get("probe") if isinstance(gh_data, dict) else {},
            "bridges": bridges,
        },
        "layer5_integration": {
            "wrappers": wrappers_present,
            "default_first_rules": rules,
            "wsl_posix_venv": wsl_venv,
            **l5,
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Unified 5-layer WebSearchCrawl doctor")
    ap.add_argument("--offline", action="store_true", help="skip live remote network probes")
    args = ap.parse_args()
    rep = collect_doctor(offline=args.offline)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
