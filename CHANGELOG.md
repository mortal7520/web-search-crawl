# Changelog

All notable changes to WebSearchCrawl are documented in this file.

## [4.3.0] - 2026-12-18

### Follow a question back to the source

- Use `wsc-py research` to locate passages, inspect missing evidence and revisit saved text. With cognition off, a verified text location leaves semantic entailment unverified.
- Look up a phrase by PDF page and column. Check the cited destination separately from the page that linked to it.
- Batch reads preserve input order, duplicates and rejections. Repeated Crawl4AI reads make a fresh request to confirm HTTP status and the final destination.

### GitHub MCP compatibility

When mcp-proxy launches the GitHub stdio wrapper, the wrapper declines initial discovery so GitHub MCP Server negotiates its native legacy catalog. This keeps older clients from receiving the nullable and array schemas of the newer protocol. Through that shared connection, clients receive GitHub's legacy text results. Direct modern stdio clients retain native structured results.

Install updated dependencies, including psutil, then refresh the GitHub connector in your host. Run `python scripts/check_github_runtime.py` for direct stdio or add `--shared` for the local gateway on port 5295. Both checks list tools without reading repository data.

## [4.2.0] - 2026-12-07

### Changed
- **Clean 6-Layer Strict DAG Skeleton (`L0 -> L5`, enforced by Rust `tach`)**:
  - Replaced flat `wsc/` files and the 1,061-line `wsc/fetch.py` monolith with single-responsibility packages: `wsc/kernel/` (L0: `config`, `net_guard`, `models`, `registry`, `cache`, `archive`, `tailnet`), `wsc/gpu/` (L1: `models`, `sidecar`), `wsc/fetch/` (L2: `distill`, `http`, `browsers_fast`, `browsers_crawl`, `browsers_stealth`, `browser_ego`, `shadow_api`, `router`), `wsc/search/` (L3: `catalog`, `providers`, `bandit`, `fusion`, `deep_research`), `wsc/store/` (L4a: `memory`, `tree_index`, `temporal_graph`, `docs_media`, `pipeline`), `wsc/desktop/` (L4b: `cua_vision`), `wsc/governance/` (L4c: `audit`), and `wsc/surfaces/` (L5: `cli`, `mcp_crawl`, `mcp_search`, `mcp_proxy.mjs`, `bench`).
  - Upgraded `modules.toml` + `wsc/kernel/registry.py` with auto-derived `UsedBy` blast radius, transitive 4-state contracts (`ACTIVE`/`DEGRADED`/`DETACHED`/`MISSING_CONTRACT`), `required_paths`, `verify_cmd`, `upgrade_policy`, `kill_switch`, `[tombstones]`, and file-locked SHA-256 hash-chained `modules-changelog.jsonl`.
- **Full 59-Platform Search, Tier-0 APIs, BanditRouter & Deep Research v2 (`wsc/search/`)**:
  - Restored 59-platform declarative catalog + `route_url()`, optional `.env` Tier-0 APIs (`tavily`/`brave`/`serper`/`bocha`/`perplexity`/`jina`), 24h-decayed quality-weighted `BanditRouter`, true Per-Source RRF fusion, persistent SQLite search cache, and multi-round `deep_research(schema_version=2)`.
- **Knowledge, OCR, Shadow API Replay & Tailnet Deployment**:
  - Completed Shadow API loop (`HAR 1.2` + Scrapling `record_requests` -> SQLite `shadow_routes.db` -> `$0` pure HTTP replay).
  - Added `PageIndex`-inspired hierarchical TOC tree retriever (`wsc/store/tree_index.py`), embedded SQLite bi-temporal graph (`wsc/store/temporal_graph.py`), RTX GPU OCR stage (`LightOnOCR-3` / `Qwen3-VL` loopback), and ready-to-deploy `deploy/jdcloud-win/` Tailnet CGNAT worker kit.
- **Warm Keep-Alive Loopback Daemon & Protocol-First Upgrades (`wsc/surfaces/daemon.py`, `wsc/surfaces/canary.py`, `wsc/governance/contracts.py`)**:
  - Added stdlib `127.0.0.1`-only warm daemon (`wsc daemon start|stop|status`, OS-separated `daemon.win.json`/`daemon.posix.json`, Windows NTFS DACL / POSIX `0600` `O_EXCL|O_NOFOLLOW`, proxy-bypass loopback client, thread-local stdio isolation, 120s idle auto-exit) + Go `wsc.exe` fast-path with automatic env-override bypass and seamless cold fallback (`wsc modules`: `169.3 ms` cold -> `24.6 ms` warm).
  - Added protocol-first Next.js `RSC: 1` Flight parser (`text/x-component` passthrough + byte-length `T<hexlen>,` chunks + CJK support), `/llms.txt` + same-origin doc shard discovery (`wsc llms` & `wsc map --source llms`), direct-child Lexbor HTML `<table>` extraction (`--tables`), row-scoped Scrapling CSS extraction (`--base-selector`), Crawlee-style `_SessionPool` (`max_uses`/`max_age_sec`/`error_score`), and `engine="shadow"` / `--shadow` exact-path `$0` HTTP replay + `.har` CLI compilation.
  - Added zero-key first-party `arXiv` Atom XML search (`wsc search arxiv`), intent-aware GitHub/arXiv vertical boosts, strengthened off-language CJK noise filtering for English queries, offline `.warc.gz` golden-fixture contracts (`wsc warc --contract`), strict `provenance.json` `spdx_allowlist` validation in `wsc audit`, live 3-bucket `wsc canary` drift triage, and context-saving `max_chars` spill to `OUT_DIR` on `crawl_fetch` & `crawl_doc`.
- **Cross-Project & Dual-Platform Compatibility**:
  - Kept semver `4.2.0` (`4.` prefix compatible with downstream monitors) and preserved live LanceDB `passages_v4` schema untouched.
  - Added `wsc read <url>`, `crawl fetch --format markdown|json|html`, `agent-reach search <platform> <query>`, cross-platform `APP_ROOT` resolution (Windows/WSL/Linux), and dual-OS GitHub Actions CI (`ubuntu-latest` + `windows-latest`).

### Fixed
- **P0 Security & Protocol Fixes**:
  - Eliminated Windows `.cmd` shell shim execution (BatBadBut / CVE-2024-24576) across `mcporter`, `opencli`, `twitter`, `defuddle`, `cf`, and `yt-dlp`.
  - Fixed Scrapling pre-navigation SSRF routing by switching all 3 browser call sites from `page_action=` (post-load) to `page_setup=` (pre-navigation).
  - Hardened `_fetch_wreq` with `redirect=Policy.none()`, per-hop `validate_public_url`, `strip_cross_origin_headers`, explicit `timeout`, and 8 MiB cap.
  - Restored `Ego-Lite` fail-closed rejection of `proxy`/`headers`, moved auth token from process argv to `WSC_EGO_TOKEN` env, made missing `page.route` fail closed, and enforced explicit proxy handling across all engines.
  - Fixed `mcp_proxy.mjs` idle-reap lifecycle bug by replaying cached `initialize` + `notifications/initialized` on lazy respawn, replacing `intentionalReap` with `WeakSet`, and killing process trees on Windows.
  - Added process-level `fd=1` stdio isolation in `mcp_crawl` & `mcp_search` so third-party prints can never corrupt MCP JSON-RPC framing.
  - Fixed RFC 8288 alternate markdown link check to block HTTPS->HTTP credential downgrade, set `ignore_https_errors=False` in Crawl4AI, stripped sensitive headers + added file locks in `warcio` archival, and prevented `CuaDriver` UIA queries from overwriting caller input screenshots.
- **P1 Concurrency, Search, Memory & CLI Fixes**:
  - Removed global `_LOCK` around blocking `hishel` network I/O and `robots.txt` fetches (using lock-free `hishel` + per-origin single-flight locking).
  - Fixed `openserp` JSON object parsing, added Exa's required `objective` parameter, fixed true Per-Source RRF math, eliminated CLI exit hang on early-exit search threads, and moved `FlashRank` & `Crawl4AI` caches off C: drive.
- **GPT-6.3 Astra Whole-Codebase Review Hardening (81 Findings Resolved Across L0-L5 + Go CLI + MCP Proxy)**:
  - **L0 Kernel & L1 GPU**: Guarded POSIX `kill_process_tree` against killing caller's process group (`own_process_group=False`, `start_new_session=True` for PinchTab), fixed `run_cmd` timeout & `stdin_bytes` pipe deadlock, added `native_sqlite_dir()` to keep WAL DBs (`hishel`, `scrapling_adaptive.db`) off WSL DrvFS, fixed HTTP charset/BOM decoding (`decode_http_bytes`), SQLite rollback & migration file locking, weak origin locks, registry cache deepcopy/path/dependency validation, atomic GPU sidecar eviction (`try_evict`), zombie reaping, per-request timeout updates, non-retry on HTTP 4xx/5xx, strict mmproj pairing, and finite-coordinate vision grounding.
  - **L2 Fetch & Browsers**: Fixed `wreq 0.13.0` iterable `HeaderMap` (`memoryview` pairs), unified streaming `asyncio.timeout`, trailer handling, bounded `_SessionPool` semaphore & retired accounting, non-HTTP WARC recording & explicit WARC error propagation, WAF challenge-shell error marking, RSC Flight truncation check, full `rowspan`/`colspan` table extraction, HTML link unescaping, relative `/llms.txt` & shard URL path checks, shadow API exact-path & JSON validation (`{id1}`/`{id2}`), Crawl4AI `redirected_url` & aggregate `ok`, Ego-Lite worker cancellation/deadline/waiter wakeup + `ego-browser 0.6.5.30` `space.newPage()` support.
  - **L3 Search, L4 Store/Desktop/Governance, L5 Surfaces**: Guarded GPU sidecar calls inside `try/except`, preserved CJK tokens in `arXiv` queries and operator stripping in spam filter, honored `cache_ttl`/`max_fetch=0` and error/citation honesty in `deep_research`, made `BanditRouter` & `TemporalGraph` updates transactional (`BEGIN IMMEDIATE`) with historical interval splitting, upgraded LanceDB ingest to atomic `merge_insert("id")` with full-pool RRF fusion and index-failure retention, added `tree_index` fenced-code/Preamble handling, `docs_media` truncation metadata, CUA `window_id` filtering, strict `modules.toml`/`provenance.json` pinning + source/dist audit fingerprinting, Go CLI daemon protocol v2 / 180s timeout / exact env-bypass (`CUA_DRIVER_RS_*` safe), daemon `file_lock`/503 graceful drain, and `mcp_proxy.mjs` response-only `inFlightIds`, deferred EOF during replay, and replay-init failure propagation.
  - Fixed LanceDB `url_prefix` LIKE wildcard injection (`starts_with` + exact literal match), mixed-embedder FTS recall invisibility, and per-store mutation locking.
  - Fixed Go `wsc.exe` CWD hijacking (now injects `PYTHONPATH` and preserves caller CWD) and cross-platform Python resolution; fixed `scripts/bootstrap.ps1` and Windows `WinError 123` on inline text in `wsc memory ingest`.
  - Added Windows Job Object (`KILL_ON_JOB_CLOSE`) to `llama-server.exe` & `ego-browser`, batched `embed()` to prevent HTTP 400 ubatch overflow, fixed `discover_models()` non-commercial allowlist firewall, and protected in-flight GPU inference from idle reaping.

## [4.0.0] - 2026-12-06

### Changed
- **Radical OSS-First Rewrite (`68,906 -> 5,043 LOC`, `-92.7%`)**: Archived legacy v3 at tag `v3-legacy-archive` (`a1588fd`) and replaced custom engine wrappers with a lean, detachable orchestration shell (`wsc/`, `modules.toml`, `tach.toml`, `provenance.json`).
- **Official RFC 9111 Cache & RFC 9309 `robots.txt` (`wsc/cache.py`, `wsc/fetch.py`)**: Replaced hand-rolled SQLite HTTP cache with `hishel` 2.1 (`BSD-3-Clause`, Sans-IO `handle_request_with_rfc` + `SqliteStorage`, live `695 ms -> 1.5 ms` cache hit) and Scrapy `protego` 0.7 (`BSD-3-Clause`, `--respect-robots`), respecting `Cache-Control`, `Vary`, `ETag`/`304`, and `Content-Signal: ai-input=no`.
- **Deep `Crawl4AI` 0.9.6 & `Scrapling` 0.5.2 Utilization (`wsc/crawl_site.py`, `wsc/fetch.py`)**:
  - Added `wsc map` / `crawl_map` via `Crawl4AI` `AsyncUrlSeeder` (`sitemap+cc` + BM25 scoring, zero browser launch).
  - Added `wsc batch` / `crawl_batch` via `Crawl4AI` `MemoryAdaptiveDispatcher` + streaming `arun_many` and `Scrapling` `AsyncStealthySession` tab pooling (`real_chrome=True`, `pierce_shadow=True`, `block_ads=True`).
  - Added `wsc apis` / `crawl_discover_apis` via `Scrapling` `StealthySession(record_requests=True)` network capture.
  - Enabled `BM25ContentFilter`, `FilterChain` (`DomainFilter`, `ContentTypeFilter`, `URLPatternFilter`), and `CacheMode` on site crawls.
- **Native `LanceDB` 0.42.1 Hybrid Memory & Local RTX Vulkan GPU (`wsc/memory.py`, `wsc/gpu.py`)**: Replaced hand-written Python RRF with native Rust `query_type="hybrid"` + `RRFReranker`, Tantivy CJK `ngram(2,3)` FTS, `BTree` scalar indexes, and `table.optimize()` (`wsc memory optimize`), backed by local Vulkan `llama.cpp` running Apache-2.0 `Qwen3-Embedding-0.6B`, `Qwen3-Reranker-0.6B`, and loopback-only `Qwen3-VL-4B-Instruct` with automatic idle VRAM unload.
- **Local Assets & Firecrawl Production Patterns (`wsc/fetch.py`, `wsc/extract.py`, `wsc/desktop.py`)**: Persistent Rust `wreq` client, Firecrawl two-pass HTML fallback, KaTeX LaTeX preservation, Edge Markdown + RFC 8288 alternate Link follow, `Ego-Lite` `page.snapshot` fallback, `CloakBrowser` Chromium 158 Pro & `Camoufox` opt-in anti-bot slots, isolated `IBM Docling` venv (`wsc doc --deep`), live `CuaDriver` UIA-first resolution (`0` GPU), and zero-token `wsc watch` (`new`/`same`/`changed` + diff).
- **Governance & MCP (`wsc/audit.py`, `wsc/mcp_server.py`, `tach.toml`)**: Enforced module boundaries and external dependency declarations with official Rust `tach` (`tach check` + `tach check-external`), strict SPDX License Firewall (blocking GPL/AGPL/EPL/CC-BY-NC), and official `mcp` v2 `MCPServer` (`crawl-kit` 12 tools + `agent-reach` 7 tools) plus zero-copy `wsc/mcp_proxy.mjs`.

## [3.0.0] - 2026-12-02

### Added
- **Detachable Microkernel (`wsc/`, `modules.toml`, `SPEC.md`, `D:\Apps\WebSearchCrawl\local\overlay.toml`)**: Zero-dependency `wsc/contracts.py`, typed `pluggy 1.7.0` `wsc/slots.py`, overlay-aware `wsc/registry.py` (`ACTIVE | DETACHED | DEGRADED_NO_DEP` via `WSC_DISABLE_CAPSULES` or `overlay.toml`), and `AsyncWriteBehindBus` (`wsc/bus.py`).
- **10 Isolated `<= 250 LOC` High-Impact Capsules (`wsc/capsules/`)**:
  - `transport_pool`: Persistent HTTP/2 & HTTP/3 session pool with per-hop `CurlOpt.RESOLVE` DNS-rebinding protection, `H2OriginTracker`, Zstd negotiation, and cached `wreq`/`primp` clients.
  - `edge_negotiator`: `Accept: text/markdown` edge negotiation, Next.js `RSC: 1` pure-HTTP Flight streaming, `/llms.txt` + `/_llms/*` shard harvesting, and IETF `aipref` / `Content-Signal` (`use=immediate`) compliance.
  - `identity_coherence`: Chrome 158 TLS/HTTP2/Client-Hints header coherence (`Sec-CH-UA` GREASE + `image/jxl`).
  - `shadow_api_replay`: `Unbrowse` (`arXiv:2604.00694`) parameterized XHR/GraphQL/RSC learning and pure-HTTP replay with automatic auth-header scrubbing.
  - `async_browser_pool`: Multi-context async Patchright CDP multiplexer (`8` concurrent contexts/Chromium), `140ms` `MutationObserver + rAF` event settle, and W3C `WebMCP` untrusted tool discovery (`browser/settle_webmcp.py`).
  - `single_pass_distiller`: Single-pass `selectolax.lexbor` DOM parse + Hydration-first + KaTeX `$...$` preservation + Rust `html-to-markdown` (`9.19x` speedup over v2 double-Trafilatura, `1.000` Extraction F1).
  - `neuro_extractor`: Row-AST (`__row__` / `baseSelector` + `+ tr` sibling rows), WAF challenge circuit-breaker guard, zero-token `Scrapling`-style structural relocation, and automatic Tier-B GBNF -> Tier-A CSS selector synthesis.
  - `bandit_frontier`: Non-blocking per-host token buckets (`950ms -> 0ms` across 20 distinct hosts), Manku `4x16-bit` Pigeonhole `WITHOUT ROWID` SQLite SimHash (`O(1)` exact `d <= 3` lookup), and Discounted Thompson Sampling over URL templates.
  - `mrl_memory_graph`: Matryoshka (`MRL`) `1024d -> 128d` vector slicing + L2 norm, asymmetric `Instruct:` query prefixes, `$0` AST breadcrumbs, dirty-watermarked USearch HNSW checkpoints, and 2-hop bounded ego-subgraph PPR.
  - `hedged_search`: Intent-pruned federated search, SQLite query cache with BanditRouter telemetry writeback, and quorum-hedged cancellation.
- **Governance, Auditability & Native CLI Ops (`wsc/governance/`, `tach.toml`, `provenance.json`, `daemon/cli-go/main.go`)**:
  - `boundary_guard`: `<200ms` stdlib AST boundary firewall enforcing `<=250 LOC` per capsule, zero cross-capsule imports, and zero `wsc -> scripts` upward imports.
  - `supply_chain_gate`: Full SPDX allowlist scan across `222` installed distributions, CycloneDX 1.5 SBOM exporter, and `provenance.json` verifier.
  - `warc_contracts` & `ab_bench`: Zero-network ISO 28500 `.warc.gz` contract runner, 3-bucket canary drift classifier, and `wsc bench ab` SHA-256 receipt benchmark.
  - `WSC_MCP_PROFILE=core|standard|full` progressive MCP tool disclosure enforced on both `tools/list` and `tools/call`; recompiled `wsc.exe` with `capsules`, `audit`, `canary`, and `bench ab`.

### Fixed
- Fixed `"ok": page.ok` bound-method JSON serialization crash (`HTTP 500`) in `daemon/server.py` `/v1/dispatch` `fetch`.
- Fixed `1024d != 128d` `Qwen3-Embedding` vector drop and per-page USearch HNSW full-file rewrite in `memory/store.py` plus `--pooling last -b 4096 -ub 4096` in `gpu/llama_sidecar.py`.
- Replaced per-fetch `TemporaryDirectory` + `System32\curl.exe` (`agent-reach/2.0` UA) subprocess churn in `agent_reach/reading/platforms.py` with pooled in-process Chrome-impersonated HTTP fetching.
- Deduplicated SQLite WAL connection pools across `crawl/cond_cache.py`, `crawl/domain_policy.py`, `telemetry/ledger.py`, and `extract/engine.py` via `core/sqlite_util.py`.

## [2.0.0] - 2026-12-02

### Added
- **Go 1.27.4 Thin CLI (`daemon/cli-go/`)**: Native `wsc.exe` (`5.49 ms` warm `--help`, `113.22 us` Go-to-Python loopback RTT).
- **Warm Local Daemon & MCP `2025-11-25` (`daemon/server.py`, `daemon/mcp_http.py`)**: Idle-reaped `127.0.0.1` HTTP/1.1 Keep-Alive server with per-instance `Bearer` auth, strict `Origin` rejection (`HTTP 403` + request-body drain), `SEP-1686` durable `tasks/create` idempotency, and interactive read-only `/ui` explorer (Light/Dark themes).
- **Rust Compute Wheels**: `pdf_oxide 0.3.78` (`0.308 ms` digital PDF fast path), `xberg 1.5.5`, `selectolax.lexbor 1.0.2` + `html-to-markdown 3.23.5`, `xxhash` `XXH3` (`0.00782 ms`), `rensa 0.6.0`, `simsimd 6.5.16`, `orjson 3.13.0`, `msgspec 0.23.0`.
- **Tiered Lightweight Vector Engine (`memory/store.py`)**: Replaced `lancedb` + `pyarrow` (`-362.6 MB`) with `sqlite-vec 0.1.9` (`<50K` rows) and mmap `usearch 2.26.6` (`>=50K` rows).
- **Zero-PyTorch Vulkan GPU Sidecar (`gpu/llama_sidecar.py`)**: Orchestrates `llama.cpp b12921 win-vulkan-x64` for local embeddings, `--pooling rank` reranking, and GBNF extraction.
- **2026 Frontier Modules**: ISO 28500 `.warc.gz` archival & `0.264 ms` offline replay (`crawl/warc_store.py`), two-tier CSS-cache/GBNF `/extract` (`extract/engine.py`), zero-token `Watch + Diff` (`watch/engine.py`), 3-table PPR Knowledge Graph (`memory/graph.py`), and `whisper.cpp` ASR router (`media/transcribe.py`).
- **Disk Compaction & License Firewall (`scripts/slim_and_compact.py`, `scripts/license_audit.py`)**: Reduced physical NTFS footprint by `61.24%` (`10,287.45 -> 3,986.97 MiB`) with WOF safety exclusions; automated strict permissive license audit across `222` packages (`0` GPL/AGPL/SSPL).
- **Portable Onboarding**: Added root `pyproject.toml`, `scripts/bootstrap.ps1`, dynamic `core.env.APP_ROOT` fallback (`%LOCALAPPDATA%\WebSearchCrawl`), dynamic WSL user detection (`core.env.wsl_user()`), `DESIGN.md`, `SECURITY.md`, `CONTRIBUTING.md`, and bilingual `README.md` / `README.zh-CN.md`.

### Fixed
- Eliminated `128` silent `except ...: pass` blocks across `41` modules in favor of `contextlib.suppress(...)` or explicit fallbacks.
- Drained small request bodies and returned `Connection: close` on daemon `403`/`401`/`413` responses to prevent Windows Winsock TCP `RST` races.
- Added explicit UTF-8 subprocess decoding in Go CLI tests for Chinese Windows GBK consoles without `PYTHONUTF8=1`.

## [1.0.0] - 2026-11-30

### Added
- Initial Windows-native 5-layer unification: Layer 0 (`core/` Job Objects, SSRF guard, `msvcrt` lock), Layer 1 (`agent-reach` 59 platforms, `BanditRouter`, Convex Fusion, `FlashRank`, `deep_loop` v2), Layer 2 (`crawl/` adaptive TLS/Scrapling/Crawl4AI/Patchright pool, `ETag`/`304`, Best-First frontier, isolated `Docling`), Layer 3 (`CloakBrowser`, `fingerprint-chromium`, `Camoufox`, `pydoll`), Layer 4 (`gh_recon`, `github`/`context7`/`deepwiki` MCPs, `opencli` 171 adapters), and Layer 5 (`telemetry`, `evals`, `selftest_all`, `adversarial_verify`, cross-client sync).
