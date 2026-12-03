# Upstream Reuse & Attribution Matrix

Every external component was selected for active 2025–2026 maintenance, permissive or clearly identified licensing, native Windows x64 compatibility, and concrete functional fit for a 5-layer search/crawl/browser/recon architecture.

> Note: Stale or superseded projects (such as `hexium-browser` and legacy `nodriver`) were explicitly excluded or removed during provisioning.

## 1. Python & Search / Crawl / Browser Packages (`D:\Apps\WebSearchCrawl\venv`)

| Layer | Component | Upstream URL | Installed Version / Commit | License | Purpose & Windows Notes |
| --- | --- | --- | --- | --- | --- |
| L1 | **Agent-Reach** | https://github.com/Panniantong/Agent-Reach | `1.5.0` local fork + cherry-picks from `v1.6.1` (`7a38047acf26a729cbb27851e3cb81639da86b29`) | MIT | 59-platform search/read router, `federated_search` (`convex_fuse` + `dedup` + `FlashRank` ONNX / BM25), `BanditRouter` (Discounted UCB1 + `brave-context`/`valyu` Tier-0), and `deep_loop.py` (`schema_version=2` iterative loop), preserving 7 MCP tools and WSL compatibility. |
| L1 | **ddgs** | https://github.com/deedy5/ddgs | `9.16.1` | MIT | DuckDuckGo / meta web & news search fallback. |
| L1 | **datasketch** | https://github.com/ekzhu/datasketch | `2.0.0` | MIT | MinHashLSH near-duplicate search result clustering paired with CJK-aware 64-bit SimHash (`dedup.py`). |
| L1 | **FlashRank** | https://github.com/PrithivirajDamodaran/FlashRank | `0.2.10` | Apache-2.0 | Pure-CPU ONNX cross-encoder reranker (`ms-marco-MiniLM-L-12-v2` cached under `D:\Apps\WebSearchCrawl\cache\flashrank`) with pure-Python CJK BM25 fallback (`rerank.py`). |
| L1 | **xhshow** | https://github.com/ReaJason/xhshow | `0.2.0` | MIT | Xiaohongshu protocol signature helper (`x-s` / `x-t`). |
| L1/L4 | **twitter-cli** | https://github.com/jackwener/twitter-cli | `0.9.0` | Apache-2.0 | X/Twitter timeline & search CLI bridge. |
| L2 | **Scrapling** | https://github.com/D4Vinci/Scrapling | `0.5.2` | BSD-3-Clause | Adaptive parser & `StealthyFetcher` engine (`solve_cloudflare=True`, `block_webrtc=True`). |
| L2 | **Crawl4AI** | https://github.com/unclecode/crawl4ai | `0.9.6` | Apache-2.0 | Browser markdown & structured extraction engine (`PruningContentFilter` / `BM25ContentFilter` enabled in `c4ai_engine.py`). |
| L2 | **curl_cffi** | https://github.com/lexiforest/curl_cffi | `0.17.0` | MIT | Chrome BoringSSL TLS JA3/JA4 impersonation HTTP client & `http_tls_probe`. |
| L2 | **wreq** | https://github.com/0x676e67/wreq-python | `0.13.0` | Apache-2.0 | Rust BoringSSL `Chrome154` TLS impersonation fallback in `http_engine.py` on `403`/challenge (`redirect.Policy.none()`). |
| L2 | **impit** | https://github.com/apify/impit | `0.15.3` | Apache-2.0 | Apify Rust HTTP TLS/HTTP2 impersonation tertiary fallback in `http_engine.py`. |
| L2 | **trafilatura** | https://github.com/adbar/trafilatura | `2.4.0` | Apache-2.0 | Primary article boilerplate removal -> Markdown extractor. |
| L2 | **html-to-markdown** | https://github.com/Goldziher/html-to-markdown | `3.23.5` | MIT | Rust-backed fast HTML -> Markdown fallback when page length is short. |
| L2 | **selectolax** | https://github.com/rushter/selectolax | `1.0.2` | MIT | Fast Modest/Lexbor C HTML CSS extraction, boilerplate DOM pruning & link parser. |
| L2 | **Protego** | https://github.com/scrapy/protego | `0.7.0` | BSD-3-Clause | Standards-compliant `robots.txt` evaluator. |
| L2 | **MarkItDown** | https://github.com/microsoft/markitdown | `0.1.9` | MIT | Lightweight Python PDF/Office/HTML -> Markdown fallback converter in `doc_pipeline.py`. |
| L2 | **pdf_oxide** | https://github.com/yfedoseev/pdf_oxide | `0.3.78` | MIT OR Apache-2.0 | Tier-1 pure Rust digital PDF -> Markdown fast path (`crawl/doc_pipeline.py`, sub-ms/low-ms extraction). |
| L2 | **xberg** | https://github.com/xberg-io/xberg | `1.5.5` | MIT | Tier-2 Rust multi-format document/layout extraction (`crawl/doc_pipeline.py`, base wheel only, zero `torch`). |
| L2 | **IBM Docling** (isolated venv) | https://github.com/docling-project/docling | `2.155.0` | MIT | Isolated under `D:\Apps\WebSearchCrawl\venvs\docling` (model caches on `D:\Apps\WebSearchCrawl\cache\docling`); Tier-3 scanned/deep layout parser via `docling_worker.py` (CLI + `--serve` lazy-warm HTTP singleton). |
| L2 | **sqlite-vec + USearch** | https://github.com/asg017/sqlite-vec / https://github.com/unum-cloud/USearch | `0.1.9` / `2.26.6` (`numkong 7.8.7`) | MIT/Apache-2.0 / Apache-2.0 | Replaces `lancedb+pyarrow` (`-362.6 MB`, `-1,155 ms` import): tiered SQLite WAL+FTS5 + `sqlite-vec` (`<50K` rows) / `usearch` mmap HNSW (`>=50K`) in `memory/store.py`. |
| L2 | **xxHash + rensa + simsimd** | https://github.com/Cyan4973/xxHash / https://github.com/beowolx/rensa / https://pypi.org/project/simsimd/ | `3.8.2` / `0.6.0` / `6.5.16` | BSD-2-Clause / MIT / Apache-2.0 | Accelerated `XXH3` content hashing & byte-histogram `simhash64` (`crawl/cond_cache.py`) and Rust MinHashLSH near-deduplication (`dedup.py`). |
| L2 | **orjson + msgspec** | https://pypi.org/project/orjson/ / https://pypi.org/project/msgspec/ | `3.13.0` / `0.23.0` | MPL-2.0 AND (Apache-2.0 OR MIT) / BSD-3-Clause | Fast UTF-8 JSON envelope serialization (`core/envelope.py`) and structured IPC framing. |
| L2 | **warcio** | https://github.com/webrecorder/warcio | `1.8.2` | Apache-2.0 | ISO 28500 `.warc.gz` archival store & zero-network deterministic offline replay (`crawl/warc_store.py`, post-decompression SHA-256 `#74` & header sanitization `#128`). |
| L2/GPU | **llama.cpp (Vulkan x64)** | https://github.com/ggml-org/llama.cpp | `b12921` (`win-vulkan-x64`, zip SHA-256 `B81ACA8B...`, `36.33 MiB`) | MIT | Zero-PyTorch RTX 5070 Ti Vulkan inference sidecar (`D:\Apps\WebSearchCrawl\bin\llama\llama-server.exe`, `gpu/llama_sidecar.py`) for embeddings, `--pooling rank` reranking, GBNF `/extract`, and VLM without CUDA 13 driver friction. |
| L2 | **yt-dlp** | https://github.com/yt-dlp/yt-dlp | `2026.11.23` | Unlicense | Media metadata & subtitle extraction (`cmd_media` with URL guard + `--`). |
| L2 | **gallery-dl** | https://github.com/mikf/gallery-dl | `1.32.21` | GPL-2.0-only | Image/gallery extractor wrapper in `bin/`. |
| L3 | **Patchright** | https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python | `1.64.4` | Apache-2.0 | CDP leak-patched Chromium automation driver (primary driver for `best`, `fingerprint-chromium`, and lazy-warm `browser/pool.py`). |
| L3 | **Playwright** | https://github.com/microsoft/playwright-python | `1.62.0` | Apache-2.0 | Standard browser automation driver & CDP attach (`pw`, `cdp`). |
| L3 | **Camoufox** | https://github.com/daijro/camoufox | `0.5.9` (`v158.0.1-beta.41`) | MIT | C++-patched Firefox anti-detect engine with GeoIP support. |
| L3 | **fingerprint-chromium** | https://github.com/adryfish/fingerprint-chromium | `150.0.7871.186-1.1` (Win x64) | BSD-3-Clause / Ungoogled | Ungoogled Chromium 150 Windows x64 binary with `--fingerprint` & `--fingerprint-platform=windows`. |
| L3 | **pydoll** | https://github.com/autoscrape-labs/pydoll | `3.0.1` | MIT | Zero-WebDriver async CDP Chromium driver. |
| L3 | **zendriver** | https://github.com/cdpdriver/zendriver | `0.18.0` | AGPL-3.0 | Active async CDP successor replacing archived `nodriver` (not bundled directly into core proprietary binaries; invoked optionally). |
| L3 | **CloakBrowser** | https://github.com/CloakHQ/CloakBrowser | `0.7.3` (binary `156.0.8078.47.7`) | MIT | Primary anti-detect Chromium engine for `best` / `smart` with signed binary & owner-only `license.key` under `D:\Apps\WebSearchCrawl\browsers\cloakbrowser` (`1`-session Free limit, automatic `fingerprint-chromium` concurrency fallback). |
| L5 | **MCP Python SDK** | https://github.com/modelcontextprotocol/python-sdk | `2.3.0` | MIT | Stdio JSON-RPC servers (`Server` for `agent-reach`; `MCPServer` for `crawl-kit`). |

## 2. Node.js, Go & Isolated `uv-tool` Binaries (`D:\Apps\WebSearchCrawl\node-tools`, `uv-tools\`, `bin\`)

| Layer | Tool | Upstream URL | Installed Version | License | Role |
| --- | --- | --- | --- | --- | --- |
| L1/L4 | **mcporter** | https://github.com/openclaw/mcporter | `0.17.1` | MIT | Hosted Exa, local `open-websearch`, `deepwiki`, `context7`, `grep_app`, `jina`, & `linkedin` bridge (`D:\Apps\WebSearchCrawl\config\mcporter.json`). |
| L1/L4 | **github-mcp-server** | https://github.com/github/github-mcp-server | `v2.3.0` (`c6b62954`) | MIT | Official Go GitHub MCP binary (`bin\github-mcp-server.exe`, exe SHA-256 `69f1ad367f0404e6e193520b18821f49e7d6eb4a3dfad8288cc6b12ca826a3e4`; release zip SHA-256 `15b658171f82622975f9d72037c7ad1ce8a5124cd1d516925c19c908a5b646d8`), wrapped via `scripts/github_mcp_wrapper.py` (read-only lean toolsets + in-memory `gh` token injection). |
| L1/L4 | **@upstash/context7-mcp** | https://github.com/upstash/context7 | `4.9.1` | MIT | Live library & SDK API documentation MCP installed in `node-tools/`, exposed natively as `context7`, wrapped via `context7.cmd`, and registered in `mcporter.json`. |
| L1/L4 | **DeepWiki MCP** | https://mcp.deepwiki.com/mcp | Remote HTTPS MCP | Service SaaS | Repo architecture wiki & Q&A bridged natively over stdio via SSRF-guarded `scripts/remote_mcp_stdio.py` (`deepwiki-mcp.cmd`) and registered in `mcporter.json`. |
| L1/L4 | **grep.app / Jina MCP** | https://mcp.grep.app / https://mcp.jina.ai/v1 | Remote HTTPS MCP | Service SaaS | Public GitHub code regex (`grep_app`) & Jina search/reader (`jina`, `JINA_API_KEY`) adapters registered in `mcporter.json`. |
| L1/L4 | **@jackwener/opencli** | https://github.com/jackwener/opencli | `2.0.3` | Apache-2.0 | 171 built-in site adapters reusing Chrome `Default`; first-class `.cmd` wrappers (`zhihu`, `weibo`, `douyin`, `tiktok`, `opencli`) with on-demand Chrome auto-launch via `scripts/opencli_wrapper.py`. |
| L1 | **open-websearch** | https://github.com/Aas-ee/open-webSearch | `2.2.0` | Apache-2.0 | Keyless multi-engine AI web search & fetch CLI (`open-websearch.cmd`) + stdio MCP server (`MODE=stdio`) in `mcporter.json`. |
| L1 | **ddgs** (`uv-tool` CLI) | https://github.com/deedy5/ddgs | `9.16.1` | MIT | Standalone keyless metasearch CLI shim (`bin\ddgs.exe` from `uv-tools\ddgs`), complementing L1 Python library use in `agent-reach`. |
| L2 | **@sylphx/anymd** | https://github.com/SylphxAI/anymd | `8.5.19` | MIT | Fast Node-based HTML/DOCX/PDF -> Markdown converter (primary in `crawl doc --backend auto`). |
| L2 | **defuddle** | https://github.com/kepano/defuddle | `0.19.13` | MIT | Article content & metadata HTML-to-Markdown CLI (`defuddle.cmd`). |
| L3 | **agent-browser** | https://github.com/vercel-labs/agent-browser | `0.45.0` | Apache-2.0 | AI agent browser automation CLI (`agent-browser.cmd`) backed by `@agent-browser/cli-win32-x64-msvc`. |
| L3 | **PinchTab** | https://github.com/pinchtab/pinchtab | `v0.15.2` | MIT | Single-binary Go Chromium bridge/accessibility CLI (`bin\pinchtab.exe`, SHA-256 `387e6d49b70fe6e82247391275123abe45922bebcb6f6316f3837413661e8703`). |
| L4 | **OpenSERP** | https://github.com/karust/openserp | `v0.8.22` | Unspecified (upstream Go repo) | Go Google/Yandex/Baidu SERP CLI compiled natively to `D:\Apps\WebSearchCrawl\bin\openserp.exe`. |
| L4 | **bilibili-cli** (`bili`) | https://github.com/jackwener/bilibili-cli | `0.6.2` | Apache-2.0 | Isolated `uv-tools` Bilibili search/user/video CLI (`bin\bili.exe`). |
| L4 | **boss-agent-cli** (`boss`) | https://github.com/can4hou6joeng4/boss-agent-cli | `1.20.0` (`4c991b77086a203173bf08a4cb64a23af6514fe6`) | MIT | Isolated `uv-tools` Boss直聘 CLI & MCP (`bin\boss.exe`, `bin\boss-mcp.exe`). |
| L4 | **xiaohongshu-cli** (`xhs`) | https://github.com/jackwener/xiaohongshu-cli | `0.6.4` | Apache-2.0 | Isolated `uv-tools` Xiaohongshu search/read/comments CLI (`bin\xhs.exe`). |

## 3. Summary of Local Windows Adaptations

1. **Cross-platform Bounded Subprocess (`core/subproc.py` & `agent_reach/reading/_subproc.py`)**: Replaced POSIX-only `os.killpg` and pipe `selectors.DefaultSelector` with Windows Job Objects (`CREATE_NEW_PROCESS_GROUP` + `AssignProcessToJobObject` + `TerminateJobObject`) and daemon reader threads for bounded timeouts and output byte caps.
2. **Unified Network & Credential Guard (`core/net_guard.py`)**: Enforces public HTTP(S) schemes, blocks loopback/RFC1918/CGNAT/link-local/metadata/obfuscated IPv4 literals and redirect hops, and scrubs embedded credentials/bearer/GitHub tokens.
3. **File Locking (`core/locking.py` & `agent_reach/reading/state.py`)**: Replaced `fcntl.flock` with `msvcrt.locking` on Windows + retry-safe `os.replace`, while preserving `XDG_STATE_HOME` precedence before `AGENT_REACH_STATE_DIR` for isolated testing.
4. **Windows Entrypoint Discovery (`core/env.py` & `.cmd` wrappers)**: Resolves Windows `curl.exe` Schannel, `node.exe` + JS module entrypoints (`anymd.js`, `mcporter/dist/cli.js`, `opencli/dist/src/main.js`), `yt-dlp.exe`, Chrome/Edge, and `fingerprint-chromium` without relying on `.ps1` shims blocked by PowerShell ExecutionPolicy.
5. **Direct-Script `sys.path` Ordering & Security Hardening**: Cleans script directory shadowing in `crawl.py`, `mcp_server.py`, `browser_layer.py`, `audit_one.py`, and `gh_recon.py`; locks `redirect_stdout` in `crawl/mcp_server.py`; enforces URL/flag validation in `cmd_media` & `cmd_doc`.
6. **Authenticated & On-Demand Browser Wrappers (`scripts/twitter_wrapper.py` & `scripts/opencli_wrapper.py`)**: Injects saved X credentials when absent (`twitter.cmd`) and auto-launches Chrome `Default` via exact executable-path Win32 PID filtering (`QueryFullProcessImageNameW`) only for `cli-manifest.json` browser-required commands (`opencli`, `zhihu`, `weibo`, `douyin`, `tiktok`), keeping pre-existing desktop Chrome untouched while cleanly closing hidden-desktop launches on exit.
7. **v3.0 Detachable Microkernel & Governance (`wsc/`, `modules.toml`, `tach.toml`, `provenance.json`)**: Uses `pluggy 1.7.0` (MIT), `primp 2.0.1` (MIT), and `browserforge 1.2.4` (Apache-2.0) alongside existing Rust/C wheels (`wreq 0.13.0`, `curl_cffi 0.17.0`, `selectolax 1.0.2`, `html-to-markdown 3.23.5`, `sqlite-vec 0.1.9`, `usearch 2.26.6`, `warcio 1.8.2`) inside 10 isolated `<=250 LOC` capsules verified by `wsc.governance.boundary_guard` and `wsc.governance.supply_chain_gate`.
