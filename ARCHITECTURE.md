# Web Search & Crawler Stack — v3.0 Modular Microkernel & Five-Layer Architecture (Windows Native)

## Overview

`D:\workspace\web-search-crawl` is a Windows-native, strictly modular and detachable web search, scraping, anti-detection browser, and GitHub reconnaissance microkernel. All mutable runtime assets, virtual environments, Node packages, browser binaries, caches, state, logs, and private machine overlays (`D:\Apps\WebSearchCrawl\local\overlay.toml`) live under `D:\Apps\WebSearchCrawl` so `C:` remains clean and WSL remains untouched.

```
┌─────────────────────────────────────────────────────────────────────────┐
│ Layer 5: Agent Integration & Governance (wsc/governance/, skill/, evals)│
│   5 Native MCPs (WSC_MCP_PROFILE=core|standard|full) + tach.toml AST    │
│   + SPDX Allowlist/CycloneDX 1.5 SBOM + .warc.gz Contracts + A/B Bench  │
├─────────────────────────────────────────────────────────────────────────┤
│ v3 Detachable Microkernel (wsc/ + modules.toml + local/overlay.toml)    │
│   contracts.py (0-dep) -> slots.py (pluggy 1.7) -> registry -> bus      │
│   10 Isolated <=250-LOC Capsules (ACTIVE | DETACHED | DEGRADED_NO_DEP)  │
├─────────────────────────────────────────────────────────────────────────┤
│ Control & GPU Planes (daemon/, gpu/)                                    │
│   Go 1.27.4 wsc.exe (capsules/audit/canary/bench ab) -> Warm Daemon     │
│   + llama.cpp b12921 win-vulkan-x64 (--pooling last/rank, GBNF)         │
├─────────────────────────────────────────────────────────────────────────┤
│ Layer 4: Specialized Research & Social Bridges (recon/, scripts/*_wrap) │
│   gh_recon + github/context7/deepwiki MCPs + mcporter (7 servers)       │
│   + opencli (171, on-demand Chrome) + twitter_wrapper + uv-tools        │
├───────────────────────────────┬─────────────────────────────────────────┤
│ Layer 1: Hedged Web Search    │ Layer 2 + Frontier: Crawl & Memory      │
│   search/agent-reach/ (59)    │   H2/H3 Pool + Edge Markdown + RSC:1    │
│   Intent Pruning + Quorum     │   Shadow API Replay + Row-AST + 0-tok   │
│   In-Proc Fetch + Cache Bandit│   4x16 Pigeonhole SimHash + MRL Memory  │
├───────────────────────────────┴─────────────────────────────────────────┤
│ Layer 3: Coherent Stealth & Async CDP Browser Pool (browser/)           │
│   Chrome 158 Coherence | Async Multi-Context CDP + 140ms Event Settle   │
│   + W3C WebMCP | CloakBrowser -> fp-chromium | Camoufox | pydoll        │
├─────────────────────────────────────────────────────────────────────────┤
│ Layer 0: Shared Backbone (core/)                                        │
│   env.py | net_guard.py | subproc.py | locking.py | envelope.py | sql   │
└─────────────────────────────────────────────────────────────────────────┘
```

## v3.0 Microkernel & Detachable Capsules (`wsc/`)

- **Zero-Coupling Kernel**: `wsc/contracts.py` (stdlib-only frozen dataclasses), `wsc/slots.py` (`pluggy 1.7.0` typed hookspecs), `wsc/registry.py` (reads `modules.toml` -> `D:\Apps\WebSearchCrawl\local\overlay.toml` -> `WSC_DISABLE_CAPSULES`), and `wsc/bus.py` (`AsyncWriteBehindBus` decoupling hot crawl workers from SQLite WAL, `.warc.gz`, memory, and knowledge-graph persistence).
- **10 Isolated `<= 250 LOC` Capsules (`wsc/capsules/`)**:
  1. `transport_pool.py`: Persistent HTTP/2 & HTTP/3 session pooling (`PinnedCurlSessionPool` + `CurlOpt.RESOLVE` SSRF DNS-rebinding lock + `H2OriginTracker` + Zstd + cached `wreq`/`primp`).
  2. `edge_negotiator.py`: Cloudflare `Accept: text/markdown` edge negotiation, Next.js `RSC: 1` direct HTTP Flight extraction, `/llms.txt` + `/_llms/*` shard harvesting, and IETF `aipref` / `Content-Signal` `use=immediate` retention enforcement.
  3. `identity_coherence.py`: Coherent Chrome 158 TLS/HTTP2/Client-Hints (`Sec-CH-UA` GREASE, `image/jxl`) eliminating the `Chrome/141` mismatch.
  4. `shadow_api_replay.py`: `Unbrowse`-style (`arXiv:2604.00694`) parameterized XHR/GraphQL/RSC discovery and sub-10ms pure-HTTP replay with automatic auth-header scrubbing and 2-strike self-invalidation.
  5. `async_browser_pool.py`: Multi-context async Patchright CDP multiplexer (`8` concurrent contexts on 1 Chromium), `140ms` `MutationObserver + rAF` event settle, and W3C `WebMCP` (`navigator.modelContext` / `form[toolname]`) untrusted tool discovery.
  6. `single_pass_distiller.py`: Single-pass C-speed `selectolax.lexbor` DOM parse + Hydration-first + `defuddle` KaTeX/MathML `$...$` preservation + Rust `html-to-markdown` (`9.19x` faster than v2 double-Trafilatura, `1.000` 4-gram F1).
  7. `neuro_extractor.py`: Row-AST (`baseSelector` + `+ tr` sibling merge) eliminating ragged-table column skew, WAF challenge guard, `<12ms` zero-token `Scrapling`-style structural relocation, and automatic Tier-B GBNF -> Tier-A CSS writeback.
  8. `bandit_frontier.py` supplies the per-host rate limiter, URL-template bandit, and four SQLite expression indexes on completed frontier rows. At Hamming distance three or less, at least one 16-bit band matches. SQLite retrieves candidates from the indexes and the frontier verifies their full distance. Candidate count depends on the corpus. The standalone digest-only API retains its own band table.
  9. `mrl_memory_graph.py`: Matryoshka (`MRL`) `1024d -> 128d` vector slicing + L2 normalization, asymmetric `Instruct:` query prefixes, `$0` AST breadcrumbs (`[Title | Host | Section]`), watermarked USearch HNSW checkpoints, and 2-hop bounded ego-subgraph PPR.
  10. `hedged_search.py`: Intent-routed platform pruning (`14 -> 3..5` sources), normalized SQLite search cache with BanditRouter telemetry writeback, and quorum-hedged cancellation.
- **Auditability & Governance (`wsc/governance/`)**: `boundary_guard.py` (`<200ms` AST `tach.toml` boundary & `<=250 LOC` capsule gate), `supply_chain_gate.py` (SPDX allowlist across `222` installed wheels + CycloneDX 1.5 SBOM + `provenance.json` verifier), `warc_contracts.py` (`<0.5s` zero-network ISO 28500 `.warc.gz` contracts + 3-bucket canary triage), and `ab_bench.py` (`wsc bench ab` head-to-head v2-vs-v3 verifier with SHA-256 receipt).

## Layer Contracts

### Layer 0 — `core/` (Shared Backbone)
- **`core/env.py`**: Central path resolution (`APP_ROOT`, `SRC_ROOT`), UTF-8 stdio reconfiguration (`ensure_utf8_stdio`), dynamic WSL distro/user discovery (`wsl_distro`, `wsl_user`, `wsl_home_unc`, `wsl_home_posix`), Windows executable/browser discovery (`find_chrome`, `find_fpchromium`, `find_curl`, `find_ffmpeg`, `find_node`, `find_ytdlp`, `find_mcporter_js`, `find_opencli_js`, `find_anymd_js`, `find_defuddle_js`, `find_open_websearch_js`, `find_agent_browser_js`, `find_context7_js`), and ephemeral localhost port selection (`free_port`).
- **`core/sqlite_util.py`**: Unified SQLite WAL connection helper (`busy_timeout`, `synchronous=NORMAL`, foreign keys) shared across telemetry, conditional cache, domain affinity, memory, watch, and knowledge graph databases.
- **`core/net_guard.py`**: Single source of truth for SSRF protection and credential scrubbing:
  - Enforces `http`/`https` scheme and rejects embedded URL credentials (`user:pass@`).
  - Resolves all `A`/`AAAA` DNS answers via `socket.getaddrinfo` and rejects loopback, RFC1918 private, link-local (`169.254.0.0/16`, `fe80::/10`), CGNAT (`100.64.0.0/10`), multicast, reserved, unspecified, and IPv4-mapped IPv6 (`::ffff:127.0.0.1`) addresses—as well as integer/hex/octal IP literals (`0x7f000001`, `2130706433`).
  - Validates every redirect hop before following.
  - Scrubs credentials (`user:pass@`, tokens, cookies) from logs and error payloads.
- **`core/subproc.py`**: Cross-platform bounded subprocess runner replacing POSIX-only `selectors.DefaultSelector` on pipes and `os.killpg`/`SIGKILL`:
  - Uses `CREATE_NEW_PROCESS_GROUP` on Windows (`start_new_session=True` on POSIX).
  - Drains `stdout` and `stderr` concurrently on daemon reader threads with hard byte caps (`max_stdout`, `max_stderr`, `max_total`) and `deadline` enforcement.
  - Terminates the full process tree on Windows via `taskkill /F /T /PID` with `proc.kill()` fallback.
- **`core/locking.py`**: Cross-platform advisory file lock (`msvcrt.locking` on Windows using a dedicated 1-byte lock file, `fcntl.flock` on POSIX) plus atomic UTF-8 JSON writes with Windows `os.replace` retry/backoff.
- **`core/envelope.py`**: `orjson`-accelerated uniform `{ok, ...}` / `{ok: false, error, state, ...}` JSON response wrappers and bounded text truncation (`cap_text`).

### V2 Control & GPU Planes — `daemon/` & `gpu/`
- **`daemon/server.py` & `daemon/ipc.py`**: Thread-safe localhost (`127.0.0.1`) HTTP/1.1 Keep-Alive resident daemon with idle auto-reap, per-instance random `Bearer` authentication, and strict `Origin` header validation (`HTTP 403` with request-body draining and `Connection: close`). Exposes `/v1/health`, `/v1/dispatch`, `/v1/shutdown`, `/mcp`, and `/ui`.
- **`daemon/mcp_http.py`**: Unified Streamable HTTP MCP endpoint implementing `MCP-Protocol-Version: 2025-11-25`, idempotent `SEP-1686` durable `tasks/create`, and a read-only localhost `/ui` explorer.
- **`daemon/cli-go/`**: Zero-dependency `Go 1.27.4` thin CLI compiled to `D:\Apps\WebSearchCrawl\bin\wsc.exe` (`5.49 ms` local `--help`, `113.22 us` Go-to-Python loopback RTT).
- **`gpu/llama_sidecar.py`**: Zero-PyTorch `llama.cpp` (`b12921 win-vulkan-x64`) GPU sidecar auto-detecting Vulkan RTX hardware for local embeddings, `--pooling rank` reranking, and GBNF grammar-constrained extraction.

### Layer 1 — `search/agent-reach/` (59-Platform Web Search & Public Reader)
- Preserves WSL's 55-platform `agent_reach/reading/` architecture (`search_registry.py`, `platforms.py`, `research.py`, `coverage.py`, `selftest.py`, `sync_registry.py`) and contract suites while fixing all Windows incompatibilities (`fcntl`, pipe `selectors`, `os.killpg`, `/usr/bin/curl`, `.cmd` JSON argument mangling, GBK console crashes).
- Extends registry from 55 to **59 platforms** by adding `huggingface`, `bing-cn`, `pubmed`, `wikidata`, plus Tier-0 `brave-context` & `valyu` alongside `bocha`/`parallel`/`perplexity`/`tavily`/`serper`/`brave`/`jina`.
- Retrieval Intelligence & Deep Research v2: `query_intel.py` (intent classification & decomposition), `dedup.py` (`datasketch 2.0.0` MinHashLSH + SimHash clustering), `rerank.py` (calibrated Convex Combination + CPU `FlashRank 0.2.10` ONNX / CJK BM25 fallback), `router.py` (`BanditRouter` Discounted UCB1 + `WSC_DAILY_PAID_BUDGET_USD`), and `deep_loop.py` (`research.py` `schema_version=2` gap-driven iterative loop, Usefulness Gate, primary-source outbound link chasing, context offloading, and numeric/year contradiction auditor, leaving `schema_version=1` untouched). Keeps `agent-reach` MCP at **7 tools** (`federated_search` supports optional `dedup`).

### Layer 2 — `crawl/` & `memory/` (Extraction, Adaptive Crawl & Compounding Memory)
- High-SNR Extraction & Conditional Caching: `hydration.py` (JSON-LD, `__NEXT_DATA__`, React 19 RSC flight, XHR capture), `models.py` (`selectolax.lexbor` boilerplate pruning + Rust `html-to-markdown 3.23.5` + `Trafilatura 2.4.0` fallback + query BM25 section pruning), and `cond_cache.py` (SQLite WAL `ETag`/`Last-Modified`/`304 Not Modified` + `xxhash` `XXH3` + byte-histogram 64-bit CJK `simhash64`).
- Adaptive Engines & Frontier v2: `domain_policy.py` (SQLite domain affinity + ε-exploration), `http_engine.py` (`wreq 0.13.0` / `impit 0.15.3` / `curl_cffi 0.17.0` TLS fallback), `engines/pool_engine.py`, `engines/c4ai_engine.py` (`PruningContentFilter`/`BM25ContentFilter`), opt-in `engines/lightpanda_wsl_engine.py`, and `frontier.py` (Best-First scoring, URL trap breaker, per-host `429` exponential backoff + `Retry-After`, `/llms.txt` discovery, SimHash near-dup guard).
- Permissive Document Pipeline, Memory & 2026 Frontier: `doc_pipeline.py` (Tier-1 Rust `pdf_oxide 0.3.78` digital PDF `0.308 ms` fast path -> Tier-2 `xberg 1.5.5` -> `@sylphx/anymd`/`MarkItDown` -> Tier-3 isolated `IBM Docling 2.155.0` warm HTTP worker in `D:\Apps\WebSearchCrawl\venvs\docling`), `memory/store.py` (SQLite WAL+FTS5 CJK bigrams + tiered `sqlite-vec 0.1.9` `<50K` / `usearch 2.26.6` mmap HNSW `>=50K`, replacing `lancedb`+`pyarrow`), `memory/graph.py` (3-table PPR + recursive CTE knowledge graph), `crawl/warc_store.py` (ISO 28500 `.warc.gz` archival & `0.264 ms` offline replay), `extract/engine.py` (two-tier CSS-cache + GBNF `/extract`), `watch/engine.py` (zero-token `Watch + Diff`), and `media/transcribe.py` (`whisper.cpp` ASR router). Keeps `crawl-kit` stdio MCP at **10 tools**.

### Layer 3 — `browser/` (Native Windows Anti-Detect Browser Layer)
- Primary `best`/`smart` routes to **CloakBrowser** (`0.7.3` / `156.0.8078.47.7` signed binary, 1 concurrent seat with automatic fallback to `fingerprint-chromium` `150.0.7871.186`), alongside lazy-warm idle-reaped `browser/pool.py` (`Patchright 1.64.4`, `180s` idle / `50` contexts, `atexit`, LIFO static asset abort + RSC/XHR capture), `camoufox`, `pydoll`, `zendriver`, `cdp`, and `http_tls_probe` (`curl_cffi`).
- Standalone AI agent browsers: `agent-browser` (`0.45.0` via `@agent-browser/cli-win32-x64-msvc`) and `pinchtab` (`v0.15.2` Go binary isolated on `D:` via `PINCHTAB_CONFIG`).
- Native Windows font validation via `%WINDIR%\Fonts` and strict `consistency_report`.
- CDP stays disabled unless explicitly opted in (`enable_cdp=True`), dynamically picks a free localhost port, and restricts `--remote-allow-origins` to localhost/devtools origins.

### Layer 4 — `recon/` (Specialized Research & Social Bridges)
- `gh_recon.py`: Quota-ledger-enforced 3-channel GitHub research (`api` / `raw` / `html`) writing under `D:\Apps\WebSearchCrawl\work\gh-recon`.
- `social_bridge.py` & wrappers: routes `opencli` (171 built-in site adapters + first-class `zhihu`, `weibo`, `douyin`, `tiktok` shims) through `scripts/opencli_wrapper.py` (manifest-aware on-demand Chrome `Default` launch via `QueryFullProcessImageNameW` PID guard), `github-mcp-server.exe` (`v2.3.0`, read-only with in-memory `gh` token injection) through `scripts/github_mcp_wrapper.py`, remote `DeepWiki` HTTPS MCP through SSRF-guarded `scripts/remote_mcp_stdio.py`, `twitter.cmd` through `scripts/twitter_wrapper.py`, `mcporter` (`v0.17.1`, 7 servers: `exa`, `open-websearch`, `linkedin`, `deepwiki`, `context7`, `grep_app`, `jina`), `openserp`, and isolated `uv-tools` (`ddgs`, `bili`, `boss`, `xhs`).

### Layer 5 — `telemetry/`, `evals/`, `skill/` & `scripts/`
- Observability & Golden Evals: `telemetry/ledger.py` (SQLite WAL OTel-aligned spans, latency/cost/quality reward scoring) and `evals/run_evals.py` (quantitative offline + local loopback benchmarks covering Phases 1–4).
- Unified Windows skill (`web-search-crawl` with 11 reference docs including `opencli-sites.md`) synced idempotently across 3 Windows MCP configs (5 native servers each), 5 Windows+WSL skill mirrors, 7 default-first rule surfaces (WSL using `cmd.exe /c` batch interop + direct `.exe`), 32 PATH shims under `D:\Apps\WebSearchCrawl\bin\` (including `wsc.exe`), and bounded `backups/` retention (10 newest snapshots).
- Automated verification & hygiene (`scripts/selftest_all.py`: 43 checks + WSL 791/0-skip parity; `scripts/adversarial_verify.py`: 9 checks; `scripts/license_audit.py --strict`: 222 packages / 0 blocked; `scripts/slim_and_compact.py`: `-61.24%` NTFS footprint with WOF exclusions; `scripts/bench_v2_verify.py`: reproducible hot-path microbenchmarks).

## Threat Model & Invariants
1. **SSRF Boundary**: Every HTTP/browser crawl and fetch entry validates targets via `core.net_guard.validate_public_url` unless explicitly authorized (`--private`). Redirects are re-checked per hop.
2. **Process & Context Bounds**: Subprocesses have hard wall-clock deadlines and byte caps; MCP tools cap returned bodies (default 20,000 chars) and wrap sync Playwright/Crawl4AI execution in `asyncio.to_thread` to prevent FastMCP loop crashes.
3. **Credential Hygiene**: Private WSL cookies and credentials are never copied; error messages and URLs are scrubbed before returning.
4. **Upgrade Discipline**: Upstream versions, commits/tags, licenses, and every local adaptation are tracked in `UPSTREAM-REUSE.md`.

## Offline retrieval and persistence review, 2026-12-03

The primary crawl and the modular pipeline share extraction and persistence components. The registry chooses the active distiller. The JSON daemon and MCP transport both call `daemon.operations.dispatch_op`. Their transport-specific input validation stays at their respective entry points.

| Measurement from `0378bc8` to `c6aad8c` | Baseline | Revised |
| --- | ---: | ---: |
| Completed-page SimHash lookup, miss among 50,000 indexed rows | 16.521 ms | 0.0126 ms |
| Same dataset, hit on the first inserted digest | 0.0215 ms | 0.0080 ms |
| One cached-page event through publish, flush, and SQLite telemetry | 157.22 ms | 0.253 ms |
| Re-ingest identical 30,000-character mixed-language page | 2.603 ms | 0.0521 ms |
| Fresh CLI process crawling a 17-page loopback site at the default per-host interval | 9.183 s | 8.315 s |
| Same loopback crawl with no configured delay between requests | 0.962 s | 1.111 s |

The frontier comparison used a copy of the same populated WAL database on each side, using the median of nine samples with eight calls each. On this fixture, first open including the index build took 269 ms and grew the database by 2.39 MiB. Detached operation and thresholds above three use an exhaustive scan. The flush comparison used 30 samples after five warmups and checked the contents of all 35 telemetry records. The page ingest measurement used 21 warm samples with sqlite-vec. The site measurement used four runs per version in alternating order, a fresh output directory each time, and identical path, status, and Markdown digest tuples for every page.

SQLite owns the frontier state, full-text index, and WARC record offsets. The archive writer obtains a database write transaction before appending a gzip member. On a legacy memory database, the first open rebuilds the full-text index once. The write-behind worker retains the configured batching window during normal operation. An explicit flush wakes it immediately and includes work running on a publisher thread.

### Recovery after an interrupted crawl

The crawler and managed deployment scripts use the same lock implementation. Windows locks a byte in the lock file. On a Windows drive mounted by WSL, a Windows PowerShell helper holds that same byte until its Linux owner closes the pipe or exits. The operation reports an error if Windows interop is unavailable. Linux-native filesystems use `flock`.

Each crawl or batch claim has a token. SQLite checks that token inside the writer transaction that accepts the result, updates the counter and queues child URLs. A reclaimed worker can finish an in-flight request, but only the current claim can publish its result. Library callers use `publish_claim(url, token)` for batch result writes. An invalid claim raises `LeaseLost`.

The same transaction records the pending Markdown and JSONL output. On restart the publisher uses the recorded byte offset to finish interrupted output without duplicating a completed line. For an older log ending in an incomplete record, the publisher preserves the exact suffix in a sibling file named with its offset and SHA-256, then truncates the log at the last complete record. A valid final record missing its newline is retained. An unterminated suffix over 1 MiB or conflicting external edits stop publication and leave the data in place for inspection.

Passage text and its pending embedding input commit together. SQLite stores each completed float32 vector with its passage, adding 512 bytes of vector data at 128 dimensions plus database overhead. The sqlite-vec and USearch search indexes can be reconstructed from those bytes. A USearch writer checkpoints under the SQLite writer lock and records the revision and file hash. A reader that falls behind the retained change log rebuilds its index. First migration or a full rebuild can delay other writers.

The recovery tests terminate real processes during file publication and embedding, reopen legacy stores, and exercise concurrent USearch writers and a reader opened before either writer. Sudden loss of power to the host or storage device remains outside the tested conditions.
