# Web Search & Crawler Stack — Five-Layer Architecture (Windows Native)

## Overview

`D:\workspace\web-search-crawl` is a Windows-native, upstream-upgraded unification of the WSL web search, scraping, anti-detection browser, and GitHub reconnaissance stack. All mutable runtime assets, virtual environments, Node packages, browser binaries, caches, state, logs, and configuration backups live under `D:\Apps\WebSearchCrawl` so `C:` remains clean and WSL remains completely untouched.

```
┌─────────────────────────────────────────────────────────────────────────┐
│ Layer 5: Agent Integration (skill/, scripts/sync_mcp_and_skills.py)     │
│   5 Native MCPs (AGY/Codex/Claude) + 5 Skill Mirrors + 7 Rule Surfaces  │
│   + 31 PATH shims under D:\Apps\WebSearchCrawl\bin\ & 10-slot Backups   │
├─────────────────────────────────────────────────────────────────────────┤
│ Layer 4: Specialized Research & Social Bridges (recon/, scripts/*_wrap) │
│   gh_recon + github/context7/deepwiki MCPs + mcporter (7 servers)       │
│   + opencli (171, on-demand Chrome) + twitter_wrapper + uv-tools        │
├───────────────────────────────┬─────────────────────────────────────────┤
│ Layer 1: Full-Web Search      │ Layer 2: Extraction & Crawl Pipeline    │
│   search/agent-reach/ (59)    │   crawl/ + memory/ (FTS5 + LanceDB)     │
│   query_intel/dedup/rerank    │   auto: domain_policy -> http(wreq/imp) │
│   BanditRouter + deep_loop v2 │   -> scrapling -> c4ai -> pool/browser  │
├───────────────────────────────┴─────────────────────────────────────────┤
│ Layer 3: Native Anti-Detect & Agent Browsers (browser/, node-tools/bin) │
│   best (CloakBrowser primary -> fp-chromium fallback) | pool(Patchright)│
│   | camoufox | cdp | pydoll | zendriver + lightpanda-wsl + agent/pinchtab│
├─────────────────────────────────────────────────────────────────────────┤
│ Layer 0: Shared Backbone (core/)                                        │
│   env.py | net_guard.py | subproc.py | locking.py | envelope.py         │
└─────────────────────────────────────────────────────────────────────────┘
```

## Layer Contracts

### Layer 0 — `core/` (Shared Backbone)
- **`core/env.py`**: Central path resolution (`APP_ROOT`, `SRC_ROOT`), UTF-8 stdio reconfiguration (`ensure_utf8_stdio`), Windows executable/browser discovery (`find_chrome`, `find_fpchromium`, `find_curl`, `find_ffmpeg`, `find_node`, `find_ytdlp`, `find_mcporter_js`, `find_opencli_js`, `find_anymd_js`, `find_defuddle_js`, `find_open_websearch_js`, `find_agent_browser_js`, `find_context7_js`), and ephemeral localhost port selection (`free_port`).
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
- **`core/envelope.py`**: Uniform `{ok, ...}` / `{ok: false, error, state, ...}` JSON response wrappers and bounded text truncation (`cap_text`).

### Layer 1 — `search/agent-reach/` (59-Platform Web Search & Public Reader)
- Preserves WSL's 55-platform `agent_reach/reading/` architecture (`search_registry.py`, `platforms.py`, `research.py`, `coverage.py`, `selftest.py`, `sync_registry.py`) and contract suites while fixing all Windows incompatibilities (`fcntl`, pipe `selectors`, `os.killpg`, `/usr/bin/curl`, `.cmd` JSON argument mangling, GBK console crashes).
- Extends registry from 55 to **59 platforms** by adding `huggingface`, `bing-cn`, `pubmed`, `wikidata`, plus Tier-0 `brave-context` & `valyu` alongside `bocha`/`parallel`/`perplexity`/`tavily`/`serper`/`brave`/`jina`.
- Retrieval Intelligence & Deep Research v2: `query_intel.py` (intent classification & decomposition), `dedup.py` (`datasketch 2.0.0` MinHashLSH + SimHash clustering), `rerank.py` (calibrated Convex Combination + CPU `FlashRank 0.2.10` ONNX / CJK BM25 fallback), `router.py` (`BanditRouter` Discounted UCB1 + `WSC_DAILY_PAID_BUDGET_USD`), and `deep_loop.py` (`research.py` `schema_version=2` gap-driven iterative loop, Usefulness Gate, primary-source outbound link chasing, context offloading, and numeric/year contradiction auditor, leaving `schema_version=1` untouched). Keeps `agent-reach` MCP at **7 tools** (`federated_search` supports optional `dedup`).

### Layer 2 — `crawl/` & `memory/` (Extraction, Adaptive Crawl & Compounding Memory)
- High-SNR Extraction & Conditional Caching: `hydration.py` (JSON-LD, `__NEXT_DATA__`, React 19 RSC flight, XHR capture), `models.py` (`Trafilatura 2.4.0`, `selectolax` boilerplate pruning, query BM25 section pruning), and `cond_cache.py` (SQLite WAL `ETag`/`Last-Modified`/`304 Not Modified` + 64-bit CJK SimHash).
- Adaptive Engines & Frontier v2: `domain_policy.py` (SQLite domain affinity + ε-exploration), `http_engine.py` (`curl_cffi` + `wreq 0.13.0` / `impit 0.15.3` TLS fallback), `engines/pool_engine.py`, `engines/c4ai_engine.py` (`PruningContentFilter`/`BM25ContentFilter`), opt-in `engines/lightpanda_wsl_engine.py`, and `frontier.py` (Best-First scoring, URL trap breaker, per-host `429` exponential backoff + `Retry-After`, `/llms.txt` discovery, SimHash near-dup guard).
- Permissive Document Pipeline & Compounding Memory: `doc_pipeline.py` (`@sylphx/anymd` / `MarkItDown` MIT defaults + isolated `IBM Docling 2.155.0` MIT worker in `D:\Apps\WebSearchCrawl\venvs\docling` w/ D: model caches + opt-in `paddleocr-vl` guard) and `memory/store.py` (SQLite WAL+FTS5 w/ CJK bigrams + `LanceDB 0.42.1` hybrid vectors). Keeps `crawl-kit` MCP at **10 tools** (`crawl_site` supports optional `query`; `crawl_doc` supports optional `doc_deep`).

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
- Unified Windows skill (`web-search-crawl` with 11 reference docs including `opencli-sites.md`) synced idempotently across 3 Windows MCP configs (5 native servers each), 5 Windows+WSL skill mirrors, 7 default-first rule surfaces (WSL using `cmd.exe /c` batch interop + direct `.exe`), 31 PATH shims under `D:\Apps\WebSearchCrawl\bin\`, and bounded `backups/` retention (10 newest snapshots).
- Automated verification (`scripts/selftest_all.py`: 43 checks + WSL 791/0-skip parity) and adversarial verification (`scripts/adversarial_verify.py`: 9 checks).

## Threat Model & Invariants
1. **SSRF Boundary**: Every HTTP/browser crawl and fetch entry validates targets via `core.net_guard.validate_public_url` unless explicitly authorized (`--private`). Redirects are re-checked per hop.
2. **Process & Context Bounds**: Subprocesses have hard wall-clock deadlines and byte caps; MCP tools cap returned bodies (default 20,000 chars) and wrap sync Playwright/Crawl4AI execution in `asyncio.to_thread` to prevent FastMCP loop crashes.
3. **Credential Hygiene**: Private WSL cookies and credentials are never copied; error messages and URLs are scrubbed before returning.
4. **Upgrade Discipline**: Upstream versions, commits/tags, licenses, and every local adaptation are tracked in `UPSTREAM-REUSE.md`.
