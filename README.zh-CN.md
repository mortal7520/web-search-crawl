# WebSearchCrawl v4.0

[![CI](https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml/badge.svg)](https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-3b82f6?style=flat)](./LICENSE)

[English](./README.md) | **简体中文**

彻底抛弃旧版 68,906 行自研轮子，重构为 **~3,800 行（代码量砍掉 94.5%）** 的极简可插拔编排薄壳，全部核心能力直接调用顶级成熟开源项目，并打通本地 RTX 5070 Ti（Vulkan）、`Ego-Lite`、`CuaDriver` 与 Cloudflare 边缘渲染。

## 底层顶级开源项目清单

| 能力层 | 实际调用的成熟开源项目 | 许可证 |
| :--- | :--- | :--- |
| **HTTP / TLS / 网页清洗** | `curl_cffi`（H2 连接池）、`wreq`（Rust HTTP/2+3）、`selectolax`、`html-to-markdown`（Rust）、`trafilatura`、`defuddle` | MIT / Apache-2.0 |
| **无头浏览器与边缘渲染** | `Obscura` v0.2.8（原生 Windows Rust 无头反检测）、Cloudflare `cf browser-run`（0 本地内存）、`Crawl4AI` 0.9.6、`Scrapling` 0.5.2、`Ego-Lite`（热池并行 TaskSpace）、`PinchTab` | Apache-2.0 / BSD-3 / MIT |
| **整站深爬与结构化抽取** | `Crawl4AI`（`BFS` / `Best-First` + `PruningContentFilter` + `JsonCssExtractionStrategy`）、`Scrapling`（`adaptive=True`）、HAR 1.2 接口编译、`/llms.txt` 零浏览器快路径 | Apache-2.0 / BSD-3 |
| **混合语义记忆库** | `LanceDB` 0.42.1（Rust Arrow + 原生 Tantivy 中文 n-gram FTS + 512 维向量）+ RTX Vulkan `Qwen3-Embedding-0.6B` 与 `Qwen3-Reranker-0.6B` | Apache-2.0 |
| **多引擎联邦搜索** | `ddgs`、`mcporter`（`open-websearch` / `exa`）、`openserp`、`opencli`（171 站点适配器）、`gh`/`twitter`/`xhs`/`bili`、Rust `rensa` 去重、RTX `Qwen3-Reranker` / `FlashRank` | MIT / Apache-2.0 |
| **文档与音视频** | `pdf_oxide`（Rust PDF）、`markitdown`、`yt-dlp` | MIT / Unlicense |
| **本地桌面视觉与跨机** | `CuaDriver` UIA 优先 + 本地回环 RTX Vulkan `Qwen3-VL-4B-Instruct`（零截图外传）+ Tailscale 节点只读探测 | MIT / Apache-2.0 |
| **归档 / MCP / 治理** | `warcio` 1.8.2、`mcp` 2.3.0 `MCPServer`、`wsc/mcp_proxy.mjs`（`--profile core`）、官方 Rust `tach`（`check` + `check-external`）、SPDX 许可证防火墙 | Apache-2.0 / MIT |

## 常用命令

```powershell
wsc fetch https://example.org --engine auto          # auto|http|wreq|obscura|cf|scrapling|crawl4ai|ego|pinchtab
wsc site https://docs.example.org --depth 2 --ingest # Crawl4AI 深爬并写入 LanceDB
wsc search "LanceDB Rust hybrid search"              # 多引擎联邦搜索 + Rust rensa 去重 + RTX Qwen3 重排
wsc doc report.pdf                                   # Rust pdf_oxide / markitdown / yt-dlp
wsc memory search "容器内存溢出退出码137"               # LanceDB 中文 FTS + RTX Qwen3 跨语言语义检索
wsc vision screen.png "red submit button"            # 本地 RTX Qwen3-VL-4B 视觉坐标定位
wsc modules                                          # 查看 ACTIVE / DETACHED 模块（支持 WSC_DISABLE_MODULES 一键卸载）
wsc audit                                            # 运行官方 Rust tach check + check-external + SPDX 防火墙
```

## 验证门禁

```powershell
tach check
tach check-external
pytest -v
```
