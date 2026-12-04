"""Phase 3 tests: Compounding Memory (SQLite FTS5 + LanceDB), Frontier v2, /llms.txt, Docling & Lightpanda guard."""

from __future__ import annotations

import argparse
import contextlib
import json
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from crawl import crawl as crawl_cli  # noqa: E402
from crawl import doc_pipeline  # noqa: E402
from crawl.engines import lightpanda_wsl_engine  # noqa: E402
from crawl.frontier import Frontier, is_url_trap, score_url  # noqa: E402
from crawl.models import Page  # noqa: E402
from memory import store as memory_store  # noqa: E402


def _build_minimal_pdf(text: str) -> bytes:
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 14 Tf 50 750 Td ({safe}) Tj ET\n".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        b"5 0 obj\n<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"endstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def test_memory_store_disabled_under_pytest_and_hybrid_cjk_en(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("WSC_MEMORY_DIR", raising=False)
    assert memory_store.get_store() is None

    st = memory_store.MemoryStore(tmp_path / "mem")
    try:
        now = time.time()
        p_en = Page(
            url="https://docs.example.org/rerank-guide",
            status=200,
            title="FlashRank Cross-Encoder Guide",
            markdown=(
                "## Architecture\n\n"
                "FlashRank ONNX reranking improves top-3 retrieval precision with pure CPU inference.\n\n"
                "Convex Combination normalizes BM25 lexical and LanceDB vector scores."
            ),
            engine="http",
        )
        p_zh = Page(
            url="https://zh.example.org/crawl-architecture",
            status=200,
            title="分布式爬虫架构实践",
            markdown=(
                "## 前沿队列调度\n\n"
                "礼貌调度结合自适应指数退避与最佳优先策略，可显著降低反爬封禁率并提升有效语料召回。\n\n"
                "双引擎复利记忆库通过本地混合检索沉淀高质量中文技术文档。"
            ),
            engine="pool",
        )
        r1 = st.ingest_page(p_en, now=now)
        r2 = st.ingest_page(p_zh, now=now)
        assert r1["ingested"] is True and r1["vector_ready"] is True
        assert r2["ingested"] is True and r2["vector_ready"] is True

        dup = st.ingest_page(p_en, now=now + 1)
        assert dup["ingested"] is False and dup["dedup_unchanged"] is True

        q_en = st.hybrid_query("FlashRank ONNX reranking precision", top_k=2, now=now + 2)
        assert q_en["state"] == "read_ok" and q_en["count"] >= 1
        assert "fts5" in q_en["backends_used"] and q_en["vector_backend"] in q_en["backends_used"]
        assert q_en["items"][0]["url"] == "https://docs.example.org/rerank-guide"

        q_zh = st.hybrid_query("分布式爬虫 礼貌调度 反爬封禁", top_k=2, now=now + 2)
        assert q_zh["state"] == "read_ok" and q_zh["count"] >= 1
        assert "fts5" in q_zh["backends_used"] and q_zh["vector_backend"] in q_zh["backends_used"]
        assert q_zh["items"][0]["url"] == "https://zh.example.org/crawl-architecture"

        # Staleness filter excludes aged pages
        q_future = st.hybrid_query("FlashRank ONNX", max_age_days=1.0, now=now + 10 * 86400)
        assert q_future["count"] == 0

        st.record_claim("https://docs.example.org/rerank-guide", "FlashRank runs on pure CPU.")
        stats = st.stats()
        assert stats["documents"] == 2
        assert stats["claims"] == 1
        assert stats["vector_ready"] is True
    finally:
        st.close()


def test_memory_passage_offsets_and_bounded_cjk_grams():
    body = "# First\n\n\n  中文资料  \n\n\n\n示例\n\n# Second\n\nNext section."
    passages = memory_store._chunk_markdown_passages(body, max_chars=25, min_chars=1)
    assert [p["heading"] for p in passages] == ["First", "Second"]
    assert body[passages[0]["char_start"]:passages[0]["char_end"]] == "# First\n\n\n  中文资料  \n\n\n\n示例"
    assert passages[0]["text"] == "# First\n\n  中文资料  \n\n示例"
    assert memory_store._cjk_bigrams("甲 " + "天地" * 1500).split() == ["甲"] + ["天地", "地天"] * 1249 + ["天地"]


def test_memory_exact_near_and_changed_pages(tmp_path: Path, monkeypatch):
    st = memory_store.MemoryStore(tmp_path)
    page = Page(url="https://example.org/revision", status=200, markdown="A searchable English paragraph with several terms.")
    try:
        initial = st.ingest_page(page, now=1)
        with monkeypatch.context() as patch:
            patch.setattr(memory_store, "simhash64", lambda _: pytest.fail("hashed exact duplicate"))
            assert st.ingest_page(page, now=2)["sha256"] == initial["sha256"]
        page.markdown += "!"
        near = st.ingest_page(page, now=3)
        assert near["dedup_unchanged"] and near["sha256"] != initial["sha256"]
        assert st.db.execute("SELECT sha256, fetched_at, updated_at FROM documents").fetchone() == (
            initial["sha256"], 1, 3
        )
        page.markdown = "An entirely distinct replacement about winter squash and summer fruit."
        assert st.ingest_page(page, now=4)["ingested"]
        assert st.db.execute("SELECT fetched_at, updated_at FROM documents").fetchone() == (4, 4)
    finally:
        st.close()


def test_memory_reopens_legacy_fts_with_existing_rows(tmp_path: Path):
    st = memory_store.MemoryStore(tmp_path)
    try:
        page = Page(url="https://example.org/doc", status=200, markdown="Archived bibliography on 中文资料检索方法 and history.")
        st.ingest_page(page)
        st.db.executescript("""
            DELETE FROM memory_meta WHERE key='passages_fts_version';
            DROP TRIGGER passages_ai;
            DROP TRIGGER passages_ad;
            DROP TABLE passages_fts;
            ALTER TABLE passages DROP COLUMN cjk_grams;
            CREATE VIRTUAL TABLE passages_fts USING fts5(text, heading, url_norm, content='passages', content_rowid='id');
        """)
    finally:
        st.close()
    reopened = memory_store.MemoryStore(tmp_path)
    try:
        for query in ("bibliography", "资料"):
            assert reopened.db.execute(
                "SELECT COUNT(*) FROM passages_fts WHERE passages_fts MATCH ?", (query,)
            ).fetchone() == (1,)
    finally:
        reopened.close()


@pytest.mark.parametrize("defer_replacement", [False, True])
def test_memory_superseded_embeddings_do_not_leave_orphans(tmp_path: Path, monkeypatch, defer_replacement):
    first = memory_store.MemoryStore(tmp_path, vector_backend="sqlite-vec")
    second = memory_store.MemoryStore(tmp_path, vector_backend="sqlite-vec")
    try:
        if first._active_vector_backend != "sqlite-vec":
            pytest.skip("sqlite-vec is required")
        page = Page(url="https://example.org/race", status=200, markdown="Initial catalog of northern European corn varieties.")
        replacement = Page(url=page.url, status=200, markdown="Current publication covering hydraulic valve inspection.")
        embed = first._embed_batch
        if defer_replacement:
            monkeypatch.setattr(second, "_recover_vectors", lambda: False)

        def supersede(texts, *, is_query=False):
            assert second.ingest_page(replacement)["ingested"]
            return embed(texts, is_query=is_query)

        monkeypatch.setattr(first, "_embed_batch", supersede)
        assert first.ingest_page(page)["vector_ready"] is (not defer_replacement)
        monkeypatch.setattr(first, "_embed_batch", embed)
        assert first._recover_vectors()
        ids = first.db.execute("SELECT passage_id FROM passage_vecs").fetchall()
        assert ids == first.db.execute("SELECT id FROM passages").fetchall()
        assert len(ids) == 1
    finally:
        first.close()
        second.close()



@pytest.mark.parametrize("backend", ["sqlite-vec", "usearch"])
def test_memory_recovers_embeddings_after_writer_exit(tmp_path, backend, monkeypatch):
    root = tmp_path / backend
    reference = memory_store.MemoryStore(tmp_path / "expected", vector_backend=backend)
    page = Page(url="https://example.org/crash", status=200, title="Catalog", markdown="## Winter\n\nArchive of northern gardening publications.")
    try:
        if reference._active_vector_backend != backend:
            pytest.skip(f"{backend} unavailable")
        reference.ingest_page(page)
        original = reference.db.execute("SELECT embedding FROM memory_vectors").fetchone()[0]
    finally:
        reference.close()
    # The callback runs after the passage and its queue entry commit. Hard exit bypasses atexit.
    program = """
import os, sys
from crawl.models import Page
from memory.store import MemoryStore
st = MemoryStore(sys.argv[1], vector_backend=sys.argv[2])
st._embed_batch = lambda *_args, **_kw: os._exit(23)
st.ingest_page(Page(url=sys.argv[3], status=200, title=sys.argv[4], markdown=sys.argv[5]))
"""
    crashed = subprocess.run(
        [sys.executable, "-c", program, str(root), backend, page.url, page.title, page.markdown],
        cwd=ROOT, timeout=30, capture_output=True,
    )
    assert crashed.returncode == 23, crashed.stderr
    with contextlib.closing(sqlite3.connect(root / "index.db")) as db:
        assert db.execute("SELECT COUNT(*) FROM memory_vectors WHERE embedding IS NULL").fetchone() == (1,)
    revived = memory_store.MemoryStore(root, vector_backend=backend)
    try:
        assert revived.db.execute("SELECT embedding FROM memory_vectors").fetchone() == (original,)
        assert backend in revived.search("gardening")["backends_used"]
        monkeypatch.setattr(revived, "_embed_batch", lambda *_a, **_k: pytest.fail("embedded healthy duplicate"))
        assert revived.ingest_page(page)["dedup_unchanged"]
    finally:
        revived.close()


def test_usearch_readers_follow_concurrent_writers_and_stale_closes(tmp_path):
    writer = memory_store.MemoryStore(tmp_path, vector_backend="usearch")
    reader = memory_store.MemoryStore(tmp_path, vector_backend="usearch")
    try:
        if writer._active_vector_backend != "usearch":
            pytest.skip("USearch unavailable")
        writer.ingest_page(Page(url="https://example.org/initial", status=200, markdown="Initial archive of tulip growing instructions."))
        assert len(reader._vectors.current_index()) == 1
        program = """
import sys
from crawl.models import Page
from memory.store import MemoryStore
st = MemoryStore(sys.argv[1], vector_backend='usearch')
for i in range(8):
    token = sys.argv[2]+str(i)
    st.ingest_page(Page(url='https://example.org/'+token,status=200,markdown='Archive of reference material for '+token))
st.close()
"""
        def write_batch(prefix):
            subprocess.run([sys.executable, "-c", program, str(tmp_path), prefix], cwd=ROOT, check=True, timeout=30)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(write_batch, ("spring", "autumn")))
        assert len(reader._vectors.current_index()) == 17
        writer.ingest_page(Page(url="https://example.org/initial", status=200, markdown="Independent catalog of hydraulic pump maintenance."))
        writer.close()
        reader.close()
        reopened = memory_store.MemoryStore(tmp_path, vector_backend="usearch")
        try:
            ids = {r[0] for r in reopened.db.execute("SELECT id FROM passages")}
            assert len(ids) == 17 and set(reopened._vectors.current_index().keys) == ids
            assert "usearch" in reopened.search("hydraulic pump")["backends_used"]
        finally:
            reopened.close()
    finally:
        reader.close()
        writer.close()


@pytest.mark.parametrize("legacy_backend", ["sqlite-vec", "usearch"])
def test_memory_migrates_existing_vector_bytes(tmp_path, monkeypatch, legacy_backend):
    st = memory_store.MemoryStore(tmp_path, vector_backend=legacy_backend)
    try:
        if st._active_vector_backend != legacy_backend:
            pytest.skip(f"{legacy_backend} unavailable")
        st.ingest_page(Page(url="https://example.org/old", status=200, markdown="Legacy embedding from a prior local store."))
        vector = st.db.execute("SELECT embedding FROM memory_vectors").fetchone()[0]
    finally:
        st.close()
    with contextlib.closing(sqlite3.connect(tmp_path / "index.db")) as db:
        db.executescript("""
            DROP TRIGGER drop_passage_vector;
            DROP TABLE memory_vectors;
            DROP TABLE vector_changes;
            DELETE FROM memory_meta WHERE key IN ('vector_dimension','usearch_revision','usearch_sha256','sqlite_vector_mirror_dirty');
        """)
        if legacy_backend == "usearch":
            import sqlite_vec
            db.enable_load_extension(True)
            sqlite_vec.load(db)
            db.execute("DELETE FROM passage_vecs")
            db.commit()
    monkeypatch.setattr(memory_store.MemoryStore, "_embed_batch", lambda *_a, **_k: pytest.fail("re-embedded existing vector"))
    migrated = memory_store.MemoryStore(tmp_path, vector_backend=legacy_backend)
    try:
        assert migrated.db.execute("SELECT embedding FROM memory_vectors").fetchone() == (vector,)
    finally:
        migrated.close()



def test_memory_repairs_usearch_checkpoint_and_live_sqlite_mirror(tmp_path, monkeypatch):
    reader = memory_store.MemoryStore(tmp_path, vector_backend="sqlite-vec")
    if reader._active_vector_backend != "sqlite-vec" or not reader._usearch_available():
        reader.close()
        pytest.skip("Both index backends required")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(memory_store.MemoryStore, "_try_load_sqlite_vec", lambda _: False)
            writer = memory_store.MemoryStore(tmp_path, vector_backend="usearch")
            try:
                page = Page(url="https://example.org/detached", status=200, markdown="A locally stored reference to gardening calendars.")
                assert writer.ingest_page(page)["vector_ready"]
            finally:
                writer.close()
        assert "sqlite-vec" in reader.search("gardening")["backends_used"]
    finally:
        reader.close()
    snapshot = tmp_path / "passages.usearch"
    snapshot.write_bytes(b"interrupted old checkpoint")
    fixed = memory_store.MemoryStore(tmp_path, vector_backend="usearch")
    try:
        assert "usearch" in fixed.search("gardening")["backends_used"]
        assert snapshot.read_bytes() != b"interrupted old checkpoint"
    finally:
        fixed.close()


def test_frontier_traps_best_first_politeness_simhash_and_migration(tmp_path: Path):
    # Legacy v1 schema seamlessly upgrades on Frontier init
    legacy_db = tmp_path / "legacy.sqlite"
    con = sqlite3.connect(str(legacy_db))
    con.execute(
        "CREATE TABLE urls(url TEXT PRIMARY KEY, depth INT, status TEXT, engine TEXT, title TEXT, sha TEXT, err TEXT, ts REAL)"
    )
    con.execute(
        "INSERT INTO urls VALUES('https://old.example.org/a', 0, 'done', 'http', 'Old', 'abc', '', 1.0)"
    )
    con.commit()
    con.close()

    fr_legacy = Frontier(legacy_db)
    try:
        cols = {r[1] for r in fr_legacy.db.execute("PRAGMA table_info(urls)").fetchall()}
        assert {"host", "priority", "simhash", "next_allowed_at"} <= cols
        assert "https://old.example.org/a" in fr_legacy.done_urls()
    finally:
        fr_legacy.close()

    # Traps vs legitimate URLs
    assert is_url_trap("https://shop.example.com/list?sort=price&filter=red") is True
    assert is_url_trap("https://example.com/a/b/a/b/a/b") is True
    assert is_url_trap("https://example.com/wp-login.php") is True
    assert is_url_trap("https://example.com/assets/logo.png") is True
    assert is_url_trap("https://example.com/" + "/".join([f"s{i}" for i in range(14)])) is True
    assert is_url_trap("https://docs.example.org/guide/hybrid-search") is False
    assert is_url_trap("https://arxiv.org/pdf/2501.00001.pdf") is False

    # Best-First ordering & host politeness throttling
    fr = Frontier(tmp_path / "frontier.sqlite")
    try:
        assert fr.add("https://docs.example.org/assets/img.jpg", 1) is False
        assert fr.add("https://slow.example.org/items?page=4", 1, query="hybrid search") is True
        assert fr.add("https://fast.example.org/docs/hybrid-search", 1, query="hybrid search") is True
        assert fr.add("https://fast.example.org/llms.txt", 1, query="hybrid search") is True

        assert (
            score_url("https://fast.example.org/llms.txt", query="hybrid search")
            > score_url("https://fast.example.org/docs/hybrid-search", query="hybrid search")
            > score_url("https://slow.example.org/items?page=4", query="hybrid search", depth=2)
        )

        # Throttle slow host via 429 -> claim_pending skips slow.example.org immediately
        d1 = fr.record_host_throttle("https://slow.example.org/items?page=4", status=429, retry_after_sec=30.0)
        d2 = fr.record_host_throttle("https://slow.example.org/items?page=4", status=429, base_delay=2.0)
        assert d1 >= 30.0 and d2 >= 4.0

        claimed = fr.claim_pending(10)
        claimed_urls = [u for u, _ in claimed]
        assert "https://fast.example.org/llms.txt" in claimed_urls
        assert "https://fast.example.org/docs/hybrid-search" in claimed_urls
        assert "https://slow.example.org/items?page=4" not in claimed_urls
        assert claimed_urls[0] == "https://fast.example.org/llms.txt"

        # SimHash near-duplicate guard against done pages
        body_a = " ".join(f"retrieval token paragraph sample {i}" for i in range(40))
        body_b = " ".join(f"retrieval token paragraph sample {i}" for i in range(39)) + " minor tweak"
        fr.mark("https://fast.example.org/docs/hybrid-search", "done", simhash="0")
        from crawl.cond_cache import simhash64

        fr.mark("https://fast.example.org/docs/hybrid-search", "done", simhash=simhash64(body_a))
        assert fr.has_similar_content(body_b, max_hamming=4) is True
        assert fr.has_similar_content("completely unrelated cryptography polynomial key exchange text") is False
    finally:
        fr.close()


def test_llms_txt_discovery_in_map_and_crawl(tmp_path: Path, capsys, monkeypatch):
    monkeypatch.setenv("WSC_COND_CACHE_DB", str(tmp_path / "cond.db"))
    monkeypatch.setenv("WSC_AFFINITY_DB", str(tmp_path / "aff.db"))

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/llms.txt":
                txt = (
                    "# Example Docs\n"
                    "- [Architecture Guide](/docs/guide)\n"
                    f"- Full Spec: http://127.0.0.1:{self.server.server_port}/docs/spec\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(txt)
                return
            if p == "/robots.txt":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"User-agent: *\nAllow: /\n")
                return
            if p == "/":
                body = (
                    "<html><head><title>Root Home</title></head><body><main>"
                    "<h1>Welcome Home</h1>"
                    "<p>" + ("Root index page with overview paragraphs for testing crawler frontier seeds. " * 6) + "</p>"
                    "</main></body></html>"
                ).encode("utf-8")
            elif p == "/docs/guide":
                body = (
                    "<html><head><title>Architecture Guide</title></head><body><article>"
                    "<h1>Architecture Guide</h1>"
                    "<p>" + ("Detailed architectural guide explaining hybrid search, Best-First scoring, and SQLite WAL persistence. " * 6) + "</p>"
                    "</article></body></html>"
                ).encode("utf-8")
            else:
                body = (
                    "<html><head><title>Technical Spec</title></head><body><article>"
                    "<h1>Technical Spec</h1>"
                    "<p>" + ("Formal protocol specification covering conditional ETag requests and circuit breakers in full detail. " * 6) + "</p>"
                    "</article></body></html>"
                ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    srv = HTTPServer(("127.0.0.1", 0), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        ns_map = argparse.Namespace(
            url=base,
            max_urls=50,
            same_domain=True,
            exclude=None,
            out=None,
            engine="http",
            timeout=15,
            wait=None,
            stealth=False,
            proxy=None,
            private=True,
            quiet=True,
        )
        assert crawl_cli.cmd_map(ns_map) == 0
        map_out = json.loads(capsys.readouterr().out)
        assert f"{base}/docs/guide" in map_out["urls"]
        assert f"{base}/docs/spec" in map_out["urls"]

        crawl_out_dir = tmp_path / "crawl_out"
        ns_crawl = argparse.Namespace(
            seed=base,
            out=str(crawl_out_dir),
            depth=1,
            max_pages=10,
            concurrency=2,
            rate=0.0,
            same_domain=True,
            include=None,
            exclude=None,
            resume=False,
            fresh=True,
            ignore_robots=True,
            css=None,
            query="Architecture Guide",
            engine="http",
            timeout=15,
            wait=None,
            proxy=None,
            stealth=False,
            cookie=None,
            header=None,
            private=True,
            quiet=True,
        )
        assert crawl_cli.cmd_crawl(ns_crawl) == 0
        crawl_summary = json.loads(capsys.readouterr().out)
        assert crawl_summary["pages"] >= 3
        jsonl_lines = [json.loads(line) for line in (crawl_out_dir / "pages.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        crawled_urls = {row["url"] for row in jsonl_lines}
        assert f"{base}/docs/guide" in crawled_urls
        assert f"{base}/docs/spec" in crawled_urls
    finally:
        srv.shutdown()
        srv.server_close()


def test_doc_pipeline_light_paddle_optin_and_real_docling_pdf(tmp_path: Path):
    html_p = tmp_path / "sample.html"
    html_p.write_text("<html><body><h1>Doc Title</h1><p>Quick markitdown body paragraph.</p></body></html>", encoding="utf-8")
    light_res = doc_pipeline.convert_document(html_p, backend="markitdown")
    assert light_res["ok"] is True
    assert "Doc Title" in light_res["markdown"]

    paddle_res = doc_pipeline.convert_document(html_p, backend="paddleocr-vl")
    assert paddle_res["ok"] is False and "opt-in" in paddle_res["error"].lower()

    if not doc_pipeline.docling_available():
        pytest.skip("isolated docling venv not present")

    pdf_p = tmp_path / "docling_sample.pdf"
    pdf_p.write_bytes(_build_minimal_pdf("Docling Isolated Verification Report 2026"))
    res = doc_pipeline.convert_document(pdf_p, backend="docling", timeout=240.0)
    assert res["ok"] is True, res
    assert res["backend"] == "docling"
    assert "Docling Isolated Verification Report 2026" in res["markdown"]


def test_lightpanda_wsl_engine_ssrf_and_unavailable_guard(monkeypatch):
    blocked = lightpanda_wsl_engine.run("http://127.0.0.1:8080/internal", private=False)
    assert not blocked.ok()
    assert "rejected" in blocked.error.lower() or "private" in blocked.error.lower() or "loopback" in blocked.error.lower()

    monkeypatch.setattr(lightpanda_wsl_engine, "available", lambda: False)
    unavail = lightpanda_wsl_engine.run("https://example.org", private=False)
    assert not unavail.ok()
    assert "unavailable" in unavail.error.lower()


def test_memory_direct_ingest_honors_response_retention(tmp_path):
    from crawl.models import Page
    from memory.store import MemoryStore

    store = MemoryStore(tmp_path)
    page = Page(url="https://fixture.example/short-lived", status=200, markdown="Ephemeral content for this request.")
    try:
        page.record_content_signals({"Content-Signal": "use=immediate, use=full"})
        assert store.ingest_page(page) == {"ingested": False, "reason": "retention_disallowed"}
        assert store.db.execute("SELECT COUNT(*) FROM documents").fetchone() == (0,)
    finally:
        store.close()
