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
    assert res["rules_checked"] == 9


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
