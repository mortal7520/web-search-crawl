# WebSearchCrawl V2 (Phases 5–8) Implementation Plan

> **For agentic workers:** Follow TDD (`test-driven-development`) and `verification-before-completion` strictly on every task. All external URLs/versions/licenses come from `docs/DEEP-ARCHITECTURE-RFC-V2.md` and local host benchmarks run on `2026-12-02`.

**Goal:** Deliver >=50% true NTFS physical disk reduction (`10,294.6 MiB -> <= 5,147.3 MiB`), 85x–1,000x+ local pipeline speedup (Go `1.27.4` CLI + warm daemon + 10 prebuilt Rust/C wheels + `pdf_oxide` + `sqlite-vec`/`usearch` + RTX 5070 Ti `llama.cpp Vulkan`), strict commercial License Firewall, and 4 frontier 2026 capabilities (`warcio` replay, GBNF `/extract`, zero-token `Watch + Diff`, 3-table SQLite PPR GraphRAG + unified `2025-11-25` Streamable HTTP MCP) with ZERO missing features or regressions (`43/43` selftest, `9/9` adversarial, `82+` unit tests, `771`/`791` agent-reach tests).

**Architecture:** A single lazy-started idle-reaped warm daemon (`daemon/server.py`, `127.0.0.1` loopback HTTP/1.1 Keep-Alive `0.113 ms` RTT with NTFS-ACL per-user Bearer token, chosen after local benchmark proved Windows CPython `3.12.10` lacks `socket.AF_UNIX`) fronted by a compiled `2.2 MiB` Go `1.27.4` thin CLI (`wsc.exe`), backed by prebuilt `--only-binary=:all:` Rust/C compute wheels, SQLite WAL + FTS5 + `sqlite-vec`/`usearch` + 3-table PPR graph, and a `36.33 MiB` `llama.cpp b12921 win-vulkan-x64` RTX 5070 Ti GPU sidecar.

```mermaid
flowchart TD
    CLI["Go 1.27.4 CLI (wsc.exe)"] -->|"127.0.0.1 Keep-Alive + Bearer"| DAEMON["Warm Daemon + MCP 2025-11-25"]
    DAEMON --> COMPUTE["Rust Wheels: wreq / selectolax / html-to-markdown / xxhash / rensa / orjson"]
    DAEMON --> DOCS["pdf_oxide -> xberg -> Warm docling-serve + whisper.cpp"]
    DAEMON --> STORE["SQLite WAL + FTS5 + sqlite-vec / usearch + 3-Table PPR"]
    DAEMON --> FRONTIER["warcio Replay + GBNF /extract + Watch+Diff + /ui"]
    STORE & FRONTIER --> GPU["llama.cpp win-vulkan-x64 on RTX 5070 Ti"]
```

**Tech Stack:** Go `1.27.4`, Python `3.12.10`, SQLite WAL/FTS5, `sqlite-vec 0.1.9`, `usearch 2.26.6`, `pdf-oxide 0.3.78`, `xberg 1.5.5`, `wreq 0.13.0`, `impit 0.15.3`, `html-to-markdown 3.23.5+`, `selectolax 1.0.2`, `xxhash 3.8.2`, `rensa 0.6.0`, `simsimd 6.5.16`, `orjson 3.13.0`, `msgspec 0.23.0`, `warcio 1.8.2`, `llama.cpp b12921 win-vulkan-x64`, Windows `compact.exe` WOF.

**Spec:** [`docs/DEEP-ARCHITECTURE-RFC-V2.md`](<file:///D:/workspace/web-search-crawl/docs/DEEP-ARCHITECTURE-RFC-V2.md>)

## Global Constraints
- Windows 11 x64 (`i9-13900HX`, RTX 5070 Ti `12,227 MiB`, Driver `572.84`, Vulkan `1.4.303`, zero MSVC/Rust compiler, zero system CUDA/cuDNN in PATH).
- Zero feature removal: all 59 `agent-reach` platforms, all 10 `crawl-kit` MCP tools, all 7 `agent-reach` MCP tools, and all browser engines (`CloakBrowser`, `fingerprint-chromium`, `Patchright`, `Camoufox`, `pydoll`, `zendriver`, `cdp`) must remain functional and pass `selftest_all.py` (`43/43`) and `adversarial_verify.py` (`9/9`).
- True physical disk measurement MUST combine `os.lstat()` `(st_dev, st_ino)` hardlink deduplication with Win32 `GetCompressedFileSizeW` actual allocated bytes; target `<= 5,147.3 MiB`.
- WOF `compact.exe` MUST NEVER touch `state/`, `work/`, `memory/`, `logs/`, `.db`/`.db-wal`/`.db-shm`, `.lance`, `browser-layer/profiles/`, `geoip/`, `cache/docling/`, `cache/flashrank/`.
- License Firewall: new dependencies MUST be `MIT`/`Apache-2.0`/`BSD` (with `orjson` `MPL-2.0` noted); reject `pymupdf/pymupdf4llm`, `firecrawl`, `rnet`, `Marker` weights, `MinerU`, `ReaderLM-v2`, `jina-reranker-v2/v3`, `NuExtract-2.0-4B`. Existing legacy `zendriver` stays isolated/opt-in so `selftest_all` stays green.
- Never weaken or bypass OS security controls (do not mutate Windows Defender policies; report measured cold vs warm timings honestly).

## Review Focus
1. Windows `os.scandir` `DirEntry.stat()` returns `st_ino == 0` -> `slim_and_compact.py` MUST call `os.lstat()` + `GetCompressedFileSizeW` and unit-test real NTFS hardlinks.
2. Pruning Playwright bundled Chromium could break `crawl4ai` or `scrapling` -> both MUST reuse system Chrome / `fingerprint-chromium` (`chrome_channel="chrome"` / `real_chrome=True`) and be verified live before deleting `chromium-1248`.
3. `Qwen3-Reranker-0.6B` returns `~4.5e-23` scores without `--reranking --pooling rank --embedding` -> `gpu/llama_sidecar.py` MUST enforce those flags and verify in unit tests.
4. `warcio` Issue `#74` (wrong digest under transfer-encoding) & `#128` (non-ASCII headers) -> `crawl/warc_store.py` MUST digest post-decompression payloads and sanitize headers, pinned by unit tests.
5. Streamable HTTP MCP DNS-rebinding & `#3394` duplicate retry mutations -> `daemon/mcp_http.py` MUST reject non-localhost `Origin` with `HTTP 403` and deduplicate `SEP-1686` task calls by idempotency key.

---

### Task 1 (Phase 5A): Physical Footprint Halving & License Firewall
- **Files:** Create `scripts/slim_and_compact.py`, `scripts/license_audit.py`, `tests/test_v2_slim_and_license.py`; Modify `crawl/engines/c4ai_engine.py`, `crawl/engines/scrapling_engine.py`, `core/env.py`, `scripts/install_wrappers.py`.
- **Verification:** `pytest tests/test_v2_slim_and_license.py -v`, live `crawl_engine_c4ai` & `stealth_scrapling` test, `slim_and_compact.py --apply`, `license_audit.py --strict`, confirm physical size drops significantly en route to `<= 5,147.3 MiB`.

### Task 2 (Phase 5B-1): Shared SQLite Helper, Warm Daemon & Go `1.27.4` Thin CLI
- **Files:** Create `core/sqlite_util.py`, `daemon/__init__.py`, `daemon/ipc.py`, `daemon/server.py`, `daemon/cli-go/go.mod`, `daemon/cli-go/main.go`, `tests/test_v2_daemon_and_cli.py`.
- **Verification:** `go build -ldflags="-s -w"` -> `D:\Apps\WebSearchCrawl\bin\wsc.exe`, `pytest tests/test_v2_daemon_and_cli.py -v`, verify `<10 ms` warm Go CLI + daemon roundtrip & auth/Origin guards.

### Task 3 (Phase 5B-2): 10 Rust/C Wheels & Hot-Path Compute Upgrades
- **Files:** Modify `crawl/cond_cache.py`, `crawl/models.py`, `crawl/engines/http_engine.py`, `core/envelope.py`, `search/agent-reach/agent_reach/reading/dedup.py`; Create `tests/test_v2_rust_compute.py`.
- **Verification:** Install binary wheels via `uv pip install --only-binary=:all:`, `pytest tests/test_v2_rust_compute.py -v`, `evals/run_evals.py --json` (`mean_extraction_f1 == 1.0`, `mean_boilerplate_ratio == 0.0`).

### Task 4 (Phase 6): `sqlite-vec`/`usearch` Migration + RTX 5070 Ti `llama.cpp Vulkan` Sidecar
- **Files:** Create `gpu/__init__.py`, `gpu/llama_sidecar.py`, `tests/test_v2_memory_and_gpu.py`; Modify `memory/store.py`, `search/agent-reach/agent_reach/reading/rerank.py`, `crawl/crawl.py`, `evals/run_evals.py`.
- **Verification:** Download `llama-b12921-bin-win-vulkan-x64.zip` (`36.33 MiB`) -> `D:\Apps\WebSearchCrawl\bin\llama\`, uninstall `lancedb`+`pyarrow`, verify `llama-server.exe --list-devices` detects RTX 5070 Ti Vulkan, `pytest tests/test_v2_memory_and_gpu.py -v`, `evals/run_evals.py --json`.

### Task 5 (Phase 7): High-Speed Permissive Doc Pipeline (`pdf_oxide` -> `xberg` -> Warm `docling-serve`) & Multimodal Audio/Vision
- **Files:** Modify `crawl/doc_pipeline.py`, `crawl/docling_worker.py`, `crawl/crawl.py`; Create `media/__init__.py`, `media/transcribe.py`, `tests/test_v2_doc_and_media.py`.
- **Verification:** `pytest tests/test_v2_doc_and_media.py -v` including real generated digital PDF parsed by `pdf_oxide` in `<50 ms`, `xberg` Office/HTML extraction, scanned-PDF escalation, and warm `docling_worker` HTTP singleton.

### Task 6 (Phase 8): 4 Frontier 2026 Capabilities & Unified `2025-11-25` Streamable HTTP MCP
- **Files:** Create `crawl/warc_store.py`, `extract/__init__.py`, `extract/engine.py`, `watch/__init__.py`, `watch/engine.py`, `memory/graph.py`, `daemon/mcp_http.py`, `tests/test_v2_frontier_capabilities.py`; Modify `memory/store.py`, `search/agent-reach/agent_reach/reading/deep_loop.py`, `crawl/crawl.py`, `crawl/mcp_server.py`, `daemon/server.py`.
- **Verification:** `pytest tests/test_v2_frontier_capabilities.py -v` verifying WARC `#74`/`#128` + offline replay, `/extract` cached schema + drift invalidation + GBNF compiler, Watch `304`/0-token + diff + RSS, 3-table PPR multi-hop + CTE fallback, MCP `2025-11-25` `Origin 403` + `structuredContent` + `SEP-1686` `tasks` + `/ui`.

### Task 7: Final Compact Pass, Real Speed/Footprint Benchmarks, Docs Sync & Full Adversarial Verification
- **Files:** Modify `README.md`, `ARCHITECTURE.md`, `UPSTREAM-REUSE.md`, `docs/DEEP-ARCHITECTURE-RFC-V2.md`, `skill/SKILL.md`, `scripts/sync_mcp_and_skills.py`; Create `scripts/bench_v2_verify.py`.
- **Verification:** Run `slim_and_compact.py --apply` (confirm final physical size **`<= 5,147.3 MiB`**), `bench_v2_verify.py`, `license_audit.py --strict`, `pytest tests -v`, `agent-reach` pytest, `evals/run_evals.py --json`, `scripts/doctor.py`, `scripts/sync_mcp_and_skills.py`, `scripts/adversarial_verify.py` (alone: `9/9`), `scripts/selftest_all.py` (alone: `43/43`), `collab_evidence(action="quality_audit", strict=true)`.
