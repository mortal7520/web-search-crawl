"""TDD tests for Phase 5A: NTFS physical footprint audit, WOF exclusions, and License Firewall."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


def test_measure_physical_tree_deduplicates_hardlinks(tmp_path: Path):
    from scripts.slim_and_compact import measure_physical_tree

    a = tmp_path / "original.bin"
    b = tmp_path / "hardlinked.bin"
    payload = b"A" * (64 * 1024)
    a.write_bytes(payload)
    os.link(a, b)

    stats = measure_physical_tree([tmp_path])
    assert stats["files"] == 2
    assert stats["logical_bytes"] == 128 * 1024
    # Deduplicated physical uncompressed bytes must count the shared inode only once
    assert stats["phys_uncomp_bytes"] == 64 * 1024
    assert stats["phys_alloc_bytes"] <= 64 * 1024
    assert stats["hardlink_saved_bytes"] == 64 * 1024


def test_wof_exclusion_guard_protects_mutable_and_db_paths():
    from scripts.slim_and_compact import is_wof_excluded

    # Must NEVER compress mutable/WAL/browser-profile/dense-model directories or files
    protected = [
        Path(r"D:\Apps\WebSearchCrawl\state\cond_cache.db"),
        Path(r"D:\Apps\WebSearchCrawl\state\telemetry.db-wal"),
        Path(r"D:\Apps\WebSearchCrawl\state\telemetry.db-shm"),
        Path(r"D:\Apps\WebSearchCrawl\memory\memory.db"),
        Path(r"D:\Apps\WebSearchCrawl\memory\lancedb\passages.lance"),
        Path(r"D:\Apps\WebSearchCrawl\work\out.md"),
        Path(r"D:\Apps\WebSearchCrawl\logs\selftest-report.json"),
        Path(r"D:\Apps\WebSearchCrawl\cache\docling\hf\model.safetensors"),
        Path(r"D:\Apps\WebSearchCrawl\cache\flashrank\ms-marco.onnx"),
        Path(r"D:\Apps\WebSearchCrawl\cache\browser-layer\profiles\fpchromium-audit-best\Default\Cookies"),
        Path(r"D:\Apps\WebSearchCrawl\browsers\camoufox\camoufox\Cache\geoip\GeoLite2-City.mmdb"),
        Path(r"C:\Users\alice\AppData\Local\Google\Chrome\User Data\Default\History"),
    ]
    for p in protected:
        assert is_wof_excluded(p), f"Expected WOF exclusion for {p}"

    # Static read-mostly toolchains & browser binaries ARE eligible for WOF
    allowed = [
        Path(r"D:\Apps\WebSearchCrawl\venv\Lib\site-packages\trafilatura\core.py"),
        Path(r"D:\Apps\WebSearchCrawl\browsers\cloakbrowser\chromium-158.0.8127.36.1-pro\chrome.exe"),
        Path(r"D:\Apps\WebSearchCrawl\browsers\camoufox\camoufox\Cache\browsers\official\158.0.1-beta.41-2644bd14\xul.dll"),
        Path(r"D:\Apps\WebSearchCrawl\node-tools\node_modules\defuddle\dist\cli.js"),
        Path(r"D:\Apps\WebSearchCrawl\bin\wsc.exe"),
    ]
    for p in allowed:
        assert not is_wof_excluded(p), f"Expected WOF allowed for {p}"


def test_license_firewall_blocks_copyleft_and_noncommercial_models():
    from scripts.license_audit import audit_candidates

    report = audit_candidates(
        packages=[
            "pdf-oxide",
            "xberg",
            "sqlite-vec",
            "usearch",
            "wreq",
            "orjson",
            "flashrank",
            "zendriver",
            "pymupdf4llm",
            "firecrawl",
            "rnet",
            "marker-pdf",
            "mineru",
        ],
        models=[
            "Qwen/Qwen3-Embedding-0.6B",
            "Voodisss/Qwen3-Reranker-0.6B-GGUF-llama_cpp",
            "numind/NuExtract-2.0-2B",
            "numind/NuExtract-2.0-4B",
            "jinaai/ReaderLM-v2",
            "jinaai/jina-reranker-v3",
            "lightonai/LightOnOCR-2-1B",
        ],
    )
    assert report["ok"] is False
    blocked_names = {item["name"] for item in report["blocked"]}
    assert {
        "pymupdf4llm",
        "firecrawl",
        "rnet",
        "marker-pdf",
        "mineru",
        "numind/NuExtract-2.0-4B",
        "jinaai/ReaderLM-v2",
        "jinaai/jina-reranker-v3",
    }.issubset(blocked_names)

    notice_names = {item["name"] for item in report["notices"]}
    assert {"orjson", "flashrank", "zendriver"}.issubset(notice_names)

    # Pure permissive set must pass strictly
    clean = audit_candidates(
        packages=["pdf-oxide", "xberg", "sqlite-vec", "usearch", "wreq", "impit", "selectolax", "xxhash", "rensa", "simsimd", "msgspec", "warcio"],
        models=["Qwen/Qwen3-Embedding-0.6B", "Voodisss/Qwen3-Reranker-0.6B-GGUF-llama_cpp", "numind/NuExtract-2.0-2B", "numind/NuExtract-2.0-8B", "lightonai/LightOnOCR-2-1B"],
    )
    assert clean["ok"] is True
    assert clean["blocked"] == []


def test_playwright_env_skips_redundant_browser_downloads(monkeypatch):
    monkeypatch.delenv("PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD", raising=False)
    from core.env import ensure_playwright_env

    ensure_playwright_env()
    assert os.environ.get("PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD") == "1"
