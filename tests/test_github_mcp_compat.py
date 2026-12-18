"""Exercise the proxy's discovery fallback without credentials or network."""
import io
import json
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

wrapper = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/github_mcp_wrapper.py"))
discover = b'{"jsonrpc":"2.0","id":"probe","method":"server/discover"}\n'
initialize = b'{"jsonrpc":"2.0","id":2,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}\n'


def relay(data):
    child, client = io.BytesIO(), io.BytesIO()
    wrapper["_forward"](io.BytesIO(data), child, client)
    return child.getvalue(), client.getvalue()


def test_proxy_declines_only_first_discovery():
    tail = initialize + b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n' + discover
    forwarded, result = relay(discover + tail)
    assert forwarded == tail
    assert json.loads(result) == {"jsonrpc": "2.0", "id": "probe",
                                  "error": {"code": -32601, "message": "Method not found"}}


@pytest.mark.parametrize("first", [
    initialize, b"not-json\n", b"[]\n", discover.replace(b'"id":"probe",', b""),
    b"x" * 70000 + b"\n", b"", discover.rstrip(),
])
def test_other_traffic_is_opaque(first):
    assert relay(first) == (first, b"")


@pytest.mark.parametrize("name,expected", [("mcp-proxy.exe", True), ("mcp-proxy", True),
                                           ("my-mcp-proxy", False), ("python.exe", False)])
def test_direct_clients_keep_native_protocol(monkeypatch, name, expected):
    parent = SimpleNamespace(name=lambda: name, exe=lambda: "other")
    monkeypatch.setattr(wrapper["psutil"], "Process", lambda: SimpleNamespace(parent=lambda: parent))
    assert wrapper["_shared_proxy"]() is expected
