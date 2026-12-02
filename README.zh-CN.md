<div align="center">

# WebSearchCrawl v2.0

**Windows 原生五层 AI 联网检索、抓取、反检测浏览器与本地研究栈：真实 NTFS 物理体积缩减 `61.24%`（`10,287.45 -> 3,986.97 MiB`）、`5.49 ms` Go 轻量入口、`15.78 ms` 常驻守护热分发、`0.308 ms` Rust PDF 解析、零 PyTorch Vulkan GPU 侧车、59 个检索平台与 `2025-11-25` Streamable HTTP MCP。**

[![Version](https://img.shields.io/badge/version-v2.0.0-0ea5e9?style=flat)](https://github.com/mortal7520/web-search-crawl/releases/tag/v2.0.0)
[![Platform](https://img.shields.io/badge/platform-Windows_11_%2B_WSL2-2563eb?style=flat)](./ARCHITECTURE.md)
[![Footprint](https://img.shields.io/badge/NTFS_footprint--61.24%25-10b981?style=flat)](#v2-实测性能与体积数据)
[![MCP](https://img.shields.io/badge/MCP-2025--11--25_%2B_5_Stdio-6366f1?style=flat)](#多客户端集成)
[![License Firewall](https://img.shields.io/badge/license_firewall-222_pkgs_%7C_0_GPL-10b981?style=flat)](#安全边界与许可证防火墙)
[![License: MIT](https://img.shields.io/badge/license-MIT-3b82f6?style=flat)](./LICENSE)

[English](./README.md) | **简体中文** | [架构说明](./ARCHITECTURE.md) | [上游复用清单](./UPSTREAM-REUSE.md) | [安全策略](./SECURITY.md) | [Release v2.0.0](https://github.com/mortal7520/web-search-crawl/releases/tag/v2.0.0)

</div>

---

## 为什么构建 WebSearchCrawl？

在 Windows 上同时运行多个 AI 编程智能体（**Antigravity**、**Codex**、**Claude Code**、**WSL DSH**）做联网检索与网页采集时，通常会遇到四个工程痛点：

1. **每次调用都要支付冷启动税**：每次拉起 Python 并导入重型数据/抓取栈（`lancedb`、`pyarrow`、`crawl4ai`、`trafilatura`），请求尚未发出就先消耗 `1.88 s`。
2. **抓取引擎碎片化且容易踩假 200 陷阱**：普通 HTTP 客户端遇到 Cloudflare 质询或空壳 SPA 直接返回脏数据，而无脑拉起完整浏览器又把本可毫秒完成的静态页拖到数秒。
3. **跨盘体积失控超过 `10 GiB`**：多份重复 Chromium、未清理构建缓存、PyTorch 文档依赖与未压缩工具链分散在 `C:` 与 `D:` 盘，持续吞噬磁盘空间。
4. **多端配置漂移与凭据泄露风险**：MCP 配置、技能文件、PATH 垫片和平台 Cookie 在 Windows 与 WSL 间各自为政，容易误带私钥或在 302 跳转中触发内网 SSRF。

**WebSearchCrawl v2.0 用一套源码与运行态隔离的 Windows 原生栈（源码 `D:\workspace\web-search-crawl` + 运行态 `D:\Apps\WebSearchCrawl`）一次性收口：**

- **Go 轻量入口 + 常驻本地守护进程**（`daemon/`）：`Go 1.27.4` 编译的原生 `wsc.exe` 在 `5.49 ms` 内完成本地命令响应，并通过 `127.0.0.1` HTTP/1.1 Keep-Alive（Go 到 Python 回环 RTT 实测 `113.22 us`）对接按空闲自动回收的热守护进程，统一提供 `/v1/dispatch`、Streamable HTTP MCP `2025-11-25`（`/mcp`）、`SEP-1686` 持久化任务和只读 `/ui` 面板。
- **Rust 预编译计算轮子 + 自适应分层抓取**（`crawl/`、`search/`）：基于 SQLite 域名亲和策略（`domain_policy.py`），按需从 TLS 拟真（`wreq` / `impit` / `curl_cffi`）+ `selectolax.lexbor` 剪枝 + Rust `html-to-markdown` 逐级升级至懒启动 `Patchright` 热池、`CloakBrowser`、`fingerprint-chromium` 或 `Camoufox`，配合 `ETag`/`304` 条件缓存与 `XXH3`/`simhash64` 变更门控。
- **物理磁盘体积实减 `61.24%`**（`scripts/slim_and_compact.py`）：卸载 `lancedb` + `pyarrow`（立减 `362.6 MB`），换装分层 `sqlite-vec 0.1.9` + `usearch 2.26.6`；将 `Camoufox`（`2.58 GiB`）通过 NTFS 目录联接迁出 `C:` 盘，并对静态工具链与浏览器实施选择性 WOF 透明压缩（`compact /exe:lzx|xpress16k`），同时严格排除 SQLite WAL/SHM、`.mmdb`、`.onnx` 与活跃浏览器配置目录。
- **零 PyTorch Vulkan GPU 推理侧车**（`gpu/llama_sidecar.py`）：直接调度 `llama.cpp`（`b12921 win-vulkan-x64`）在 RTX / Vulkan 显卡上运行本地向量化、`--pooling rank` 重排与 GBNF 语法约束 JSON 提取，无需安装动辄数 GB 的 CUDA 或 PyTorch 工具链。

---

## V2 实测性能与体积数据

下列全部数据均在 Windows 11 x64 宿主机（`Intel i9-13900HX`、`RTX 5070 Ti Laptop GPU`、NVMe）通过 `scripts/bench_v2_verify.py` 与 `scripts/slim_and_compact.py` 实测取得。本地计算热路径与公网实时冷抓分表口径独立统计（单 URL 公网冷抓仍受光速 RTT 与源站 TTFB 物理限制）。

### 热路径耗时实测（`scripts/bench_v2_verify.py`）

| 测试场景 | 旧版 / 冷启基线 | V2 实测耗时 | 实测提速 | 口径说明 |
| --- | ---: | ---: | ---: | --- |
| 原生数字 PDF 转 Markdown（`pdf_oxide`） | 冷启 `Docling`（约 `10,000 ms`） | **`0.308 ms`** | **`32,467.5x`** | 仅限原生文本 PDF（扫描件/复杂表自动走 `xberg` 或热 `docling_worker`） |
| ISO 28500 离线回放（`warcio`） | 公网重新抓取 | **`0.264 ms`** | 确定性回放 | 零网络重放 + 解压后 SHA-256 校验 |
| 内容指纹哈希（`xxhash` `XXH3`） | 纯 Python `simhash64`（`8.81 ms`） | **`0.00782 ms`** | **`1,126x`** | `20 KB` HTML 精确变更门控 |
| 热守护进程调度（`/v1/dispatch`） | 重型 Python 冷导入（`1,881.3 ms`） | **`15.778 ms`** | **`119.2x`** | `127.0.0.1` Keep-Alive + Bearer 认证 |
| Go 轻量入口（`wsc.exe --help`） | Python CLI 冷启（`169.7 ms`） | **`5.49 ms`** | **`30.9x`** | 原生静态 Go 程序（Go-Python 回环 RTT `113.22 us`） |
| HTML 去噪 + Markdown（`selectolax` + Rust） | `trafilatura`（`4.42 ms/页`） | **`0.325 ms`** | **`13.6x`** | `selectolax.lexbor` 模板剪枝 + Rust `html-to-markdown` |
| 向量引擎导入（`usearch` / `sqlite-vec`） | `lancedb` + `pyarrow`（`1,155.7 ms`） | **`54.3 ms` / `140.2 ms`** | **`8.2x–21.3x`** | `<50K` 走 `sqlite-vec`，`>=50K` 自动切 `usearch` HNSW |
| 近似去重指纹（`simhash64`） | 纯 Python 分词循环（`8.81 ms`） | **`1.491 ms`** | **`5.9x`** | 字节直方图 CJK 兼容 64 位 SimHash |

### 真实 NTFS 物理体积对比（`scripts/slim_and_compact.py`）

统计口径严格采用 `(st_dev, st_ino)` 硬链接去重叠加 Win32 `GetCompressedFileSizeW` 实际分配字节，覆盖 `D:\Apps\WebSearchCrawl` 与 `Camoufox` 双盘总占用：

| 指标 | V2 瘦身前 | V2 瘦身后 | 实际变化 |
| --- | ---: | ---: | ---: |
| 双盘真实 NTFS 物理总占用 | `10,287.45 MiB` | **`3,986.97 MiB`** | **`-6,300.48 MiB`（`-61.24%`）** |
| 向量检索依赖解包占用（`lancedb`+`pyarrow` -> `sqlite-vec`+`usearch`） | `362.6 MiB` | **`< 2 MiB`** | **`-360+ MiB`** |
| `C:` 盘 `Camoufox` 物理占用 | `2,584.5 MiB` | **`0 MiB`**（NTFS 联接迁至 `D:` + `LZX`） | **`C:` 盘净释放 `2,584.5 MiB`** |

---

## 系统架构

```mermaid
flowchart TD
    Hosts["AI 客户端：Antigravity / Codex / Claude Code / WSL DSH"]
    CLI["Go 轻量入口：wsc.exe (5.49 ms)"]
    MCP["5 个 Stdio MCP 服务 + Streamable HTTP /mcp (2025-11-25)"]
    Daemon["本地热守护进程 (127.0.0.1 Keep-Alive + Bearer + Origin 403 + /ui)"]

    Hosts --> MCP
    Hosts --> CLI
    CLI -->|"113 us 回环 RTT"| Daemon
    MCP --> Daemon

    subgraph L1["Layer 1：多平台联网检索 (search/agent-reach)"]
        AR["59 个平台 + BanditRouter + Convex 融合 + rensa/SimHash 去重"]
        FBack["Tier-0 API -> Exa -> Open-WebSearch/DDGS/Bing-CN -> 本地 CLI 与 OpenCLI"]
        AR --> FBack
    end

    subgraph L2["Layer 2 与前沿能力：抓取、文档、记忆、监测、图谱"]
        Crawl["自适应抓取：domain_policy -> wreq/impit/curl_cffi -> Scrapling/C4AI -> 热池"]
        Docs["文档管线：pdf_oxide (0.31 ms) -> xberg -> anymd/MarkItDown -> 热 Docling"]
        Frontier["WARC (.warc.gz) | 双层 /extract (CSS + GBNF) | Watch+Diff | 三表 PPR 图谱"]
        Mem["SQLite WAL + FTS5 (CJK) + sqlite-vec (<50K) / usearch (>=50K)"]
        Crawl --> Frontier
        Docs --> Mem
        Frontier --> Mem
    end

    subgraph L3["Layer 3：反检测浏览器层 (browser/)"]
        Browsers["CloakBrowser (首选) -> fingerprint-chromium 150 -> Patchright 热池 / Camoufox / pydoll"]
    end

    subgraph GPU["V2 GPU 推理平面 (gpu/)"]
        Llama["llama.cpp b12921 win-vulkan-x64 (自动探测 Vulkan RTX | 零 PyTorch)"]
    end

    Daemon --> L1
    Daemon --> L2
    Crawl -->|"JS / WAF 自动升级"| L3
    Mem -.->|"可选本地向量 / 重排"| GPU
    Frontier -.->|"可选 GBNF 结构化提取"| GPU
```

### 目录结构映射

| 目录 | 所属层级 | 核心职责 |
| --- | --- | --- |
| [`core/`](./core/) | Layer 0 底座 | Windows Job-Object 进程树管控（`subproc.py`）、SSRF/跳转/凭据清洗守卫（`net_guard.py`）、`msvcrt` 跨进程锁（`locking.py`）、UTF-8 与 WSL 动态路径探测（`env.py`）、`orjson` 响应封装（`envelope.py`）、SQLite WAL 公共模块（`sqlite_util.py`）。 |
| [`daemon/`](./daemon/) 与 [`gpu/`](./gpu/) | 控制面与 GPU 平面 | 空闲自动回收的本地热守护（`server.py`）、统一 `2025-11-25` Streamable HTTP MCP + `SEP-1686` 持久化任务 + `/ui` 面板（`mcp_http.py`）、Go `1.27.4` 静态薄 CLI（`cli-go/`）及 `llama.cpp` Vulkan 推理侧车（`gpu/llama_sidecar.py`）。 |
| [`search/agent-reach/`](./search/agent-reach/) | Layer 1 检索层 | 59 平台检索与公开阅读路由、`BanditRouter`（Discounted UCB1）、Convex 融合、`rensa`/SimHash 去重、CPU `FlashRank` / Vulkan 重排、`research` 深度迭代环（`schema_version=1|2`）及 7 工具 stdio MCP 服务。 |
| [`crawl/`](./crawl/)、[`memory/`](./memory/)、[`extract/`](./extract/)、[`watch/`](./watch/)、[`media/`](./media/) | Layer 2 与前沿能力 | 自适应抓取管线、`ETag`/`304` 条件缓存、Best-First `/llms.txt` 爬行前沿、三级文档解析（`pdf_oxide` -> `xberg` -> 热 `docling_worker`）、ISO 28500 `.warc.gz` 归档、双层 `/extract`、`Watch + Diff`、分层向量检索与三表 PPR 知识图谱、`whisper.cpp` 转写路由及 10 工具 stdio MCP 服务。 |
| [`browser/`](./browser/) | Layer 3 浏览器层 | 反检测引擎路由（`best` 默认 `CloakBrowser` -> `fingerprint-chromium` 并发回退）、懒启动 `Patchright` 热池（`pool.py`）、`Camoufox`、`pydoll`、`cdp` 与 Windows 字体一致性审计。 |
| [`recon/`](./recon/) | Layer 4 专项侦察 | 配额感知三通道 GitHub 研究（`gh_recon.py`）与只读社交/站点桥接（`social_bridge.py` -> `mcporter`、`opencli`、`twitter-cli`、`openserp`）。 |
| [`telemetry/`](./telemetry/)、[`evals/`](./evals/)、[`skill/`](./skill/)、[`scripts/`](./scripts/) | Layer 5 观测与集成 | SQLite OTel 风格追踪账本、离线黄金评估集、统一 `web-search-crawl` 技能与 11 篇参考指南、垫片安装器、跨客户端同步、健康体检、许可证防火墙与全量验证套件。 |

---

## 2026 前沿能力

- **ISO 28500 `.warc.gz` 归档与离线回放（`crawl/warc_store.py`）**：抓取时保留原始 HTTP 响应字节、校验解压后 SHA-256 并脱敏敏感请求头，实现 `0.264 ms` 零网络确定性回放与可复现评测（`crawl warc`）。
- **双层结构化 `/extract`（`extract/engine.py`）**：第一层命中站点缓存 CSS 选择器，零 LLM 消耗；未命中时退回本地 Vulkan 侧车或远端模型的 GBNF 语法约束 JSON 提取（`crawl extract`）。
- **零 Token 变更监测 `Watch + Diff`（`watch/engine.py`）**：串联 HTTP `ETag`/`304`、`XXH3` 精确比对与 `simhash64` 汉明距离阈值，页面无实质变动时消耗零 Token（`crawl watch`）。
- **三表 PPR 本地知识图谱（`memory/graph.py`）**：在 SQLite WAL 内维护实体、有向关系与文本块溯源三张表，通过 Personalized PageRank 与递归 CTE 多跳遍历补强混合检索（`crawl graph`）。
- **统一 `2025-11-25` Streamable HTTP MCP（`daemon/mcp_http.py`）**：单一 `/mcp` 入口聚合检索、抓取与前沿工具，支持 `MCP-Protocol-Version: 2025-11-25`、`SEP-1686` 幂等任务去重、非法 `Origin` 拦截（`HTTP 403`）以及仅限本机访问的只读 `/ui` 面板。

---

## 快速上手

所有可变运行态资产（`venv`、`bin`、`browsers`、`node-tools`、`config`、`state`、`cache`）默认隔离在 `D:\Apps\WebSearchCrawl\`（可通过环境变量 `WSC_APP_ROOT` 覆写），保持源码仓库干净且不污染 `C:` 盘。

```powershell
# 1. 运行全栈健康体检（校验 5 层模块、59 个检索平台、浏览器与多端配置）
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\doctor.py

# 2. 使用 Go 轻量入口与本地热守护（已通过 D:\Apps\WebSearchCrawl\bin 加入用户 PATH）
wsc.exe --help
wsc.exe ping

# 3. 多平台联邦检索（含去重与重排）
agent-reach.cmd search all "agentic browser automation" --rerank --limit 5
agent-reach.cmd search huggingface "qwen" --limit 5

# 4. 自适应网页抓取、毫秒级 PDF 解析与前沿子命令
crawl.cmd fetch https://example.com/ --engine auto
crawl.cmd doc .\report.pdf --backend auto
crawl.cmd memory search "vector indexing" --limit 5
crawl.cmd watch list

# 5. 反检测浏览器体检与专项检索工具
browser-layer.cmd audit --engine best --headless --url https://example.com --json
gh-recon.cmd doctor
ddgs.exe text -q "Model Context Protocol" -m 5
defuddle.cmd parse https://example.com --md --json
open-websearch.cmd search "Model Context Protocol" --limit 3 --json
```

### 完整验证命令

```powershell
# 根仓库单元测试（104 passed）
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe -m pytest D:\workspace\web-search-crawl\tests -v

# Agent-Reach Windows 测试与 WSL POSIX 零跳过全量校验
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe -m pytest D:\workspace\web-search-crawl\search\agent-reach\tests -rs -q --tb=short
wsl.exe -d Ubuntu-24.04 -u <wsl-user> --exec env PYTHONPATH=/mnt/d/workspace/web-search-crawl/search/agent-reach ~/.cache/wsc-wsl-venv/bin/python -m pytest /mnt/d/workspace/web-search-crawl/search/agent-reach/tests -o cache_dir=/tmp/wsc-pytest-cache -rs -q --tb=short

# 端到端自检（43/43）、对抗安全验证（9/9）、黄金评估、微基准与许可证防火墙（222 包零违规）
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\selftest_all.py
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\adversarial_verify.py
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\evals\run_evals.py --json
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\bench_v2_verify.py
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\license_audit.py --strict
```

---

## 多客户端集成

升级后运行一次幂等同步脚本，即可将 **5 个原生 stdio MCP 服务**、**32 个用户 PATH 工具**、**5 份 Windows + WSL 技能镜像**与 **7 处默认优先路由规则**自动对齐（每次写入前自动备份并保留最近 10 份快照）：

```powershell
D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\sync_mcp_and_skills.py
```

| 客户端 / 作用面 | 自动同步项 |
| --- | --- |
| **Antigravity (AGY)** | `~/.gemini/config/mcp_config.json`（5 MCP）、常驻插件 `web-search-crawl-default`、`config.json` 启用开关与技能镜像 |
| **Windows Codex** | `~/.codex/config.toml`（5 MCP）、`~/.codex/AGENTS.md` 哨兵区块与技能镜像 |
| **Windows Claude Code** | `~/.claude.json`（5 MCP）、`~/.claude/CLAUDE.md` 哨兵区块与技能镜像 |
| **共享工作区与 WSL2** | `D:\workspace\AGENTS.md`、WSL `~/.dsh/AGENTS.md` / `~/.claude/CLAUDE.md` / `~/.codex/AGENTS.md` 与 WSL 技能镜像（WSL 用户名由 `core.env.wsl_user()` 动态探测，或通过 `WSC_WSL_DISTRO` / `WSC_WSL_USER` 显式指定） |

**5 个已注册原生 Stdio MCP 服务**：`agent-reach`（7 工具）、`crawl-kit`（10 工具）、`github`（`github-mcp-server v2.3.0`，28 个只读工具，运行时仅在内存注入 `gh` 令牌）、`context7`（2 个实时库文档工具）与 `deepwiki`（3 个仓库架构百科工具，经 SSRF 校验桥接）。

---

## 安全边界与许可证防火墙

完整威胁模型与漏洞披露流程见 [`SECURITY.md`](./SECURITY.md)。

- **SSRF 与重定向守卫（`core/net_guard.py`）**：仅允许公开 `http`/`https` 协议，拦截回环、RFC1918 内网、CGNAT、链路本地、云元数据 IP、IPv4 映射 IPv6 及整型/十六进制/八进制混淆地址，并在每次 30x 跳转前重新校验目标主机（仅显式传入 `--private` 时放行私网）。
- **子进程与守护进程加固（`core/subproc.py`、`daemon/server.py`）**：外部子进程运行于 Windows Job Object 内，具备硬超时与标准输出字节上限；本地热守护严格绑定 `127.0.0.1`、强制每次启动随机 `Bearer` 令牌，并在拒绝非法跨源请求（`HTTP 403`）前排空小请求体、关闭连接。
- **凭据隔离与脱敏**：`.env`、`mcporter.json`、`license.key` 与各平台 Cookie 严格存放在仓库外部运行目录中；绝不自动拷贝 WSL 私有 Cookie；错误日志与 WARC 头部自动清洗敏感令牌。
- **自动化许可证防火墙（`scripts/license_audit.py --strict`）**：强制运行态依赖符合宽松开源协议（`MIT`、`Apache-2.0`、`BSD`、`ISC`、`MPL-2.0`、`PSF-2.0`），阻止 GPL/AGPL/SSPL 污染（已审计 `222` 个包，`0` 拦截）。

---

<details>
<summary>核心上游复用与出处摘要（完整矩阵见 UPSTREAM-REUSE.md）</summary>

| 组件 | 上游仓库 | 版本 | 协议 | 角色 |
| --- | --- | --- | --- | --- |
| `Agent-Reach` | [Panniantong/Agent-Reach](https://github.com/Panniantong/Agent-Reach) | `1.5.0` + `v1.6.1` 修复 | MIT | 59 平台检索/阅读路由与 7 工具 MCP |
| `pdf_oxide` / `xberg` | [yfedoseev/pdf_oxide](https://github.com/yfedoseev/pdf_oxide) / [xberg-io/xberg](https://github.com/xberg-io/xberg) | `0.3.78` / `1.5.5` | MIT / Apache-2.0 | 亚毫秒 Rust 数字 PDF 与多格式文档解析 |
| `sqlite-vec` / `USearch` | [asg017/sqlite-vec](https://github.com/asg017/sqlite-vec) / [unum-cloud/USearch](https://github.com/unum-cloud/USearch) | `0.1.9` / `2.26.6` | MIT / Apache-2.0 | 分层 SQLite 向量检索（`<50K`）与 mmap HNSW（`>=50K`） |
| `selectolax` / `html-to-markdown` | [rushter/selectolax](https://github.com/rushter/selectolax) / [Goldziher/html-to-markdown](https://github.com/Goldziher/html-to-markdown) | `1.0.2` / `3.23.5` | MIT | C Lexbor DOM 剪枝 + Rust Markdown 转换 |
| `wreq` / `impit` / `curl_cffi` | [0x676e67/wreq-python](https://github.com/0x676e67/wreq-python) / [apify/impit](https://github.com/apify/impit) / [lexiforest/curl_cffi](https://github.com/lexiforest/curl_cffi) | `0.13.0` / `0.15.3` / `0.17.0` | Apache-2.0 / MIT | 多引擎 TLS JA3/JA4 HTTP 拟真 |
| `xxHash` / `rensa` / `warcio` | [Cyan4973/xxHash](https://github.com/Cyan4973/xxHash) / [beowolx/rensa](https://github.com/beowolx/rensa) / [webrecorder/warcio](https://github.com/webrecorder/warcio) | `3.8.2` / `0.6.0` / `1.8.2` | BSD-2 / MIT / Apache-2.0 | `XXH3` 哈希、Rust MinHashLSH 去重与 ISO 28500 `.warc.gz` |
| `llama.cpp`（`win-vulkan-x64`） | [ggml-org/llama.cpp](https://github.com/ggml-org/llama.cpp) | `b12921` | MIT | 零 PyTorch Vulkan GPU 推理侧车 |
| `CloakBrowser` / `Patchright` / `Camoufox` | [CloakHQ/CloakBrowser](https://github.com/CloakHQ/CloakBrowser) / [patchright-python](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) / [daijro/camoufox](https://github.com/daijro/camoufox) | `0.7.3` / `1.64.4` / `0.5.9` | MIT / Apache-2.0 / MIT (MPL-2.0 二进制) | 分层反检测 Chromium 与 Firefox 引擎 |
| `github-mcp-server` / `context7` / `opencli` | [github/github-mcp-server](https://github.com/github/github-mcp-server) / [upstash/context7](https://github.com/upstash/context7) / [jackwener/opencli](https://github.com/jackwener/opencli) | `v2.3.0` / `4.9.1` / `2.0.3` | MIT / MIT / Apache-2.0 | 官方 Go GitHub MCP、实时 SDK 文档与 171 站点适配器 |

完整出处、校验哈希与 Windows 本地适配记录请见 [`UPSTREAM-REUSE.md`](./UPSTREAM-REUSE.md)。

</details>

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。各第三方组件保留其原始宽松协议，详见 [`UPSTREAM-REUSE.md`](./UPSTREAM-REUSE.md)。
