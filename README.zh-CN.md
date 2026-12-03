<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/hero-dark.svg">
  <img alt="WebSearchCrawl v3.0 - 面向 Windows AI Agent 的可拆卸全网检索与抓取微内核" src="./docs/assets/hero-light.svg" width="100%">
</picture>

<br/>

[![Windows CI](https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml/badge.svg)](https://github.com/mortal7520/web-search-crawl/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/release-v3.0.0-0ea5e9?style=flat)](https://github.com/mortal7520/web-search-crawl/releases/tag/v3.0.0)
[![Platform](https://img.shields.io/badge/platform-Windows_11_%2B_WSL2-2563eb?style=flat)](./ARCHITECTURE.md)
[![Microkernel](https://img.shields.io/badge/capsules-10_%3C%3D250_LOC-8b5cf6?style=flat)](./modules.toml)
[![MCP](https://img.shields.io/badge/MCP-2025--11--25_%2B_5_Stdio-6366f1?style=flat)](#一行命令接入所有-ai-客户端)
[![Footprint](https://img.shields.io/badge/NTFS_footprint--61.24%25-10b981?style=flat)](#实测性能与体积数据)
[![License Firewall](https://img.shields.io/badge/license_firewall-222_pkgs_%7C_0_GPL-10b981?style=flat)](#安全边界与许可证防火墙)
[![License: MIT](https://img.shields.io/badge/license-MIT-3b82f6?style=flat)](./LICENSE)

[English](./README.md) | **简体中文** | [60 秒安装](#60-秒快速上手) | [v3.0 可拆卸胶囊](#v30-核心升级--可拆卸微内核与审计门禁) | [2 分钟能做什么](#装好-2-分钟后你的-agent-能做什么) | [横向对比](#与同类方案对比) | [实测基准](#实测性能与体积数据) | [架构文档](./ARCHITECTURE.md)

</div>

---

**一行命令，让 Windows 上的 Claude Code、Codex、Antigravity、Cursor 与 WSL2 拥有完整联网能力：本地运行、零月费、私有 Cookie 不出本机。**

不用再为全网搜索、Cloudflare 反爬、PDF 解析、社媒阅读和 MCP 配置分别购买 4 套 SaaS 或折腾一堆互相冲突的脚本。**WebSearchCrawl v3.0** 将 59 个检索平台、10 枚 `<=250` 行热插拔能力胶囊、分层反检测浏览器、Rust PDF/Markdown 预编译轮子、ISO 28500 离线契约回放、Matryoshka 本地向量/图谱记忆与 `5.49 ms` Go 轻量入口收拢进同一套可独立审计的 Windows 微内核。

---

## 60 秒快速上手

### 方式一：直接发给你的 AI Agent 自动装好

把下面这句话复制到 **Claude Code**、**Codex** 或 **Antigravity**：

```text
请帮我克隆 https://github.com/mortal7520/web-search-crawl，运行 .\scripts\bootstrap.ps1 -SyncClients 完成安装与配置同步，再用 scripts\doctor.py --offline 体检确认可用。
```

### 方式二：在 PowerShell 运行 3 条命令

兼容任意 Windows 10/11（内置 PowerShell 5.1 或 PowerShell 7+）。所有虚拟环境、缓存与浏览器默认隔离在 `%LOCALAPPDATA%\WebSearchCrawl`（也支持传入 `-AppRoot D:\Apps\WebSearchCrawl` 或设置环境变量 `WSC_APP_ROOT`）：

```powershell
git clone https://github.com/mortal7520/web-search-crawl.git
cd web-search-crawl
.\scripts\bootstrap.ps1 -Profile full -WithBrowsers -SyncClients
```

想先看安装计划而不改任何文件，直接加 `-DryRun`：

```powershell
.\scripts\bootstrap.ps1 -DryRun -Profile full -WithBrowsers -SyncClients
```

---

## v3.0 核心升级 — 可拆卸微内核与审计门禁

**v3.0** 将全部高杠杆增强封装为由 [`modules.toml`](./modules.toml)、[`tach.toml`](./tach.toml) 与 [`provenance.json`](./provenance.json) 统一治理的 10 枚 `<= 250` 行独立胶囊，胶囊之间零横向耦合：

- **10 枚热插拔胶囊（`wsc/capsules/`）**：`transport_pool`（100 流 H2 并发信号量 + `CurlOpt.RESOLVE` 防 DNS 重绑定）、`edge_negotiator`（`Accept: text/markdown` 边缘直取 + Next.js `RSC: 1` Flight + `Content-Signal: use=immediate` 合规门控）、`identity_coherence`（Chrome 158 TLS/Client-Hints 全栈锁定）、`shadow_api_replay`（`Unbrowse` 同站点 XHR/GraphQL 纯 HTTP 极速重放）、`async_browser_pool`（多 Context 异步 CDP + `140ms` 事件收敛 + W3C `WebMCP`）、`single_pass_distiller`（`9.39x` 单遍 Lexbor + KaTeX 公式保真 + Rust Markdown）、`neuro_extractor`（`__row__` 行级 AST + `1.16 ms` 零 Token 结构漂移自愈）、`bandit_frontier`（按域名非阻塞令牌桶 + Manku `4x16-bit` 抽屉原理 SimHash + Thompson Sampling）、`mrl_memory_graph`（`1024d -> 128d` Matryoshka 切片 + AST 面包屑 + 2 跳有界 PPR）、`hedged_search`（意图剪枝 + 仲裁取消）。
- **单开关无损拆卸与 MCP 分档披露**：通过 `WSC_DISABLE_CAPSULES=shadow_api_replay` 或私有 `<WSC_APP_ROOT>\local\overlay.toml` 即可一键拆卸任意胶囊并平滑回退；通过 `WSC_MCP_PROFILE=core|standard|full`（`6` / `10` / `13` 工具）按需收敛上下文开销。
- **内建边界审计、离线契约与 A/B 基准 CLI（`wsc.exe`）**：

```powershell
wsc capsules     # 查看 ACTIVE / DETACHED / DEGRADED 胶囊槽位状态与精确代码行数
wsc audit        # <250ms 执行 tach.toml AST 边界校验 + 布尔 SPDX 许可证门禁
wsc canary       # <200ms 零网络运行 ISO 28500 .warc.gz 契约套件
wsc bench ab     # 运行 v2 vs v3 对照基准并输出 SHA-256 校验收据
```

---

## 装好 2 分钟后，你的 Agent 能做什么

### 1. 一次并发搜遍 59 个平台（默认零 Key 开箱可用）

覆盖 Exa、GitHub、Reddit、X/Twitter、YouTube、ArXiv、HuggingFace、PubMed、Wikidata、B站、知乎、小红书等 59 个渠道，带自动并发降级、Rust `rensa` 去重与本地重排：

```powershell
agent-reach search all "MCP 2025-11-25 streamable http" --rerank --limit 5
```

```json
{
  "ok": true,
  "query": "MCP 2025-11-25 streamable http",
  "platforms_queried": ["web", "github", "reddit", "arxiv"],
  "deduped_count": 14,
  "results": [
    {
      "rank": 1,
      "source": "github",
      "title": "modelcontextprotocol/modelcontextprotocol (2025-11-25 spec)",
      "url": "https://github.com/modelcontextprotocol/modelcontextprotocol",
      "score": 0.94
    }
  ]
}
```

### 2. 绕开 Cloudflare 与空壳 SPA，直接拿干净 Markdown

SQLite 域名亲和表会自动记住每个站点最稳的抓取方式：静态页走毫秒级 Rust TLS 拟真（`wreq` / `impit` / `curl_cffi`），遇到 JS 渲染或 WAF 质询自动升级至懒启动 `Patchright` 热池、`CloakBrowser`、`fingerprint-chromium` 或 `Camoufox`：

```powershell
crawl fetch https://example.com --engine auto
```

```markdown
# Example Domain
Fetched via: wreq (HTTP/2 TLS impersonation, 304 cache enabled)
Clean body extracted by selectolax.lexbor + Rust html-to-markdown (0.325 ms parse)
```

### 3. `0.31 ms` 本地解析数字 PDF，敏感文档绝不上传云端

原生数字 PDF 走 Rust `pdf_oxide` 极速路径（`0.308 ms`），复杂排版或扫描件自动平滑回退到 `xberg` 或隔离常驻的 `IBM Docling`：

```powershell
crawl doc .\quarterly-report.pdf --backend auto
```

### 4. 零 Token 监控网页与变更日志

`Watch + Diff` 串联 HTTP `ETag`/`304`、`XXH3` 精确哈希与 `simhash64` 汉明距离门控，页面没有实质变化时消耗零 LLM Token：

```powershell
crawl watch add https://modelcontextprotocol.io/specification --name mcp-spec
crawl watch list
crawl watch rss
```

### 5. 离线回放与本地 GraphRAG 长期记忆

抓取结果可按 ISO 28500 `.warc.gz` 标准归档（自动脱敏敏感头并校验解压后 SHA-256），同时写入 SQLite WAL（中文 `FTS5` + `sqlite-vec`/`usearch` 分层向量 + 三表 Personalized PageRank 知识图谱）：

```powershell
crawl warc replay https://example.com
crawl memory search "streamable http tasks" --top-k 5
crawl graph search "BanditRouter" --top-k 8
```

---

## 内置本地控制台（`/ui`）与统一 MCP `2025-11-25`

启动常驻热守护（或由 `wsc.exe` 按需自动拉起），即可提供统一的 Streamable HTTP `/mcp`、`SEP-1686` 幂等持久化任务，以及仅限本机访问的明暗双主题控制台 `http://127.0.0.1:<port>/ui`：

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/explorer-dark.png">
  <img alt="WebSearchCrawl v2.0 本地热守护与 MCP 控制台截图" src="./docs/assets/explorer-light.png" width="100%">
</picture>
</div>

---

## 与同类方案对比

WebSearchCrawl 并非重复造轮子，而是站在 `Agent-Reach`、`Crawl4AI`、`Scrapling`、`Patchright`、`CloakBrowser` 等优秀开源项目的肩膀上，把它们统一收口到一个高速 Go CLI、本地热守护与共享 SQLite 记忆层背后：

| 对比维度 | WebSearchCrawl v3.0 | 云端 Web API（Firecrawl / Tavily / Exa） | 单层爬虫库（Crawl4AI / Scrapling / Playwright） |
| --- | --- | --- | --- |
| **使用成本** | **本地 `$0`**（可选接付费 API 并支持每日美元预算上限） | `$16` 到 `$100+` / 月按量计费 | 开源免费 |
| **59 平台检索与社媒阅读** | 内置（`BanditRouter` + 本地 CLI 与 OpenCLI 自动兜底） | 仅限通用网页搜索 | 需自行拼接检索层 |
| **反检测浏览器分层升级** | 自动按域升级（`wreq` -> `Patchright` -> `Cloak` -> `Camoufox`） | 云端托管浏览器 | 通常仅覆盖单一引擎 |
| **本地 PDF 解析耗时** | **`0.308 ms`** Rust `pdf_oxide` -> `xberg` -> 热 `Docling` | 需上传至云端 | 需额外集成文档管线 |
| **离线 WARC 与零 Token 监测** | 原生内置 ISO 28500 `.warc.gz` + `ETag`/`XXH3`/`simhash64` | 付费增值或不支持 | 需自行开发 |
| **Cookie 与数据隐私** | 100% 留在本地（`127.0.0.1` 回环绑定、日志自动脱敏） | 数据经过第三方云端 | 本地运行 |
| **多客户端 MCP 一键同步** | 一条命令同步 Antigravity / Codex / Claude Code / WSL2 | 逐个客户端手改 JSON | 需手工配置 |

---

## 实测性能与体积数据

全部数据均在 Windows 11 x64 宿主机（`Intel i9-13900HX`、`RTX 5070 Ti Laptop GPU`、NVMe）通过 `scripts/bench_v2_verify.py` 与 `scripts/slim_and_compact.py` 实测取得。本地计算热路径与公网实时抓取分开统计（单 URL 公网冷抓仍受网络 RTT 与源站 TTFB 物理限制）。

### 热路径速度对比

| 测试场景 | 旧版 / 冷启基线 | v3.0 实测耗时 | 实测提速 | 说明 |
| --- | ---: | ---: | ---: | --- |
| 原生数字 PDF 转 Markdown（`pdf_oxide`） | 冷启 `Docling`（约 `10,000 ms`） | **`0.308 ms`** | **`32,467.5x`** | 仅限数字文本 PDF；扫描件自动走 `xberg` / 热 `Docling` |
| React 19 RSC Flight 直出提取 | Chromium 冷启动（约 `2,500 ms`） | **`0.244 ms`** | **`10,245x`** | 直接解析 `RSC: 1` / `__next_f` 载荷（`1.000` F1） |
| 零 Token 选择器漂移自愈 | 本地/云端 LLM 修复（约 `1,200 ms`） | **`1.157 ms`** | **`1,037x`** | `Scrapling` 风格结构指纹重定位（消耗 `0` Token） |
| 内容指纹哈希（`xxhash` `XXH3`） | 纯 Python `simhash64`（`8.81 ms`） | **`0.00782 ms`** | **`1,126x`** | `20 KB` HTML 精确变更门控 |
| 热守护调度（`/v1/dispatch`） | 重型 Python 冷导入（`1,881.3 ms`） | **`15.778 ms`** | **`119.2x`** | `127.0.0.1` Keep-Alive + Bearer 认证 |
| Go 轻量入口（`wsc.exe --help`） | Python CLI 冷启（`169.7 ms`） | **`5.49 ms`** | **`30.9x`** | Go-Python 回环 RTT `113.22 us` |
| 单遍 Lexbor + KaTeX + Rust 蒸馏 | 双次 `trafilatura`（`6.25 ms/页`） | **`0.666 ms`** | **`9.39x`** | 原生保留 LaTeX `$...$`，`1.000` 4-gram F1（`wsc bench ab`） |
| ISO 28500 离线回放（`warcio`） | 公网重新抓取 | **`0.264 ms`** | 确定性回放 | 零网络重放 + 解压后 SHA-256 校验 |

### 真实 NTFS 物理体积缩减（`-61.24%`）

严格按 `(st_dev, st_ino)` 硬链接去重并结合 Win32 `GetCompressedFileSizeW` 实际分配字节统计：

| 磁盘指标 | V2 瘦身前 | V2 瘦身后 | 净节省 |
| --- | ---: | ---: | ---: |
| 双盘真实 NTFS 物理总占用 | `10,287.45 MiB` | **`3,986.97 MiB`** | **`-6,300.48 MiB`（`-61.24%`）** |
| 向量检索栈（`lancedb`+`pyarrow` -> `sqlite-vec`+`usearch`） | `362.6 MiB` | **`< 2 MiB`** | **`-360+ MiB`** |
| `C:` 盘 `Camoufox` 物理占用 | `2,584.5 MiB` | **`0 MiB`**（NTFS 联接迁至 `D:` + `LZX`） | **`C:` 盘净释放 `2,584.5 MiB`** |

> **可选零 PyTorch GPU 推理侧车（`gpu/llama_sidecar.py`）**：直接调用 `36.3 MiB` 的 `llama.cpp b12921 win-vulkan-x64` 自动识别 Vulkan RTX 显卡，支撑本地向量化、`--pooling rank` 重排与 GBNF 结构化 JSON 提取，无需安装动辄数 GB 的 CUDA 或 PyTorch 工具链。

---

## 一行命令接入所有 AI 客户端

幂等运行同步脚本，一键对齐 **5 个原生 stdio MCP 服务**、**32 个用户 PATH 工具**、**5 份 Windows + WSL 技能镜像**与 **7 处默认优先路由规则**（自动备份旧配置并保留最近 10 份快照）：

```powershell
python scripts\sync_mcp_and_skills.py
```

| 客户端 | 自动接入项 |
| --- | --- |
| **Antigravity (AGY)** | `~/.gemini/config/mcp_config.json`（5 MCP）、常驻插件 `web-search-crawl-default`、技能镜像 |
| **Codex（Windows 与 WSL）** | `~/.codex/config.toml`（5 MCP）、`~/.codex/AGENTS.md`、技能镜像 |
| **Claude Code（Windows 与 WSL）** | `~/.claude.json`（5 MCP）、`~/.claude/CLAUDE.md`、技能镜像 |
| **WSL2 DSH 与工作区** | `~/.dsh/AGENTS.md`、工作区 `AGENTS.md`（WSL 用户名由 `core.env.wsl_user()` 动态探测，或通过 `WSC_WSL_USER` 显式指定） |

**已注册的 5 个原生 Stdio MCP 服务**：`agent-reach`（7 工具）、`crawl-kit`（10 工具）、`github`（`github-mcp-server v2.3.0`，28 个只读工具，运行时仅在内存注入 `gh` 令牌）、`context7`（2 个实时库文档工具）与 `deepwiki`（3 个仓库架构百科工具，经 SSRF 校验桥接）。

---

## 安全边界与许可证防火墙

完整威胁模型与漏洞披露说明见 [`SECURITY.md`](./SECURITY.md)。

- **SSRF 与重定向守卫（`core/net_guard.py`）**：强制 `http`/`https` 协议，拦截回环、RFC1918 内网、CGNAT、链路本地、云元数据 IP、IPv4 映射 IPv6 及混淆数字 IP，每次 30x 跳转前重新校验目标主机（仅显式传入 `--private` 时放行私网）。
- **进程树与守护加固（`core/subproc.py`、`daemon/server.py`）**：子进程统一纳入 Windows Job Object 并设置硬超时与输出字节上限；热守护严格绑定 `127.0.0.1`、启用每次启动随机 `Bearer` 令牌，并在返回 `HTTP 403` 前排空小请求体、关闭连接。
- **许可证防火墙（`scripts/license_audit.py --strict` 与 `wsc audit`）**：对项目传递依赖闭包执行布尔 SPDX `AND`/`OR` 表达式校验（`222` 个包 `0` 项 GPL/AGPL/SSPL 违规），并支持导出 CycloneDX 1.5 SBOM。
- **实测门禁全绿**：`pytest tests`（`118 passed`）、`agent-reach` Windows（`771 passed`）与 WSL POSIX（`791 passed, 0 skipped`）、`wsc audit`（`0` 边界违规，全部胶囊 `<=248` 行）、`wsc canary`（`3/3` 离线 WARC 契约）、`adversarial_verify.py`（`9/9 PASS`）。

---

<details>
<summary>架构总览、本地全量验证命令与上游出处索引</summary>

```mermaid
flowchart TD
    Hosts["AI 客户端：Antigravity / Codex / Claude Code / WSL2"]
    CLI["Go 轻量入口：wsc.exe (5.49 ms)"]
    MCP["5 个 Stdio MCP + Streamable HTTP /mcp (2025-11-25)"]
    Daemon["本地热守护进程 (127.0.0.1 Keep-Alive + Bearer + Origin 403 + /ui)"]

    Hosts --> MCP
    Hosts --> CLI
    CLI -->|"113 us 回环 RTT"| Daemon
    MCP --> Daemon

    Daemon --> L1["Layer 1：59 平台检索 (BanditRouter + Convex 融合 + rensa)"]
    Daemon --> L2["Layer 2：自适应抓取 (wreq/impit -> Scrapling/C4AI -> 热池) + Rust PDF"]
    L2 --> L3["Layer 3：反检测浏览器 (CloakBrowser -> fp-chromium -> Camoufox)"]
    L2 --> Mem["记忆与前沿：SQLite FTS5 + vec/usearch + WARC + Watch + PPR 图谱"]
    Mem -.-> GPU["可选 Vulkan 侧车：llama.cpp b12921 (零 PyTorch)"]
```

### 本地全量验证命令

```powershell
pytest tests -v
python scripts\doctor.py
python scripts\selftest_all.py
python scripts\adversarial_verify.py
python scripts\bench_v2_verify.py
python scripts\license_audit.py --strict
```

完整分层契约、上游版本与 SHA-256 校验哈希、设计规范与贡献指引请查阅 [`ARCHITECTURE.md`](./ARCHITECTURE.md)、[`UPSTREAM-REUSE.md`](./UPSTREAM-REUSE.md)、[`DESIGN.md`](./DESIGN.md)、[`CHANGELOG.md`](./CHANGELOG.md) 与 [`CONTRIBUTING.md`](./CONTRIBUTING.md)。

</details>

## 开源协议

基于 [MIT License](./LICENSE) 开源。各第三方集成组件保留其原始宽松开源协议，详见 [`UPSTREAM-REUSE.md`](./UPSTREAM-REUSE.md)。
