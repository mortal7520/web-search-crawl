<picture><source media="(prefers-color-scheme: dark)" srcset="assets/masthead-dark.svg"><img src="assets/masthead-light.svg" alt="WebSearchCrawl"></picture>

<p align="center"><strong>循着一点线索，找到真正想找的东西。</strong><br>让 AI 跨平台搜集资料，深入阅读网页与文档，建立可反复查阅的本地资料库。</p>

<p align="center"><a href="#快速安装">快速开始</a> · <a href="#mcp-接入">接入 MCP</a> · <a href="https://github.com/mortal7520/web-search-crawl/releases/latest">版本</a> · <a href="LICENSE">MIT</a> · <a href="README.md">English</a></p>

## 为什么做 WebSearchCrawl

有时，直到读到原文，才知道当初该用什么词去找它。

我希望能用自己的话描述所求，哪怕线索有限，AI 也能循迹广搜，准确找到我需要的内容。搜得越广，越考验淘金的眼光。一百篇文章或许都在转述同一个说法，而一段少有人留意的原始记录，却足以改变我们对它的理解。

## 从一条线索到一座资料库

| 环节 | 能力 |
| --- | --- |
| **广搜** | 在多个搜索引擎和内容平台之间交叉检索，也可深入指定来源。 |
| **筛选** | 合并重复网址，综合不同来源的排名。启用重排模型后，还能按结果与问题的相关性重新排序。 |
| **精读** | 批量读取网页，提取 PDF 与 Office 文档正文，让摘要里的只言片语回到原有的上下文中。 |
| **追索** | 沿着新线索逐轮检索，查阅原文节选、引用出处和未能读取的页面记录。 |
| **回查** | 在本地保存正文与原始网址。即使只记得大意，也能通过语义检索找回段落，回到原文。 |

## 开始使用

使用 Python 3.11+，可通过命令行或 MCP 接入。平台访问、文档转换和语义检索取决于已配置的服务与依赖。

[快速开始](#快速安装) · [完整文档](#系统架构)

<details><summary>展开演示 · 读取一个公开网页</summary>

安装 Python 命令行工具后，读取网页。返回的 markdown 字段里是正文，以下摘出来源、标题与请求状态。

```sh
wsc-py read https://example.org/ --engine http --no-cache --respect-robots --json
```

实测输出节选，版本 [36e82e7](https://github.com/mortal7520/web-search-crawl/tree/36e82e76c009f8aa29d85b0f76aec7e6c7b7ace6)

```json
{
  "url": "https://example.org/",
  "status": 200,
  "title": "Example Domain",
  "engine": "http:curl_cffi_h2"
}
```

</details>

---

## 系统架构

[项目目标与研究流程](docs/architecture.zh-CN.md)说明怎样找到指定原件、判断下一步读什么，以及如何从每条引文回查。下图展示代码依赖。

```mermaid
flowchart TD
    L5["L5 Surfaces 接入面: Go CLI (wsc) / wsc.surfaces.{cli, mcp_crawl, mcp_search, mcp_proxy.mjs, bench}"]
    L4A["L4a Store 存储与知识: LanceDB 混合记忆 (passages_v4) / PageIndex 目录树 / 时序图谱 / 四级文档媒体"]
    L4B["L4b Desktop 桌面: CuaDriver UIA 优先 (0 GPU) + 本地回环 RTX Qwen3-VL"]
    L4C["L4c Governance 治理: 官方 Rust tach (check + check-external) + SPDX 许可证防火墙"]
    L3["L3 Search 搜索: 59 平台目录 / .env Tier-0 API / BanditRouter / 真分源 RRF + rensa / 多轮深搜 v2"]
    L2["L2 Fetch 采集: 清洗 (KaTeX + 按类型分流) / curl_cffi + wreq / Obscura + CF / Crawl4AI / Scrapling (page_setup) / CloakBrowser / Ego-Lite / 影子 API 回放"]
    L1["L1 GPU 显卡: Vulkan llama.cpp (Qwen3 向量/重排/视觉 + LightOnOCR-3, Job Object 防孤儿)"]
    L0["L0 Kernel 内核: 跨平台配置 / SSRF 防护 / 注册表 (UsedBy + 四态) / 无锁 hishel + protego / warcio 单一归档 / Tailnet"]

    L5 --> L4A
    L5 --> L4B
    L5 --> L4C
    L5 --> L3
    L5 --> L2
    L4A --> L2
    L4A --> L1
    L4A --> L0
    L4B --> L1
    L4B --> L0
    L4C --> L0
    L3 --> L2
    L3 --> L1
    L3 --> L0
    L2 --> L1
    L2 --> L0
    L1 --> L0
```

## 本机实测数据

以下数据均在 Windows 11（NVIDIA RTX 5070 Ti Laptop GPU 12 GB Vulkan、Python 3.12、`wsc` v4.x）实机测得：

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
| 常驻回环守护进程 + Go CLI | `wsc daemon start` -> `wsc.exe`（`127.0.0.1`） | `wsc modules` 冷启 `169.3 ms` -> 热调用 **`24.6 ms`**（提速 `6.9x`） |
| 协议优先 `/llms.txt` 与表格提取 | `wsc llms` / `wsc extract --tables` | `modelcontextprotocol.io` 发现 `366` 文档链接 / IANA 表格 `382 ms` |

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

在已激活的 Python 3.11+ 虚拟环境里运行。

```powershell
git clone https://github.com/mortal7520/web-search-crawl.git
cd web-search-crawl
python -m pip install -e .
wsc-py --version
```

看到 `wsc-py` 和版本号后，就可以运行上方的网页读取示例。下文的 `wsc` 是可选的 Go 入口。只安装了 Python 包时，把命令开头的 `wsc` 换成 `wsc-py`，参数保持不变。

如需 Go 入口，请在仓库根目录用 PowerShell 运行（Go 1.24+）。本地编译不会把程序加入 `PATH`。在当前窗口中，用 `.\daemon\cli-go\wsc.exe` 代替下文的 `wsc`。

```powershell
$env:WSC_SRC_ROOT = $PWD.Path
go build -C daemon/cli-go -o wsc.exe .
.\daemon\cli-go\wsc.exe --version
```

按需安装开发工具、Agent Reach 或浏览器驱动。

```powershell
python -m pip install -e ".[dev]"
python -m pip install -e ./search/agent-reach
python -m pip install -e ".[antibot]"
```

通过设置 `WSC_APP_ROOT` 可将缓存、LanceDB 数据、`hishel` SQLite 库、本地模型与 `local/overlay.toml` 独立存放在仓库目录之外。

## 常用命令

```powershell
# 单页抓取（自动回退 + RFC 9111 缓存）
wsc fetch https://example.org --engine auto
wsc fetch https://example.org --engine obscura --respect-robots --warc capture.warc.gz

# 零浏览器站点映射、/llms.txt、HTML 表格提取与限内存并发批抓
wsc llms modelcontextprotocol.io --max-shards 4
wsc map modelcontextprotocol.io --source llms --max-urls 50
wsc extract https://www.iana.org/assignments/http-status-codes/http-status-codes.xhtml --tables
wsc batch https://example.org https://example.com --engine crawl4ai --concurrency 4
wsc batch https://example.org https://example.com --engine scrapling --concurrency 2

# 影子 XHR/JSON API 发现、HAR 编译、纯 HTTP 回放与整站深爬
wsc apis https://app.example.org
wsc fetch https://api.example.org/v1/items --engine shadow
wsc site https://docs.example.org --depth 2 --query "hybrid search" --ingest

# 联邦搜索（59 平台 + 一手 GitHub/arXiv）、文档解析、混合记忆、变更监控与桌面视觉
wsc search "LanceDB Rust hybrid search" --limit 5
wsc search arxiv "attention is all you need" --limit 3
wsc doc report.pdf --deep
wsc memory search "容器内存溢出退出码137"
wsc memory optimize
wsc watch add https://docs.example.org --label Docs
wsc watch check
wsc vision screen.png "Save" --app Notepad

# 常驻守护进程、离线 WARC 契约、金丝雀三桶诊断与架构/许可证门禁
wsc daemon start
wsc warc capture.warc.gz --contract --expect-status 200 --require "Example Domain"
wsc canary
wsc modules
wsc doctor
wsc audit
```

### 核对批量结果

`wsc batch` 和 `crawl_batch` 按输入顺序逐条返回。用从零开始的 `input_index` 对应原输入。被拒项的地址可能留空。Crawl4AI 按原始地址匹配回包，重复地址按完成顺序各占一个位置。多个地址跳转到同一个 `url` 也分开计算。未返回的项记为失败，多余回包、流中断和空批次都会让整批的 `ok` 为假。

公开地址在发起页面请求前检查 robots，提取前复核最终地址。逐条检查 `ok`、`error` 和 `meta.text_quality`。标为 `low` 或 `incomplete` 的残缺正文不得引用。单页取证继续用 `crawl_fetch` 并传入 `respect_robots=true`。

## MCP 接入

仓库内置两套官方 `mcp` v2 服务端与零拷贝按需裁剪代理（[`wsc/surfaces/mcp_proxy.mjs`](./wsc/surfaces/mcp_proxy.mjs)，保留根垫片 `wsc/mcp_proxy.mjs`）：

| MCP 服务 | 启动入口 | 暴露工具 |
| :--- | :--- | :--- |
| **`crawl-kit`** | `python -m crawl.mcp_server` | `crawl_fetch`, `crawl_site`, `crawl_map`, `crawl_batch`, `crawl_discover_apis`, `crawl_search`, `crawl_doc`, `crawl_memory_search`, `crawl_memory_ingest`, `crawl_watch`, `crawl_vision_locate`, `crawl_doctor` |
| **`agent-reach`** | `python -m agent_reach.integrations.mcp_server` | `search`, `federated_search`, `read_url`, `research`, `list_platforms`, `route_url`, `get_status` |

若希望在对话中只暴露 6 个核心工具（`tools/list` 与 `tools/call` 双拦截）并自动回收空闲子进程：

```powershell
node wsc/surfaces/mcp_proxy.mjs --profile core --idle-ms 180000 -- python -m crawl.mcp_server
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
