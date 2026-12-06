"""Unit tests for the opt-in detachable Ego-Lite browser engine capsule."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlparse

from crawl import crawl as C
from crawl.engines import ego_lite_engine
from wsc.registry import CapsuleRegistry


def _extract_result_path_from_cmd(cmd: list[str]) -> Path:
    m = re.search(r'import\("([^"]+)"\)', cmd[-1])
    assert m, f"Expected JSON-quoted import URI in {cmd[-1]}"
    uri = m.group(1)
    p = urlparse(uri).path
    if len(p) >= 3 and p[0] == "/" and p[2] == ":":
        p = p[1:]
    script_path = Path(unquote(p))
    return script_path.parent / "result.json"


def test_ego_lite_engine_blocks_ssrf_before_spawn(monkeypatch):
    called = False

    def _boom(*_a, **_kw):
        nonlocal called
        called = True
        raise AssertionError("must not invoke worker on blocked URL")

    monkeypatch.setattr(ego_lite_engine, "_fetch_raw", _boom)
    for bad in ("http://127.0.0.1:8080/internal", "http://169.254.169.254/latest/meta-data/", "file:///etc/passwd"):
        p = ego_lite_engine.run(bad, private=False)
        assert not p.ok()
        assert p.engine == "ego-lite"
        assert "blocked" in (p.error or "").lower() or "unsupported" in (p.error or "").lower()
    assert called is False


def test_ego_lite_engine_blocks_post_redirect_ssrf(monkeypatch):
    monkeypatch.delenv("EGO_LITE_DISABLED", raising=False)
    monkeypatch.delenv("WSC_DISABLE_CAPSULES", raising=False)
    monkeypatch.setattr(ego_lite_engine, "find_ego_browser", lambda: "ego-browser.exe")
    monkeypatch.setattr(
        ego_lite_engine,
        "_fetch_raw",
        lambda *_a, **_kw: {
            "ok": True,
            "status": 200,
            "final_url": "http://127.0.0.1:9222/json",
            "title": "Internal",
            "html": "<html><body>secret</body></html>",
            "snapshot": "secret",
        },
    )
    p = ego_lite_engine.run("https://example.org", private=False)
    assert not p.ok()
    assert "blocked" in (p.error or "").lower() or "redirect" in (p.error or "").lower()
    assert p.html == ""
    assert p.markdown == ""


def test_ego_lite_engine_handles_large_payload_and_shadow_dom_and_worker_script_contracts(monkeypatch):
    monkeypatch.delenv("EGO_LITE_DISABLED", raising=False)
    monkeypatch.delenv("WSC_DISABLE_CAPSULES", raising=False)
    monkeypatch.setattr(ego_lite_engine, "find_ego_browser", lambda: "ego-browser.exe")
    huge_comment = "<!-- " + ("x" * 2_300_000) + " __WSC_EGO_END__ -->"
    snap = "heading 'Shadow DOM Dashboard'\n" + ("row 'Metric 42'\n" * 30)
    monkeypatch.setattr(
        ego_lite_engine,
        "_fetch_raw",
        lambda *_a, **_kw: {
            "ok": True,
            "status": 200,
            "final_url": "https://example.org/app",
            "title": "Shadow App",
            "html": f"<html><head><title>Shadow App</title></head><body>{huge_comment}<div id='root'></div></body></html>",
            "snapshot": snap,
        },
    )
    p = ego_lite_engine.run("https://example.org/app", private=False)
    assert p.ok()
    assert p.title == "Shadow App"
    assert "Shadow DOM Dashboard" in (p.markdown or "")
    assert p.meta["ego_snapshot_chars"] == len(snap)
    assert p.meta["isolation"] == "ego_ephemeral_taskspace"
    # Verify generated worker JS obeys orphan reaper, responseStatus, full_page, finish, and CDP guard
    assert "listTaskSpaces" in ego_lite_engine._WORKER_TEMPLATE
    assert "responseStatus" in ego_lite_engine._WORKER_TEMPLATE
    assert "full_page" in ego_lite_engine._WORKER_TEMPLATE
    assert "space.finish({ keep: [] })" in ego_lite_engine._WORKER_TEMPLATE
    assert ego_lite_engine.lint_ego_script(ego_lite_engine._WORKER_TEMPLATE) == []


def test_ego_lite_engine_detaches_cleanly_via_env_and_capsule_registry(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("EGO_LITE_DISABLED", "1")
    assert ego_lite_engine.find_ego_browser() is None
    assert ego_lite_engine.available() is False
    p = ego_lite_engine.run("https://example.org", private=False)
    assert not p.ok()
    assert "detached" in (p.error or "").lower()

    monkeypatch.delenv("EGO_LITE_DISABLED", raising=False)
    monkeypatch.setenv("WSC_DISABLE_CAPSULES", "ego_lite")
    p2 = ego_lite_engine.run("https://example.org", private=False)
    assert not p2.ok()
    assert "detached" in (p2.error or "").lower()

    overlay = tmp_path / "overlay.toml"
    overlay.write_text("[capsules_override]\nego_lite = true\n", encoding="utf-8")
    reg_dis = CapsuleRegistry(overlay_toml=overlay, disabled_ids={"ego_lite"})
    assert reg_dis.statuses()["ego_lite"]["state"] == "DETACHED"


def test_crawl_fetch_enforces_capsule_registry_for_ego_lite_and_disables_memory(monkeypatch):
    assert "ego-lite" in C.SUPPORTED_ENGINES
    from wsc import registry as reg_mod

    class _InactiveReg:
        def is_active(self, cid: str) -> bool:
            return False

    monkeypatch.setattr(reg_mod, "get_registry", lambda: _InactiveReg())
    blocked = C.fetch("https://example.org", engine="ego-lite", use_cache=False)
    assert not blocked.ok()
    assert "detached" in (blocked.error or "").lower()

    class _ActiveReg:
        def is_active(self, cid: str) -> bool:
            return cid == "ego_lite"

    monkeypatch.setattr(reg_mod, "get_registry", lambda: _ActiveReg())
    seen = {}

    def _fake_run(url, **kw):
        seen["url"] = url
        return C.Page(url=url, engine="ego-lite", status=200, title="OK", markdown="# OK", text="OK")

    def _fake_telemetry(p, **kw):
        seen["allow_memory"] = kw.get("allow_memory")

    monkeypatch.setattr(ego_lite_engine, "run", _fake_run)
    monkeypatch.setattr(C, "_telemetry_log_page", _fake_telemetry)
    p = C.fetch("https://example.org", engine="ego-lite", use_cache=False)
    assert p.ok()
    assert p.engine == "ego-lite"
    assert seen["url"] == "https://example.org/"
    assert seen["allow_memory"] is False


def test_find_ego_browser_prefers_direct_exe_over_cmd_wrapper(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("EGO_LITE_DISABLED", raising=False)
    monkeypatch.delenv("WSC_DISABLE_CAPSULES", raising=False)
    monkeypatch.delenv("EGO_BROWSER_BIN", raising=False)
    fake_exe = tmp_path / ".local" / "share" / "ego" / "active_version_dir" / "ego-browser.exe"
    fake_exe.parent.mkdir(parents=True)
    fake_exe.write_bytes(b"MZ")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        ego_lite_engine.shutil,
        "which",
        lambda name: r"D:\Apps\WebSearchCrawl\bin\ego-browser.CMD" if name == "ego-browser" else None,
    )
    assert ego_lite_engine.find_ego_browser() == str(fake_exe)


def test_ego_lite_engine_preserves_real_http_status_and_handles_chrome_error_and_none_timeout(monkeypatch):
    monkeypatch.delenv("EGO_LITE_DISABLED", raising=False)
    monkeypatch.delenv("WSC_DISABLE_CAPSULES", raising=False)
    monkeypatch.setattr(ego_lite_engine, "find_ego_browser", lambda: "ego-browser.exe")

    monkeypatch.setattr(
        ego_lite_engine,
        "_fetch_raw",
        lambda *_a, **_kw: {
            "ok": True,
            "status": 404,
            "final_url": "https://example.org/missing",
            "title": "Not Found",
            "html": "<html><body><h1>404 Not Found</h1><p>" + ("missing page " * 20) + "</p></body></html>",
            "snapshot": "",
        },
    )
    p404 = ego_lite_engine.run("https://example.org/missing", timeout=None, private=False)
    assert p404.status == 404
    assert not p404.ok()

    monkeypatch.setattr(
        ego_lite_engine,
        "_fetch_raw",
        lambda *_a, **_kw: {
            "ok": True,
            "status": 0,
            "final_url": "chrome-error://chromewebdata/",
            "title": "",
            "html": "",
            "snapshot": "",
        },
    )
    perr = ego_lite_engine.run("https://example.org/tls-fail", private=False)
    assert not perr.ok()
    assert "navigation" in (perr.error or "").lower()
    assert "redirect" not in (perr.error or "").lower()


def test_crawl_fetch_rejects_unsupported_proxy_headers_cookies_for_ego_lite(monkeypatch):
    from wsc import registry as reg_mod

    class _ActiveReg:
        def is_active(self, cid: str) -> bool:
            return cid == "ego_lite"

    monkeypatch.setattr(reg_mod, "get_registry", lambda: _ActiveReg())
    p_proxy = C.fetch("https://example.org", engine="ego-lite", proxy="http://127.0.0.1:7890", use_cache=False)
    assert not p_proxy.ok()
    assert "proxy" in (p_proxy.error or "").lower()

    p_hdr = C.fetch("https://example.org", engine="ego-lite", headers={"X-Test": "1"}, use_cache=False)
    assert not p_hdr.ok()
    assert "headers" in (p_hdr.error or "").lower()


def test_ego_lite_cdp_guard_blocks_profile_wide_wipes_and_allows_scoped_clears():
    bad_scripts = [
        "await page.cdp('Network.clearBrowserCookies')",
        "await page.cdp('Network.clearBrowserCache')",
        "await page.cdp('Storage.clearCookies')",
    ]
    for s in bad_scripts:
        violations = ego_lite_engine.lint_ego_script(s)
        assert violations, f"Expected violation for: {s}"
    ok_scripts = [
        "await page.cdp('Storage.clearDataForOrigin', { origin: 'https://example.com', storageTypes: 'cookies' })",
        "await page.cdp('Network.deleteCookies', { name: 'sid', domain: 'example.com' })",
        "await page.cdp('Storage.clearCookies', { browserContextId: 'ctx-1' })",
    ]
    for s in ok_scripts:
        assert ego_lite_engine.lint_ego_script(s) == []
