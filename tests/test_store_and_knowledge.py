"""L4a Store & Knowledge tests: single-truth WARC/blob archive, LanceDB CJK hybrid + wildcard SQLi fix + cross-embedder FTS visibility, PageIndex TOC tree, and TemporalGraph."""

from __future__ import annotations

from pathlib import Path


def test_archive_warc_strips_sensitive_headers_and_stores_content_blob(tmp_path: Path):
    from wsc.kernel.archive import read_markdown_blob, replay_url, store_markdown_blob, write_response

    ref = store_markdown_blob("# Hello Archive\nBody text.", archive_dir=tmp_path)
    assert len(ref) == 16 and read_markdown_blob(ref, archive_dir=tmp_path) == "# Hello Archive\nBody text."

    warc_file = tmp_path / "sample.warc.gz"
    write_response(
        warc_file,
        url="https://example.org/secret",
        status=200,
        body=b"Safe Body",
        headers={"Content-Type": "text/html", "Set-Cookie": "sid=LEAK", "Authorization": "Bearer LEAK"},
    )
    recs = replay_url(warc_file, target_url="https://example.org/secret")
    assert len(recs) == 1 and recs[0]["body"] == "Safe Body"
    assert "set-cookie" not in recs[0]["headers"] and "authorization" not in recs[0]["headers"]


def test_lancedb_cjk_fts_no_wildcard_sqli_and_cross_embedder_recall(tmp_path: Path, monkeypatch):
    from wsc.store.memory import MemoryStore

    ms = MemoryStore(tmp_path / "lancedb")
    long_tail = "TAIL_SENTINEL_MARKER_999"
    long_doc = ("微服务架构容器内存溢出排查指南。" * 90) + long_tail
    r1 = ms.ingest(url="https://a.example.org/k8s", title="K8s", markdown=long_doc)
    assert r1["ok"] and r1["chunks"] >= 2
    ms.ingest(url="https://b.example.org/other", title="Other", markdown="Another document about containers.")

    # CJK substring & long tail match
    cjk_hit = ms.search("内存溢出", limit=3, rerank=False)
    assert cjk_hit["ok"] and cjk_hit["results"][0]["url"] == "https://a.example.org/k8s"
    assert any(long_tail in r["text"] for r in ms.search(long_tail, limit=3, rerank=False)["results"])

    # P1-6 regression: url_prefix="%" MUST NOT act as SQL LIKE wildcard leaking all URLs!
    wild = ms.search("containers", limit=5, rerank=False, url_prefix="%")
    assert wild["results"] == []
    exact = ms.search("containers", limit=5, rerank=False, url_prefix="https://b.example.org/")
    assert len(exact["results"]) == 1 and exact["results"][0]["url"] == "https://b.example.org/other"

    # Cross-embedder FTS recall: simulate older row written under another embedder space
    ms.table.add([{
        "id": "legacy_rtx_1",
        "url": "https://legacy.example.org/rtx",
        "title": "Legacy RTX",
        "text": "Special keyword QUASAR_CROSS_SPACE_42 stored under rtx_vulkan.",
        "embedder": "rtx_vulkan:Qwen3-Embedding-0.6B",
        "ts": 1.0,
        "vector": [0.0] * 512,
    }])
    ms.rebuild_indexes()
    cross = ms.search("QUASAR_CROSS_SPACE_42", limit=5, rerank=False)
    assert any(r["id"] == "legacy_rtx_1" for r in cross["results"])

    # Orphan chunk cleanup + native optimize()
    r2 = ms.ingest(url="https://a.example.org/k8s", title="K8s", markdown="Short updated guide.")
    assert r2["chunks"] == 1 and ms.optimize()["ok"] is True


def test_pageindex_toc_tree_and_temporal_graph(tmp_path: Path):
    from wsc.store.temporal_graph import TemporalGraph
    from wsc.store.tree_index import query_toc_tree

    doc = (
        "# Architecture\nOverview text.\n\n"
        "## Storage Engine\nLanceDB uses Arrow and Tantivy n-gram FTS.\n\n"
        "## Security Policy\nSSRF protection pins DNS per redirect hop.\n"
    )
    res = query_toc_tree(doc, "DNS redirect SSRF", top_k=1)
    assert res["ok"] and res["sections"][0]["title"] == "Security Policy"

    tg = TemporalGraph(tmp_path / "tg.db")
    tg.add_fact("web-search-crawl", "version", "4.0.0", valid_from=100.0, source_url="https://example.org/v4")
    upd = tg.add_fact("web-search-crawl", "version", "4.2.0", valid_from=200.0, source_url="https://example.org/v42")
    assert upd["ok"] and upd["superseded"] == 1
    assert tg.query(subject="web-search-crawl", predicate="version", at_time=150.0)[0]["object"] == "4.0.0"
    assert tg.query(subject="web-search-crawl", predicate="version", at_time=250.0)[0]["object"] == "4.2.0"
    assert len(tg.query(subject="web-search-crawl", include_history=True)) == 2
