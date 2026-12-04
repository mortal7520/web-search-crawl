"""Self-test reporting must survive a broken or missing external command."""

import subprocess

import pytest

from scripts import selftest_all as checks


@pytest.mark.parametrize(("error", "code"), [
    (FileNotFoundError("missing command"), 127),
    (PermissionError("command unavailable"), 126),
    (subprocess.TimeoutExpired("command", 1), 124),
])
def test_command_failure_is_reportable(monkeypatch, error, code):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(checks, "_base_env", dict)
    monkeypatch.setattr(checks.subprocess, "run", fail)
    rc, stdout, stderr, elapsed = checks._run_cmd(["fixture"])
    assert rc == code and stdout == "" and stderr and elapsed >= 0


def test_missing_mcp_program_records_launch_failure(monkeypatch):
    def missing(command):
        raise FileNotFoundError("missing fixture")

    monkeypatch.setattr(checks, "_McpStdioClient", missing)
    ok, detail = checks._mcp_handshake(["fixture"], set(), "example", {})
    assert not ok and detail["stage"] == "launch" and detail["error"] == "missing fixture"


@pytest.mark.parametrize("stdout", ["truncated {", "[]", "null"])
def test_malformed_batch_result_still_records_resume(monkeypatch, stdout):
    monkeypatch.setattr(checks, "_run_cmd", lambda *args, **kwargs: (0, stdout, "", 1))
    rows = {}
    checks._check_crawl_commands(lambda name, ok, ms, detail: rows.update({name: (ok, detail)}))
    ok, detail = rows["crawl_batch_resume"]
    assert not ok and detail["run1"]["error"] and detail["run2"]["error"]


def test_invalid_doctor_shape_records_failure(monkeypatch):
    monkeypatch.setattr(checks, "_run_cmd", lambda *args, **kwargs: (
        0, '{"ok":true,"layer1_agent_reach":"invalid"}', "", 0
    ))
    rows = []
    checks._check_installation(lambda *row: rows.append(row))
    assert rows[-1] == ("unified_doctor", False, 0, {"exit": 0, "platforms": None})
