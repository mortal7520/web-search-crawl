"""Phase 4 tests: schema_version=2 iterative Deep Research loop, link chasing, offloading, Usefulness Gate & contradiction audit."""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
SEARCH_ROOT = ROOT / "search" / "agent-reach"
for p in (ROOT, SEARCH_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from agent_reach.reading import platforms, research  # noqa: E402
from agent_reach.reading.research import ResearchError  # noqa: E402


def _public_url_guard(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"} or host.startswith("10.") or host.startswith("192.168."):
        raise ValueError(f"blocked private host: {host}")
    return url


def test_schema_version_validation_and_v1_preserved():
    with pytest.raises(ResearchError):
        research.validate_plan({"schema_version": 3, "questions": [{"id": "q1", "text": "x"}]})
    with pytest.raises(ResearchError):
        research.validate_plan({"schema_version": True, "questions": [{"id": "q1", "text": "x"}]})

    v1 = research.validate_plan({
        "schema_version": 1,
        "questions": [{"id": "q1", "text": "What is Crawl4AI?"}],
        "urls": ["https://docs.crawl4ai.com"],
    })
    assert v1["schema_version"] == 1

    v2 = research.validate_plan({
        "schema_version": 2,
        "questions": [{"id": "q1", "text": "What is FlashRank?"}],
        "mode": "beast",
        "max_iterations": 2,
    })
    assert v2["schema_version"] == 2 and v2["mode"] == "beast"


@pytest.mark.parametrize(("version", "expected"), [
    (1, "Budget 'chars' must be at least 100, got 99"),
    (2, "Budget 'chars' must be in 100..200000, got 99"),
])
def test_validation_preserves_versioned_budget_errors_and_precedence(version, expected):
    plan = {
        "schema_version": version, "questions": [{"id": "q", "text": "A question"}],
        "urls": ["an archived document"], "budget": {"chars": 99},
    }
    if version == 2:
        plan["offload_dir"] = ""
    with pytest.raises(ResearchError) as exc:
        research.validate_plan(plan)
    assert exc.value.to_dict() == {"state": "rejected", "reason": expected}


def test_deep_loop_gap_convergence_chase_offload_and_contradiction(tmp_path: Path):
    offload_dir = tmp_path / "offload"
    search_calls = []

    def fake_search(platform, query, **_kw):
        search_calls.append((platform, query))
        ql = query.lower()
        if "flashrank" in ql:
            return {
                "state": "ok",
                "data": [
                    {
                        "url": "https://blog.example.com/flashrank-overview",
                        "title": "FlashRank Reranking Overview",
                        "snippet": "FlashRank ONNX reranking latency and recall overview.",
                    },
                    {
                        "url": "https://vendor.example.io/flashrank-bench",
                        "title": "FlashRank Vendor Benchmark",
                        "snippet": "FlashRank hybrid recall and latency measurements.",
                    },
                    {
                        "url": "https://shop.example.org/sneakers",
                        "title": "Summer Sneakers Clearance Sale",
                        "snippet": "Running shoes 50% discount free shipping coupon.",
                    },
                ],
            }
        if "lancedb" in ql:
            return {
                "state": "ok",
                "data": [
                    {
                        "url": "https://lancedb.com/docs/hybrid-search",
                        "title": "LanceDB Hybrid Search Docs",
                        "snippet": "LanceDB columnar vector + FTS5 hybrid recall guide.",
                    }
                ],
            }
        return {"state": "ok", "data": []}

    pages = {
        "https://blog.example.com/flashrank-overview": (
            "Secondary blog review of FlashRank ONNX.\n"
            "See primary benchmark paper [ArXiv Study](https://arxiv.org/abs/2501.00001) and bad http://127.0.0.1/secret."
        ),
        "https://vendor.example.io/flashrank-bench": (
            "FlashRank hybrid pipeline achieves 40% recall in 450ms latency reported in 2024 on vendor corpus."
        ),
        "https://arxiv.org/abs/2501.00001": (
            "Primary study: FlashRank hybrid pipeline achieves 92% recall in 45ms latency published 2026 on BEIR benchmark."
        ),
        "https://lancedb.com/docs/hybrid-search": (
            "LanceDB stores 128-dim passage vectors for fast local hybrid search."
        ),
    }

    def fake_read(url, **_kw):
        return {"state": "read_ok", "text": pages[url], "resolved_url": url}

    plan = {
        "schema_version": 2,
        "questions": [
            {"id": "q1", "text": "FlashRank hybrid latency recall"},
            {"id": "q2", "text": "LanceDB vector storage"},
        ],
        "queries": [
            {"id": "rq1", "question_id": "q1", "platform": "web", "query": "FlashRank hybrid latency recall"},
        ],
        "claims": [
            {
                "id": "c1",
                "question_id": "q1",
                "text": "FlashRank hybrid pipeline achieves 92% recall in 45ms latency",
                "evidence": [
                    {
                        "source_url": "https://arxiv.org/abs/2501.00001",
                        "quote": "FlashRank hybrid pipeline achieves 92% recall in 45ms latency",
                    }
                ],
            }
        ],
        "max_iterations": 3,
        "chase_links": True,
        "max_chased_links": 4,
        "min_usefulness": 0.15,
        "offload_dir": str(offload_dir),
        "budget": {"seconds": 60, "requests": 16, "pages": 8, "chars": 50000},
    }

    res = research.run(plan, search=fake_search, read=fake_read, public_url=_public_url_guard)
    assert res["schema_version"] == 2
    assert res["status"] == "completed"
    assert res["stop_reason"] == "all_questions_covered"
    assert len(res["iterations"]) >= 2

    read_urls = {d["resolved_url"] for d in res["documents"]}
    assert "https://arxiv.org/abs/2501.00001" in read_urls
    assert "https://lancedb.com/docs/hybrid-search" in read_urls
    assert "https://shop.example.org/sneakers" not in read_urls
    assert "http://127.0.0.1/secret" not in read_urls

    pruned_urls = {p["url"] for p in res["pruned_candidates"]}
    assert "https://shop.example.org/sneakers" in pruned_urls

    chased_urls = {c["url"] for c in res["chased_links"]}
    assert chased_urls == {"https://arxiv.org/abs/2501.00001"}

    # Verify raw context offloading & exact unicode offsets
    arxiv_doc = next(d for d in res["documents"] if d["resolved_url"] == "https://arxiv.org/abs/2501.00001")
    off_p = Path(arxiv_doc["offload_path"])
    assert off_p.is_file()
    raw_disk = off_p.read_text(encoding="utf-8")
    ev = res["claims"][0]["verified_evidence"][0]
    assert res["claims"][0]["status"] == "quote_matched"
    s_i, e_i = ev["char_range"]
    assert raw_disk[s_i:e_i] == ev["quote"]

    # Contradiction detector flags 92% vs 40% / 45ms vs 450ms / 2026 vs 2024 across distinct domains
    assert len(res["contradictions"]) >= 1
    dims = {c["dimension"] for c in res["contradictions"]}
    assert dims & {"%", "ms", "year"}
    assert res["audit_summary"]["offloaded_files_count"] >= 3


def test_deep_loop_beast_mode_budget_and_platforms_run_research(tmp_path: Path, monkeypatch):
    def fake_search(platform, query, **_kw):
        return {
            "state": "read_ok",
            "data": [
                {"url": f"https://example.org/p1?q={platform}", "title": query, "snippet": f"{query} details part 1"},
                {"url": f"https://example.org/p2?q={platform}", "title": query, "snippet": f"{query} details part 2"},
                {"url": f"https://example.org/p3?q={platform}", "title": query, "snippet": f"{query} details part 3"},
            ],
        }

    def fake_read(url, **_kw):
        return {"state": "read_ok", "text": f"Verified quote for {url}: bounded deep research works cleanly."}

    monkeypatch.setattr(platforms, "search", fake_search)
    monkeypatch.setattr(platforms, "read", fake_read)

    plan = {
        "schema_version": 2,
        "mode": "beast",
        "max_iterations": 4,
        "questions": [{"id": "q1", "text": "bounded deep research evaluation"}],
        "claims": [
            {
                "id": "cl1",
                "question_id": "q1",
                "text": "bounded deep research works cleanly.",
            }
        ],
        "offload_dir": str(tmp_path / "out"),
        "budget": {"seconds": 30, "requests": 4, "pages": 2, "chars": 20000},
    }
    res = platforms.run_research(plan)
    assert res["schema_version"] == 2
    assert res["budget"]["consumed"]["requests"] <= 4
    assert res["budget"]["consumed"]["pages"] <= 2
    assert res["audit_summary"]["claims_quote_matched"] == 1
