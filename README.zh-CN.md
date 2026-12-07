<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./docs/assets/hero-light.svg">
    <img alt="WebSearchCrawl v4.0" src="./docs/assets/hero-dark.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/mortal7520/web-search-crawl/releases/tag/v4.0.0"><img alt="Release v4.0.0" src="https://img.shields.io/badge/release-v4.0.0-0284c7?style=flat"></a>
  <a href="./LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-059669?style=flat"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776ab?style=flat">
  <img alt="Go 1.22+" src="https://img.shields.io/badge/go-1.22%2B-00add8?style=flat">
  <a href="./tach.toml"><img alt="tach enforced" src="https://img.shields.io/badge/boundaries-tach_enforced-18181b?style=flat"></a>
</p>

<p align="center">
  <a href="./README.md">English</a> | <strong>简体中文</strong>
</p>

---

**WebSearchCrawl v4.0** 是一个专为 AI Agent 打造的 **`5,043` 行**（相比 v3 的 `68,906` 行精简 `92.7%`）极简可插拔编排薄壳。它不再手写爬虫、缓存或向量检索轮子，而是深度串联成熟的顶级开源项目，对外提供统一 Go 命令行（`wsc`）、声明式模块开关（[`modules.toml`](./modules.toml)）以及两套官方 MCP 服务（`crawl-kit` 12 个工具与 `agent-reach` 7 个工具）。

旧版 v3 完整归档在标签 [`v3-legacy-archive`](https://github.com/mortal7520/web-search-crawl/releases/tag/v3-legacy-archive)。

## 系统架构

```mermaid
flowchart TD
    Clients["AI Agent (Claude Code, Codex, Antigravity, Cursor) / CLI"] --> Entry["Go 薄壳 CLI (wsc) + 官方 MCPServer (12 + 7 工具) + mcp_proxy.mjs"]
    Entry --> Guard["wsc.net_guard (SSRF / DNS 钉扎 / 跨源去敏感头) + wsc.cache (hishel RFC 9111 + protego RFC 9309)"]
    Guard --> Fast["高速 HTTP 与清洗: curl_cffi H2 连接池, Rust wreq, selectolax (KaTeX), html-to-markdown, trafilatura"]
    Guard --> Crawl["映射、批抓与浏览器: Crawl4AI (AsyncUrlSeeder, MemoryAdaptiveDispatcher), Scrapling (AsyncStealthySession, 网络录制), Obscura, cf browser-run, CloakBrowser, Ego-Lite"]
    Guard --> Search["多引擎联邦搜索: ddgs, mcporter, openserp, opencli, Rust rensa 去重, FlashRank / Qwen3-Reranker"]
    Fast --> Store["存储与本地 GPU: LanceDB 原生混合检索 (RRFReranker + 中文 FTS + BTree) + Vulkan llama.cpp (Qwen3 向量/重排/视觉) + warcio"]
    Crawl --> Store
    Search --> Store
    Entry --> Gov["架构与合规门禁: 官方 Rust tach (check + check-external) + SPDX 许可证防火墙"]
```

## 本机实测数据

以下数据均在 Windows 11（NVIDIA RTX 5070 Ti Laptop GPU 12 GB Vulkan、Python 3.12、`wsc` v4.0.0）实机测得：

| 场景 | 底层开源引擎 | 实测结果 |
| :--- | :--- | :--- |
| RFC 9111 HTTP 缓存命中 | `curl_cffi` H2 -> `hishel` 2.1 SQLite | 首次 `695.0 ms` -> 缓存命中 **`1.5 ms`**（提速 `463x`） |
| Rust HTTP/2+3 与原生无头 | `wreq` 0.13 / `Obscura` v0.2.8 | `679 ms`（`wreq`） / `1,312 ms`（`obscura`） |
| 零本机内存边缘渲染 | Cloudflare `cf browser-run` | `3,662 ms`，本机内存占用 **`0 MB`** |
| 零浏览器站点 URL 映射 | `Crawl4AI` `AsyncUrlSeeder`（`sitemap`） | `docs.lancedb.com` 发现 `8` 条 URL 耗时 `6.2 s` |
| 限内存并发批抓 | `Crawl4AI` `MemoryAdaptiveDispatcher` | 2 站流式并发返回 `[200, 200]` 耗时 `3.36 s` |
| 多标签隐身浏览器池 | `Scrapling` `AsyncStealthySession(max_pages=2)` | 2 站返回 `[200, 200]` 耗时 `4.99 s`，复用单浏览器 |
| 影子 API 网络抓包 | `Scrapling` `StealthySession(record_requests=True)` | `2.79 s` 捕获 `application/json` 端点 |
| 跨语言混合语义检索 | `LanceDB` 0.42.1 + RTX `Qwen3-Embedding` / `Reranker` | 中文提问命中英文 K8s 文档第 1 名（`score=0.829833`） |
| 本地回环桌面视觉定位 | `CuaDriver` UIA 优先 -> RTX `Qwen3-VL-4B`（`0..1000`） | UIA 实时返回 `4` 窗口（`0` GPU）；视觉定位命中 `conf=0.98` |
| 显存空闲自动回收 | `llama-server.exe --sleep-idle-seconds 120` | 活跃 `8,347 MiB` -> 空闲回落 **`997 MiB`**（释放 `7.35 GB`） |

## 底层开源引擎清单

每个能力槽位均直接调用上游成熟开源项目，详细版本与许可证清单见 [`UPSTREAM-REUSE.md`](./UPSTREAM-REUSE.md) 与 [`provenance.json`](./provenance.json)。

| 能力槽位 | 深度调用的上游开源项目 | 许可证 |
| :--- | :--- | :--- |
| **HTTP、缓存与爬虫协议** | [`curl_cffi`](https://github.com/lexiforest/curl_cffi)（H2 连接池）、[`wreq`](https://github.com/0x676e67/wreq-python)（持久化 Rust 客户端）、[`hishel`](https://github.com/karpetrosyan/hishel) 2.1（官方 RFC 9111 SQLite 缓存）、[`protego`](https://github.com/scrapy/protego) 0.7（Scrapy 官方 RFC 9309 `robots.txt`） | MIT / Apache-2.0 / BSD-3 |
| **网页清洗与边缘协议** | [`selectolax`](https://github.com/rushter/selectolax)（KaTeX LaTeX 公式保留）、[`html-to-markdown`](https://github.com/Goldziher/html-to-markdown)（Rust + 两阶段全量兜底）、[`trafilatura`](https://github.com/adbar/trafilatura)、[`defuddle`](https://github.com/kepano/defuddle)、Edge Markdown 与 `Content-Signal` | MIT / Apache-2.0 |
| **深爬、映射与浏览器** | [`Crawl4AI`](https://github.com/unclecode/crawl4ai) 0.9.6（`AsyncUrlSeeder`、`MemoryAdaptiveDispatcher`、`BM25ContentFilter`、`FilterChain`、`CacheMode`）、[`Scrapling`](https://github.com/D4Vinci/Scrapling) 0.5.2（`AsyncStealthySession`、`record_requests`、`pierce_shadow`、`adaptive`）、[`Obscura`](https://github.com/h4ckf0r0day/obscura) v0.2.8、Cloudflare `cf browser-run`、[`CloakBrowser`](https://github.com/CloakHQ/CloakBrowser)、[`Camoufox`](https://github.com/daijro/camoufox)、`Ego-Lite`、[`PinchTab`](https://github.com/pinchtab/pinchtab) | Apache-2.0 / BSD-3 / MIT |
| **混合语义记忆库** | [`LanceDB`](https://github.com/lancedb/lancedb) 0.42.1（原生 Rust `query_type="hybrid"` + `RRFReranker`、Tantivy 中文 n-gram FTS、`BTree` 标量索引、`optimize()` 整理） | Apache-2.0 |
| **本地 Vulkan GPU** | [`llama.cpp`](https://github.com/ggml-org/llama.cpp) Vulkan 守护进程运行 `Qwen3-Embedding-0.6B`、`Qwen3-Reranker-0.6B` 与纯回环 `Qwen3-VL-4B-Instruct` | MIT / Apache-2.0 |
| **联邦搜索** | [`ddgs`](https://github.com/deedy5/ddgs)、[`mcporter`](https://github.com/openclaw/mcporter)（`open-websearch` / `exa`）、[`openserp`](https://github.com/karust/openserp)、[`opencli`](https://github.com/jackwener/opencli)、[`rensa`](https://github.com/beowolx/rensa)（Rust MinHash 去重）、[`FlashRank`](https://github.com/PrithivirajDamodaran/FlashRank) | MIT / Apache-2.0 |
| **文档与音视频** | [`pdf_oxide`](https://github.com/yfedoseev/pdf_oxide)（Rust PDF）、独立隔离 [`IBM Docling`](https://github.com/docling-project/docling) 虚拟环境（`--deep`）、[`markitdown`](https://github.com/microsoft/markitdown)、[`yt-dlp`](https://github.com/yt-dlp/yt-dlp) | MIT / Unlicense |
| **归档、MCP 与治理** | [`warcio`](https://github.com/webrecorder/warcio) 1.8.2（ISO 28500）、[`mcp`](https://github.com/modelcontextprotocol/python-sdk) 2.3.0 `MCPServer`、[`tach`](https://github.com/gauge-sh/tach) 0.35.3（`check` + `check-external`）、SPDX 许可证防火墙 | Apache-2.0 / MIT |

## 快速安装

```powershell
git clone https://github.com/mortal7520/web-search-crawl.git
cd web-search-crawl

# 安装核心开源依赖与测试/架构门禁（pytest、tach）
pip install -e ".[dev]"
pip install -e ./search/agent-reach

# 可选：安装反检测浏览器驱动（CloakBrowser、Camoufox）
pip install -e ".[antibot]"

# 可选：编译原生 Go 薄壳命令行
cd daemon/cli-go && go build -o wsc.exe .
```

通过设置 `WSC_APP_ROOT` 可将缓存、LanceDB 数据、`hishel` SQLite 库、本地模型与 `local/overlay.toml` 独立存放在仓库目录之外。

## 常用命令

```powershell
# 单页抓取（自动回退 + RFC 9111 缓存）
wsc fetch https://example.org --engine auto
wsc fetch https://example.org --engine obscura --respect-robots --warc capture.warc.gz

# 零浏览器站点 URL 发现与限内存并发批抓
wsc map docs.lancedb.com --source sitemap --max-urls 50
wsc batch https://example.org https://example.com --engine crawl4ai --concurrency 4
wsc batch https://example.org https://example.com --engine scrapling --concurrency 2

# 影子 XHR/JSON API 发现与整站深爬
wsc apis https://app.example.org
wsc site https://docs.example.org --depth 2 --query "hybrid search" --ingest

# 联邦搜索、文档解析、混合记忆、变更监控与桌面视觉
wsc search "LanceDB Rust hybrid search" --limit 5
wsc doc report.pdf --deep
wsc memory search "容器内存溢出退出码137"
wsc memory optimize
wsc watch add https://docs.example.org --label Docs
wsc watch check
wsc vision screen.png "Save" --app Notepad

# 模块开关检查、健康诊断与架构/许可证门禁
wsc modules
wsc doctor
wsc audit
```

## MCP 接入

仓库内置两套官方 `mcp` v2 服务端与零拷贝按需裁剪代理（[`wsc/mcp_proxy.mjs`](./wsc/mcp_proxy.mjs)）：

| MCP 服务 | 启动入口 | 暴露工具 |
| :--- | :--- | :--- |
| **`crawl-kit`** | `python -m crawl.mcp_server` | `crawl_fetch`, `crawl_site`, `crawl_map`, `crawl_batch`, `crawl_discover_apis`, `crawl_search`, `crawl_doc`, `crawl_memory_search`, `crawl_memory_ingest`, `crawl_watch`, `crawl_vision_locate`, `crawl_doctor` |
| **`agent-reach`** | `python -m agent_reach.integrations.mcp_server` | `search`, `federated_search`, `read_url`, `research`, `list_platforms`, `route_url`, `get_status` |

若希望在对话中只暴露 6 个核心工具并自动回收空闲子进程：

```powershell
node wsc/mcp_proxy.mjs --profile core --idle-ms 180000 -- python -m crawl.mcp_server
```

## 可插拔卸载与门禁验证

所有模块声明在 [`modules.toml`](./modules.toml)，机器私有开关（`browser_cf`、`browser_ego`、`desktop_cua`）存放在 `WSC_APP_ROOT/local/overlay.toml`，不污染仓库 Git diff。运行时可随时通过环境变量零破坏卸载任意模块：

```powershell
$env:WSC_DISABLE_MODULES = "browser_obscura,browser_cf,gpu_vulkan"
wsc modules
```

本地验证门禁：

```powershell
tach check
tach check-external
pytest -v
```

## 安全与合规边界

- **SSRF 与 DNS 重绑定防护**：`wsc.net_guard` 拦截内网、回环、链路本地、CGNAT 与云元数据 IP，按跳钉扎解析结果（`CurlOpt.RESOLVE`），跨源剥离敏感请求头，并在浏览器引擎挂载 `page.route` 子资源拦截。
- **严禁绕过验证码**：不提供任何自动破解验证码、付费墙或访问控制的功能；遇到 `Content-Signal: ai-input=no` 或 `X-Robots-Tag: noai/noindex` 时自动触发 RFC 9111 `no-store`。
- **桌面视觉严格本地回环**：本地视觉定位（`Qwen3-VL-4B-Instruct`）拒绝一切非 `127.0.0.1` 地址，桌面截图绝不外传。
- **SPDX 许可证防火墙**：`wsc audit` 持续扫描依赖，阻断 GPL/AGPL/EPL/CC-BY-NC 进入核心运行栈。

更多文档见 [`SECURITY.md`](./SECURITY.md)、[`CONTRIBUTING.md`](./CONTRIBUTING.md)、[`CHANGELOG.md`](./CHANGELOG.md) 与 [`UPSTREAM-REUSE.md`](./UPSTREAM-REUSE.md)。
