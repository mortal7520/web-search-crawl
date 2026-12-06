# WebSearchCrawl v4.0

[![CI](https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml/badge.svg)](https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-3b82f6?style=flat)](./LICENSE)

**English** | [简体中文](./README.zh-CN.md)

Ultra-thin, modular, detachable orchestration shell (`~3,800 LOC`, cut `-94.5%` from v3's `68,906 LOC`) wiring top open-source web search, crawling, browser, memory, and local GPU projects behind one unified CLI and official `MCPServer`.

## Open-Source Engines Under the Hood

| Capability | Open-Source Engines | License |
| :--- | :--- | :--- |
| **HTTP / TLS / Distill** | `curl_cffi` (H2 pool), `wreq` (Rust HTTP/2+3), `selectolax`, `html-to-markdown` (Rust), `trafilatura`, `defuddle` | MIT / Apache-2.0 |
| **Headless & Edge Browsers** | `Obscura` v0.2.8 (Rust), Cloudflare `cf browser-run` (`0 MB` local RAM), `Crawl4AI` 0.9.6, `Scrapling` 0.5.2, `Ego-Lite` (warm parallel TaskSpaces), `PinchTab` | Apache-2.0 / BSD-3 / MIT |
| **Deep Crawl & Extraction** | `Crawl4AI` (`BFS` / `Best-First` + `PruningContentFilter` + `JsonCssExtractionStrategy`), `Scrapling` (`adaptive=True`), HAR 1.2 shadow-API compiler, `/llms.txt` fast-path | Apache-2.0 / BSD-3 |
| **Hybrid Memory** | `LanceDB` 0.42.1 (Rust Arrow + native Tantivy CJK n-gram FTS + 512d vector ANN) + RTX Vulkan `Qwen3-Embedding-0.6B` & `Qwen3-Reranker-0.6B` | Apache-2.0 |
| **Federated Search** | `ddgs`, `mcporter` (`open-websearch` / `exa`), `openserp`, `opencli` (171 site adapters), `gh`/`twitter`/`xhs`/`bili`, Rust `rensa` MinHash dedup, `Qwen3-Reranker` / `FlashRank` | MIT / Apache-2.0 |
| **Docs & Media** | `pdf_oxide` (Rust PDF), `markitdown`, `yt-dlp` | MIT / Unlicense |
| **Local Desktop Vision** | `CuaDriver` UIA-first + local loopback RTX Vulkan `Qwen3-VL-4B-Instruct` (`0..1000` normalized click grounding, zero cloud upload) + Tailscale peer probe | MIT / Apache-2.0 |
| **WARC / MCP / Governance** | `warcio` 1.8.2 (ISO 28500), `mcp` 2.3.0 `MCPServer`, `wsc/mcp_proxy.mjs` (`--profile core`), official Rust `tach` (`tach check` + `tach check-external`), SPDX License Firewall | Apache-2.0 / MIT |

## Quick Usage

```powershell
# Unified Go thin CLI (or `python -m wsc.cli`)
wsc fetch https://example.org --engine auto          # auto|http|wreq|obscura|cf|scrapling|crawl4ai|ego|pinchtab
wsc site https://docs.example.org --depth 2 --ingest # Crawl4AI deep crawl -> LanceDB
wsc search "LanceDB Rust hybrid search"              # ddgs + mcporter + openserp + rensa + RTX Qwen3 rerank
wsc doc report.pdf                                   # Rust pdf_oxide / markitdown / yt-dlp
wsc memory search "容器内存溢出退出码137"               # LanceDB CJK FTS + RTX Qwen3 cross-lingual retrieval
wsc vision screen.png "red submit button"            # Local loopback RTX Qwen3-VL-4B click coordinates
wsc modules                                          # Inspect ACTIVE / DETACHED slots (modules.toml + local/overlay.toml)
wsc audit                                            # Official Rust `tach check` + `tach check-external` + SPDX gate
```

## Architecture Governance & Verification

```powershell
tach check
tach check-external
pytest -v
```
