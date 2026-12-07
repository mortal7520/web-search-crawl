"""Dedicated Ego-Lite security contract tests (restores & strengthens `83a5391a` invariants)."""

from __future__ import annotations


def test_ego_lite_rejects_proxy_and_headers_fail_closed(monkeypatch):
    from wsc.fetch.browser_ego import fetch_ego

    monkeypatch.setenv("WSC_ENABLE_MODULES", "browser_ego")
    monkeypatch.delenv("EGO_LITE_DISABLED", raising=False)

    p_proxy = fetch_ego("https://example.org", proxy="http://127.0.0.1:8080")
    assert not p_proxy.ok() and "rejected" in p_proxy.error.lower()

    p_hdr = fetch_ego("https://example.org", headers={"Authorization": "Bearer secret"})
    assert not p_hdr.ok() and "rejected" in p_hdr.error.lower()


def test_ego_lite_detachment_and_worker_hardening_invariants(monkeypatch):
    from wsc.fetch.browser_ego import _EGO_WORKER_JS, fetch_ego
    from wsc.fetch.router import fetch

    monkeypatch.setenv("EGO_LITE_DISABLED", "1")
    p_det = fetch("https://example.org", engine="ego")
    assert not p_det.ok() and "detached" in p_det.error.lower()

    # Worker JS invariants: private tokenFile/env auth (never in argv), fail-closed CDP Network.setBlockedURLs, IPv6/CGNAT blocks, snapshot, finally cleanup
    assert "C.tokenFile" in _EGO_WORKER_JS
    assert "ego_fail_closed_no_cdp_api" in _EGO_WORKER_JS
    assert "Network.setBlockedURLs" in _EGO_WORKER_JS
    assert "page.snapshot" in _EGO_WORKER_JS
    assert "space.finish({ keep: [] })" in _EGO_WORKER_JS
    assert "[::ffff:" in _EGO_WORKER_JS
