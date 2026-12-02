# Changelog

All notable changes to WebSearchCrawl are documented in this file.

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
