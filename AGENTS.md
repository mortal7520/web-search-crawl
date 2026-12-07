# WebSearchCrawl v4.2 — Repository Rules

Strictly layered 6-layer OSS-first orchestration shell (`L0 Kernel -> L1 GPU -> L2 Fetch -> L3 Search -> L4 Store/Desktop/Governance -> L5 Surfaces`, enforced by Rust `tach`) over battle-tested open-source engines.

- **Never reinvent the wheel**: delegate HTTP/TLS & RFC caching (`curl_cffi` H2 pool / Rust `wreq` with `DnsOptions.add_resolve` / `hishel` RFC 9111 / `protego` RFC 9309), HTML distillation (`selectolax` + Rust `html-to-markdown` + `trafilatura`), headless stealth (`obscura` Rust / `cf browser-run` / `Crawl4AI` / `Scrapling` / `CloakBrowser` / `Camoufox` / `Ego-Lite` / `PinchTab`), hybrid memory (`LanceDB` native hybrid `RRFReranker` + RTX Vulkan `Qwen3-Embedding`/`Qwen3-Reranker`), local vision (`CuaDriver` UIA + RTX Vulkan `Qwen3-VL-4B`), search (`ddgs` + `openserp` + `mcporter` + `opencli` + Rust `rensa`), WARC (`warcio`), MCP (`mcp` v2 `MCPServer`), and architecture boundaries (Rust `tach`).
- **Declarative Spec vs Status**: edit `modules.toml` for public defaults and `D:\Apps\WebSearchCrawl\local\overlay.toml` for machine-specific opt-ins (`browser_ego`, `browser_cf`, `desktop_cua`); audit receipts write strictly out-of-tree to `D:\Apps\WebSearchCrawl\status\audit_receipt.json`.
- **Mandatory Gates Before Push**:
  ```powershell
  tach check
  tach check-external
  pytest -v
  ```
- **Security**: never bypass SSRF guards (`wsc/kernel/net_guard.py`) or MCP root confinement (`wsc/surfaces/mcp_crawl.py`), never read or print secrets/cookies under `D:\Apps\WebSearchCrawl\config\` or `~/.agent-reach/`, and never bundle GPL/AGPL/EPL/CC-BY-NC dependencies or weights.
