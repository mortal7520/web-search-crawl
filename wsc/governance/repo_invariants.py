"""Executable repository invariants replacing unstructured prose rules (SPEC/DESIGN/CONTRIBUTING/SECURITY/CLAUDE)."""

from __future__ import annotations

import ast
import contextlib
import json
import os
import re
import subprocess
import time
import tomllib
from pathlib import Path
from typing import Any

from core.env import SRC_ROOT
from wsc.contracts import parse_content_signals_headers
from wsc.governance.boundary_guard import run_boundary_audit
from wsc.registry import CapsuleRegistry

_RUNTIME_DIRS = (
    "wsc", "core", "crawl", "browser", "daemon", "extract",
    "gpu", "media", "memory", "telemetry", "watch", "recon",
)
_DESIGN_UI_TOKENS = (
    "--bg-canvas", "--bg-surface", "--bg-subtle", "--border-hairline",
    "--text-primary", "--text-secondary", "--accent", "--status-ok", "--status-warn",
    "tabular-nums", "focus-visible", 'name="viewport"', "<header", "<main", "<section", "<table",
)
_CRAWL_MCP_TOOLS = (
    "crawl_fetch", "crawl_batch", "crawl_site", "crawl_map", "crawl_extract",
    "crawl_doc", "crawl_media", "crawl_search_and_fetch", "crawl_browser_audit", "crawl_doctor",
)
_AR_MCP_TOOLS = (
    "get_status", "route_url", "read_url", "search", "research", "federated_search", "list_platforms",
)
_SECRET_RES = (
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"-----BEGIN (?:RSA|OPENSSH|EC|PRIVATE) KEY-----"),
    re.compile(r"(?:auth_token|web_session)['\"]?\s*[:=]\s*['\"]?[0-9a-f]{24,}", re.I),
    re.compile(r"ct0['\"]?\s*[:=]\s*['\"]?[0-9a-f]{32,}", re.I),
)
_PERSONAL_PATH_RE = re.compile(r"(?i)(?:C:[\\/]+Users[\\/]+(?!<|user\b|name\b)[A-Za-z0-9._-]{2,}|/home/mortal\b)")


def _check_runtime_ast_and_hygiene(repo: Path) -> list[dict[str, Any]]:
    """Enforce E1 (no bare/silent catch-all except), E2 (no personal paths), E3 (no U+00B7/U+30FB)."""
    hits: list[dict[str, Any]] = []
    for dname in _RUNTIME_DIRS:
        base = repo / dname
        if not base.is_dir():
            continue
        for py in sorted(base.rglob("*.py")):
            rel = py.relative_to(repo).as_posix()
            txt = py.read_text(encoding="utf-8", errors="replace")
            if "\u00b7" in txt or "\u30fb" in txt:
                hits.append({"rule": "E3_middle_dot", "file": rel})
            if rel != "wsc/governance/repo_invariants.py" and _PERSONAL_PATH_RE.search(txt):
                hits.append({"rule": "E2_personal_path", "file": rel})
            try:
                tree = ast.parse(txt, filename=rel)
            except SyntaxError as exc:
                hits.append({"rule": "E1_syntax", "file": rel, "detail": str(exc)})
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                if node.type is None:
                    hits.append({"rule": "E1_bare_except", "file": f"{rel}:{node.lineno}"})
                elif len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    tname = node.type.id if isinstance(node.type, ast.Name) else ""
                    if tname in {"Exception", "BaseException"}:
                        hits.append({"rule": "E1_silent_broad_except", "file": f"{rel}:{node.lineno}"})
    return hits


def _check_tracked_secrets(repo: Path) -> list[dict[str, Any]]:
    """Enforce E2: zero committed secret tokens or private credential files in git index."""
    hits: list[dict[str, Any]] = []
    try:
        tracked = subprocess.check_output(["git", "-C", str(repo), "ls-files"], text=True, timeout=10).splitlines()
    except Exception:
        tracked = [p.relative_to(repo).as_posix() for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts]
    for rel in tracked:
        low = rel.lower()
        name = Path(rel).name.lower()
        if name in {".env", "mcporter.json", "license.key"} or name.endswith((".pem", ".key", ".pfx", ".p12")):
            hits.append({"rule": "E2_forbidden_tracked_file", "file": rel})
            continue
        if not low.endswith((".py", ".md", ".toml", ".json", ".yml", ".yaml", ".ps1", ".go", ".sh", ".txt")):
            continue
        if rel in {"wsc/governance/repo_invariants.py", "scripts/adversarial_verify.py"}:
            continue
        p = repo / rel
        if not p.is_file() or p.stat().st_size > 512_000:
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        for line in txt.splitlines():
            if rel.startswith("tests/") and "scrub_credentials" in line:
                continue
            for pat in _SECRET_RES:
                if pat.search(line):
                    hits.append({"rule": "E2_secret_pattern", "file": rel, "pattern": pat.pattern})
                    break
    return hits


def _check_design_ui() -> list[dict[str, Any]]:
    """Enforce E4: DESIGN.md tokens, accessibility landmarks, and zero U+00B7 in rendered /ui HTML."""
    from daemon.mcp_http import StreamableMCPHandler

    stub = type("_Stub", (), {"token": "invariant-check", "started_at": time.time(), "status": lambda s: {"ok": True, "pid": os.getpid(), "port": 0}})()
    html = StreamableMCPHandler(daemon=stub).render_ui_html()
    hits = [{"rule": "E4_ui_token_missing", "token": tok} for tok in _DESIGN_UI_TOKENS if tok not in html]
    if "\u00b7" in html or "\u30fb" in html:
        hits.append({"rule": "E3_ui_middle_dot"})
    return hits


def _check_mcp_and_capsules(repo: Path) -> list[dict[str, Any]]:
    """Enforce E5 (MCP tool contracts), E6 (exhaustive capsule detachability), and E7 (SSRF/Content-Signal)."""
    from core.net_guard import NetGuardError, validate_public_url
    from daemon.mcp_http import resolve_mcp_tools

    hits: list[dict[str, Any]] = []
    crawl_src = (repo / "crawl" / "mcp_server.py").read_text(encoding="utf-8", errors="replace")
    hits.extend({"rule": "E5_crawl_mcp_tool_missing", "tool": t} for t in _CRAWL_MCP_TOOLS if f"def {t}(" not in crawl_src)
    ar_src = (repo / "search" / "agent-reach" / "agent_reach" / "integrations" / "mcp_server.py").read_text(encoding="utf-8", errors="replace")
    hits.extend({"rule": "E5_ar_mcp_tool_missing", "tool": t} for t in _AR_MCP_TOOLS if f'"{t}"' not in ar_src)
    if len(resolve_mcp_tools("core")) != 6 or len(resolve_mcp_tools("standard")) != 10 or len(resolve_mcp_tools("full")) < 13:
        hits.append({"rule": "E5_unified_mcp_profile_counts"})

    mod_cfg = tomllib.loads((repo / "modules.toml").read_text(encoding="utf-8"))
    for cid, spec in (mod_cfg.get("capsules") or {}).items():
        if not (isinstance(spec, dict) and spec.get("slot") and spec.get("module") and spec.get("description") and isinstance(spec.get("priority"), int)):
            hits.append({"rule": "E6_capsule_metadata_incomplete", "capsule": cid})
        reg = CapsuleRegistry(modules_toml=repo / "modules.toml", overlay_toml=repo / ".nonexistent-overlay", disabled_ids={cid})
        st = reg.statuses().get(cid)
        if not st or st["state"] != "DETACHED":
            hits.append({"rule": "E6_capsule_detach_failed", "capsule": cid, "state": st["state"] if st else "MISSING"})
        for other_id, other_st in reg.statuses().items():
            if other_st["state"] == "ERROR":
                hits.append({"rule": "E6_capsule_error_state", "capsule": other_id, "reason": other_st["reason"]})

    for bad_url in (
        "http://127.0.0.1/", "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/", "http://0x7f000001/", "http://[::ffff:127.0.0.1]/", "file:///etc/passwd",
        "http://[64:ff9b:1::127.0.0.1]/", "http://[2001:0000:4136:e378:8000:63bf:80ff:fffe]/",
        "http://[2001:0000:7f00:0001:8000:63bf:fefe:fefe]/",
        "\u2028https://example.com/", "https://example.com/a\x7fb", "https://example.com/\u0085",
    ):
        try:
            validate_public_url(bad_url, allow_private=False, resolve_dns=False)
            hits.append({"rule": "E7_ssrf_not_blocked", "url": repr(bad_url)})
        except NetGuardError:
            pass
    from crawl.engines.http_engine import redact_headers_for_redirect
    red = redact_headers_for_redirect(
        {"Cookie": "a=1", "Authorization": "Bearer x", "X-Api-Key": "k", "X-Auth-Token": "t", "Accept": "*/*"},
        "https://example.com/a", "https://other.example.com/b",
    )
    if set(red) != {"Accept"}:
        hits.append({"rule": "E7_redirect_header_redaction", "remaining": sorted(red)})
    sig = parse_content_signals_headers({"content-signal": "use=immediate"})
    if sig.allow_persistent_storage:
        hits.append({"rule": "E7_content_signal_retention"})
    return hits


def _check_agent_reach_contracts(repo: Path) -> list[dict[str, Any]]:
    """Enforce E8: agent-reach version sync & BaseChannel subclass contract (replaces search/agent-reach/CLAUDE.md)."""
    hits: list[dict[str, Any]] = []
    ar_root = repo / "search" / "agent-reach"
    toml_ver = tomllib.loads((ar_root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    init_txt = (ar_root / "agent_reach" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', init_txt)
    if not m or m.group(1) != toml_ver:
        hits.append({"rule": "E8_ar_version_mismatch", "pyproject": toml_ver, "init": m.group(1) if m else None})
    chan_dir = ar_root / "agent_reach" / "channels"
    for py in sorted(chan_dir.glob("*.py")):
        if py.name in {"__init__.py", "base.py"}:
            continue
        tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"), filename=py.name)
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and any(
                (isinstance(b, ast.Name) and b.id == "Channel") or (isinstance(b, ast.Attribute) and b.attr == "Channel")
                for b in node.bases
            ):
                methods = {n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
                if not {"can_handle", "check"}.issubset(methods):
                    hits.append({"rule": "E8_channel_contract", "file": py.name, "class": node.name})
    return hits


def _check_ego_lite_contracts(repo: Path) -> list[dict[str, Any]]:
    """Enforce E10 when optional ego_lite engine is present in the repository."""
    eng_path = repo / "crawl" / "engines" / "ego_lite_engine.py"
    caps = tomllib.loads((repo / "modules.toml").read_text(encoding="utf-8")).get("capsules", {})
    if "ego_lite" not in caps and not eng_path.is_file():
        return []
    hits: list[dict[str, Any]] = []
    if caps.get("ego_lite", {}).get("enabled") is not False:
        hits.append({"rule": "E10_ego_lite_ci_default_must_be_false"})
    if not eng_path.is_file():
        return hits + [{"rule": "E10_ego_lite_engine_missing"}]
    eng_txt = eng_path.read_text(encoding="utf-8")
    if "validate_public_url" not in eng_txt or "finish({ keep: [] })" not in eng_txt:
        hits.append({"rule": "E10_ego_lite_ssrf_or_finish_missing"})
    from crawl.engines.ego_lite_engine import _WORKER_TEMPLATE, lint_ego_script
    if lint_ego_script(_WORKER_TEMPLATE):
        hits.append({"rule": "E10_ego_lite_profile_wipe_cdp_forbidden"})
    crawl_txt = (repo / "crawl" / "crawl.py").read_text(encoding="utf-8")
    if 'policy="explicit_ego_lite", allow_memory=False' not in crawl_txt:
        hits.append({"rule": "E10_ego_lite_allow_memory_false_required"})
    return hits


def run_repo_invariants(root: str | Path | None = None) -> dict[str, Any]:
    """Run all executable repository invariants (E1-E10) and return a structured audit receipt."""
    t0 = time.perf_counter()
    repo = Path(root).resolve() if root else SRC_ROOT.resolve()
    violations = (
        _check_runtime_ast_and_hygiene(repo) + _check_tracked_secrets(repo) + _check_design_ui()
        + _check_mcp_and_capsules(repo) + _check_agent_reach_contracts(repo) + _check_ego_lite_contracts(repo)
    )
    boundary = run_boundary_audit(repo)
    violations.extend({"rule": "E9_boundary", **bv} for bv in (boundary.get("violations") or ()))
    return {
        "ok": not violations, "rules_checked": 10, "violation_count": len(violations),
        "violations": violations, "boundary_scanned_files": boundary.get("scanned_files", 0),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


if __name__ == "__main__":
    res = run_repo_invariants()
    print(json.dumps(res, indent=2, ensure_ascii=False))
    raise SystemExit(0 if res["ok"] else 1)
