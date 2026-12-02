# Windows Native Web Search, Crawl & Anti-Detect Browser Stack

Complete Windows-native 5-layer web intelligence, multi-platform search, extraction, anti-detect browser automation, and GitHub research platform.

## Architecture & Directory Layout

- **Source & Tests** (`D:\workspace\web-search-crawl\`):
  - `core/` (Layer 0) — Windows Job-Object subprocess runner (`subproc.py`), SSRF/redirect/credential guard (`net_guard.py`), `msvcrt` lock (`locking.py`), UTF-8 stdio/path discovery (`env.py`), `orjson`-accelerated JSON envelopes (`envelope.py`), shared SQLite WAL helper (`sqlite_util.py`).
  - `daemon/` & `gpu/` (V2 Control & GPU Planes) — Lazy-started idle-reaped warm resident daemon (`daemon/server.py`, `127.0.0.1` Keep-Alive + Bearer + `Origin 403`), unified `2025-11-25` Streamable HTTP MCP + `SEP-1686` durable `tasks` + `/ui` explorer (`daemon/mcp_http.py`), Go `1.27.4` native thin CLI (`daemon/cli-go/` -> `bin/wsc.exe`), and zero-PyTorch `llama.cpp b12921 win-vulkan-x64` RTX 5070 Ti sidecar (`gpu/llama_sidecar.py`).
  - `search/agent-reach/` (Layer 1) — Windows-ported Agent-Reach (`1.5.0` + `v1.6.1` fixes, 59 platforms including `huggingface`, `bing-cn`, `pubmed`, `wikidata`, concurrent Convex Fusion `search_all`, optional `.env` Tier-0 APIs + `exa` + parallel race fallback `open-websearch`/`ddgs`/`bing-cn` -> `searxng` + automatic local CLI [`twitter-cli`, `xhs-cli`, `bili-cli`] & read-only `opencli` site fallback excluding LinkedIn + `cache_ttl=120`, Rust `rensa`/SimHash `dedup`, optional `llama.cpp` Vulkan / `FlashRank` rerank, 7-tool MCP server).
  - `crawl/`, `memory/`, `extract/`, `watch/`, `media/` (Layer 2 + V2 Frontier) — `crawl-kit` unified extraction & SQLite WAL resumable crawl pipeline (`http` [`wreq`/`impit`/`curl_cffi`], `pool`, `scrapling`, `stealth`, `c4ai`, `browser`, `pw`, optional `obscura`), `selectolax.lexbor` + Rust `html-to-markdown` + `trafilatura`, `xxhash` `XXH3` + byte-histogram `simhash64`, `pdf_oxide 0.3.78` -> `xberg 1.5.5` -> `anymd`/`markitdown` -> warm `docling_worker`, SQLite WAL+FTS5 + tiered `sqlite-vec 0.1.9`/`usearch 2.26.6` + 3-table PPR knowledge graph (`memory/graph.py`), ISO 28500 `.warc.gz` offline replay (`crawl/warc_store.py`), two-tier CSS-cache/GBNF `/extract` (`extract/engine.py`), zero-token `Watch + Diff` (`watch/engine.py`), `whisper.cpp` ASR router (`media/transcribe.py`), and 10-tool MCP server.
  - `browser/` (Layer 3) — Anti-detect browser stack (`best` = `cloakbrowser` 0.7.3 primary -> Windows `fingerprint-chromium` 150 + `patchright` 1.64.4 fallback + Windows font consistency, `camoufox`, `pydoll`, `zendriver`, `cdp`, `http_tls_probe`).
  - `recon/` (Layer 4) — Quota-aware 3-channel GitHub research (`gh_recon.py`) and read-only CLI bridges (`social_bridge.py` -> `mcporter`, `opencli`, `twitter-cli`, `openserp`).
  - `skill/` & `scripts/` (Layer 5) — Unified `web-search-crawl` skill (`SKILL.md` + 11 reference guides), wrapper installer, cross-client MCP/Skill/PATH sync, unified doctor, self-test suite, and adversarial verifier.
- **Isolated Runtime** (`D:\Apps\WebSearchCrawl\`):
  - `venv/` — Python 3.12.10 `uv` environment (`D:` only).
  - `bin/` — 24 `.cmd` wrappers (`cloakbrowser.cmd`, `linkedin-login.cmd`, `github-mcp.cmd`, `context7.cmd`, `deepwiki-mcp.cmd`, `zhihu.cmd`, `weibo.cmd`, `douyin.cmd`, `tiktok.cmd`, `defuddle.cmd`, `open-websearch.cmd`, `agent-browser.cmd`, auto-authenticated `twitter.cmd`, etc.) + `8` native/tool executables (`wsc.exe`, `github-mcp-server.exe`, `openserp.exe`, `pinchtab.exe`, isolated `uv-tools/` shims `ddgs.exe`, `bili.exe`, `boss.exe`, `xhs.exe`) = `32` tools added cleanly to Windows User `PATH`.
  - `browsers/` — CloakBrowser primary binary & owner-only `license.key`, Playwright/Patchright Chromium, and Windows `fingerprint-chromium` 150 fallback binary.
  - `node-tools/`, `config/`, `state/`, `cache/`, `logs/`, `work/`, `backups/` — Isolated runtime artifacts and config backups (`config/` holds `mcporter.json` with 7 servers `exa`, `open-websearch`, `linkedin`, `deepwiki`, `context7`, `grep_app`, `jina`, plus `pinchtab.json` & optional `.env`; private cookies reside under `~/.agent-reach/` & `~/.xiaohongshu-cli/`; never read, print, or expose secrets).

## Quickstart

```powershell
# Unified health check
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\doctor.py

# CLI wrappers (available in any new shell via D:\Apps\WebSearchCrawl\bin)
agent-reach.cmd search all "agentic browser automation" --rerank --limit 5
agent-reach.cmd search huggingface "qwen" --limit 5
crawl.cmd fetch https://example.com/ --engine auto
crawl.cmd doc .\report.pdf --backend auto
browser-layer.cmd audit --engine best --headless --url https://example.com --json
twitter.cmd status --json
xhs.exe search "Python" --json
bili.exe search "Python" --max 3
douyin.cmd whoami
douyin.cmd search "AI" --limit 5
zhihu.cmd hot -f json
weibo.cmd hot -f json
tiktok.cmd explore -f json
ddgs.exe text -q "Model Context Protocol" -m 5
defuddle.cmd parse https://example.com --md --json
open-websearch.cmd search "Model Context Protocol" --limit 3 --json
agent-browser.cmd open https://example.com && agent-browser.cmd snapshot -i
pinchtab.exe --version
gh-recon.cmd doctor
openserp.exe --help
```

## Client Integration (AGY / Codex / Claude Code)

Run idempotently after changes:

```powershell
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\sync_mcp_and_skills.py
```

Registers five stdio MCP servers (`agent-reach` with 7 tools, `crawl-kit` with 10 tools, `github` with 28 read-only tools, `context7` with 2 live-docs tools, and `deepwiki` with 3 repo-wiki tools), syncs the `web-search-crawl` skill across Windows + WSL (`~/.claude/skills/`, `~/.codex/skills/`), and idempotently wires default-first global routing rules across all 7 agent surfaces:
- Antigravity (`~/.gemini/config/mcp_config.json`, always-on plugin `~/.gemini/config/plugins/web-search-crawl-default/`, enabled in `config.json`, skill mirror)
- Windows Codex (`~/.codex/config.toml`, `~/.codex/AGENTS.md`, skill mirror)
- Windows Claude Code (`~/.claude.json`, `~/.claude/CLAUDE.md`, skill mirror)
- Shared Workspace (`D:\workspace\AGENTS.md`)
- WSL DSH / Claude / Codex (`~/.dsh/AGENTS.md`, `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md` via `\\wsl.localhost\<distro>\home\<wsl-user>\`, dynamically detected via `core.env.wsl_user()` or overridden via `WSC_WSL_DISTRO` / `WSC_WSL_USER`)

## V2 Highlights & Verified Benchmarks

Measured on Windows 11 x64 (`scripts/bench_v2_verify.py`, `scripts/slim_and_compact.py`, `scripts/license_audit.py --strict`):

- **Physical NTFS Footprint (`-61.24%`)**: Reduced from `10,287.45 MiB` to `3,986.97 MiB` via `lancedb`+`pyarrow` removal (`-362.6 MB`), redundant cache pruning, NTFS junction relocation of `Camoufox` (`C: -> D:`), and WOF (`compact /c /exe:lzx|xpress16k`) with strict exclusions on SQLite WAL/SHM, `.mmdb`, `.onnx`/`.safetensors`, and live browser profiles.
- **Hot-Path Native Acceleration**:
  - `pdf_oxide` digital PDF extraction: `0.308 ms` (`32,467.5x` vs cold Docling)
  - `warcio` ISO 28500 offline replay: `0.264 ms`
  - `xxhash` `XXH3` content fingerprint: `0.00782 ms` (`1,126x`)
  - Go `wsc.exe` thin CLI warm `--help`: `5.49 ms` (`30.9x`); `127.0.0.1` Go-Python Keep-Alive RTT: `113.22 µs`
  - Warm daemon dispatch: `15.778 ms` (`119.2x` vs heavy Python cold import)
  - `selectolax.lexbor` + Rust `html-to-markdown`: `0.325 ms` (`13.6x`)
  - Tiered vector backends (`usearch` `54.3 ms` / `sqlite-vec` `140.2 ms` import; `8.2x–21.3x` faster than legacy LanceDB/PyArrow)
- **Zero-PyTorch Vulkan GPU Sidecar**: `gpu/llama_sidecar.py` orchestrates `llama.cpp` `win-vulkan-x64` (`b12921`) with auto-detected RTX/Vulkan acceleration for local embeddings, reranking, and GBNF grammar-constrained JSON extraction without shipping multi-GB CUDA/PyTorch toolchains.
- **2026 Frontier Capabilities**: ISO 28500 `.warc.gz` archival & replay (`crawl warc`), two-tier CSS-cache/GBNF structured extraction (`crawl extract`), zero-token `Watch + Diff` (`crawl watch`), 3-table PPR Knowledge Graph (`crawl graph`), and unified `2025-11-25` Streamable HTTP MCP + `SEP-1686` durable `tasks` + `/ui` explorer (`daemon/mcp_http.py`).
- **License & Security Firewall**: `scripts/license_audit.py --strict` enforces zero GPL/AGPL/SSPL runtime packages (`222` audited, `0` blocked); see [`SECURITY.md`](SECURITY.md) and [`LICENSE`](LICENSE).

## Optional Notes

- **CloakBrowser (`cloakbrowser`)**: Active primary browser engine for `best` and `smart` (Free tier supports 1 concurrent session and automatically falls back to `fingerprint-chromium` under concurrency); managed via `cloakbrowser.cmd` with signed binary and owner-only `license.key` stored under `D:\Apps\WebSearchCrawl\browsers\cloakbrowser`.
- **WSL Cookie Privacy**: WSL private cookies and secrets are never imported automatically.
- **Native Windows Symlinks vs WSL POSIX Parity**: Full POSIX semantics (18 symlink tests, FIFO, POSIX shebang, `0o600` POSIX modes) run end-to-end with 0 skips via the WSL test venv (`~/.cache/wsc-wsl-venv`). Optionally, enabling Windows Developer Mode allows unprivileged native Windows symlinks too.

## Verification

```powershell
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe -m pytest D:\workspace\web-search-crawl\tests -v
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe -m pytest D:\workspace\web-search-crawl\search\agent-reach\tests -rs -q --tb=short
wsl.exe -d Ubuntu-24.04 -u <wsl-user> --exec env PYTHONPATH=/mnt/d/workspace/web-search-crawl/search/agent-reach ~/.cache/wsc-wsl-venv/bin/python -m pytest /mnt/d/workspace/web-search-crawl/search/agent-reach/tests -o cache_dir=/tmp/wsc-pytest-cache -rs -q --tb=short
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\selftest_all.py   # 43 end-to-end checks
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\adversarial_verify.py
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\license_audit.py --strict
```

## Upstream Reuse & Provenance (Isolated under `D:\Apps\WebSearchCrawl\`)

| Component | Upstream / Package | Version | License | Role & Local Adaptation |
| --- | --- | --- | --- | --- |
| `ddgs.exe` | `https://github.com/deedy5/ddgs` | `9.16.1` | MIT | Keyless metasearch CLI; installed via isolated `uv tool` (`D:\Apps\WebSearchCrawl\uv-tools`, shim in `bin/`) |
| `defuddle.cmd` | `https://github.com/kepano/defuddle` | `0.19.13` | MIT | Article HTML-to-Markdown parser; installed in `node-tools/`, wrapped via `defuddle.cmd` |
| `open-websearch.cmd` & MCP | `open-websearch` (`https://github.com/Aas-ee/open-webSearch`) | `2.2.0` | Apache-2.0 | Keyless multi-engine search & fetch; wrapped via `open-websearch.cmd` and registered in `mcporter.json` (`MODE=stdio`) |
| `agent-browser.cmd` | `https://github.com/vercel-labs/agent-browser` | `0.45.0` | Apache-2.0 | Fast AI browser automation CLI + `@agent-browser/cli-win32-x64-msvc`; wrapped via `agent-browser.cmd` |
| `pinchtab.exe` | `https://github.com/pinchtab/pinchtab` | `v0.15.2` | MIT | Go browser bridge/accessibility server (`pinchtab-windows-amd64.exe`, SHA-256 verified) |
| `zhihu.cmd`, `weibo.cmd`, `douyin.cmd`, `tiktok.cmd`, `opencli.cmd` | `https://github.com/jackwener/opencli` | `2.0.3` | Apache-2.0 | 171 built-in site adapters reusing Chrome `Default` via `scripts/opencli_wrapper.py` (auto-launches Chrome on demand for browser-backed commands; configurable via `WSC_OPENCLI_AUTO_LAUNCH` / `WSC_OPENCLI_CLOSE_BROWSER`) + catalog in [`skill/references/opencli-sites.md`](skill/references/opencli-sites.md) |
| `github-mcp-server.exe` & `github-mcp.cmd` | `https://github.com/github/github-mcp-server` | `v2.3.0` | MIT | Official Go GitHub MCP binary (zip SHA-256 `15b65817...`; exe SHA-256 `69f1ad36...`) wrapped in read-only mode with in-memory `gh` token injection via `scripts/github_mcp_wrapper.py` |
| `context7.cmd` & MCP | `https://github.com/upstash/context7` (`@upstash/context7-mcp`) | `4.9.1` | MIT | Live library & SDK documentation MCP server installed under `D:\Apps\WebSearchCrawl\node-tools` |
| `deepwiki-mcp.cmd` & `deepwiki` MCP | `https://mcp.deepwiki.com/mcp` | Remote HTTPS MCP | Service SaaS | Repo wiki & architecture Q&A bridged over stdio with SSRF validation via `scripts/remote_mcp_stdio.py` |
