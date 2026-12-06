# WebSearchCrawl v4.0

[![CI](https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml/badge.svg)](https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-3b82f6?style=flat)](./LICENSE)

**English** | [简体中文](./README.zh-CN.md)

Ultra-thin, modular, detachable orchestration shell (`~5,000 LOC`, cut `-92.7%` from v3's `68,906 LOC`) deeply wiring top open-source web search, crawling, RFC 9111 caching, browser pooling, LanceDB hybrid memory, and local GPU projects behind one unified CLI and official `MCPServer`.

## Open-Source Engines Under the Hood

| Capability | Open-Source Engines & Deep Features | License |
| :--- | :--- | :--- |
| **HTTP / RFC 9111 / Distill** | `curl_cffi` (H2 pool), `wreq` (persistent Rust HTTP/2+3), `hishel` 2.1 (RFC 9111 SQLite HTTP cache), `protego` 0.7 (Scrapy RFC 9309 `robots.txt`), `selectolax` (KaTeX LaTeX preservation), `html-to-markdown` (Rust + Firecrawl two-pass fallback), `trafilatura`, `defuddle`, Edge Markdown + `Content-Signal` | MIT / Apache-2.0 / BSD-3 |
| **Headless, Anti-Bot & Edge** | `Obscura` v0.2.8 (Rust), Cloudflare `cf browser-run` (`0 MB` local RAM), `Crawl4AI` 0.9.6 (`AsyncUrlSeeder` `/map`, `MemoryAdaptiveDispatcher` `arun_many`, `BM25ContentFilter`, `FilterChain`, `CacheMode`), `Scrapling` 0.5.2 (`AsyncStealthySession` tab pool, `StealthySession(record_requests=True)` Shadow API discovery, `pierce_shadow`, `adaptive=True`), `CloakBrowser` (Chromium 158 Pro), `Camoufox`, `Ego-Lite` (warm parallel TaskSpaces + `page.snapshot`), `PinchTab` | Apache-2.0 / BSD-3 / MIT |
| **Hybrid Memory** | `LanceDB` 0.42.1 (native Rust `query_type="hybrid"` + `RRFReranker`, Tantivy CJK n-gram FTS, `BTree` scalar indexes, `optimize()` compaction) + RTX Vulkan `Qwen3-Embedding-0.6B` & `Qwen3-Reranker-0.6B` | Apache-2.0 |
| **Federated Search** | `ddgs`, `mcporter` (`open-websearch` / `exa`), `openserp`, `opencli` (171 site adapters), `gh`/`twitter`/`xhs`/`bili`, Rust `rensa` MinHash dedup, `Qwen3-Reranker` / `FlashRank` | MIT / Apache-2.0 |
| **Docs & Media** | `pdf_oxide` (Rust PDF), isolated `IBM Docling` venv (`--deep`), `markitdown`, `yt-dlp` | MIT / Unlicense |
| **Local Desktop Vision** | Live `CuaDriver` UIA query first (`0` GPU) + local loopback RTX Vulkan `Qwen3-VL-4B-Instruct` (`0..1000` normalized click grounding, zero cloud upload) + Tailscale peer probe | MIT / Apache-2.0 |
| **Watch / WARC / Governance** | Zero-token change monitor (`new`/`same`/`changed` + unified diff), `warcio` 1.8.2 (ISO 28500), `mcp` 2.3.0 `MCPServer`, `wsc/mcp_proxy.mjs`, official Rust `tach` (`check` + `check-external`), SPDX License Firewall | Apache-2.0 / MIT |

## Quick Usage

```powershell
# Unified Go thin CLI (or `python -m wsc.cli`)
wsc fetch https://example.org --engine auto          # auto|http|wreq|obscura|cf|scrapling|crawl4ai|ego|pinchtab|cloakbrowser|camoufox
wsc map docs.lancedb.com --source sitemap --max-urls 50   # Crawl4AI AsyncUrlSeeder (/map, 0 browser)
wsc batch https://a.org https://b.org --engine crawl4ai   # Crawl4AI MemoryAdaptiveDispatcher or Scrapling AsyncStealthySession pool
wsc apis https://app.example.org                     # Scrapling StealthySession(record_requests=True) Shadow API discovery
wsc site https://docs.example.org --depth 2 --ingest # Crawl4AI FilterChain + BM25ContentFilter -> LanceDB
wsc search "LanceDB Rust hybrid search"              # ddgs + mcporter + openserp + rensa + RTX Qwen3 rerank
wsc doc report.pdf --deep                            # Rust pdf_oxide / isolated IBM Docling (--deep) / markitdown / yt-dlp
wsc memory search "容器内存溢出退出码137"               # LanceDB native hybrid RRFReranker + RTX Qwen3 cross-lingual retrieval
wsc memory optimize                                  # LanceDB native table.optimize() compaction
wsc watch add https://docs.example.org --label Docs  # Zero-token SHA-256 + diff change monitor
wsc vision screen.png "Save" --app Notepad           # Live CuaDriver UIA first (0 GPU), else local RTX Qwen3-VL-4B
wsc modules                                          # Inspect ACTIVE / DETACHED slots (modules.toml + local/overlay.toml)
wsc audit                                            # Official Rust `tach check` + `tach check-external` + SPDX gate
```

## Architecture Governance & Verification

```powershell
tach check
tach check-external
pytest -v
```
