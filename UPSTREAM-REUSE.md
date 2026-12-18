# Upstream Reuse and Attribution Matrix (v4.3)

### GitHub MCP protocol compatibility

The shared connector uses [GitHub MCP Server 2.3.0](https://github.com/github/github-mcp-server/blob/c6b62954c062b3ad779f4e208716e09cb4a723e0/pkg/inventory/typed_schema.go) (MIT) for both registration and results. [mcp-proxy 1.6.0](https://github.com/TBXark/mcp-proxy/blob/4525ba4251887b646abd329b0952178d9d8e725a/client.go) (MIT) publishes one upstream catalog to clients with different protocol versions. The wrapper declines initial discovery on this path to select the server's native legacy registration. It never rewrites tool schemas or result data. [psutil 7.2.2](https://github.com/giampaolo/psutil/tree/release-7.2.2) (BSD-3-Clause) identifies the launcher on Windows and Unix without reading command lines. Direct clients keep protocol negotiation. [Python MCP SDK 2.3.0](https://github.com/modelcontextprotocol/python-sdk/tree/v2.3.0) (MIT) checks both handshakes.

WebSearchCrawl v4.2 organizes all crawling, caching, parsing, search, vector memory, archival, and governance work into a strict 6-layer DAG (`L0 Kernel -> L5 Surfaces`) delegating to maintained upstream open-source projects with permissive licenses. Machine-readable provenance is tracked in [`provenance.json`](./provenance.json) and enforced at runtime by `wsc audit`.

## 1. Core Python, Rust-Backed, and Governance Packages

| Module Slot | Project | Upstream URL | Verified Version | SPDX License | Role in v4.2 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `http_wreq` | **w3lib** | https://github.com/scrapy/w3lib | `2.6.0` | BSD-3-Clause | Recognize HTML encoding declarations, BOMs and standard charset labels before strict decoding for HTTP and WARC. |
| `http_wreq` | **frostwork** | https://github.com/scrapy/frostwork | `0.2.2` | Apache-2.0 | HTML encoding prescan used by w3lib. |
| `http_wreq` | **curl_cffi** | https://github.com/lexiforest/curl_cffi | `0.17.0` | MIT | Pooled HTTP/2 Chrome TLS transport with per-hop `CurlOpt.RESOLVE` DNS pinning (`wsc/fetch/http.py`). |
| `http_wreq` | **wreq** | https://github.com/0x676e67/wreq-python | `0.13.0` | Apache-2.0 | Rust HTTP/2+3 TLS client with `redirect.Policy.none()` and `DnsOptions.add_resolve` IP pinning (`wsc/fetch/http.py`). |
| `cache_watch` | **hishel** | https://github.com/karpetrosyan/hishel | `2.1.0` | BSD-3-Clause | Official Sans-IO RFC 9111 HTTP cache (`handle_request_with_rfc` + `SqliteStorage`) honoring `Cache-Control`, `Vary`, `ETag`/`304`, and `Content-Signal: ai-input=no` (`wsc/kernel/cache.py`). |
| `cache_watch` | **protego** | https://github.com/scrapy/protego | `0.7.0` | BSD-3-Clause | Scrapy RFC 9309 `robots.txt` parser and sitemap extractor (`wsc/kernel/cache.py`). |
| `distill_rust` | **selectolax** | https://github.com/rushter/selectolax | `1.0.2` | MIT | Lexbor HTML DOM pruning and KaTeX LaTeX formula preservation (`wsc/fetch/distill.py`). |
| `distill_rust` | **html-to-markdown** | https://github.com/Goldziher/html-to-markdown | `3.23.5` | MIT | Rust HTML-to-Markdown distiller with two-pass full-DOM fallback (`wsc/fetch/distill.py`). |
| `distill_rust` | **trafilatura** | https://github.com/adbar/trafilatura | `2.4.0` | Apache-2.0 | Main-article boilerplate extraction fallback (`wsc/fetch/distill.py`). |
| `browser_crawl4ai` | **Crawl4AI** | https://github.com/unclecode/crawl4ai | `0.9.6` | Apache-2.0 | `AsyncUrlSeeder` (`/map`), `MemoryAdaptiveDispatcher` + streaming `arun_many`, `BM25ContentFilter`, `PruningContentFilter`, `FilterChain`, `CacheMode`, and `JsonCssExtractionStrategy` (`wsc/fetch/browsers_crawl.py`, `wsc/store/pipeline.py`). |
| `browser_scrapling` | **Scrapling** | https://github.com/D4Vinci/Scrapling | `0.5.2` | BSD-3-Clause | `AsyncStealthySession` tab pool (`real_chrome`, `pierce_shadow`, `block_ads`, `page_setup` SSRF guard), `StealthySession(record_requests=True)` Shadow API capture, and adaptive CSS relocation (`wsc/fetch/browsers_stealth.py`, `wsc/fetch/shadow_api.py`, `wsc/fetch/distill.py`). |
| `memory_lancedb` | **LanceDB** | https://github.com/lancedb/lancedb | `0.42.1` | Apache-2.0 | Native Rust `query_type="hybrid"` + `RRFReranker`, Tantivy CJK `ngram(2,3)` FTS, `BTree` scalar indexes, and `table.optimize()` (`wsc/store/memory.py`). |
| `memory_lancedb` | **PyArrow** | https://github.com/apache/arrow | `26.0.1` | Apache-2.0 | Columnar schema and vector storage backing LanceDB (`wsc/store/memory.py`). |
| `search_oss` | **ddgs** | https://github.com/deedy5/ddgs | `9.16.1` | MIT | Keyless federated web search backend (`wsc/search/providers.py`). |
| `search_oss` | **rensa** | https://github.com/beowolx/rensa | `0.6.0` | MIT | Rust `RMinHashLSH` near-duplicate search result deduplication with CJK 2-gram tokenization (`wsc/search/fusion.py`). |
| `search_oss` | **FlashRank** | https://github.com/PrithivirajDamodaran/FlashRank | `0.2.10` | Apache-2.0 | Local CPU ONNX cross-encoder reranker fallback when local GPU is disabled (`wsc/search/fusion.py`). |
| `doc_rust` | **pdf_oxide** | https://github.com/yfedoseev/pdf_oxide | `0.3.78` | MIT OR Apache-2.0 | Pure Rust PDF-to-Markdown fast path (`wsc/store/docs_media.py`). |
| `doc_rust` | **MarkItDown** | https://github.com/microsoft/markitdown | `0.1.9` | MIT | Office and document conversion fallback (`wsc/store/docs_media.py`). |
| `doc_rust` | **IBM Docling** (isolated venv) | https://github.com/docling-project/docling | `2.155.0` | MIT | Subprocess-isolated complex table/OCR PDF conversion via `--deep` (`wsc/store/docs_media.py`). |
| `warc_io` | **warcio** | https://github.com/webrecorder/warcio | `1.8.2` | Apache-2.0 | ISO 28500 `.warc.gz` response recording and offline replay (`wsc/kernel/archive.py`). |
| `governance` | **MCP Python SDK** | https://github.com/modelcontextprotocol/python-sdk | `2.3.0` | MIT | Official `MCPServer` powering `crawl-kit` and `agent-reach` (`wsc/surfaces/mcp_crawl.py`, `wsc/surfaces/mcp_search.py`). |
| `governance` | **tach** | https://github.com/gauge-sh/tach | `0.35.3` | MIT | Official Rust module boundary and external dependency verifier (`tach.toml`, `wsc/governance/audit.py`). |

## 2. Optional Anti-Bot, Native Binaries, Local GPU, and CLI Tools

| Module Slot | Tool | Upstream URL | Verified Version | SPDX License | Role |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `browser_obscura` | **Obscura** | https://github.com/h4ckf0r0day/obscura | `0.2.8` | Apache-2.0 | Native Windows Rust headless stealth browser (`wsc/fetch/browsers_fast.py`). |
| `browser_antibot` | **CloakBrowser** | https://github.com/CloakHQ/CloakBrowser | `0.7.3` | MIT | Optional anti-detect Chromium engine (`wsc/fetch/browsers_stealth.py`). |
| `browser_antibot` | **Camoufox** | https://github.com/daijro/camoufox | `0.5.9` | Apache-2.0 / MIT | Optional anti-detect Firefox engine (`wsc/fetch/browsers_stealth.py`). |
| `browser_pinchtab` | **PinchTab** | https://github.com/pinchtab/pinchtab | `0.15.2` | MIT | Single-binary Go Chromium accessibility bridge (`wsc/fetch/browsers_fast.py`). |
| `distill_rust` | **defuddle** | https://github.com/kepano/defuddle | `0.19.13` | MIT | Optional HTML-to-Markdown article cleaner CLI (`wsc/fetch/distill.py`). |
| `gpu_vulkan` | **llama.cpp (Vulkan)** | https://github.com/ggml-org/llama.cpp | `b12921` | MIT | Local Vulkan GPU sidecar for `Qwen3-Embedding-0.6B`, `Qwen3-Reranker-0.6B`, and loopback `Qwen3-VL-4B-Instruct` (all Apache-2.0 GGUF weights, `wsc/gpu/sidecar.py`). |
| `search_oss` | **mcporter** | https://github.com/openclaw/mcporter | `0.17.1` | MIT | Bridge for `open-websearch` and `exa` search tools (`wsc/search/providers.py`). |
| `search_oss` | **opencli** | https://github.com/jackwener/opencli | `2.0.3` | Apache-2.0 | Site adapters for vertical platform searches (`wsc/search/providers.py`, `scripts/opencli_wrapper.py`). |
| `search_oss` | **OpenSERP** | https://github.com/karust/openserp | `0.8.22` | MIT / Go | Optional native Go SERP CLI (`wsc/search/providers.py`). |
| `search_oss` | **github-mcp-server** | https://github.com/github/github-mcp-server | `2.3.0` | MIT | Official read-only Go GitHub MCP binary wrapped with in-memory `gh` token injection (`scripts/github_mcp_wrapper.py`). |
| `doc_rust` | **yt-dlp** | https://github.com/yt-dlp/yt-dlp | `2026.11.23` | Unlicense | Video metadata and subtitle list extraction (`wsc/store/docs_media.py`). |

## 3. Quarantined Optional CLI Tools (Never Imported by Core)

Per `provenance.json`, copyleft standalone CLIs (`gallery-dl`, `mutagen`, `zendriver`) are never imported by core `wsc/` modules and are explicitly separated in `wsc audit`.
