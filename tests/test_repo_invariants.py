"""Executable tests enforcing repository invariants previously stored only in prose docs."""

from __future__ import annotations

from pathlib import Path

from wsc.governance.repo_invariants import (
    _check_agent_reach_contracts,
    _check_design_ui,
    _check_mcp_and_capsules,
    _check_runtime_ast_and_hygiene,
    _check_tracked_secrets,
    run_repo_invariants,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_repo_invariants_all_pass():
    res = run_repo_invariants(REPO_ROOT)
    assert res["ok"], f"Repository invariant violations: {res['violations']}"
    assert res["rules_checked"] >= 9


def test_runtime_ast_no_bare_or_silent_broad_except_and_no_middle_dot():
    assert _check_runtime_ast_and_hygiene(REPO_ROOT) == []


def test_tracked_files_contain_no_secrets():
    assert _check_tracked_secrets(REPO_ROOT) == []


def test_ui_explorer_satisfies_design_tokens_and_a11y():
    assert _check_design_ui() == []


def test_mcp_tool_contracts_capsule_detachability_and_ssrf_invariants():
    assert _check_mcp_and_capsules(REPO_ROOT) == []


def test_agent_reach_version_sync_and_channel_contracts():
    assert _check_agent_reach_contracts(REPO_ROOT) == []


def test_recurring_ssrf_teredo_server_and_boundary_separators():
    import pytest
    from core.net_guard import NetGuardError, validate_public_url

    # Teredo private server (127.0.0.1 = 7f00:0001) with public client (1.1.1.1 -> ~01010101 = fefe:fefe)
    with pytest.raises(NetGuardError):
        validate_public_url("http://[2001:0000:7f00:0001:8000:63bf:fefe:fefe]/", allow_private=False, resolve_dns=False)
    # Leading/trailing Unicode separators must fail BEFORE .strip()
    for bad in ("\u0085https://example.com/", "https://example.com/\u2028", "https://example.com/\u2029", "https://example.com/\x7f"):
        with pytest.raises(NetGuardError):
            validate_public_url(bad, allow_private=False, resolve_dns=False)
    # RFC 8215 /48 private embedded IPv4 blocked; public /48 control allowed
    with pytest.raises(NetGuardError):
        validate_public_url("http://[64:ff9b:1:7f00:1::]/", allow_private=False, resolve_dns=False)


def test_recurring_redirect_monotonic_redaction_and_default_ports():
    from crawl.engines.http_engine import redact_headers_for_redirect

    hdrs = {"Cookie": "s=1", "Authorization": "Bearer a", "X-Api-Key": "k", "X-Auth-Token": "t", "Accept": "*/*"}
    # Same origin with default port preserves credentials
    assert redact_headers_for_redirect(hdrs, "https://EXAMPLE.COM/a", "https://example.com:443/b") == hdrs
    assert redact_headers_for_redirect(hdrs, "http://[::1]/a", "http://[::1]:80/b") == hdrs
    # Cross-origin hop A -> B strips credentials, and returning B -> A does not restore them
    hop1 = redact_headers_for_redirect(hdrs, "https://a.example/1", "https://b.example/2")
    assert set(hop1) == {"Accept"}
    hop2 = redact_headers_for_redirect(hop1, "https://b.example/2", "https://a.example/3")
    assert set(hop2) == {"Accept"}
    assert "Cookie" in hdrs  # input dict never mutated
