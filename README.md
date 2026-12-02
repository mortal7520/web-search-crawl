<div align="center">

# WebSearchCrawl v2.0

**Windows-native 5-layer AI web search, crawl, anti-detect browser, and local research stack: `-61.24%` physical NTFS footprint (`10,287.45 -> 3,986.97 MiB`), `5.49 ms` Go thin CLI, `15.78 ms` warm daemon dispatch, `0.308 ms` Rust PDF extraction, zero-PyTorch Vulkan GPU sidecar, 59 search platforms, and `2025-11-25` Streamable HTTP MCP.**

[![Version](https://img.shields.io/badge/version-v2.0.0-0ea5e9?style=flat)](https://github.com/mortal7520/web-search-crawl/releases/tag/v2.0.0)
[![Platform](https://img.shields.io/badge/platform-Windows_11_%2B_WSL2-2563eb?style=flat)](./ARCHITECTURE.md)
[![Footprint](https://img.shields.io/badge/NTFS_footprint--61.24%25-10b981?style=flat)](#v2-verified-benchmarks)
[![MCP](https://img.shields.io/badge/MCP-2025--11--25_%2B_5_Stdio-6366f1?style=flat)](#client-integration)
[![License Firewall](https://img.shields.io/badge/license_firewall-222_pkgs_%7C_0_GPL-10b981?style=flat)](#security-and-license-firewall)
[![License: MIT](https://img.shields.io/badge/license-MIT-3b82f6?style=flat)](./LICENSE)

**English** | [简体中文](./README.zh-CN.md) | [Architecture](./ARCHITECTURE.md) | [Upstream Reuse](./UPSTREAM-REUSE.md) | [Security](./SECURITY.md) | [Release v2.0.0](https://github.com/mortal7520/web-search-crawl/releases/tag/v2.0.0)

</div>

---

## Why WebSearchCrawl?

Running AI coding agents (**Antigravity**, **Codex**, **Claude Code**, **WSL DSH**) on Windows exposes four recurring bottlenecks when fetching live web data:

1. **Cold Python startup tax on every tool call**: Launching Python plus heavy ML/vector libraries (`lancedb`, `pyarrow`, `crawl4ai`, `trafilatura`) costs `1.88 s` before a single byte leaves the socket.
2. **Silent WAF blocks and fragmented scrapers**: Plain HTTP requests hit HTTP 200 Cloudflare challenges or empty JS shells, while heavy headless browsers waste seconds on static pages that a TLS-impersonating client handles in milliseconds.
3. **10+ GiB runtime bloat across `C:` and `D:`**: Duplicated Chromium downloads, unpruned build caches, PyTorch document workers, and uncompacted binary toolchains quietly consume over `10 GiB`.
4. **Client drift and secret leakage**: MCP server registrations, skills, PATH wrappers, and platform cookies drift across Windows and WSL clients, inviting accidental plaintext leaks or unsafe SSRF redirects.

**WebSearchCrawl v2.0 addresses all four in one isolated Windows stack (`D:\workspace\web-search-crawl` source + `D:\Apps\WebSearchCrawl` runtime):**

- **Go Thin CLI + Warm Local Daemon** (`daemon/`): Native `wsc.exe` (`Go 1.27.4`) answers local commands in `5.49 ms` and talks over `127.0.0.1` HTTP/1.1 Keep-Alive (`113.22 us` Go-to-Python RTT) to an idle-reaped warm daemon serving `/v1/dispatch`, Streamable HTTP MCP `2025-11-25` (`/mcp`), `SEP-1686` durable `tasks`, and a read-only `/ui` explorer.
- **Rust Compute Wheels + Adaptive Tiered Crawl** (`crawl/`, `search/`): Escalates per domain (`domain_policy.py`) from TLS impersonation (`wreq` / `impit` / `curl_cffi`) through `selectolax.lexbor` + Rust `html-to-markdown` to lazy-warm `Patchright` pool, `CloakBrowser`, `fingerprint-chromium`, or `Camoufox`, with SQLite `ETag`/`304` conditional caching and `XXH3`/`simhash64` deduplication.
- **Physical Footprint Cut by `61.24%`** (`scripts/slim_and_compact.py`): Drops `lancedb` + `pyarrow` (`-362.6 MB`) in favor of `sqlite-vec 0.1.9` + `usearch 2.26.6`, relocates `Camoufox` (`2.58 GiB`) off `C:` via NTFS junction, and applies selective Windows WOF compression (`compact /exe:lzx|xpress16k`) while excluding live SQLite WAL/SHM, `.mmdb`, `.onnx`, and browser profiles.
- **Zero-PyTorch Vulkan GPU Sidecar** (`gpu/llama_sidecar.py`): Runs `llama.cpp` (`b12921 win-vulkan-x64`) directly on RTX/Vulkan GPUs for local embeddings, `--pooling rank` reranking, and GBNF grammar-constrained JSON extraction without multi-GB CUDA or PyTorch toolchains.

---

## V2 Verified Benchmarks

All numbers below were measured on Windows 11 x64 (`Intel i9-13900HX`, `RTX 5070 Ti Laptop GPU`, NVMe) via `scripts/bench_v2_verify.py` and `scripts/slim_and_compact.py`. Hot-path local acceleration is reported separately from network-bound live fetches (which remain physically bounded by WAN RTT and origin TTFB).

### Hot-Path Speed (`scripts/bench_v2_verify.py`)

| Workload | Legacy / Cold Baseline | V2 Measured | Speedup | Scope |
| --- | ---: | ---: | ---: | --- |
| Digital PDF to Markdown (`pdf_oxide`) | Cold `Docling` (`~10,000 ms`) | **`0.308 ms`** | **`32,467.5x`** | Native text PDFs (scanned docs route to `xberg` / warm `docling_worker`) |
| ISO 28500 Offline Replay (`warcio`) | Live network re-fetch | **`0.264 ms`** | Deterministic | Zero-network replay with post-decompression SHA-256 verification |
| Content Fingerprint (`xxhash` `XXH3`) | Pure Python `simhash64` (`8.81 ms`) | **`0.00782 ms`** | **`1,126x`** | Exact change gate (`20 KB` HTML payload) |
| Warm Daemon Dispatch (`/v1/dispatch`) | Heavy Python cold import (`1,881.3 ms`) | **`15.778 ms`** | **`119.2x`** | Localhost Keep-Alive + Bearer auth |
| Go Thin CLI (`wsc.exe --help`) | Python CLI cold `--help` (`169.7 ms`) | **`5.49 ms`** | **`30.9x`** | Native Go binary (`113.22 us` Go-Python loopback RTT) |
| HTML Prune + Markdown (`selectolax` + Rust) | `trafilatura` (`4.42 ms/page`) | **`0.325 ms`** | **`13.6x`** | `selectolax.lexbor` boilerplate prune + `html-to-markdown` |
| Vector Backend Import (`usearch` / `sqlite-vec`) | `lancedb` + `pyarrow` (`1,155.7 ms`) | **`54.3 ms` / `140.2 ms`** | **`8.2x–21.3x`** | Tiered `<50K` `sqlite-vec` / `>=50K` `usearch` HNSW |
| Near-Duplicate Fingerprint (`simhash64`) | Pure Python token loop (`8.81 ms`) | **`1.491 ms`** | **`5.9x`** | Byte-histogram CJK-aware 64-bit SimHash |

### Physical Disk Footprint (`scripts/slim_and_compact.py`)

Measured with `(st_dev, st_ino)` hardlink deduplication plus Win32 `GetCompressedFileSizeW` actual allocated bytes across `D:\Apps\WebSearchCrawl` and `Camoufox`:

| Metric | Before V2 | After V2 | Delta |
| --- | ---: | ---: | ---: |
| Combined physical NTFS allocation | `10,287.45 MiB` | **`3,986.97 MiB`** | **`-6,300.48 MiB` (`-61.24%`)** |
| Vector stack unpacked size (`lancedb`+`pyarrow` -> `sqlite-vec`+`usearch`) | `362.6 MiB` | **`< 2 MiB`** | **`-360+ MiB`** |
| `C:` drive `Camoufox` allocation | `2,584.5 MiB` | **`0 MiB`** (NTFS junction -> `D:` + `LZX`) | **`-2,584.5 MiB` on `C:`** |

---

## Architecture

```mermaid
flowchart TD
    Hosts["AI Clients: Antigravity / Codex / Claude Code / WSL DSH"]
    CLI["Go Thin CLI: wsc.exe (5.49 ms)"]
    MCP["5 Stdio MCP Servers + Streamable HTTP /mcp (2025-11-25)"]
    Daemon["Warm Local Daemon (127.0.0.1 Keep-Alive + Bearer + Origin 403 + /ui)"]

    Hosts --> MCP
    Hosts --> CLI
    CLI -->|"113 us loopback RTT"| Daemon
    MCP --> Daemon

    subgraph L1["Layer 1: Multi-Platform Search (search/agent-reach)"]
        AR["59 Platforms + BanditRouter + Convex Fusion + rensa/SimHash Dedup"]
        FBack["Tier-0 APIs -> Exa -> Open-WebSearch/DDGS/Bing-CN -> Local CLIs & OpenCLI"]
        AR --> FBack
    end

    subgraph L2["Layer 2 & Frontier: Crawl, Docs, Memory, Watch, Graph"]
        Crawl["Adaptive Crawl: domain_policy -> wreq/impit/curl_cffi -> Scrapling/C4AI -> Pool"]
        Docs["Doc Pipeline: pdf_oxide (0.31 ms) -> xberg -> anymd/MarkItDown -> warm Docling"]
        Frontier["WARC (.warc.gz) | Two-Tier /extract (CSS + GBNF) | Watch+Diff | 3-Table PPR Graph"]
        Mem["SQLite WAL + FTS5 (CJK) + sqlite-vec (<50K) / usearch (>=50K)"]
        Crawl --> Frontier
        Docs --> Mem
        Frontier --> Mem
    end

    subgraph L3["Layer 3: Anti-Detect Browsers (browser/)"]
        Browsers["CloakBrowser (primary) -> fingerprint-chromium 150 -> Patchright Pool / Camoufox / pydoll"]
    end

    subgraph GPU["V2 GPU Plane (gpu/)"]
        Llama["llama.cpp b12921 win-vulkan-x64 (Auto Vulkan RTX Detect | Zero PyTorch)"]
    end

    Daemon --> L1
    Daemon --> L2
    Crawl -->|"JS / WAF Escalation"| L3
    Mem -.->|"Optional Local Embed / Rerank / GBNF"| GPU
    Frontier -.->|"Optional GBNF Extract"| GPU
```

### Repository Layout

| Directory | Layer | Responsibility |
| --- | --- | --- |
| [`core/`](./core/) | Layer 0 | Windows Job-Object bounded subprocess runner (`subproc.py`), SSRF/redirect/credential guard (`net_guard.py`), `msvcrt` advisory locks (`locking.py`), UTF-8/WSL path discovery (`env.py`), `orjson` envelopes (`envelope.py`), SQLite WAL helpers (`sqlite_util.py`). |
| [`daemon/`](./daemon/) & [`gpu/`](./gpu/) | Control & GPU Planes | Idle-reaped warm HTTP daemon (`server.py`), unified `2025-11-25` Streamable HTTP MCP + `SEP-1686` tasks + `/ui` (`mcp_http.py`), Go `1.27.4` thin CLI (`cli-go/`), and `llama.cpp` Vulkan sidecar (`gpu/llama_sidecar.py`). |
| [`search/agent-reach/`](./search/agent-reach/) | Layer 1 | 59-platform search/read router, `BanditRouter` (Discounted UCB1), Convex Fusion, `rensa`/SimHash dedup, CPU `FlashRank` / Vulkan rerank, `research` (`schema_version=1|2`), and 7-tool stdio MCP server. |
| [`crawl/`](./crawl/), [`memory/`](./memory/), [`extract/`](./extract/), [`watch/`](./watch/), [`media/`](./media/) | Layer 2 + Frontier | Adaptive crawl pipeline, `ETag`/`304` conditional cache, Best-First `/llms.txt` frontier, 3-tier doc pipeline (`pdf_oxide` -> `xberg` -> warm `docling_worker`), ISO 28500 `.warc.gz` store, CSS-cache/GBNF `/extract`, `Watch + Diff`, tiered `sqlite-vec`/`usearch` + 3-table PPR graph, `whisper.cpp` ASR router, and 10-tool stdio MCP server. |
| [`browser/`](./browser/) | Layer 3 | Anti-detect browser dispatcher (`best` = `CloakBrowser` -> `fingerprint-chromium` fallback), lazy-warm `Patchright` pool (`pool.py`), `Camoufox`, `pydoll`, `cdp`, and Windows font consistency checks. |
| [`recon/`](./recon/) | Layer 4 | Quota-aware 3-channel GitHub research (`gh_recon.py`) and read-only social/CLI bridges (`social_bridge.py` -> `mcporter`, `opencli`, `twitter-cli`, `openserp`). |
| [`telemetry/`](./telemetry/), [`evals/`](./evals/), [`skill/`](./skill/), [`scripts/`](./scripts/) | Layer 5 | SQLite OTel-style span ledger, golden evaluation harness, unified `web-search-crawl` skill + 11 references, wrapper installer, cross-client sync, health doctor, license firewall, and verification suites. |

---

## 2026 Frontier Capabilities

- **ISO 28500 `.warc.gz` Archival & Replay (`crawl/warc_store.py`)**: Archives raw HTTP responses with post-decompression SHA-256 verification and stripped sensitive headers for deterministic `0.264 ms` offline replay and reproducible evals (`crawl warc`).
- **Two-Tier Structured `/extract` (`extract/engine.py`)**: Tier 1 matches cached per-domain CSS selectors at zero LLM cost; Tier 2 falls back to GBNF grammar-constrained JSON extraction via the local Vulkan sidecar or configured LLM endpoint (`crawl extract`).
- **Zero-Token `Watch + Diff` (`watch/engine.py`)**: Combines HTTP `ETag`/`304 Not Modified`, `XXH3` exact hashing, and `simhash64` Hamming-distance gating so unchanged monitored pages consume zero tokens (`crawl watch`).
- **3-Table PPR Knowledge Graph (`memory/graph.py`)**: Stores entities, directed relations, and chunk provenance inside SQLite WAL, running Personalized PageRank and recursive-CTE multi-hop retrieval alongside FTS5 + `sqlite-vec`/`usearch` (`crawl graph`).
- **Unified `2025-11-25` Streamable HTTP MCP (`daemon/mcp_http.py`)**: Exposes unified search/crawl/frontier tools over `/mcp` with `MCP-Protocol-Version: 2025-11-25`, idempotent `SEP-1686` `tasks/create` deduplication, strict `Origin` rejection (`HTTP 403`), and a localhost-only `/ui` explorer.

---

## Quickstart

All mutable runtimes (`venv`, `bin`, `browsers`, `node-tools`, `config`, `state`, `cache`) live under `D:\Apps\WebSearchCrawl\` (override via `WSC_APP_ROOT`), keeping source clean and `C:` untouched.

```powershell
# 1. Verify all 5 layers, 59 search platforms, browsers, and client integrations
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\doctor.py

# 2. Fast Go thin CLI & warm daemon (available on User PATH via D:\Apps\WebSearchCrawl\bin)
wsc.exe --help
wsc.exe ping

# 3. Multi-platform search with rerank & deduplication
agent-reach.cmd search all "agentic browser automation" --rerank --limit 5
agent-reach.cmd search huggingface "qwen" --limit 5

# 4. Adaptive web fetch, digital PDF fast path, and frontier commands
crawl.cmd fetch https://example.com/ --engine auto
crawl.cmd doc .\report.pdf --backend auto
crawl.cmd memory search "vector indexing" --limit 5
crawl.cmd watch list

# 5. Anti-detect browser audit & specialized CLIs
browser-layer.cmd audit --engine best --headless --url https://example.com --json
gh-recon.cmd doctor
ddgs.exe text -q "Model Context Protocol" -m 5
defuddle.cmd parse https://example.com --md --json
open-websearch.cmd search "Model Context Protocol" --limit 3 --json
```

### Verification Suite

```powershell
# Unit tests (104 passed)
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe -m pytest D:\workspace\web-search-crawl\tests -v

# Agent-Reach Windows tests & WSL POSIX full-parity tests (0 skipped)
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe -m pytest D:\workspace\web-search-crawl\search\agent-reach\tests -rs -q --tb=short
wsl.exe -d Ubuntu-24.04 -u <wsl-user> --exec env PYTHONPATH=/mnt/d/workspace/web-search-crawl/search/agent-reach ~/.cache/wsc-wsl-venv/bin/python -m pytest /mnt/d/workspace/web-search-crawl/search/agent-reach/tests -o cache_dir=/tmp/wsc-pytest-cache -rs -q --tb=short

# End-to-end (43/43), Adversarial security (9/9), Evals, Benchmarks & License Firewall (222 pkgs / 0 blocked)
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\selftest_all.py
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\adversarial_verify.py
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\evals\run_evals.py --json
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\bench_v2_verify.py
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\license_audit.py --strict
```

---

## Client Integration

Run idempotently after upgrades to sync **5 native stdio MCP servers**, **32 User PATH CLIs**, **5 Windows + WSL skill mirrors**, and **7 default-first routing surfaces** (automatic config backup kept to the 10 latest snapshots):

```powershell
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\sync_mcp_and_skills.py
```

| Surface | Synced Artifacts |
| --- | --- |
| **Antigravity (AGY)** | `~/.gemini/config/mcp_config.json` (5 MCPs), always-on plugin `web-search-crawl-default`, `config.json` enable flag, skill mirror |
| **Windows Codex** | `~/.codex/config.toml` (5 MCPs), `~/.codex/AGENTS.md` sentinel block, skill mirror |
| **Windows Claude Code** | `~/.claude.json` (5 MCPs), `~/.claude/CLAUDE.md` sentinel block, skill mirror |
| **Workspace & WSL2** | `D:\workspace\AGENTS.md`, WSL `~/.dsh/AGENTS.md`, `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, WSL skill mirrors (WSL user auto-detected via `core.env.wsl_user()` or overridden via `WSC_WSL_DISTRO` / `WSC_WSL_USER`) |

**5 Registered Stdio MCP Servers:** `agent-reach` (7 tools), `crawl-kit` (10 tools), `github` (28 read-only tools via `github-mcp-server v2.3.0` with in-memory `gh` token injection), `context7` (2 live SDK docs tools), and `deepwiki` (3 repo wiki tools over SSRF-guarded stdio bridge).

---

## Security and License Firewall

See [`SECURITY.md`](./SECURITY.md) for the full threat model and vulnerability disclosure policy.

- **SSRF & Redirect Guard (`core/net_guard.py`)**: Validates `http`/`https` schemes, blocks loopback, RFC1918, CGNAT, link-local, metadata, IPv4-mapped IPv6, and integer/hex/octal IP literals, and re-checks every redirect hop unless `--private` is explicitly passed.
- **Process & Daemon Hardening (`core/subproc.py`, `daemon/server.py`)**: Child processes run inside Windows Job Objects with wall-clock deadlines and stdout/stderr byte caps; the warm daemon binds strictly to `127.0.0.1`, requires a per-instance `Bearer` token, and rejects cross-origin requests with `HTTP 403` and proper HTTP/1.1 connection cleanup.
- **Zero Secret Leakage**: Runtime secrets (`.env`, `mcporter.json`, `license.key`, cookies) remain strictly outside the repository under isolated runtime directories; WSL cookies are never auto-imported; all error payloads and WARC headers are scrubbed.
- **Automated License Firewall (`scripts/license_audit.py --strict`)**: Enforces permissive runtime dependencies (`MIT`, `Apache-2.0`, `BSD`, `ISC`, `MPL-2.0`, `PSF-2.0`) and blocks GPL/AGPL/SSPL drift (`222` audited, `0` blocked).

---

<details>
<summary>Upstream Reuse & Provenance Highlights (Full Matrix in UPSTREAM-REUSE.md)</summary>

| Component | Upstream | Version | License | Role |
| --- | --- | --- | --- | --- |
| `Agent-Reach` | [Panniantong/Agent-Reach](https://github.com/Panniantong/Agent-Reach) | `1.5.0` + `v1.6.1` fixes | MIT | 59-platform search/read router & 7-tool MCP |
| `pdf_oxide` / `xberg` | [yfedoseev/pdf_oxide](https://github.com/yfedoseev/pdf_oxide) / [xberg-io/xberg](https://github.com/xberg-io/xberg) | `0.3.78` / `1.5.5` | MIT / Apache-2.0 | Sub-ms Rust digital PDF & multi-format document extraction |
| `sqlite-vec` / `USearch` | [asg017/sqlite-vec](https://github.com/asg017/sqlite-vec) / [unum-cloud/USearch](https://github.com/unum-cloud/USearch) | `0.1.9` / `2.26.6` | MIT / Apache-2.0 | Tiered SQLite vector scan (`<50K`) & mmap HNSW (`>=50K`) |
| `selectolax` / `html-to-markdown` | [rushter/selectolax](https://github.com/rushter/selectolax) / [Goldziher/html-to-markdown](https://github.com/Goldziher/html-to-markdown) | `1.0.2` / `3.23.5` | MIT | C Lexbor DOM pruning + Rust Markdown conversion |
| `wreq` / `impit` / `curl_cffi` | [0x676e67/wreq-python](https://github.com/0x676e67/wreq-python) / [apify/impit](https://github.com/apify/impit) / [lexiforest/curl_cffi](https://github.com/lexiforest/curl_cffi) | `0.13.0` / `0.15.3` / `0.17.0` | Apache-2.0 / MIT | Multi-stack TLS JA3/JA4 HTTP impersonation |
| `xxHash` / `rensa` / `warcio` | [Cyan4973/xxHash](https://github.com/Cyan4973/xxHash) / [beowolx/rensa](https://github.com/beowolx/rensa) / [webrecorder/warcio](https://github.com/webrecorder/warcio) | `3.8.2` / `0.6.0` / `1.8.2` | BSD-2 / MIT / Apache-2.0 | `XXH3` hashing, Rust MinHashLSH dedup, ISO 28500 `.warc.gz` |
| `llama.cpp` (`win-vulkan-x64`) | [ggml-org/llama.cpp](https://github.com/ggml-org/llama.cpp) | `b12921` | MIT | Zero-PyTorch Vulkan GPU inference sidecar |
| `CloakBrowser` / `Patchright` / `Camoufox` | [CloakHQ/CloakBrowser](https://github.com/CloakHQ/CloakBrowser) / [patchright-python](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) / [daijro/camoufox](https://github.com/daijro/camoufox) | `0.7.3` / `1.64.4` / `0.5.9` | MIT / Apache-2.0 / MIT (MPL-2.0 bin) | Tiered anti-detect Chromium & Firefox engines |
| `github-mcp-server` / `context7` / `opencli` | [github/github-mcp-server](https://github.com/github/github-mcp-server) / [upstash/context7](https://github.com/upstash/context7) / [jackwener/opencli](https://github.com/jackwener/opencli) | `v2.3.0` / `4.9.1` / `2.0.3` | MIT / MIT / Apache-2.0 | Official Go GitHub MCP, live SDK docs, 171 site adapters |

Full provenance, SHA-256 hashes, and Windows adaptations are documented in [`UPSTREAM-REUSE.md`](./UPSTREAM-REUSE.md).

</details>

## License

Released under the [MIT License](./LICENSE). Third-party components retain their respective permissive upstream licenses documented in [`UPSTREAM-REUSE.md`](./UPSTREAM-REUSE.md).
