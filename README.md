<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./docs/assets/hero-light.svg">
    <img alt="WebSearchCrawl v4.2" src="./docs/assets/hero-dark.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/mortal7520/web-search-crawl/releases/tag/v4.2.0"><img alt="Release v4.2.0" src="https://img.shields.io/badge/release-v4.2.0-0284c7?style=flat"></a>
  <a href="./LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-059669?style=flat"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776ab?style=flat">
  <img alt="Go 1.22+" src="https://img.shields.io/badge/go-1.22%2B-00add8?style=flat">
  <a href="./tach.toml"><img alt="tach enforced" src="https://img.shields.io/badge/boundaries-tach_enforced-18181b?style=flat"></a>
</p>

<p align="center">
  <strong>English</strong> | <a href="./README.zh-CN.md">简体中文</a>
</p>

---

**WebSearchCrawl v4.2** is a clean, strictly layered 6-layer modular orchestration shell for AI agents (`L0 Kernel -> L1 GPU -> L2 Fetch -> L3 Search -> L4 Store/Desktop/Governance -> L5 Surfaces`, enforced by official Rust [`tach`](./tach.toml)). Instead of maintaining custom scrapers, caches, or vector stores, it wires maintained open-source engines behind one cross-platform native Go CLI (`wsc`), one declarative module registry ([`modules.toml`](./modules.toml) with auto-derived `UsedBy` blast radius, 4-state contracts, and `[tombstones]`), and two `fd=1`-isolated official MCP v2 servers (`crawl-kit` with 12 tools and `agent-reach` with 7 tools covering 59 platforms).

Legacy v3 remains untouched at git tag [`v3-legacy-archive`](https://github.com/mortal7520/web-search-crawl/releases/tag/v3-legacy-archive).

## Architecture

```mermaid
flowchart TD
    L5["L5 Surfaces: Go CLI (wsc) / wsc.surfaces.{cli, mcp_crawl, mcp_search, mcp_proxy.mjs, bench}"]
    L4A["L4a Store & Knowledge: LanceDB Hybrid (passages_v4) / PageIndex TOC Tree / TemporalGraph / 4-Stage Docs & Media"]
    L4B["L4b Desktop: CuaDriver UIA First (0 GPU) + Loopback RTX Qwen3-VL"]
    L4C["L4c Governance: Official Rust tach (check + check-external) + SPDX License Firewall"]
    L3["L3 Search: 59-Platform Catalog / Tier-0 .env APIs / BanditRouter / True Per-Source RRF + rensa / Deep Research v2"]
    L2["L2 Fetch: Distill (KaTeX + Content-Type) / curl_cffi + wreq / Obscura + CF / Crawl4AI / Scrapling (page_setup) / CloakBrowser / Ego-Lite / Shadow API Replay"]
    L1["L1 GPU: Vulkan llama.cpp Sidecar (Qwen3 Embed/Rerank/VL + LightOnOCR-3, Job Object, Batched Embed)"]
    L0["L0 Kernel: Portable Config / SSRF NetGuard / Registry (UsedBy + 4-State) / Lock-Free hishel + protego / warcio Archive / Tailnet"]

    L5 --> L4A
    L5 --> L4B
    L5 --> L4C
    L5 --> L3
    L5 --> L2
    L4A --> L2
    L4A --> L1
    L4A --> L0
    L4B --> L1
    L4B --> L0
    L4C --> L0
    L3 --> L2
    L3 --> L1
    L3 --> L0
    L2 --> L1
    L2 --> L0
    L1 --> L0
```

## Measured Benchmarks

All figures below were measured on Windows 11 (NVIDIA RTX 5070 Ti Laptop GPU 12 GB via Vulkan, Python 3.12, `wsc` v4.x):

| Workload | Engine / Path | Measured Result |
| :--- | :--- | :--- |
| RFC 9111 HTTP cache hit | `curl_cffi` H2 -> `hishel` 2.1 SQLite | `695.0 ms` cold -> **`1.5 ms`** cache hit (`463x`) |
| Rust HTTP/2+3 & Native Stealth | `wreq` 0.13 / `Obscura` v0.2.8 | `679 ms` (`wreq`) / `1,312 ms` (`obscura`) |
| Zero-RAM Edge Markdown | Cloudflare `cf browser-run` | `3,662 ms`, **`0 MB`** local RAM |
| Zero-browser site URL mapping | `Crawl4AI` `AsyncUrlSeeder` (`sitemap`) | `8` URLs from `docs.lancedb.com` in `6.2 s` |
| RAM-bounded batch crawl | `Crawl4AI` `MemoryAdaptiveDispatcher` | 2 sites streaming `[200, 200]` in `3.36 s` |
| Pooled stealth browser tabs | `Scrapling` `AsyncStealthySession(max_pages=2)` | 2 sites `[200, 200]` in `4.99 s`, 1 shared browser |
| Shadow API network discovery | `Scrapling` `StealthySession(record_requests=True)` | Captured `application/json` endpoint in `2.79 s` |
| Cross-lingual hybrid retrieval | `LanceDB` 0.42.1 + RTX `Qwen3-Embedding` / `Reranker` | Chinese query -> English K8s doc `#1` (`score=0.829833`) |
| Local loopback desktop vision | `CuaDriver` UIA first -> RTX `Qwen3-VL-4B` (`0..1000`) | UIA `4` live windows (`0` GPU); VLM bullseye `conf=0.98` |
| Idle GPU memory cleanup | `llama-server.exe --sleep-idle-seconds 120` | `8,347 MiB` active -> **`997 MiB`** idle (`7.35 GB` freed) |
| Warm loopback daemon + Go CLI | `wsc daemon start` -> `wsc.exe` (`127.0.0.1`) | `wsc modules` `169.3 ms` cold -> **`24.6 ms`** warm (`6.9x`) |
| Protocol-first `/llms.txt` & tables | `wsc llms` / `wsc extract --tables` | `366` doc links (`modelcontextprotocol.io`) / IANA tables in `382 ms` |

## Open-Source Engines

Every capability slot delegates to maintained upstream projects. See [`UPSTREAM-REUSE.md`](./UPSTREAM-REUSE.md) and [`provenance.json`](./provenance.json) for pinned versions and SPDX metadata.

| Slot | Upstream Projects & Features Used | License |
| :--- | :--- | :--- |
| **HTTP, Cache & Robots** | [`curl_cffi`](https://github.com/lexiforest/curl_cffi) (H2 pool), [`wreq`](https://github.com/0x676e67/wreq-python) (persistent Rust client), [`hishel`](https://github.com/karpetrosyan/hishel) 2.1 (RFC 9111 SQLite cache), [`protego`](https://github.com/scrapy/protego) 0.7 (RFC 9309 `robots.txt`) | MIT / Apache-2.0 / BSD-3 |
| **HTML Distill & Edge** | [`selectolax`](https://github.com/rushter/selectolax) (KaTeX LaTeX preservation), [`html-to-markdown`](https://github.com/Goldziher/html-to-markdown) (Rust + two-pass fallback), [`trafilatura`](https://github.com/adbar/trafilatura), [`defuddle`](https://github.com/kepano/defuddle), Edge Markdown & `Content-Signal` | MIT / Apache-2.0 |
| **Crawl, Map & Stealth** | [`Crawl4AI`](https://github.com/unclecode/crawl4ai) 0.9.6 (`AsyncUrlSeeder`, `MemoryAdaptiveDispatcher`, `BM25ContentFilter`, `FilterChain`, `CacheMode`), [`Scrapling`](https://github.com/D4Vinci/Scrapling) 0.5.2 (`AsyncStealthySession`, `record_requests`, `pierce_shadow`, `adaptive`), [`Obscura`](https://github.com/h4ckf0r0day/obscura) v0.2.8, Cloudflare `cf browser-run`, [`CloakBrowser`](https://github.com/CloakHQ/CloakBrowser), [`Camoufox`](https://github.com/daijro/camoufox), `Ego-Lite`, [`PinchTab`](https://github.com/pinchtab/pinchtab) | Apache-2.0 / BSD-3 / MIT |
| **Hybrid Memory** | [`LanceDB`](https://github.com/lancedb/lancedb) 0.42.1 (native Rust `query_type="hybrid"`, `RRFReranker`, Tantivy CJK n-gram FTS, `BTree` scalar indexes, `optimize()`) | Apache-2.0 |
| **Local Vulkan GPU** | [`llama.cpp`](https://github.com/ggml-org/llama.cpp) Vulkan sidecar running `Qwen3-Embedding-0.6B`, `Qwen3-Reranker-0.6B`, and loopback-only `Qwen3-VL-4B-Instruct` | MIT / Apache-2.0 |
| **Federated Search** | [`ddgs`](https://github.com/deedy5/ddgs), [`mcporter`](https://github.com/openclaw/mcporter) (`open-websearch` / `exa`), [`openserp`](https://github.com/karust/openserp), [`opencli`](https://github.com/jackwener/opencli), [`rensa`](https://github.com/beowolx/rensa) (Rust MinHash LSH), [`FlashRank`](https://github.com/PrithivirajDamodaran/FlashRank) | MIT / Apache-2.0 |
| **Docs & Media** | [`pdf_oxide`](https://github.com/yfedoseev/pdf_oxide) (Rust PDF), isolated [`IBM Docling`](https://github.com/docling-project/docling) venv (`--deep`), [`markitdown`](https://github.com/microsoft/markitdown), [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) | MIT / Unlicense |
| **Archival, MCP & Audit** | [`warcio`](https://github.com/webrecorder/warcio) 1.8.2 (ISO 28500), [`mcp`](https://github.com/modelcontextprotocol/python-sdk) 2.3.0 `MCPServer`, [`tach`](https://github.com/gauge-sh/tach) 0.35.3 (`check` + `check-external`), SPDX License Firewall | Apache-2.0 / MIT |

## Installation

```powershell
git clone https://github.com/mortal7520/web-search-crawl.git
cd web-search-crawl

# Core OSS stack + dev tools (pytest, tach)
pip install -e ".[dev]"
pip install -e ./search/agent-reach

# Optional anti-bot browser drivers (CloakBrowser, Camoufox)
pip install -e ".[antibot]"

# Optional native Go thin CLI
cd daemon/cli-go && go build -o wsc.exe .
```

Set `WSC_APP_ROOT` to relocate caches, LanceDB tables, `hishel` SQLite storage, models, and `local/overlay.toml` outside the repository.

## CLI Quickstart

```powershell
# Single-page fetch with automatic fallback and RFC 9111 caching
wsc fetch https://example.org --engine auto
wsc fetch https://example.org --engine obscura --respect-robots --warc capture.warc.gz

# Site URL discovery (0 browser), /llms.txt, tables, and RAM-bounded batch crawling
wsc llms modelcontextprotocol.io --max-shards 4
wsc map modelcontextprotocol.io --source llms --max-urls 50
wsc extract https://www.iana.org/assignments/http-status-codes/http-status-codes.xhtml --tables
wsc batch https://example.org https://example.com --engine crawl4ai --concurrency 4
wsc batch https://example.org https://example.com --engine scrapling --concurrency 2

# Shadow XHR/JSON API discovery, HAR compilation, $0 replay, and deep crawling
wsc apis https://app.example.org
wsc fetch https://api.example.org/v1/items --engine shadow
wsc site https://docs.example.org --depth 2 --query "hybrid search" --ingest

# Federated search (59 platforms + first-party GitHub/arXiv), docs, memory, watch, vision
wsc search "LanceDB Rust hybrid search" --limit 5
wsc search arxiv "attention is all you need" --limit 3
wsc doc report.pdf --deep
wsc memory search "容器内存溢出退出码137"
wsc memory optimize
wsc watch add https://docs.example.org --label Docs
wsc watch check
wsc vision screen.png "Save" --app Notepad

# Warm loopback daemon, WARC offline contracts, canary triage, and governance gates
wsc daemon start
wsc warc capture.warc.gz --contract --expect-status 200 --require "Example Domain"
wsc canary
wsc modules
wsc doctor
wsc audit
```

### Reading batch results

`wsc batch` and `crawl_batch` return one row per input in order. Match by zero-based `input_index`. Rejected inputs can have blank URLs. Each Crawl4AI response consumes one slot for its original URL in completion order, even when several requests redirect to the same `url`. A missing response fails its slot. Extra responses, an interrupted stream or an empty batch prevent overall success.

Public batches check robots before dispatch and validate the final URL before extraction. Check each row’s `ok`, `error` and `meta.text_quality`. Never cite partial text marked `low` or `incomplete`. For individual evidence, keep using `crawl_fetch` with `respect_robots=true`.

## MCP Integration

WebSearchCrawl ships two official `mcp` v2 servers plus a zero-copy subsetting proxy ([`wsc/surfaces/mcp_proxy.mjs`](./wsc/surfaces/mcp_proxy.mjs), with root shim `wsc/mcp_proxy.mjs`):

| Server | Entrypoint | Exposed Tools |
| :--- | :--- | :--- |
| **`crawl-kit`** | `python -m crawl.mcp_server` | `crawl_fetch`, `crawl_site`, `crawl_map`, `crawl_batch`, `crawl_discover_apis`, `crawl_search`, `crawl_doc`, `crawl_memory_search`, `crawl_memory_ingest`, `crawl_watch`, `crawl_vision_locate`, `crawl_doctor` |
| **`agent-reach`** | `python -m agent_reach.integrations.mcp_server` | `search`, `federated_search`, `read_url`, `research`, `list_platforms`, `route_url`, `get_status` |

To expose only the 6 core tools (`crawl_fetch`, `crawl_site`, `crawl_search`, `crawl_doc`, `crawl_memory_search`, `crawl_doctor`) — enforced on both `tools/list` and `tools/call` — and reap idle children automatically:

```powershell
node wsc/surfaces/mcp_proxy.mjs --profile core --idle-ms 180000 -- python -m crawl.mcp_server
```

## Modular Detachment & Governance

Every module slot is declared in [`modules.toml`](./modules.toml). Machine-local opt-ins (`browser_cf`, `browser_ego`, `desktop_cua`) live in `WSC_APP_ROOT/local/overlay.toml` so git diffs stay clean. Disable any slot at runtime without breaking health checks or tests:

```powershell
$env:WSC_DISABLE_MODULES = "browser_obscura,browser_cf,gpu_vulkan"
wsc modules
```

Run the full verification gate locally:

```powershell
tach check
tach check-external
pytest -v
```

## Security & Compliance

- **SSRF and DNS Rebinding Defense**: `wsc.net_guard` blocks private, loopback, link-local, CGNAT, and cloud metadata IPs, pins resolved IPs per hop (`CurlOpt.RESOLVE`), strips sensitive headers across origins, and attaches `page.route` subresource guards to browser engines.
- **No CAPTCHA Bypass**: This project does not solve or bypass CAPTCHAs, paywalls, or access controls. `Content-Signal: ai-input=no` and `X-Robots-Tag: noai/noindex` force RFC 9111 `no-store`.
- **Loopback-Only Vision**: Local VLM click grounding (`Qwen3-VL-4B-Instruct`) rejects non-loopback endpoints so desktop screenshots never leave the host.
- **SPDX License Firewall**: `wsc audit` enforces permissive licenses across core runtime packages (`0` GPL/AGPL/EPL/CC-BY-NC).

See [`SECURITY.md`](./SECURITY.md), [`CONTRIBUTING.md`](./CONTRIBUTING.md), [`CHANGELOG.md`](./CHANGELOG.md), and [`UPSTREAM-REUSE.md`](./UPSTREAM-REUSE.md).
