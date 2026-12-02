"""TDD tests for Phase 6: sqlite-vec/usearch hybrid memory + RTX 5070 Ti llama.cpp Vulkan sidecar."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest


def test_memory_store_sqlite_vec_and_usearch_tiers(tmp_path: Path):
    from crawl.models import Page
    from memory.store import MemoryStore

    # 1. Default tier (<50K chunks): sqlite-vec + FTS5
    st = MemoryStore(tmp_path / "mem_vec", vector_backend="sqlite-vec")
    try:
        p1 = Page(
            url="https://docs.example.org/vulkan",
            title="RTX 5070 Ti Vulkan Inference",
            markdown="# Vulkan Sidecar\nRunning llama.cpp win-vulkan-x64 avoids CUDA 13 driver conflicts on Windows 572.84.",
            status=200,
        )
        p2 = Page(
            url="https://zh.example.org/wof",
            title="NTFS WOF 物理减半",
            markdown="# 物理压缩\n选择性使用 compact.exe xpress16k 与 lzx 可显著缩小浏览器和虚拟环境体积。",
            status=200,
        )
        st.ingest_page(p1)
        st.ingest_page(p2)
        info = st.stats()
        assert info["pages"] == 2
        assert info["vector_backend"] == "sqlite-vec"
        assert info["vector_ready"] is True
        assert info["embedding_model_id"]

        res_en = st.search("Vulkan CUDA 13 driver", limit=3)
        assert res_en["results"] and res_en["results"][0]["url"] == "https://docs.example.org/vulkan"

        res_zh = st.search("物理压缩 体积", limit=3)
        assert res_zh["results"] and res_zh["results"][0]["url"] == "https://zh.example.org/wof"
    finally:
        st.close()

    # 2. Scale tier (>=50K chunks): usearch mmap HNSW persistence + reopen
    st_u = MemoryStore(tmp_path / "mem_usearch", vector_backend="usearch")
    try:
        p3 = Page(
            url="https://docs.example.org/hnsw",
            title="USearch HNSW Index",
            markdown="# USearch\nMemory-mapped HNSW with i8 and bf16 quantization scales past 100K chunks.",
            status=200,
        )
        st_u.ingest_page(p3)
        assert st_u.stats()["vector_backend"] == "usearch"
        assert st_u.stats()["vector_ready"] is True
        st_u.close()

        # Reopen from disk and confirm persisted index still answers queries
        st_u2 = MemoryStore(tmp_path / "mem_usearch", vector_backend="usearch")
        try:
            r = st_u2.search("HNSW quantization", limit=3)
            assert r["results"] and r["results"][0]["url"] == "https://docs.example.org/hnsw"
        finally:
            st_u2.close()
    finally:
        st_u.close()


def test_llama_sidecar_rerank_flags_license_guard_and_http_client():
    from gpu.llama_sidecar import LlamaSidecarClient, build_llama_server_cmd

    # 1. Reranker CLI MUST include --reranking --pooling rank --embedding (cls.output.weight fix)
    cmd = build_llama_server_cmd(
        server_exe=Path(r"D:\Apps\WebSearchCrawl\bin\llama\llama-server.exe"),
        model_path=Path(r"D:\Apps\WebSearchCrawl\models\Qwen3-Reranker-0.6B-Q8_0.gguf"),
        mode="rerank",
        port=18901,
    )
    assert "--reranking" in cmd
    assert "--pooling" in cmd and cmd[cmd.index("--pooling") + 1] == "rank"
    assert "--embedding" in cmd

    # 2. License Firewall must reject non-commercial models
    with pytest.raises(ValueError, match="blocked"):
        LlamaSidecarClient.validate_model_license("jinaai/ReaderLM-v2")
    with pytest.raises(ValueError, match="blocked"):
        LlamaSidecarClient.validate_model_license("numind/NuExtract-2.0-4B")

    # 3. Mock OpenAI-compatible /v1/embeddings and /v1/rerank HTTP exchange
    class _MockLlama(BaseHTTPRequestHandler):
        def log_message(self, *a):
            return

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            if self.path == "/v1/embeddings":
                inputs = req.get("input") or []
                resp = {"data": [{"index": i, "embedding": [0.25, 0.75, 0.5, 0.1]} for i in range(len(inputs))]}
            elif self.path == "/v1/rerank":
                docs = req.get("documents") or []
                resp = {"results": [{"index": i, "relevance_score": round(0.9 - i * 0.2, 4)} for i in range(len(docs))]}
            else:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), _MockLlama)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        client = LlamaSidecarClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0)
        vecs = client.embed(["hello world", "中文测试"])
        assert len(vecs) == 2 and len(vecs[0]) == 4
        ranked = client.rerank("vulkan", ["doc A", "doc B"])
        assert ranked[0]["index"] == 0 and ranked[0]["score"] > ranked[1]["score"]
    finally:
        srv.shutdown()
        srv.server_close()
