import importlib
import json

import pytest

from wsc.kernel.models import Page
from wsc.search.qualifications import aligned_items
from wsc.surfaces.mcp_search import research

Q = "LUMA vs VELA remote workers"
A = """1. **Local**: Default installation.
2. **Shared**: A remote worker is available through a server.
3. **Managed**: No configuration needed."""
B = """- **Shared**. Remote workers use one dedicated server each.
- **Local**. A host is required."""


def test_match_different_order_and_punctuation_and_recall(monkeypatch):
    dr = importlib.import_module("wsc.search.deep_research")
    docs = {"https://a.example/": A, "https://b.example/": B}
    monkeypatch.setattr(dr, "fetch", lambda u, **kw: Page(url=u, markdown=docs[u], status=200,
                                                         meta={"final_url": u}))
    d = json.loads(research(Q, sources=list(docs), track="new"))
    row, = d["evidence"]["aligned_items"]
    assert row["label"] == "Shared" and row["matches"] == ["remote", "workers"]
    brief = research(Q, sources=list(docs), brief=True, recall=d["tracking"]["ref"])
    assert len(row["passages"]) == 2
    for p in row["passages"]:
        assert docs[p["url"]][p["start"]:p["end"]] == p["excerpt"] and p["excerpt"] in brief


@pytest.mark.parametrize("body", [
    A, "~~~\n" + B + "\n~~~", B + "\n- **Shared**. Remote workers are free.",
    B.replace("Local", "Other"), B.replace("Remote workers", "[Requests](https://example.org/remote/workers)"),
    B.replace("Shared", "Shared Backup"), B.replace("Remote workers", "Clients"),
])
def test_ambiguous_or_superficial_link_is_not_a_match(body):
    assert not aligned_items([dict(url="a", markdown=A), dict(url="b", markdown=body)], Q, ("LUMA", "VELA"))
