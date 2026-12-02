# RFC V2: `web-search-crawl` 百倍本地提速、体积减半与 2026 前沿能力演进架构

> **状态：** `Implemented (Phases 5–8 Verified)`（已按 5 项最佳推荐方案完成全量落地、实机微基准闭环与对抗/自检验收）  
> **前置基线：** [`DEEP-ARCHITECTURE-RFC.md`](<file:///D:/workspace/web-search-crawl/docs/DEEP-ARCHITECTURE-RFC.md>)（Phase 1–4 已完整落地并验证通过：`82/82` 单元测试、`9/9` 对抗验证、`43/43` 全量自检）  
> **研究证据基线：** 6 路并发深度研究 + 红队独立核验（`262` 篇笔记外链 `0` 死链、报告 `128/128` 实测外链活跃可用 `errorCount: 0`），完整引证见 [`WebSearchCrawl百倍提速与体积减半深度架构调研.md`](<file:///D:/workspace/reports/WebSearchCrawl百倍提速与体积减半深度架构调研.md>) 与 [`_verification.md`](<file:///D:/workspace/research_notes/WebSearchCrawl百倍提速与体积减半深度架构调研/_verification.md>)。

---

## 0. 宿主机实测基线与“百倍提速”的物理学诚实拆解

Phase 1–4 彻底治好了“无域亲和、无重排去重、反向正文筛选、`ETag/304` 缺失”等表层胶水病，但在本机实际测量下，系统仍背负两座沉重的运行时与体积大山：**冷启动解释器与重型数据科学栈税**，以及 **双盘合计逾 `10 GiB` 的浏览器/PyTorch/缓存冗余**。

### 0.1 宿主机硬边界（2026-12-01/02 实机审计，非外推值）

| 维度 | 本机已实测事实（`已实测基线`） | 对 V2 架构的刚性约束 |
| :--- | :--- | :--- |
| **OS 与 CPU** | Windows 11 x64 + WSL2 `Ubuntu-24.04`；`Intel(R) Core(TM) i9-13900HX`（`24` 核 / `32` 线程） | 高并发异步采集可充分吃满多核，且同盘跨 WSL 读写互通 |
| **GPU 与驱动锁** | `NVIDIA GeForce RTX 5070 Ti Laptop GPU`（`12,227 MiB` VRAM，Blackwell `sm_120`，Windows 驱动 **`572.84`**，当前零使用） | 依据 NVIDIA 官方 Table 3，驱动 `572.84` 将 CUDA 上限硬锁在 **CUDA 12.8 Update 1 (`>=572.61`)**；`CUDA 12.9` 需 `>=576.02`，`CUDA 13.0–13.5` 需 `R580–R620` |
| **本地编译器矩阵** | 已预装 `go version go1.27.4 windows/amd64`、`Node.js`、`uv`、`Python 3.12.10`；**不存在** `rustc`/`cargo`/`cl.exe`/`gcc`/`cmake`/`zig`/`bun` | 严禁为了扩展编译引入 `850 MB–210 GB` Visual Studio / `rustup`（典型 `20–50 GB`）；原生 CLI 走 `go1.27.4`，计算面严格锁定 `--only-binary=:all:` 预编译轮子 |
| **冷启与导入耗时** | `crawl --help` = `169.7 ms`；`agent-reach --help` = `152.2 ms`；重型导入合计 **`1,881.3 ms`**（`lancedb` `1,155.7 ms` + `crawl4ai` `444.1 ms` + `trafilatura` `177.6 ms` + `curl_cffi` `103.9 ms`，另含 `flashrank` `54.6 ms`） | 控制面必须从“每次 `python.exe` 冷启动”转向 **Go 薄 CLI + 本地 `AF_UNIX` 常驻热守护**，并移除 `lancedb`+`pyarrow` |
| **解析与哈希单页基线** | `trafilatura to_markdown` = `4.42 ms/page`；纯 Python `simhash64` = `8.81 ms/page`；`html_to_markdown` 导入 `8.5 ms`、`impit` `3.9 ms`、`wreq` `2.9 ms`、`selectolax` `0.7 ms` | 热内驻留 + Rust/SIMD 计算面可交付真 `10x–8,800x` 加速，但仅在 `selectolax` 去噪前置后替代 `trafilatura` |
| **实机物理磁盘占用** | `D:\Apps\WebSearchCrawl` 逻辑 `10,657.3 MiB`，NTFS `(st_dev, st_ino)` 硬链接去重后实际物理 **`7,710.1 MiB`**（`2,947.2 MiB` 已硬链接共享）；叠加 C 盘 `Camoufox` **`2,584.5 MiB`** -> **真实唯一物理总基线 `10,294.6 MiB`**（`13,241.9 MiB` 逻辑） | 目标 `<50%` 物理红线为 **`<= 5,147.3 MiB`**；删除 `cache\uv`（逻辑 `2,564.8 MiB`）实际仅能收回 **`273.7 MiB`** 独占字节 |

### 0.2 “百倍提速”物理学诚实拆解表

工程上必须严禁把“本地缓存命中”混充“冷站实时抓取”。V2 所有性能汇报拆分为互不混淆的五条赛道：

| 执行阶段 / 场景 | 当前基线 (`已实测`) | V2 架构目标方案 | 理论/文献倍速与物理上限 | 诚实度定性（核心瓶颈） |
| :--- | :--- | :--- | :--- | :--- |
| **1. CLI 控制面 + 缓存命中** | `152.2–169.7 ms`（冷 CLI）~ `1,881.3 ms`（全栈导入） | Go `1.27.4` 静态薄 CLI + `AF_UNIX` (`afunix.sys`) 常驻热守护（`127.0.0.1` 回环兜底） | **`85x–950x`**（本地控制面与条件缓存命中压至 `<2 ms`） | **可实证兑现（待本机压测 `MsMpEng.exe` 扫描税）** |
| **2. 内容哈希与近重指纹** | 纯 Python `simhash64`：`8.81 ms/page` | `Cyan4973/xxHash` `XXH3` AVX2（文献 `31.5–59.4 GB/s`）+ Rust `rensa` / `simsimd` | **`>100x` ~ `>8,800x`**（`20 KB` `XXH3` `<1 µs`，近重 `<0.08 ms/page`） | **可实证兑现（纯 CPU/SIMD 算力受限域）** |
| **3. 静态 HTML 转 Markdown** | `trafilatura`: `177.6 ms` 导入 + `4.42 ms/page` | 守护进程常驻 + `selectolax 1.0.2` / `dom_smoothie 0.20.0` 剪枝 + `html-to-markdown 3.24.0` | **约 `8x–51x`**（`19–116 MB/s` 吞吐，`10 KB` 转换 `0.086–0.53 ms`；含去导入更佳） | **中等倍速（注意 `html-to-markdown` 自身无去噪，必须前置剪枝）** |
| **4. 原生数字 PDF 解析** | 冷启隔离 `Docling`: `10–15 s` 含 PyTorch 导入，处理 `~2.9 s/doc` | 第一级路由 **`pdf_oxide 0.3.78`**（文献 `3,830` 份公开 PDF 平均 **`0.8 ms/doc`**） | **`>1,000x`**（相对冷启子进程） | **仅限原生数字文本 PDF**；扫描件/复杂表仍为秒级（`xberg` `~2.8x`） |
| **5. 多主机异步批爬** | 串行或低并发 Python：`~1–5 pages/s` | 守护进程多核 HTTP/2 & HTTP/3 连接池并发（参考 `spider-rs/spider` 回环 `25.6k–35.7k pages/s`） | **`100x+` 聚合批吞吐**（`100–500+ pages/s` 跨异构域名） | **多域名批处理受单域礼貌与 WAN 带宽约束** |
| **6. 单 URL 公网实时冷抓** | `RTT + TLS 1.3 + TTFB + parse` | 连接复用 + `wreq 0.13.0` + 热池 / `Camoufox` | **`1.2x–3x` 物理天花板** | **绝无百倍**：受光速 RTT（`10–250 ms`）、TTFB、Turnstile / `Critical-CH`（[wreq#1299](<https://github.com/0x676e67/wreq/issues/1299>)）限制 |

> [!WARNING]
> **Windows Defender 隐藏税警告：** 在无代码签名的本地自编译 Go `.exe` 上，若未为 `D:\Apps\WebSearchCrawl\bin\` 设置 Defender 排除目录，Windows 实时防护 `MsMpEng.exe` 冷执行查杀仍可能叠加 **`20–100+ ms`**，具体差值须在编码前于本机直接对比实测关闭。

---

## 1. 物理体积减半工程：硬链接真相与 WOF 选择性透明压缩

直接按资源管理器“属性字节求和”规划磁盘清理存在 **`2,947.2 MiB` 的巨大测量幻觉**。因为 `uv` 在 `D:` 同卷下自动采用 `UV_LINK_MODE=hardlink`（[uv Caching Docs](<https://docs.astral.sh/uv/concepts/cache/>)），`{venv, venvs\docling, uv-tools, cache\uv}` 逻辑之和 `5,469.3 MiB` 实际只消耗 **`2,543.7 MiB`** 物理区块。因此 V2 瘦身脚本 `scripts/slim_and_compact.py`（规划中）必须全程以 NTFS `(st_dev, st_ino)` 唯一物理占量为准绳。

### 表 1：双盘真实物理占用分解与减半测算（单位均为 `MiB`）

| 存储层级与组件 (`已实测 inode 基线`) | 逻辑大小 | 真实物理基线 | 第一步：零损删减/合并后 | 第二步：WOF 策略与模型系数 | 保守终值 (`三内核独立`) | 激进零损终值 (`共享 fp-chromium`) |
| :--- | ---: | ---: | ---: | :--- | ---: | ---: |
| **`Camoufox` 浏览器本体 (`%LOCALAPPDATA%\camoufox`)** | 2,468.0 | 2,468.0 | 2,468.0 | `/exe:lzx` (`-40%` / `-50%`) | 1,480.8 | **1,234.0** |
| **`Camoufox` `geoip` 数据库 (`.mmdb`)** | 116.6 | 116.6 | 116.6 | **严禁压缩 (`0%`)** | 116.6 | **116.6** |
| **本地 Chromium 群 (`browsers\`)** | 2,894.9 | 2,894.9 | 1,399.9 *(激进 `959.4`)* | `/exe:xpress16k` (`-35%`) | 909.9 | **623.6** |
| **Python 环境 (`venv` + `docling` + `uv-tools`)** | 2,904.5 | 2,270.0 | 2,160.0 | `/exe:xpress16k` (`-40%`) | 1,296.0 | **1,296.0** |
| **冗余缓存清理 (`cache\uv` + `go`/`go-build`/`npm`)** | 3,600.6 | 1,309.5 | 0.0 | 删除 / `uv cache prune` | 0.0 | **0.0** |
| **`node-tools` (`238.6`) + `bin` (`93.8`)** | 332.4 | 332.4 | 332.4 | `/exe:xpress16k` (`-35%`) | 216.1 | **216.1** |
| **运行态缓存与状态目录 (`docling`/`browser-layer`/`flashrank`/杂项 + `state`/`work`)** | 924.1 | 924.1 | 924.1 | **严禁压缩 (`0%`)** | 924.1 | **924.1** |
| **系统总计（含跨桶硬链接 `~20.8 MiB` 差额与舍入）** | **13,241.9** | **10,294.6** | **7,380.2** *(激进 `6,939.8`)* | **`compact.exe` WOF 模型净减 `-2,457.5 MiB`** | **4,943.5 (`4.83 GiB`, `-52.0%`)** | **4,410.4 (`4.31 GiB`, `-57.2%`)** |

### 核心物理工程动作与硬约束（0 功能损失）

1. **浏览器同族版本去重与 `executable_path` 共享：**
   - **保守零损删除（`-1,495.0 MiB`）：** 移除过时 `playwright\chromium-1234`（`-426.7 MiB`）、两套 `chromium_headless_shell-1234/1248`（`-270.7 - 277.4 MiB`）、旧 `ffmpeg-1011`（`-3.4 MiB`）与 `cloakbrowser\chromium-156.0.8078.47.7-pro`（`-516.8 MiB`），保留 `CloakBrowser 158`、`fingerprint-chromium 150` 与 `Playwright chromium-1248`（亦解开 `crawl4ai==0.9.6` `playwright>=1.64.1` 与 `cloakbrowser==0.7.3` `<1.66` 交错拉出的双重版本）。
   - **推荐激进零损共享（再减 `-440.4 MiB`）：** 按 [Playwright Browsers Docs](<https://playwright.dev/python/docs/browsers>) 将 `browser/pool.py` 与 `browser/browser_layer.py` 中常规 Playwright/Patchright 启动参数统一以 `executable_path` 指向 `fingerprint-chromium` 并屏蔽 `playwright install` 自动拉取 `headless_shell`；中长期将非 C++ 隐身场景的 Playwright/Patchright 迁移至 **`pydoll 3.0.1`**（[GitHub](<https://github.com/autoscrape-labs/pydoll>)）、**`cdp-use 1.4.5`**（[GitHub](<https://github.com/browser-use/cdp-use>)）或已原生支持 `cloak` provider 的 **`pinchtab v0.15.2`**（[GitHub](<https://github.com/pinchtab/pinchtab>)），可消除 `playwright` (`106.2 MB`) + `patchright` (`107.8 MB`) 共 **`~204 MB` 重复 Node 驱动税**，且绝对不碰 **`AGPL-3.0`** 的 `zendriver`。
2. **死缓存与虚拟环境整理（`-1,309.5 - 110.0 = -1,419.5 MiB` 物理）：**
   - 直接清除毫无运行期引用的 `cache\go`（`601.1 MiB`）、`cache\go-build`（`280.7 MiB`）与 `cache\npm`（`154.0 MiB`）并运行 `uv cache prune`（收回 `273.7 MiB` 独占空间，硬链接保留不变）。
   - 将 `uv-tools` 中的 `boss-agent-cli==3.9.88` 合并入主 `venv`（使其与 `venv` 的 `patchright==1.64.4` 共享 inode，收回 **`~110 MiB` 物理**）；但 **`xiaohongshu-cli==0.6.4`** 因 `camoufox>=0.4.11 -> playwright<1.63` 与 `crawl4ai>=1.64.1` 硬冲突，保留轻量隔离环境。
   - **可选迁移：** 通过 `mklink /J` 将 C 盘 `Camoufox`（`2,584.5 MiB`）移至 `D:` 可释放 C 盘空间（注意总双盘物理体积变化为 `0 B`；Python `camoufox==0.5.9` 对 `CAMOUFOX_INSTALL_DIR` 的支持仅在 `apify/camoufox-js` 中明确验证）。
3. **选择性 NTFS WOF 压缩（`compact.exe`）与严格排除清单：**
   - **风险警示：** 保守方案终值 `4,943.5 MiB` 距离 `5,147.3 MiB` 红线仅剩 **`203.9 MiB`** 裕量，而实盘检查揭示 `Camoufox` 含大量伪装字体（`82__Apple Color Emoji.ttc` `192.1 MB`、`PingFang.ttc` `77.9 MB`、`314__Songti.ttc` `66.9 MB`、`22__STHeiti Light.ttc` `55.8 MB`）及**已预压缩 ZIP 归档**（`browser\omni.ja` `80.6 MB`、`omni.ja` `69.6 MB`）。若 `Camoufox` 实际 `LZX` 压缩比落至 `30%`，保守方案将反弹至 `5,190.3 MiB`。因此推荐采纳激进共享（`4,410.4 MiB`），并保留后续剥离 `venvs\docling` 内 `484.3 MB` `torch` 的备用杠杆。
   - **算法分区（依据 [Microsoft Learn compact](<https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/compact>) & [CompactGUI](<https://github.com/IridiumIO/CompactGUI>)）：** 活跃可读二进制与 Python/Node 环境（`venv`、`venvs\docling`、`uv-tools`、`node-tools`、`bin`、`browsers`）统一用 **`compact.exe /c /s /a /exe:xpress16k`**（16 KB 粒度块解压对 NVMe 随机读损耗极低）；静态备份引擎 `Camoufox` 本体目录使用 **`/exe:lzx`**。每次 `uv` 安装新轮子后触发增量 `compact`。
   - **严格排除名单（严禁 WOF，防原地改写解包放大与 SQLite 抖动）：** `D:\Apps\WebSearchCrawl\state\`、`work\`、`memory\`、所有 `.db`/`.db-wal`/`.db-shm`、`.lance`、`browser-layer\profiles\`（Chromium `User Data`）、`camoufox\Cache\geoip\`（`.mmdb`）、`cache\docling\`、`cache\flashrank\`、`logs\`。

---

## 2. V2 五大核心演进子系统与代码映射（Phases 5–8）

V2 在延续 Phase 1–4 `telemetry/ledger.py`、`crawl/cond_cache.py`、`crawl/domain_policy.py`、`browser/pool.py`、`research.py` (`deep_loop.py`)、`evals/run_evals.py` 的基础上，通过**统一热守护进程 + Vulkan 推理边车**将 `search/` 与 `crawl/` 融合为单一高频微内核架构：

```mermaid
flowchart TD
    CLI["Go 1.27.4 Thin CLI: wsc / crawl / ar"] -->|"AF_UNIX Primary or 127.0.0.1 Bearer Fallback"| DAEMON["Unified Warm Daemon: HTTP + Stdio Shim"]
    MCPCLIENT["AI Hosts: AGY / Claude / Codex"] -->|"Streamable HTTP 2025-11-25 or Stdio Shim"| DAEMON

    DAEMON -->|"Cold Docs Fast Path 0.8 ms"| PDFOX["pdf_oxide 0.3.78 or xberg 1.5.5 (MIT)"]
    PDFOX -->|"Scan or Complex Table Fallback"| DOCSERVE["Warm docling-serve v1.41.0 + LightOnOCR-2-1B"]

    DAEMON -->|"Web Search & Fetch"| ROUTER["BanditRouter + TLS (wreq 0.13.0 / impit 0.15.3)"]
    ROUTER -->|"Anti-Bot Escalation"| POOL["Shared Fingerprint Pool: fp-chromium / Cloak / Camoufox"]
    ROUTER & POOL -->|"HTML Prune & Extract"| EXTRACT["selectolax -> html-to-markdown / GBNF NuExtract-2.0"]
    EXTRACT -->|"Archive Raw Bytes"| WARC["warcio 1.8.2 .warc.gz Store (Post-Decompress SHA-256)"]

    EXTRACT -->|"Chunk & Index"| MEM["SQLite WAL + FTS5 + sqlite-vec / usearch + 3-Table PPR"]
    DAEMON -->|"Schedule Poll"| WATCH["Watch+Diff: ETag 304 + simhash64 Zero-Token Gate"]
    WATCH -->|"Changed & Above Threshold"| GPU

    MEM & EXTRACT -->|"Local Embedding / Rerank / VLM"| GPU["llama.cpp b12921 win-vulkan-x64 on RTX 5070 Ti"]
    GPU -->|"1.22 GB VRAM"| Q3E["Qwen3-Embed-0.6B Q8 + Voodisss Rerank Q8 (--pooling rank)"]
    GPU -->|"On-Demand 3.1-5.8 GB VRAM"| Q3VL["Qwen3-VL-4B/8B + NuExtract-2.0-2B/8B (GBNF)"]
    DAEMON -->|"AV Transcription"| AUDIO["whisper.cpp v1.9.6 (Default) or faster-whisper 1.2.1"]
```

### 2.1 子系统五（Phase 5）：Go 薄 CLI、`AF_UNIX` 守护进程与 10 个预编译 Rust/C 轮子

- **新增目录：** `daemon/`（`daemon/server.py`、`daemon/ipc.py`、`cli-go/`）。
- **Go `1.27.4` 薄客户端（`cli-go/cmd/wsc/`）：** 利用本机预装 Go 编译零外部依赖静态分发可执行文件（`go build -ldflags="-s -w"`），直接通过 `scripts/install_wrappers.py` 暴露为 `crawl.exe` / `ar.exe` / `wsc.exe`：
  - 纯本地只读信息（`--help`、`--version`）在 Go 进程内 **`<5 ms`（待本机测 Defender 开销）** 直接返回，零 Python 启动。
  - 业务命令先通过 Windows `AF_UNIX` 域套接字（[Microsoft Command Line Blog](<https://devblogs.microsoft.com/commandline/af_unix-comes-to-windows/>)）使用标准 `SOCK_STREAM` + `shutdown()` 投递，目录 ACL 仅限当前用户访问；遇到跨 WSL2 边界或低版本句柄受限时，自动回退带本地临时 Bearer 密钥的 `127.0.0.1` HTTP/2 回环（规避 Named Pipes 在连接抖动与 `NT AUTHORITY\NETWORK` DACL 审计上的复杂度 [Microsoft Named Pipes](<https://learn.microsoft.com/en-us/windows/win32/ipc/named-pipes>)）。
  - **独立无守护进程快速降级路径：** 当守护进程尚未拉起且用户禁止常驻时，在 Python 侧遵循显式函数内延迟导入原则（模拟 PEP 810 思想 [PEP 810](<https://peps.python.org/pep-0810/>)），把 `lancedb`/`trafilatura`/`curl_cffi`/`flashrank` 从顶层彻底剥离，仅按需加载 `wreq`（`2.9 ms`）+ `selectolax`（`0.7 ms`）+ `html_to_markdown`（`8.5 ms`）。
- **10 个零 MSVC `--only-binary=:all:` PyPI `win_amd64` 轮子清单（LTS 9 轮 `58.48 MB` / 主干 `xberg`+`pdf_oxide` 10 轮 `91.58 MB`）：**
  1. HTTP/TLS 拟真：`wreq 0.13.0`（`4.20 MB`, `Apache-2.0`, 实测导入 `2.9 ms` 对比 `curl_cffi` `103.9 ms`，[PyPI wreq](<https://pypi.org/project/wreq/>)）与 `impit 0.15.3`（`4.79 MB`, `Apache-2.0`, 导入 `3.9 ms`, [PyPI impit](<https://pypi.org/project/impit/>)）前置为 Tier-1 HTTP 首选、`curl_cffi` 留作特征互补回退。
  2. 流式去噪与极速转换：`selectolax 1.0.2`（`1.21 MB`, `MIT`, 导入 `0.7 ms`, [PyPI selectolax](<https://pypi.org/project/selectolax/>)）或 Rust Readability 移植 `dom_smoothie 0.20.0`（`MIT`, [niklak/dom_smoothie](<https://github.com/niklak/dom_smoothie>)）先剥离 `nav`/`footer`/脚本样板，再交由 **`html-to-markdown 3.24.0`**（`8.57 MB`, `MIT`, `19–116 MB/s`, [xberg-io/html-to-markdown](<https://github.com/xberg-io/html-to-markdown>)）转换，保留 `trafilatura` 作为模糊结构页面的高召回对照回退。
  3. 向量与全文档：`usearch 2.26.6`（`0.33 MB` + `numkong 7.8.7` `0.47 MB`, `Apache-2.0`, [PyPI usearch](<https://pypi.org/project/usearch/>)）、`sqlite-vec 0.1.9`（`0.28 MB`, zero-deps, `MIT/Apache-2.0`, [PyPI sqlite-vec](<https://pypi.org/project/sqlite-vec/>)）、`pdf-oxide 0.3.78`（`11.07 MB`, `MIT OR Apache-2.0`, [PyPI pdf-oxide](<https://pypi.org/project/pdf-oxide/>)）与 **`xberg 1.5.5`**（`57.00 MB`, `MIT`, **严禁附加 `[all]`/`[easyocr]` 避免暗拉 `torch`**, [PyPI xberg](<https://pypi.org/project/xberg/>)；或 LTS `kreuzberg 4.10.4` `34.97 MB`, [PyPI kreuzberg](<https://pypi.org/project/kreuzberg/>)）。
  4. 极速序列化与 SIMD 哈希：`msgspec 0.23.0`（`0.20 MB`, `BSD-3-Clause`, [PyPI msgspec](<https://pypi.org/project/msgspec/>)）与 `orjson 3.13.0`（`0.12 MB`, `MPL-2.0 AND (Apache-2.0 OR MIT)`, [PyPI orjson](<https://pypi.org/project/orjson/>)，不修改其源码则无扩散约束），叠加 `python-xxhash`（`XXH3`, `BSD-2-Clause`, [Cyan4973/xxHash](<https://github.com/Cyan4973/xxHash>)）、`rensa`（Rust MinHash, `MIT`, [beowolx/rensa](<https://github.com/beowolx/rensa>)）与 `simsimd`（`Apache-2.0`, [PyPI simsimd](<https://pypi.org/project/simsimd/>)）替换 `crawl/cond_cache.py` 中 `8.81 ms/page` 的纯 Python `simhash64` 循环与 `search/.../dedup.py`。
  5. 归档引擎：`warcio 1.8.2`（`0.04 MB`, `Apache-2.0`, [PyPI warcio](<https://pypi.org/project/warcio/>)）。

### 2.2 子系统六（Phase 6）：轻量化混合检索引擎与 `llama.cpp` Vulkan RTX 5070 Ti 推理平面

- **存储替换（改造 `memory/store.py`）：**
  1. 完全卸载 `lancedb 0.42.1` + `pyarrow 26.0.1`（收回 `362.6 MB` 解包空间与 `1,155.7 ms` 冷导入），继续沿用既有经实践验证的高效 **SQLite WAL + FTS5（`_cjk_bigrams`）** 作为元数据与中文全文检索唯一权威账本（比编译 `tantivy 0.27.0` 自定义分词器 [tantivy-py#25](<https://github.com/quickwit-oss/tantivy-py/issues/25>) 或启用尚处实验阶段的 `duckdb-vss` 持久化 [DuckDB VSS](<https://duckdb.org/docs/2.0/core_extensions/vss>) 更可靠）。
  2. **双段阈值自动向量路由：** 当活跃切片数 `< 50,000` 时，直接通过 **`sqlite-vec 0.1.9`** 在同一 `.db` 内完成事务一致的 AVX2 SIMD 扫描（单库零文件同步，[Vectorlite Benchmarks](<https://1yefuwang1.github.io/vectorlite/markdown/news.html>) 证实在中小规模下优于图索引建图耗时）；当索引切片跨越 `50,000` 并向 `100K–1M+` 增长时，无缝切换至磁盘内存映射 **`usearch 2.26.6`**（`i8` / `bf16` 量化 HNSW `view`），维持亚 5 ms ANN 查询且支持在无本地 GPU 时平滑退回既有 `_embed_hashed` 128 维确定性签名特征。
- **GPU 计算边车（新增 `gpu/llama_sidecar.py`，零 PyTorch / 零 CUDA 13 冲突）：**
  1. 针对主机 **RTX 5070 Ti（`12,227 MiB`, Driver `572.84`, CUDA `12.8` 天花板）**，拒绝会撞 `572.84` 报错退回的 `onnxruntime-gpu >= 1.29.0` (`cu13`)、已冻结功能的 `onnxruntime-directml 1.24.4` 与 `2.73 GB` `PyTorch cu128`，选用仅 **`36.33 MiB`** 压缩包的 **`ggml-org/llama.cpp b12921 win-vulkan-x64`**（`MIT`, [Release b12921](<https://github.com/ggml-org/llama.cpp/releases/tag/b12921>)）作为独立本地 HTTP `/v1` 推理边车，Python 导入膨胀 **`0 B`**。
  2. **模型选型与 `cls.output.weight` 修复：**
     - 嵌入模型：`Qwen/Qwen3-Embedding-0.6B`（`Apache-2.0`, `Q8_0` `609.5 MB`, [HF GGUF](<https://huggingface.co/Qwen/Qwen3-Embedding-0.6B-GGUF>)）服务 `POST /v1/embeddings`。
     - 重排模型：使用专门保留 `cls.output.weight` 与 `pooling_type = RANK` 的 **`Voodisss/Qwen3-Reranker-0.6B-GGUF-llama_cpp`**（`Apache-2.0`, `Q4_K_M` `378.1 MB` / `Q8_0` `609.5 MB`, [HF Voodisss](<https://huggingface.co/Voodisss/Qwen3-Reranker-0.6B-GGUF-llama_cpp>)），启动命令**必须传入 `--reranking --pooling rank --embedding`**，否则 `/v1/rerank` 会回归退化为 `~4.5e-23` 近零分。双 0.6B `Q8_0` 模型常驻显存仅 **`~1.22 GB`**（闲余显存 `>10.5 GB`）。

### 2.3 子系统七（Phase 7）：两级纯许可文档解析、视觉 DOM/OCR 与音视频转录

- **重构文档路由（升级 `crawl/doc_pipeline.py` 与 `crawl/docling_worker.py`）：**
  - **Fast Path 1（原生数字 PDF — `pdf_oxide 0.3.78`）：** 先做轻量跨页文本层探测；对于占日常 `80%–90%` 的数字 PDF，直接在守护进程内调用 `pdf_oxide`（`11.07 MB`, `MIT OR Apache-2.0`, 文献平均 `0.8 ms/doc`, `detect_headings=True`，[yfedoseev/pdf_oxide](<https://github.com/yfedoseev/pdf_oxide>)）或支持多格式/RAG 切片的 `oxidize-pdf 0.24.1`（`7.73 MB`, `MIT`, [PyPI oxidize-pdf](<https://pypi.org/project/oxidize-pdf/>)），彻底避免每次唤醒 `10–15 s` 的 `docling` 子进程。
  - **Fast Path 2（Office / 多格式 / 轻量版面 — `xberg 1.5.5`）：** 覆盖 `docx/pptx/xlsx/epub` 等多格式与轻结构 PDF，复用内置 `Docling Heron` RT-DETR v2 Apache-2.0 版面模型（`~2.8x` 快于传统 Docling，[xberg-io/xberg](<https://github.com/xberg-io/xberg>)），替代部分慢路径脚本。
  - **Complex / Scanned Fallback（按需热启 `docling-serve` + 视觉 VLM）：** 当遇到扫描影印件、复杂嵌套表或显式 `--doc-deep` 时，将 `docling_worker.py` 从冷子进程改造为闲置自动退出的常驻 **`docling-serve v1.41.0`**（`MIT`, [docling-serve](<https://github.com/docling-project/docling-serve>)）HTTP 单例（严格禁用 `force_ocr=True` 默认全局开启，辅以 `rapidocr-onnxruntime 1.4.4` 规避 `#2152`/`#2635` [docling#2152](<https://github.com/docling-project/docling/issues/2152>)）；并在视觉通道接入 **`LightOnOCR-2-1B`**（`Apache-2.0`, 约 `~2.0–2.5 GB` 显存 [HF LightOnOCR-2-1B](<https://huggingface.co/lightonai/LightOnOCR-2-1B>)）与通过 `llama-server` (`libmtmd` + `-c 8192+`) 按需挂载的 **`Qwen3-VL-4B-Instruct` (`Q4_K_M`+`mmproj` `3.11 GB`) / `8B` (`5.76 GB`)** 处理图表与可视化 DOM 抽取。
- **音视频本地转录（升级 `crawl_media` 后端）：**
  - 默认零依赖通道采用 **`whisper.cpp v1.9.6`**（`MIT`, CPU 版 `8.7 MB` 或可选基于本机 Vulkan 本地构建 `-DGGML_VULKAN=1`，避开 `701.5 MB` CUDA `12.4` 库膨胀，[ggml-org/whisper.cpp](<https://github.com/ggml-org/whisper.cpp>)）。
  - 高速可选通道支持 **`faster-whisper 1.2.1`**（`MIT`, `1.07 MB`）+ **`ctranslate2 >= 4.9.1`**（`22.04 MB`, PR `#2156` 已含 `sm_120` 编译目标 [CTranslate2 PR #2156](<https://github.com/OpenNMT/CTranslate2/pull/2156>)），严格检测系统 PATH 是否已备齐外部 **CUDA 12 (`cuBLAS`) + cuDNN 9 DLL** 后方开放 GPU 批转写。

### 2.4 子系统八（Phase 8）：四大 2026 前沿能力扩展与严格许可防火墙

1. **零 Token 稳态监控与增量 Diff 告警（新增 `watch/engine.py`）：**
   - 在现有 SQLite WAL 上新增 `watches`（`url`, `selector`, `json_pointer`, `interval_s`, `webhook_url`, `llm_predicate`, `last_etag`, `last_simhash64`）与 `watch_snapshots` 两表，省去安装 `changedetection.io` + `LiteLLM`。
   - 严格区分本地状态缓存与外部反代头以避免 `changedetection.io #2053` 式 `304` 异常（[Issue #2053](<https://github.com/dgtlmoon/changedetection.io/issues/2053>)）；仅当正文发生变化且提取子区域的 `simhash_64` / `XXH3` 指纹跨越阈值时，方才按需调用 `llama-server` 校验语义条件并写出增量 Diff、RSS Feed 与 Webhook 通知，稳态周期检查保持 **`0 LLM Token`**。
2. **两级抗漂移结构化抽取引擎（升级 `crawl_extract` -> `extract/engine.py`）：**
   - **一级（0 Token 确定性）：** 复用 `selectolax`、`crawl/hydration.py`（`__NEXT_DATA__`/RSC `self.__next_f`）与仿照 Crawl4AI `JsonCssExtractionStrategy` 的域级缓存选择器表（[Crawl4AI No-LLM](<https://raw.githubusercontent.com/unclecode/crawl4ai/main/docs/md_v2/extraction/no-llm-strategies.md>)）；内置“字段空值率突增/类型漂移”熔断器防止网站改版静默返回全空对象。
   - **二级（本地 GBNF Schema 兜底）：** 规则缓存未命中或页面结构剧烈异构时，下发基于 `JSON Schema` 编译生成的 `llama.cpp` **GBNF 语法约束**（[GBNF Guide](<https://raw.githubusercontent.com/ggml-org/llama.cpp/master/grammars/README.md>)）驱动 **`NuExtract-2.0-2B` 或 `NuExtract-2.0-8B`**（`MIT`，支持 `verbatim-string` 与 `null`/`[]`，[NuExtract-2.0-8B](<https://huggingface.co/numind/NuExtract-2.0-8B/raw/main/README.md>)），确保输出 100% 结构合规且严禁使用基座存疑的 `4B` 型号。
3. **三表 SQLite WAL 个性化 PageRank 局部知识图谱（升级 `memory/graph.py` + `research.py` v3）：**
   - 针对单机本地图谱增量更新场景，放弃携带高昂社区重算成本与已知缺陷的重型框架（如 `GraphRAG v3.3.0` 增量更新产生悬空 ID [graphrag#2540](<https://github.com/microsoft/graphrag/issues/2540>)、`LightRAG` 别名归并悬案 [LightRAG#1323](<https://github.com/HKUDS/LightRAG/issues/1323>)、`HippoRAG` 写入安全网隐患 [HippoRAG#191](<https://github.com/OSU-NLP-Group/HippoRAG/issues/191>)）。
   - 直接在既有 SQLite WAL 中落盘三张邻接表：`entities(id, canonical_name, type, aliases_json)`、`edges(src_id, rel, dst_id, doc_id, weight)`（双端索引 `(src_id, dst_id)` / `(dst_id, src_id)`）、`entity_passages(entity_id, chunk_id, score)`，在元数据表效仿 `LightRAG v1.5.8` 锁定当前 `embedding_model_id`；查询时通过局部稀疏幂迭代 **Personalized PageRank (PPR)**（辅以 SQLite 递归 CTE 2-hop 邻域回退）与 FTS5/Vector 进行关联重排，代码增重 **`<1 MB`**。
4. **统一双栈 `2025-11-25` Streamable HTTP MCP + `warcio` 确定性归档回放（升级 `daemon/mcp_http.py` + `crawl/warc_store.py`）：**
   - 将分离的 `agent-reach`（`7` 工具）与 `crawl-kit`（`10` 工具）收拢入同一个热守护进程内的统一路由，兼容原各自名称的轻量 **`stdio` 转发壳**与单端点 `127.0.0.1:<port>/mcp` **Streamable HTTP**（遵循 [MCP 2025-03-26](<https://modelcontextprotocol.io/specification/2025-03-26/basic/transports>) / [2025-06-18](<https://modelcontextprotocol.io/specification/2025-06-18/changelog>) / [2025-11-25](<https://modelcontextprotocol.io/specification/2025-11-25/changelog>)：非法 `Origin` 强返 **`HTTP 403`**、强制检查 `MCP-Protocol-Version`、返回 `structuredContent` + `resource_link` 省去全量文本直注上下文，并用 `2025-11-25` **`tasks` (`SEP-1686`)** 异步托管多跳 Deep Research 长任务以避免连接断开重试导致的重复写入 [MCP#3394](<https://github.com/modelcontextprotocol/modelcontextprotocol/issues/3394>)）。提供只读 `/ui` 页面及可选 `SEP-1865` `@modelcontextprotocol/ext-apps` 嵌入式遥测视图（针对已知 `Claude Desktop` iframe 问题 [ext-apps#671](<https://github.com/modelcontextprotocol/ext-apps/issues/671>) 自动以 `/ui` URL + `resource_link` 保底）。
   - 同时引入 **`webrecorder/warcio 1.8.2`**（`Apache-2.0`, `0.04 MB`, [PyPI warcio](<https://pypi.org/project/warcio/>)），把 HTTP 原始响应与子资源持久化为 ISO 28500 `.warc.gz`（显式对解压后正文字节流手工重算 SHA-256 并规范非 ASCII 头部编码，绕过 `warcio #74` 与 `#128` 缺陷 [warcio#74](<https://github.com/webrecorder/warcio/issues/74>) / [warcio#128](<https://github.com/webrecorder/warcio/issues/128>)），让任意引证复核和 CSS 提取实验可在零公网请求下百分百确定性重演。

### 2.5 商业合规硬门槛（License Firewall）

任何 V2 依赖合入、模型权重下载和打包发布前均须通过 `scripts/license_audit.py` 自动化校验：
- **允许默认进主干：** `MIT`、`Apache-2.0`、`BSD-2-Clause`、`BSD-3-Clause`（如 `wreq`、`impit`、`html-to-markdown`、`selectolax`、`usearch`、`sqlite-vec`、`pdf_oxide`、`oxidize-pdf`、`xberg`、`msgspec`、`xxHash`、`rensa`、`warcio`、`llama.cpp`、`docling-serve`、`whisper.cpp`、`Qwen3-Embedding/Reranker/VL`、`LightOnOCR-2-1B`、`NuExtract-2.0-2B/8B`、`pydoll`、`pinchtab`）；单独登记文件级 `MPL-2.0` 的 `orjson 3.13.0`。
- **仅作在线按需可选（禁入离线发行镜像）：** `FlashRank 0.2.10`（代码 `Apache-2.0`，但下载 ONNX 模型权重为 **`CC-BY-SA-4.0`**，[HF flashrank](<https://huggingface.co/prithivida/flashrank>)）。
- **红线硬拦截（禁止合入默认主线）：** **`pymupdf` / `pymupdf4llm`**（`AGPL-3.0`）、**`firecrawl/firecrawl`**（`AGPL-3.0`）、**`zendriver`**（`AGPL-3.0`）、**`rnet`**（`GPL-3.0`）、**`Marker` 权重**（`OpenRAIL-M` `$5M` 年营收/融资上限与竞品禁止条款）、**`MinerU 4.3.0`**（`LicenseRef-MinerU` 强制产品 UI 署名与营收上限违约自动终止 [MinerU LICENSE.md](<https://raw.githubusercontent.com/opendatalab/MinerU/master/LICENSE.md>)）、**`ReaderLM-v2` / `jina-reranker-v2/v3`**（`CC-BY-NC-4.0`）、**`NuExtract-2.0-4B`**（基座 `Qwen2.5-VL-3B-Instruct` 非商用许可冲突 [NuExtract-2.0-4B](<https://huggingface.co/numind/NuExtract-2.0-4B>)）。

---

## 3. 可回滚四波次演进路线（Phase 5 → Phase 8）与实施前本机基准门

V2 不采用推倒重写，而严格以**四波次灰度切换 + 兼容老路径开关**演进：

| 波次 | 目标边界 | 关键交付与回滚保险丝 | 上线后量化验收指标 |
| :--- | :--- | :--- | :--- |
| **Phase 5A：无损瘦身与合规门禁** | 物理占用 `10,294.6 MiB -> 4,410–4,944 MiB` | `scripts/slim_and_compact.py`（支持 `--dry-run`/`--apply`、`compact /exe:xpress16k|lzx` 与 WAL 严格排除）；`license_audit.py` CI 检查 | 双盘 `lstatSync` 物理唯一占用 **`<= 5,147.3 MiB`**；`selftest_all` `43/43` & `adversarial` `9/9` 零退化 |
| **Phase 5B：Go CLI + 热守护 + 10 Rust 轮子** | 控制面 `<2 ms` 与零 MSVC 解析加速 | `cli-go/` (`go1.27.4`) + `daemon/` (`AF_UNIX` + 回环兜底，保留 `WSC_DAEMON_DISABLE=1` 一键回退纯 Python）；`wreq`/`impit`、`selectolax`+`html-to-markdown`、`xxhash`/`rensa`、`msgspec`/`orjson` | `--help` 与缓存读取 `<5 ms`；批爬并发吞吐对比基线跃升；`evals` `Extraction F1` 与正文 SNR 无下降 |
| **Phase 6：轻存储迁移与 Vulkan GPU 边车** | `lancedb` 退场 + 12 GB RTX 5070 Ti 就位 | `memory/store.py` 切 `sqlite-vec`/`usearch`（保留 `_embed_hashed` 降级通道）；`gpu/llama_sidecar.py` 托管 Vulkan `Qwen3-Embedding/Reranker-0.6B` | 解包体积净减 `>350 MB`、`import` `<15 ms`；Reranker 分数正常非 `1e-23` 级退化；`Recall@K`/`NDCG@K` 持平或超越 Phase 4 |
| **Phase 7：高速文档与多模态流水线** | 原生 PDF 毫秒化 + VLM/ASR 赋能 | `crawl/doc_pipeline.py` 接入 `pdf_oxide 0.3.78` -> `xberg 1.5.5` -> 热启 `docling-serve` / `LightOnOCR-2-1B`；`Qwen3-VL-4B` + `whisper.cpp` | 数字 PDF 延迟入毫秒级；扫描表不触发 `#2152` 卡死；多模态音视频/OCR 任务纯 `MIT/Apache-2.0` 闭环 |
| **Phase 8：四大前沿能力与 Streamable HTTP** | Watch+Diff、`/extract`、GraphRAG、`.warc.gz` | `watch/engine.py`、`extract/engine.py` (GBNF `NuExtract-2.0`)、`memory/graph.py` (3 表 PPR)、`daemon/mcp_http.py` (`2025-11-25` `tasks`) + `crawl/warc_store.py` (`warcio`) | Watch 稳态 `0 Token`；`/extract` 漂移可恢复；多跳 `BrowseComp` 评测提升；`.warc.gz` 零网络回放 `100%` 复现 |

### 实施编码前必须在本机关闭的五项微基准验证（Pre-Implementation Checklist）

在真正修改任何 `D:\workspace\web-search-crawl` 生产代码之前，首先用独立临时压测脚本（不触及现有主干代码）关闭调研中留存的 5 项宿主机空白：
1. **Go `1.27.4` + Windows `AF_UNIX` + Defender (`MsMpEng.exe`) 实测**：对比未加入 Defender 排除列表前后，静态 `go build -ldflags="-s -w"` 二进制在 `i9-13900HX` 上的冷/热启动毫秒，以及 Windows 11 `afunix.sys` vs `127.0.0.1` 回环微秒往返 RTT。
2. **`compact.exe` 真实压缩比与 `Camoufox` 启动抖动**：实测 `XPRESS16K` 对 `venv` / `browsers` / `node-tools` 及 `LZX` 对 `Camoufox`（含 `fonts\` `.ttc` 与 `omni.ja`）的精确收缩率与首次启动时间差，并核查 `cache\browser-layer`（`190.2 MiB`）可安全清理比例。
3. **RTX 5070 Ti (`572.84`) `llama-server Vulkan` vs `CUDA 12.4 PTX` 及新轮子 `importtime`**：实测 `Qwen3-Embedding-0.6B`、`Voodisss/Qwen3-Reranker-0.6B`（`--reranking --pooling rank --embedding`）与 `Qwen3-VL-4B` 在 `win-vulkan-x64` 下的真实 **`ms / 100 docs`**；核实 `ctranslate2 4.9.1` 在当前机器上的 CUDA 12 / cuDNN 9 共享库就绪度；用 `python -X importtime` 精确测量 `sqlite-vec`、`usearch`、`pdf_oxide`、`xberg` 解包占地与导入毫秒。
4. **`venvs\docling` 去 `torch` 与 `LightOnOCR-2-1B` 运行时实测**：验证 `docling-slim` 搭配 `rapidocr-onnxruntime` 能否无损剔除 `484.3 MB` `torch`；检测 `LightOnOCR-2-1B` 在无 `vLLM` 的原生 Windows 下的合理推理路径。
5. **文档与图谱质量/延迟对照**：在同一 200 页多栏与复杂表格夹具上测试 `pdf_oxide 0.3.78` + `xberg 1.5.5` F1，对 `NuExtract-2.0-2B/8B` 测试脏 HTML 抽取效果，并压测 10 万至 50 万条边规模下 SQLite 递归 CTE vs 内存稀疏矩阵 PPR 的端到端查询耗时。

---

## 4. 启动 Phase 5 编码前必须由您共同拍板的 5 项核心架构权衡

1. **物理减半激进程度与 `torch` / `Camoufox` 处置策略：**
   - **选项 A（推荐，激进零损，预期 `4,410.4 MiB` / `-57.2%`）：** 在删除旧浏览器与死缓存（`-2,804.5 MiB`）、合并 `boss-agent-cli`（`-110.0 MiB`）的基础上，让 Playwright/Patchright 通过 `executable_path` 共享 `fingerprint-chromium`（再省 **`-440.4 MiB`**），并执行分层 `compact.exe` WOF 压缩（同时保留可随时 `compact /u` 解压及用 `ONNX` 剥离 `venvs\docling` `484.3 MB` `torch` 的后手，另外询问是否用 `mklink /J` 把 `Camoufox 2.58 GiB` 从 C 盘挪入 D 盘）。
   - **选项 B（保守三核保留，预期 `4,943.5 MiB` / `-52.0%`）：** 保留独立 `playwright\chromium-1248`（`436.4 MiB`），但该路线距离 `5,147.3 MiB` 减半红线仅剩 `203.9 MiB` 安全裕量，若 `Camoufox` LZX 压缩低于预期有超标风险。
2. **常驻热守护进程与 Windows Defender (`MsMpEng.exe`) 策略：**
   - **选项 A（推荐，按需懒启 + 空闲回收）：** CLI/MCP 首次调用自动在后台拉起统一热守护进程（承载热浏览器池、`usearch`、`llama-server`），默认空闲 $10\text{–}15$ 分钟无请求自动退出释放内存，兼顾 `<2 ms` 高频热复用与空闲 `0 RAM`；配合用户一次性将 `D:\Apps\WebSearchCrawl\bin` 加入本地 Defender 排除目录以消除 Go `.exe` 冷扫描毛刺。
   - **选项 B（开机常驻 Windows 服务 / Scheduled Task）：** 登录即驻留，彻底消除每天首次激活延迟，但后台长期固定占用少量 RAM。
   - **选项 C（纯无守护模式）：** 仅依靠 Python `import` 优化 + Rust 轮子加速（维持 `~30–80 ms` CLI 冷启），适合不愿在后台留任何进程的环境。
3. **RTX 5070 Ti（驱动 `572.84`）GPU 推理路线与显存驻留开关：**
   - **选项 A（推荐，当前零折腾 `llama.cpp win-vulkan-x64`）：** 不升级主机 NVIDIA 驱动，`36.33 MiB` Vulkan 后端即插即用，完全避开 CUDA 13 断档与 `2.73 GB` PyTorch；日常 `Embedding-0.6B` + `Reranker-0.6B` 仅占 **`~1.22 GB` 显存**，大体积 `Qwen3-VL-4B/8B`（`3.1–5.8 GB`）与 `LightOnOCR-2-1B` 用完自动卸载（例如设置空闲 `120 s` TTL），避免与本机游戏/Blender/其他 AI 应用抢显存。
   - **选项 B（升级显卡驱动至 `R580+`）：** 若您日常本来就会升级最新版 NVIDIA GameReady/Studio 驱动，未来可扩展更高吞吐的 CUDA 13 原生算子或 `faster-whisper` 批转录路径。
4. **商业许可防火墙（License Firewall）的严格执行边界：**
   - **选项 A（推荐，严格 `MIT / Apache-2.0 / BSD` 商业洁净基线）：** 默认全局禁止任何 `AGPL-3.0` / `OpenRAIL-M` / `LicenseRef-MinerU` / `CC-BY-NC-4.0` 代码与权重进入默认流水线；仅将已用多年的 `FlashRank`（权重 `CC-BY-SA-4.0`）标为“纯联网按需下载兜底、不入分发包”，新文档默认全量切至 `pdf_oxide` + `xberg` + `Docling` + `LightOnOCR-2-1B`。
   - **选项 B（仅个人本地自用豁免模式）：** 由于系统跑在本地开发机且不对外分发网络服务，是否允许通过显式开关 `--allow-noncommercial-local`（保留隔离告警但不默认开启）放开可选实验对比通道？
5. **四大 2026 前沿新功能的交付顺序与接口合并形态：**
   - **是否同意**将原本分离注册在各宿主客户端中的 `agent-reach`（`7` 工具）与 `crawl-kit`（`10` 工具）底层收拢为**单热守护进程双协议服务**（保持原 MCP 工具签名 100% 向后兼容的同时新增 Streamable HTTP `127.0.0.1:<port>/mcp` 与 `tasks` 长任务支持），并按 **“① `warcio` 确定性归档回放 + `/extract` GBNF → ② `Watch + Diff` 零 Token 监控 → ③ 3 表 PPR GraphRAG Deep Research v3”** 的优先级分波次上线？

---

## 5. 落地实现映射与本机实测验收结果（Phases 5–8）

已按上述 5 项最佳拍板方案完成全四阶段落地与实机验证（关键适配发现：Windows 端 CPython `3.12.10` 未暴露 `socket.AF_UNIX`，故热守护进程切换至实测单次往返仅 `113.22 µs` 的 `127.0.0.1` HTTP/1.1 Keep-Alive + 每用户 Bearer 令牌与 `Origin 403` 防护；`selectolax 1.0.2` 全库升级为 `selectolax.lexbor.LexborHTMLParser`）：

| Phase | 落地核心模块 | 本机实测量化结果（`2026-12-02`） |
| :--- | :--- | :--- |
| **Phase 5A（瘦身与合规）** | `scripts/slim_and_compact.py`、`scripts/license_audit.py`、`core/env.py`、`scripts/install_wrappers.py`、`crawl/engines/{c4ai_engine,scrapling_engine}.py` | 双盘真实唯一物理占用 **`10,287.45 MiB -> 3,986.97 MiB`（`3.89 GiB`, `-61.24%`）**；`Camoufox 2.58 GiB` 已迁入 `D:`（`LZX` `1.9:1`）；`license_audit --strict` `0` 拦截通过 |
| **Phase 5B（Go CLI + 热守护 + Rust 计算）** | `core/sqlite_util.py`、`daemon/{ipc,server}.py`、`daemon/cli-go/`（`bin/wsc.exe`）、`core/envelope.py`、`crawl/{cond_cache,models}.py`、`dedup.py` | `wsc.exe` `2.2 MiB` 热启 `5.49 ms`（`30.9x`，首跑冷扫 `226.21 ms`）；热守护分发 `15.78 ms`（较重导入 `119.2x`）；`XXH3` `0.0078 ms`；`simhash64` `1.491 ms`（`5.9x`）；`selectolax+html-to-markdown` `0.325 ms`（`13.6x`） |
| **Phase 6（轻量存储 + Vulkan GPU）** | `memory/store.py`（`sqlite-vec 0.1.9` / `usearch 2.26.6`）、`gpu/llama_sidecar.py`、`bin/llama/`（`llama.cpp b12921 win-vulkan-x64`）、`rerank.py` | 卸载 `lancedb+pyarrow`（`-362.6 MB`）；`usearch` 导入 `54.3 ms`、`sqlite-vec` `140.2 ms`（`8.2x–21.3x`）；实测识别 `Vulkan0: NVIDIA GeForce RTX 5070 Ti Laptop GPU (11856 MiB, 11088 MiB free)` |
| **Phase 7（文档与多模态）** | `crawl/doc_pipeline.py`（`pdf_oxide 0.3.78` -> `xberg 1.5.5` -> 温热 `docling_worker.py --serve`）、`media/transcribe.py`（`whisper.cpp` 默认 + CUDA 12/cuDNN 9 DLL 门控） | 原生数字 PDF `pdf_oxide` 实测 **`0.308 ms`**（较 `10 s` 冷启 Docling 快 `32,467x`）；`xberg 1.5.5` 与低密度扫描件自动升级均通过单测 |
| **Phase 8（2026 四大前沿能力）** | `crawl/warc_store.py`（`warcio 1.8.2`）、`extract/engine.py`（CSS 缓存+漂移熔断+GBNF）、`watch/engine.py`、`memory/graph.py`（3 表 PPR）、`daemon/mcp_http.py`（`2025-11-25` MCP + `SEP-1686` `tasks` + `/ui`） | `.warc.gz` 零网络校验回放 **`0.264 ms`**；漂移熔断、0 Token Watch、2-hop PPR 及 `Origin 403`/`tasks` 幂等均通过自动化测试 |
