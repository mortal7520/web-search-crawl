# WebSearchCrawl v3.0 Engineering Specification (OpenSpec)

## 1. Goal & Scope
Maintain the detachable microkernel and existing CLI and MCP interfaces. The twelve capabilities below have independent acceptance criteria. Report measured performance for the workload and baseline actually tested. End-to-end crawl measurements and local operation timings are recorded in `ARCHITECTURE.md`.

## 2. Non-Goals
- Do NOT introduce MSVC/Rust/C++ build toolchains or PyTorch runtime bloat (`--only-binary=:all:` wheels only; physical footprint stays `< 4.5 GiB`).
- Do NOT break existing 10 `crawl-kit` or 7 `agent-reach` MCP tool signatures when `WSC_MCP_PROFILE` is unset (`full` backward-compatible default; `core` / `standard` opt-in profiles).
- Do NOT commit personal cookies, credentials, or private host bindings into `D:\workspace\web-search-crawl` (all private extensions reside strictly under `D:\Apps\WebSearchCrawl\local\`).
- Never bypass CAPTCHAs, access controls, or `Content-Signal: use=immediate` / IETF `Content-Usage` retention prohibitions.

## 3. Architectural Invariants & Pass/Fail Gates
1. **Strict 4-Layer DAG (`tach.toml` + `wsc.governance.boundary_guard`)**:
   - Layers: `cli_mcp` -> `orchestrator` -> `slots` -> `contracts`.
   - Zero cross-capsule imports (`wsc.capsules.*` may depend ONLY on `wsc.contracts`, `wsc.slots`, and `core.*` utilities).
   - Every file under `wsc/capsules/` and `wsc/governance/` MUST stay `<= 250` LOC (`0` circular imports, `0` `sys.path` mutations inside `wsc/`).
2. **True Detachability (`modules.toml`)**:
   - Setting `enabled = false` on any capsule in `modules.toml` transitions its status to `DETACHED` with `0` `ImportError`s and automatic fallback routing.
3. **Twelve capability areas**:
   - `#01 TransportPool`: Persistent async `wreq` / `primp` / `PinnedAsyncSession` (`CurlOpt.CONNECT_TO`) + `H2Tracker` 100-stream CAS multiplexing + pooled L1 HTTP reader.
   - `#02 EdgeNegotiator`: `Accept: text/markdown` + RFC 8288 `Link` alternate + sharded `/_llms/*.txt` + Next.js `RSC: 1` Flight negotiation + `Content-Signal` gate.
   - `#03 IdentityCoherence`: Native host Chrome major-version coherence (no `Chrome/141` mismatch) + `BrowserForge` major-locked headers + `Camoufox` / `CloakBrowser` seat routing.
   - `#04 ShadowApiReplay`: Automatic XHR/GraphQL-APQ/RSC parameterized `RouteRecipe` learning & `<100 ms` pure-HTTP replay.
   - `#05 AsyncBrowserPool`: Multi-context concurrent pool + `MutationObserver` + inflight-XHR `150 ms` quiet-window settle + `WebMCP` (`document.modelContext`) + opt-in `lightpanda` slot.
   - `#06 SinglePassDistiller`: Single-pass `LexborHTMLParser` (title + links + JSON-LD/`__NEXT_DATA__`/RSC hydration) + Rust `html-to-markdown` (KaTeX/MathML + callouts) + single `trafilatura(fast=True)` fallback.
   - `#07 NeuroExtractor`: Row-scoped declarative JSON AST (`baseSelector` + `fields` + `"+ tr"`) + WAF-guarded drift breaker + `Scrapling` `<5 ms` zero-token relocation + Tier-B -> Tier-A auto-writeback.
   - `#08 BanditFrontier`: Per-host rate limiting, EMA `AutoThrottle`, an async write-behind WAL bus, exact SimHash queries over completed rows, and contextual Thompson sampling. For distance up to three the active capsule uses four indexed 16-bit bands.
   - `#09 MrlMemoryGraph`: `Qwen3-Embedding-0.6B` MRL slice + L2 norm (`128/256/512d` auto-align) + `Instruct:` query prefix + `$0` AST contextual breadcrumbs + dirty-watermark `usearch` checkpointing + 2-hop ego-subgraph PPR.
   - `#10 HedgedSearchDaemon`: Fixed `WarmDaemon` `page.ok()` serialization + profile-gated MCP (`core=6` / `standard=14` / `full`) + persistent SQLite `XXH3` search cache + intent-pruned hedged federated search.
   - `#11 GovernanceBoundary`: `<250 LOC` capsules + AST `tach.toml` boundary enforcer + deduplicated shared helpers (`arch_health` improvement) + `local/` private overlay.
   - `#12 AuditUpgradeHarness`: Offline `.warc.gz` declarative `ContractCase` runner (`<1.5s`) + 3-bucket `canary` drift classifier + SPDX license allowlist & CycloneDX SBOM gate + `wsc bench ab` shadow A/B runner.
4. **Verification Gate**:
   - `pytest` (core + v3 modular/contract suites + `agent-reach` suite) 100% green.
   - Run `python -m wsc.governance.boundary_guard` and `python -m wsc.governance.supply_chain_gate --strict` from the repository root. Both commands must emit an audit report and exit successfully.
   - `collab_evidence(action="quality_audit", strict=true)` passes + fresh-context cross-family Goldfish review approved.
