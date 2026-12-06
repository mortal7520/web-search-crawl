# WebSearchCrawl v4.0 — Repository Rules

Ultra-thin OSS-first orchestration shell (`~3,800 LOC`, down from `68,906 LOC` in v3) over battle-tested open-source engines.

- **Never reinvent the wheel**: delegate HTTP/TLS (`curl_cffi` H2 pool / Rust `wreq`), HTML distillation (`selectolax` + Rust `html-to-markdown` + `trafilatura`), headless stealth (`obscura` Rust / `cf browser-run` / `Crawl4AI` / `Scrapling` / `Ego-Lite` / `PinchTab`), hybrid memory (`LanceDB` + RTX Vulkan `Qwen3-Embedding`/`Qwen3-Reranker`), local vision (`CuaDriver` + RTX Vulkan `Qwen3-VL-4B`), search (`ddgs` + `openserp` + `mcporter` + `opencli` + Rust `rensa`), WARC (`warcio`), MCP (`mcp` v2 `MCPServer`), and architecture boundaries (Rust `tach`).
- **Declarative Spec vs Status**: edit `modules.toml` for public defaults and `D:\Apps\WebSearchCrawl\local\overlay.toml` for machine-specific opt-ins (`browser_ego`, `browser_cf`, `desktop_cua`); audit receipts write strictly out-of-tree to `D:\Apps\WebSearchCrawl\status\audit_receipt.json`.
- **Mandatory Gates Before Push**:
  ```powershell
  tach check
  tach check-external
  pytest -v
  ```
- **Security**: never bypass SSRF guards (`wsc/net_guard.py`), never read or print secrets/cookies under `D:\Apps\WebSearchCrawl\config\` or `~/.agent-reach/`, and never bundle GPL/AGPL/EPL/CC-BY-NC dependencies or weights.
