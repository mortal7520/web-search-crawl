#!/usr/bin/env python3
"""Comprehensive end-to-end verification suite for the Windows WebSearchCrawl 5-layer stack."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.env import (
    APP_ROOT,
    BIN_DIR,
    BROWSERS_DIR,
    CACHE_DIR,
    CONFIG_DIR,
    LOGS_DIR,
    SRC_ROOT,
    STATE_DIR,
    VENV_DIR,
    ensure_utf8_stdio,
    find_context7_js,
    find_ffmpeg,
    find_node,
    wsl_distro,
    wsl_home_posix,
    wsl_user,
)

ensure_utf8_stdio()
PY_EXE = str(VENV_DIR / "Scripts" / "python.exe")


def _base_env() -> dict[str, str]:
    env = dict(os.environ)
    path_parts = [str(BIN_DIR), str(VENV_DIR / "Scripts")]
    ffmpeg_exe = find_ffmpeg()
    if ffmpeg_exe:
        ffmpeg_dir = str(Path(ffmpeg_exe).resolve().parent)
        if ffmpeg_dir not in path_parts:
            path_parts.append(ffmpeg_dir)
    path_parts.append(env.get("PATH", ""))
    env.update({
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PLAYWRIGHT_BROWSERS_PATH": str(BROWSERS_DIR / "playwright"),
        "AGENT_REACH_STATE_DIR": str(STATE_DIR / "agent-reach-platforms"),
        "MCPORTER_CONFIG": str(CONFIG_DIR / "mcporter.json"),
        "BROWSER_LAYER_HOME": str(CACHE_DIR / "browser-layer"),
        "CLOAKBROWSER_CACHE_DIR": str(BROWSERS_DIR / "cloakbrowser"),
        "WSC_APP_ROOT": str(APP_ROOT),
        "WSC_SRC_ROOT": str(SRC_ROOT),
        "PATH": ";".join(path_parts),
    })
    return env


def _run_cmd(cmd: list[str], *, timeout: float = 180.0, use_cmd: bool = False) -> tuple[int, str, str, int]:
    t0 = time.time()
    actual = ["cmd.exe", "/c", *cmd] if use_cmd else cmd
    proc = subprocess.run(
        actual,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(SRC_ROOT),
        env=_base_env(),
    )
    return proc.returncode, proc.stdout, proc.stderr, int((time.time() - t0) * 1000)


class _McpStdioClient:
    """Newline-delimited JSON-RPC 2.0 client compatible with mcp 2.3.0 stdio servers."""

    def __init__(self, cmd: list[str]) -> None:
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(SRC_ROOT),
            env=_base_env(),
        )
        self._q: queue.Queue[str | None] = queue.Queue()
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        try:
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    self._q.put(None)
                    return
                self._q.put(line)
        except Exception:
            self._q.put(None)

    def send(self, msg: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def recv_id(self, target_id: int, timeout: float = 30.0) -> dict[str, Any]:
        end = time.time() + timeout
        while time.time() < end:
            try:
                line = self._q.get(timeout=max(0.05, end - time.time()))
            except queue.Empty:
                break
            if line is None:
                break
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if obj.get("id") == target_id:
                return obj
        stderr_tail = ""
        if self.proc.poll() is not None and self.proc.stderr is not None:
            stderr_tail = self.proc.stderr.read()[-500:]
        raise TimeoutError(f"MCP response id={target_id} timed out; stderr={stderr_tail!r}")

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def _mcp_handshake(
    cmd: list[str],
    expected_tools: set[str],
    call_name: str,
    call_args: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    t0 = time.time()
    client = _McpStdioClient(cmd)
    try:
        client.send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "wsc-selftest", "version": "1.0"},
            },
        })
        init_resp = client.recv_id(1, timeout=30.0)
        if "error" in init_resp or "result" not in init_resp:
            return False, {"stage": "initialize", "resp": init_resp}

        client.send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        client.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        list_resp = client.recv_id(2, timeout=20.0)
        tools = {t["name"] for t in (list_resp.get("result") or {}).get("tools", []) if "name" in t}
        missing = sorted(expected_tools - tools)
        if missing:
            return False, {"stage": "tools/list", "missing": missing, "found": sorted(tools)}

        client.send({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": call_name, "arguments": call_args},
        })
        call_resp = client.recv_id(3, timeout=45.0)
        res = call_resp.get("result") or {}
        is_err = bool("error" in call_resp or res.get("isError"))
        content = res.get("content") or []
        preview = str(content[0].get("text", ""))[:300] if content else ""
        return not is_err and bool(preview), {
            "tools_count": len(tools),
            "tools": sorted(tools),
            "call_tool": call_name,
            "preview": preview,
            "ms": int((time.time() - t0) * 1000),
        }
    except Exception as exc:
        return False, {"error": f"{type(exc).__name__}: {exc}", "ms": int((time.time() - t0) * 1000)}
    finally:
        client.close()


def _parse_last_json(stdout: str) -> Any:
    txt = stdout.strip()
    if not txt:
        return {}
    try:
        return json.loads(txt)
    except ValueError:
        idx = txt.rfind("{")
        if idx >= 0:
            return json.loads(txt[idx:])
        idx_arr = txt.rfind("[")
        if idx_arr >= 0:
            return json.loads(txt[idx_arr:])
        raise


def main() -> int:
    results: list[dict[str, Any]] = []

    def record(name: str, ok: bool, ms: int, detail: Any) -> None:
        results.append({"name": name, "ok": bool(ok), "ms": ms, "detail": detail})
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {name} ({ms} ms)", flush=True)

    # 1. Core / Crawl / Browser unit tests
    rc, out, err, ms = _run_cmd([PY_EXE, "-m", "pytest", str(SRC_ROOT / "tests"), "-v"])
    record("pytest_unit", rc == 0, ms, {"exit": rc, "tail": out.splitlines()[-4:]})

    # 2. Agent-Reach test suite
    rc, out, err, ms = _run_cmd([PY_EXE, "-m", "pytest", str(SRC_ROOT / "search" / "agent-reach" / "tests"), "-q", "--tb=short"])
    record("pytest_agent_reach", rc == 0, ms, {"exit": rc, "summary": (out.splitlines() or [""])[-1]})

    # 3. Registry sync check
    rc, out, err, ms = _run_cmd([PY_EXE, str(SRC_ROOT / "search" / "agent-reach" / "tools" / "sync_registry.py"), "--check"])
    record("registry_sync", rc == 0, ms, {"exit": rc, "out": out.strip()})

    # 4. Unified doctor
    rc, out, err, ms = _run_cmd([PY_EXE, str(SRC_ROOT / "scripts" / "doctor.py")], timeout=60.0)
    try:
        doc_json = _parse_last_json(out)
        doc_ok = rc == 0 and bool(doc_json.get("ok"))
    except Exception:
        doc_json, doc_ok = {"raw": out[-300:]}, False
    record("unified_doctor", doc_ok, ms, {"exit": rc, "platforms": (doc_json.get("layer1_agent_reach") or {}).get("platforms")})

    # 5. Live crawl.cmd test (6 cases)
    rc, out, err, ms = _run_cmd(["crawl.cmd", "test"], use_cmd=True, timeout=240.0)
    try:
        cases = _parse_last_json(out)
        crawl_ok = rc == 0 and isinstance(cases, list) and len(cases) == 6 and all(c.get("pass") for c in cases)
    except Exception:
        cases, crawl_ok = {"raw": out[-400:], "err": err[-300:]}, False
    record("crawl_cmd_test", crawl_ok, ms, cases)

    # 6. crawl.cmd doc on generated HTML fixture (anymd & markitdown)
    with tempfile.TemporaryDirectory(prefix="wsc-selftest-") as td:
        tdir = Path(td)
        html_fix = tdir / "sample.html"
        html_fix.write_text(
            "<html><head><title>Doc Fixture</title></head><body>"
            "<h1>Windows Stack</h1><p>Paragraph with <b>bold</b> text and a "
            "<a href='https://example.com'>link</a>.</p></body></html>",
            encoding="utf-8",
        )
        for backend in ("anymd", "markitdown"):
            rc, out, err, ms = _run_cmd(["crawl.cmd", "doc", str(html_fix), "--backend", backend], use_cmd=True)
            ok_doc = rc == 0 and "Windows Stack" in out and "Paragraph" in out
            record(f"crawl_doc_{backend}", ok_doc, ms, {"chars": len(out), "preview": out.strip()[:140]})

        # 7. crawl.cmd batch + --resume idempotency
        batch_dir = tdir / "batch-out"
        rc1, out1, err1, ms1 = _run_cmd([
            "crawl.cmd", "batch",
            "https://example.com/", "https://quotes.toscrape.com/",
            "--out", str(batch_dir),
            "--engine", "http",
            "--ignore-robots",
        ], use_cmd=True)
        jsonl_path = batch_dir / "pages.jsonl"
        rows1 = jsonl_path.read_text(encoding="utf-8").splitlines() if jsonl_path.is_file() else []
        d1 = _parse_last_json(out1) if out1.strip() else {}

        rc2, out2, err2, ms2 = _run_cmd([
            "crawl.cmd", "batch",
            "https://example.com/", "https://quotes.toscrape.com/",
            "--out", str(batch_dir),
            "--engine", "http",
            "--ignore-robots",
            "--resume",
        ], use_cmd=True)
        rows2 = jsonl_path.read_text(encoding="utf-8").splitlines() if jsonl_path.is_file() else []
        d2 = _parse_last_json(out2) if out2.strip() else {}
        batch_ok = rc1 == 0 and rc2 == 0 and d1.get("ok") == 2 and len(rows1) == 2 and d2.get("queued") == 0 and len(rows2) == 2
        record("crawl_batch_resume", batch_ok, ms1 + ms2, {"run1": d1, "run2": d2, "rows1": len(rows1), "rows2": len(rows2)})

    # 8. Live agent-reach CLI checks
    ar_cases = [
        ("agent_reach_read", ["agent-reach.cmd", "read", "https://example.com", "--format", "markdown"],
         lambda d: d.get("state") in ("read_ok", "fetched_unverified") and ("Example Domain" in str(d.get("title", "")) or "documentation examples" in str(d.get("markdown", "")))),
        ("agent_reach_platforms", ["agent-reach.cmd", "search-platforms"],
         lambda d: d.get("total") == 59),
        ("agent_reach_github", ["agent-reach.cmd", "search", "github", "Agent-Reach", "--limit", "3"],
         lambda d: d.get("state") == "read_ok" and len(d.get("data") or []) >= 1),
        ("agent_reach_hackernews", ["agent-reach.cmd", "search", "hackernews", "python", "--limit", "3"],
         lambda d: d.get("state") == "read_ok" and len(d.get("data") or []) >= 1),
        ("agent_reach_huggingface", ["agent-reach.cmd", "search", "huggingface", "qwen", "--limit", "3"],
         lambda d: d.get("state") == "read_ok" and len(d.get("data") or []) >= 1),
        ("agent_reach_bing_cn", ["agent-reach.cmd", "search", "bing-cn", "Python", "--limit", "3"],
         lambda d: d.get("state") == "read_ok" and len(d.get("data") or []) >= 1),
        ("agent_reach_pubmed", ["agent-reach.cmd", "search", "pubmed", "crispr", "--limit", "3"],
         lambda d: d.get("state") == "read_ok" and len(d.get("data") or []) >= 1),
        ("agent_reach_wikidata", ["agent-reach.cmd", "search", "wikidata", "Python", "--limit", "3"],
         lambda d: d.get("state") == "read_ok" and len(d.get("data") or []) >= 1),
        ("agent_reach_search_all", ["agent-reach.cmd", "search", "all", "python async", "--rerank", "--limit", "5"],
         lambda d: d.get("state") in ("read_ok", "partial") and len(d.get("data") or []) >= 1),
    ]
    for cname, cmd, validator in ar_cases:
        attempts = 0
        ok_c = False
        detail: dict[str, Any] = {}
        total_ms = 0
        while attempts < 2:
            attempts += 1
            rc, out, err, ms = _run_cmd(cmd, use_cmd=True, timeout=60.0)
            total_ms += ms
            try:
                payload = _parse_last_json(out)
                ok_c = rc == 0 and bool(validator(payload))
                detail = {
                    "state": payload.get("state"),
                    "count": len(payload.get("data") or []) if isinstance(payload.get("data"), list) else payload.get("total"),
                    **({"attempt": attempts} if attempts > 1 else {}),
                }
                if ok_c or payload.get("state") not in ("network_error", "timeout", "rate_limited"):
                    break
            except Exception as exc:
                ok_c = False
                detail = {"error": f"{type(exc).__name__}: {exc}", "raw": out[-250:], "err": err[-250:]}
                if rc != 0 and attempts == 1:
                    time.sleep(1.5)
                    continue
                break
            if attempts == 1:
                time.sleep(1.5)
        record(cname, ok_c, total_ms, detail)

    # 9. Live browser-layer TLS probe & headless best audit
    rc, out, err, ms = _run_cmd(["browser-layer.cmd", "tls-probe", "--url", "https://example.com"], use_cmd=True, timeout=45.0)
    try:
        tls_d = _parse_last_json(out)
        tls_ok = rc == 0 and bool(tls_d.get("ok")) and tls_d.get("status") == 200
    except Exception:
        tls_d, tls_ok = {"raw": out[-200:]}, False
    record("browser_tls_probe", tls_ok, ms, tls_d)

    rc, out, err, ms = _run_cmd(["browser-layer.cmd", "audit", "--engine", "best", "--headless", "--url", "https://example.com", "--json"], use_cmd=True, timeout=90.0)
    try:
        au_d = _parse_last_json(out)
        verdict = au_d.get("_verdict") or {}
        au_ok = rc == 0 and au_d.get("resolved_engine") == "cloakbrowser" and bool(verdict.get("ok")) and not verdict.get("issues")
        au_detail = {"resolved_engine": au_d.get("resolved_engine"), **verdict} if isinstance(verdict, dict) else au_d
    except Exception:
        au_d, au_ok = {"raw": out[-300:], "err": err[-300:]}, False
        au_detail = au_d
    record("browser_audit_best", au_ok, ms, au_detail)

    # 9b. Live auto-authenticated twitter.cmd & standalone bili.exe checks
    rc, out, err, ms = _run_cmd(["twitter.cmd", "status", "--json"], use_cmd=True, timeout=30.0)
    try:
        tw_d = _parse_last_json(out)
        tw_ok = rc == 0 and bool((tw_d.get("data") or {}).get("authenticated"))
        tw_det = {"authenticated": (tw_d.get("data") or {}).get("authenticated"), "user": ((tw_d.get("data") or {}).get("user") or {}).get("screenName")}
    except Exception:
        tw_ok = False
        tw_det = {"raw": out[-200:], "err": err[-200:]}
    record("twitter_cmd_status", tw_ok, ms, tw_det)

    rc, out, err, ms = _run_cmd([str(BIN_DIR / "bili.exe"), "search", "Python", "--max", "2", "--json"], timeout=30.0)
    try:
        bi_d = _parse_last_json(out)
        bi_ok = rc == 0 and bool(bi_d.get("ok")) and len(bi_d.get("data") or []) >= 1
        bi_det = {"ok": bi_d.get("ok"), "count": len(bi_d.get("data") or [])}
    except Exception:
        bi_ok = False
        bi_det = {"raw": out[-200:], "err": err[-200:]}
    record("bili_cli_search", bi_ok, ms, bi_det)

    rc, out, err, ms = _run_cmd([str(BIN_DIR / "xhs.exe"), "status", "--json"], timeout=30.0)
    try:
        xh_d = _parse_last_json(out)
        xh_ok = rc == 0 and bool((xh_d.get("data") or {}).get("authenticated"))
        xh_det = {"authenticated": (xh_d.get("data") or {}).get("authenticated"), "nickname": ((xh_d.get("data") or {}).get("user") or {}).get("nickname")}
    except Exception:
        xh_ok = False
        xh_det = {"raw": out[-200:], "err": err[-200:]}
    record("xhs_cli_status", xh_ok, ms, xh_det)

    # 10. Live stdio JSON-RPC MCP handshakes
    t0 = time.time()
    ar_mcp_ok, ar_mcp_detail = _mcp_handshake(
        [PY_EXE, "-m", "agent_reach.integrations.mcp_server"],
        {"get_status", "route_url", "read_url", "search", "research", "federated_search", "list_platforms"},
        "list_platforms",
        {"tier": "protocol"},
    )
    record("mcp_agent_reach_handshake", ar_mcp_ok, int((time.time() - t0) * 1000), ar_mcp_detail)

    t0 = time.time()
    cr_mcp_ok, cr_mcp_detail = _mcp_handshake(
        [PY_EXE, str(SRC_ROOT / "crawl" / "mcp_server.py")],
        {
            "crawl_fetch", "crawl_batch", "crawl_site", "crawl_map", "crawl_extract",
            "crawl_doc", "crawl_media", "crawl_search_and_fetch", "crawl_browser_audit", "crawl_doctor",
        },
        "crawl_doctor",
        {},
    )
    record("mcp_crawl_kit_handshake", cr_mcp_ok, int((time.time() - t0) * 1000), cr_mcp_detail)

    # 11. Live previously-untested Layer 2 crawl engines (c4ai, pw, browser)
    for eng in ("c4ai", "pw", "browser"):
        rc, out, err, ms = _run_cmd(
            ["crawl.cmd", "fetch", "https://example.com/", "--engine", eng, "--format", "json"],
            use_cmd=True,
            timeout=120.0,
        )
        try:
            d = _parse_last_json(out)
            ok_eng = rc == 0 and d.get("status") == 200 and int(d.get("chars") or 0) > 50 and not d.get("error")
            det = {"status": d.get("status"), "engine": d.get("engine"), "chars": d.get("chars")}
        except Exception as exc:
            ok_eng = False
            det = {"error": f"{type(exc).__name__}: {exc}", "raw": out[-250:], "err": err[-250:]}
        record(f"crawl_engine_{eng}", ok_eng, ms, det)

    # 12. Live Layer 3 browser-layer engines (camoufox, pydoll, zendriver via unified Browser API)
    for beng in ("camoufox", "pydoll", "zendriver"):
        code = (
            "import json, sys; sys.path.insert(0, r'D:\\workspace\\web-search-crawl'); "
            "from browser.browser_layer import launch; "
            f"b = launch({beng!r}, headless=True, profile='st-{beng}', fresh=True); "
            "pg = b.new_page(); "
            "pg.goto('https://example.com/', wait_until='domcontentloaded', timeout=60000); "
            "pg.wait_for_timeout(1000); "
            "out = {'engine': b.engine, 'title': pg.title(), 'url': pg.url}; "
            "pg.close(); b.close(); print(json.dumps(out))"
        )
        rc, out, err, ms = _run_cmd([PY_EXE, "-c", code], timeout=90.0)
        try:
            bd = _parse_last_json(out)
            ok_b = rc == 0 and "Example Domain" in str(bd.get("title", ""))
        except Exception as exc:
            bd, ok_b = {"error": f"{type(exc).__name__}: {exc}", "raw": out[-200:], "err": err[-200:]}, False
        record(f"browser_{beng}", ok_b, ms, bd)

    # 13. mcporter Exa bridge live readiness
    rc, out, err, ms = _run_cmd(["mcporter.cmd", "list", "exa"], use_cmd=True, timeout=45.0)
    exa_ok = rc == 0 and "web_search_exa" in out and "web_fetch_exa" in out
    record("mcporter_exa_list", exa_ok, ms, {"exit": rc, "preview": out.strip()[:220]})

    # 14. WSL Linux POSIX full pytest parity (must achieve 0 skipped, 0 failed)
    _wsl_distro = wsl_distro()
    _wsl_user = wsl_user(_wsl_distro)
    _wsl_py = f"{wsl_home_posix(_wsl_distro, _wsl_user)}/.cache/wsc-wsl-venv/bin/python"
    rc, out, err, ms = _run_cmd(
        [
            "wsl.exe",
            "-d",
            _wsl_distro,
            "-u",
            _wsl_user,
            "--exec",
            "env",
            "PYTHONPATH=/mnt/d/workspace/web-search-crawl/search/agent-reach",
            _wsl_py,
            "-m",
            "pytest",
            "/mnt/d/workspace/web-search-crawl/search/agent-reach/tests",
            "-o",
            "cache_dir=/tmp/wsc-pytest-cache",
            "-rs",
            "-q",
            "--tb=short",
        ],
        timeout=180.0,
    )
    summary_line = (out.splitlines() or [""])[-1]
    wsl_ok = rc == 0 and "skipped" not in summary_line.lower() and "failed" not in summary_line.lower()
    record("wsl_posix_pytest_agent_reach", wsl_ok, ms, {"exit": rc, "summary": summary_line})

    # 15. 2026 AI Search / Extractor / Agent-Browser / OpenCLI multi-site wrappers
    rc, out, err, ms = _run_cmd([str(BIN_DIR / "ddgs.exe"), "text", "-q", "Python", "-m", "2", "-nc"], timeout=35.0)
    record("ddgs_live_search", rc == 0 and "href" in out and "title" in out, ms, {"exit": rc, "preview": out.strip()[:200]})

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_html = LOGS_DIR / ".selftest_defuddle.html"
    try:
        tmp_html.write_text(
            "<html><head><title>Selftest Doc</title></head><body><article><h1>Hello Defuddle</h1><p>Markdown extraction ok.</p></article></body></html>",
            encoding="utf-8",
        )
        rc, out, err, ms = _run_cmd(["defuddle.cmd", "parse", str(tmp_html), "--md", "--json"], use_cmd=True, timeout=30.0)
        try:
            df_d = json.loads(out[out.find("{") : out.rfind("}") + 1]) if "{" in out else {}
            df_ok = rc == 0 and "Hello Defuddle" in str(df_d.get("content", "")) and int(df_d.get("wordCount") or 0) >= 4
            df_det = {"wordCount": df_d.get("wordCount"), "parseTime": df_d.get("parseTime")}
        except Exception as exc:
            df_ok, df_det = False, {"error": f"{type(exc).__name__}: {exc}", "raw": out[-200:]}
        record("defuddle_parse_live", df_ok, ms, df_det)
    finally:
        tmp_html.unlink(missing_ok=True)

    rc, out, err, ms = _run_cmd(
        ["mcporter.cmd", "--config", r"D:\Apps\WebSearchCrawl\config\mcporter.json", "list", "open-websearch", "--json"],
        use_cmd=True,
        timeout=30.0,
    )
    try:
        ow_mcp = json.loads(out[out.find("{") : out.rfind("}") + 1]) if "{" in out else {}
        tool_names = [t.get("name") for t in (ow_mcp.get("tools") or [])]
        ow_mcp_ok = rc == 0 and ow_mcp.get("status") == "ok" and "search" in tool_names and "fetchWebContent" in tool_names
        ow_mcp_det = {"status": ow_mcp.get("status"), "tools": tool_names}
    except Exception as exc:
        ow_mcp_ok, ow_mcp_det = False, {"error": f"{type(exc).__name__}: {exc}", "raw": out[-200:]}
    record("open_websearch_mcp", ow_mcp_ok, ms, ow_mcp_det)

    rc, out, err, ms = _run_cmd(
        ["open-websearch.cmd", "search", "Model Context Protocol", "--limit", "2", "--engine", "bing", "--json"],
        use_cmd=True,
        timeout=45.0,
    )
    try:
        ow_live = json.loads(out[out.find("{") : out.rfind("}") + 1]) if "{" in out else {}
        ow_res = (ow_live.get("data") or {}).get("results") or []
        ow_live_ok = rc == 0 and ow_live.get("status") == "ok" and len(ow_res) >= 1
        ow_live_det = {"totalResults": (ow_live.get("data") or {}).get("totalResults"), "first": (ow_res[0].get("url") if ow_res else None)}
    except Exception as exc:
        ow_live_ok, ow_live_det = False, {"error": f"{type(exc).__name__}: {exc}", "raw": out[-200:]}
    record("open_websearch_live_search", ow_live_ok, ms, ow_live_det)

    rc, out, err, ms = _run_cmd(["agent-browser.cmd", "--version"], use_cmd=True, timeout=20.0)
    record("agent_browser_cli", rc == 0 and "0.45.0" in out, ms, {"exit": rc, "out": out.strip()})

    rc, out, err, ms = _run_cmd([str(BIN_DIR / "pinchtab.exe"), "--version"], timeout=20.0)
    record("pinchtab_binary", rc == 0 and "0.15.2" in out, ms, {"exit": rc, "out": out.strip()})

    site_checks = (
        ("zhihu.cmd", "answer-detail"),
        ("weibo.cmd", "favorites"),
        ("tiktok.cmd", "creator-videos"),
        ("douyin.cmd", "user-videos"),
    )
    site_results: dict[str, bool] = {}
    t_site = time.perf_counter()
    for cmd_name, marker in site_checks:
        c_rc, c_out, _, _ = _run_cmd([cmd_name, "--help"], use_cmd=True, timeout=20.0)
        site_results[cmd_name] = c_rc == 0 and marker in c_out
    record("opencli_site_wrappers", all(site_results.values()), round((time.perf_counter() - t_site) * 1000, 1), site_results)

    # 16. Fast GitHub / Context7 / DeepWiki native stdio MCP handshakes + live tool calls
    t_gh = time.time()
    gh_ok, gh_detail = _mcp_handshake(
        [PY_EXE, "-u", str(SRC_ROOT / "scripts" / "github_mcp_wrapper.py")],
        {"search_repositories", "search_code", "get_file_contents"},
        "search_repositories",
        {"query": "modelcontextprotocol/python-sdk in:name", "perPage": 1},
    )
    record("github_mcp_handshake", gh_ok, int((time.time() - t_gh) * 1000), gh_detail)

    node_exe = str(find_node() or r"C:\Program Files\nodejs\node.exe")
    c7_js = str(find_context7_js() or (APP_ROOT / "node-tools" / "node_modules" / "@upstash" / "context7-mcp" / "dist" / "index.js"))
    t_c7 = time.time()
    c7_ok, c7_detail = _mcp_handshake(
        [node_exe, c7_js],
        {"resolve-library-id", "query-docs"},
        "resolve-library-id",
        {"libraryName": "FastAPI", "query": "async router dependencies"},
    )
    record("context7_mcp_handshake", c7_ok, int((time.time() - t_c7) * 1000), c7_detail)

    t_dw = time.time()
    dw_ok, dw_detail = _mcp_handshake(
        [PY_EXE, "-u", str(SRC_ROOT / "scripts" / "remote_mcp_stdio.py"), "https://mcp.deepwiki.com/mcp"],
        {"read_wiki_structure", "read_wiki_contents", "ask_wiki_question"},
        "read_wiki_structure",
        {"repoName": "modelcontextprotocol/python-sdk"},
    )
    record("deepwiki_mcp_handshake", dw_ok, int((time.time() - t_dw) * 1000), dw_detail)

    # 17. agent-reach X/Twitter automatic local CLI fallback (isolated cooldown state)
    with tempfile.TemporaryDirectory(prefix="wsc-x-fallback-") as td_xf:
        xf_script = (
            "import json, os, sys; "
            "from pathlib import Path; "
            "sys.path.insert(0, r'D:\\workspace\\web-search-crawl\\search\\agent-reach'); "
            "from agent_reach.reading import platforms; "
            "from agent_reach.reading.state import State; "
            f"platforms.STATE = State(Path(r'{td_xf}') / 'state'); "
            "platforms.STATE.cooldown('exa', 5); "
            "res = platforms.search('x', 'writing craft', limit=2); "
            "print(json.dumps({'state': res.get('state'), 'engine': (res.get('source') or {}).get('engine'), 'identity': res.get('identity'), 'returned': res.get('returned'), 'first_url': (res.get('data') or [{}])[0].get('url')}, ensure_ascii=False))"
        )
        rc, out, err, ms = _run_cmd([PY_EXE, "-c", xf_script], timeout=35.0)
        try:
            xf_d = _parse_last_json(out) if rc == 0 else {}
            xf_ok = (
                rc == 0
                and isinstance(xf_d, dict)
                and xf_d.get("state") == "read_ok"
                and xf_d.get("engine") == "twitter-cli (local-cli fallback)"
                and xf_d.get("identity") == "authenticated_local_cli"
                and int(xf_d.get("returned") or 0) >= 1
            )
        except Exception as exc:
            xf_ok, xf_d = False, {"error": f"{type(exc).__name__}: {exc}", "raw": out[-250:], "err": err[-200:]}
        record("agent_reach_x_local_cli_fallback", xf_ok, ms, xf_d)

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    report_path = LOGS_DIR / "selftest-report.json"
    summary = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "passed": sum(1 for r in results if r["ok"]),
        "failed": sum(1 for r in results if not r["ok"]),
        "total": len(results),
        "ok": all(r["ok"] for r in results),
        "results": results,
    }
    report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSelftest report -> {report_path} (passed={summary['passed']}/{summary['total']}, failed={summary['failed']})")
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
