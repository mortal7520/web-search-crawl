# WebSearchCrawl v4.0

[![CI](https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml/badge.svg)](https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-3b82f6?style=flat)](./LICENSE)

[English](./README.md) | **简体中文**

彻底抛弃旧版 68,906 行自研轮子，重构为 **~5,000 行（代码量砍掉 92.7%）** 的极简可插拔编排薄壳，深度利用顶级成熟开源项目核心能力（而非浅层调用），并打通本地 RTX 5070 Ti（Vulkan）、`Ego-Lite`、`CuaDriver`、`CloakBrowser`、隔离 `IBM Docling` 与 Cloudflare 边缘渲染。

## 底层顶级开源项目与深度能力清单

| 能力层 | 实际深度调用的成熟开源项目 | 许可证 |
| :--- | :--- | :--- |
| **HTTP / RFC 9111 / 网页清洗** | `curl_cffi`（H2 连接池）、`wreq`（持久化 Rust HTTP/2+3 客户端）、`hishel` 2.1（官方 RFC 9111 SQLite 缓存，自动 `Vary`/`Cache-Control`/`ETag`/`304`）、`protego` 0.7（Scrapy 官方 RFC 9309 `robots.txt` 解析）、`selectolax`（KaTeX LaTeX 公式保留）、`html-to-markdown`（Rust + Firecrawl 两阶段全量回退）、`trafilatura`、`defuddle`、Edge Markdown 与 `Content-Signal` | MIT / Apache-2.0 / BSD-3 |
| **无头浏览器、反检测与边缘渲染** | `Obscura` v0.2.8（原生 Rust）、Cloudflare `cf browser-run`（0 本地内存）、`Crawl4AI` 0.9.6（`AsyncUrlSeeder` 零浏览器 `/map`、`MemoryAdaptiveDispatcher` 限内存流式批抓、`BM25ContentFilter`、`FilterChain`、`CacheMode`）、`Scrapling` 0.5.2（`AsyncStealthySession` 多标签连接池、`StealthySession(record_requests=True)` 影子 API 抓包、`pierce_shadow`、`adaptive=True`）、`CloakBrowser`（Chromium 158 Pro）、`Camoufox`、`Ego-Lite`（热池并行 TaskSpace + `page.snapshot`）、`PinchTab` | Apache-2.0 / BSD-3 / MIT |
| **混合语义记忆库** | `LanceDB` 0.42.1（原生 Rust `query_type="hybrid"` + `RRFReranker`、Tantivy 中文 n-gram FTS、`BTree` 标量索引、`optimize()` 碎片整理）+ RTX Vulkan `Qwen3-Embedding-0.6B` 与 `Qwen3-Reranker-0.6B` | Apache-2.0 |
| **多引擎联邦搜索** | `ddgs`、`mcporter`（`open-websearch` / `exa`）、`openserp`、`opencli`（171 站点适配器）、`gh`/`twitter`/`xhs`/`bili`、Rust `rensa` 去重、RTX `Qwen3-Reranker` / `FlashRank` | MIT / Apache-2.0 |
| **文档与音视频** | `pdf_oxide`（Rust PDF）、独立隔离 `IBM Docling` 虚拟环境（`--deep` 复杂表格/OCR）、`markitdown`、`yt-dlp` | MIT / Unlicense |
| **本地桌面视觉与跨机** | 实时 `CuaDriver` UIA 树优先（0 GPU）+ 本地回环 RTX Vulkan `Qwen3-VL-4B-Instruct`（零截图外传）+ Tailscale 节点只读探测 | MIT / Apache-2.0 |
| **变更监控 / 归档 / 治理** | 零 token 网页变更监控（`new`/`same`/`changed` + diff）、`warcio` 1.8.2、`mcp` 2.3.0 `MCPServer`、`wsc/mcp_proxy.mjs`、官方 Rust `tach`（`check` + `check-external`）、SPDX 许可证防火墙 | Apache-2.0 / MIT |

## 常用命令

```powershell
wsc fetch https://example.org --engine auto               # auto|http|wreq|obscura|cf|scrapling|crawl4ai|ego|pinchtab|cloakbrowser|camoufox
wsc map docs.lancedb.com --source sitemap --max-urls 50   # Crawl4AI AsyncUrlSeeder 零浏览器站点映射
wsc batch https://a.org https://b.org --engine crawl4ai   # Crawl4AI 限内存批抓 或 Scrapling 多标签隐身连接池
wsc apis https://app.example.org                          # Scrapling 原生网络抓包发现影子 XHR/JSON API
wsc site https://docs.example.org --depth 2 --ingest      # Crawl4AI FilterChain + BM25ContentFilter 深爬写入 LanceDB
wsc search "LanceDB Rust hybrid search"                   # 多引擎联邦搜索 + Rust rensa 去重 + RTX Qwen3 重排
wsc doc report.pdf --deep                                 # Rust pdf_oxide / 隔离 IBM Docling（--deep） / markitdown / yt-dlp
wsc memory search "容器内存溢出退出码137"                    # LanceDB 原生混合检索 RRFReranker + RTX Qwen3 跨语言重排
wsc memory optimize                                       # LanceDB 原生表碎片整理
wsc watch add https://docs.example.org --label Docs       # 零 token 变更监控（new/same/changed + diff）
wsc vision screen.png "Save" --app Notepad                # 实时 CuaDriver UIA 优先（0 GPU），未命中再走 RTX Qwen3-VL-4B
wsc modules                                               # 查看 ACTIVE / DETACHED 模块（支持 WSC_DISABLE_MODULES 一键卸载）
wsc audit                                                 # 运行官方 Rust tach check + check-external + SPDX 防火墙
```

## 验证门禁

```powershell
tach check
tach check-external
pytest -v
```
