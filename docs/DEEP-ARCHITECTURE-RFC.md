# RFC: `web-search-crawl` 深度架构演进与工程吸收方案

> **状态：** `Implemented (Phases 1–4 Verified)`  
> **基准代码库：** `D:\workspace\web-search-crawl`（已按拍板架构完整落地 Phase 1–4 工程升级并通过本地、上游、黄金评估集与对抗式校验）  
> **研究证据基线：** 6 路并发一手技术侦察 + 红队对抗审计，详尽引证与版本核验见 [`AI检索爬虫与深度研究工程架构调研.md`](<file:///D:/workspace/reports/AI检索爬虫与深度研究工程架构调研.md>) 及 [`_verification.md`](<file:///D:/workspace/research_notes/AI检索爬虫与深度研究工程架构调研/_verification.md>)。

---

## 0. 核心诊断：为什么这套五层架构目前仍停留在“表层工具封装”

我们当前构建的五层栈（`core/` → `search/agent-reach/` + `crawl/` + `browser/` → `recon/` → `skill/`）已经扎实解决了 **Windows 原生进程稳定、SSRF 防护、MCP 对接与多引擎连通性（Plumbing & Connectivity）** 等工程底座问题。但若以生产级 AI 检索与深度研究系统（如 Parallel / Exa、Crawl4AI / Firecrawl、Anthropic / Tongyi DeepResearch）的内核标准审视，现有实现仍主要停留在**“接口胶水与静态回退层”**，缺乏对 **检索排序、域亲和调度、上下文信噪比、复利记忆与量化评测闭环** 的深度工程控制。

### 表 1：当前代码库 8 项深层架构瓶颈逐点剖析

| 所属模块与精确位置 | 当前已核实实现状态 | 前沿生产架构标准与实证差距 | 直接造成的系统后果 |
| :--- | :--- | :--- | :--- |
| **`platforms.py` 检索主链路**（`L1415-1535` 等） | 采用固定顺序瀑布流（`Tier-0 → Exa → [X fast-path] → Tier-1 并发竞速 open-websearch/ddgs/bing-cn → searxng → local_cli_fallback`） | 前沿路由器采用查询意图拆解、子文档裁剪提取（Brave LLM Context、Exa Contents）、`datasketch` MinHash/SimHash 去重与 **Contextual Bandit / EWMA** 延迟-质量自适应调度 | 无法按问题类型动态选路（学术/代码/时政共用固定优先级）；跨引擎重复 URL 与 SEO 内容农场直灌下游 |
| **`research.py:compute_cormack_rrf`**（`L305-351`） | 仅基于精确 `url` / `DOI` 做未加权 Cormack RRF（`k=60`），注释亦自承非认知真实度分 | 混合融合领域 **Convex Combination** 已在实验上稳定击败纯 RRF；列表式 `0.6B` LBNL 重排（`jina-reranker-v3.5`）或轻量 ONNX（`FlashRank`）在本地剔除低质文档 | 高度相似镜像或微改标题页面重复占榜；多跳查询无法按“有用性/段落密度”重排，导致无关长文挤压上下文预算 |
| **`state.py:State`**（`L86-365`） | 本地目录按精确查询键保存短 TTL JSON 缓存与冷却时间戳；跨会话无语料累积能力 | 生产体系用 **`ETag` / `If-None-Match` (`304`)** 拦截无意义重建，并以 **LanceDB / SQLite FTS5** 沉淀跨会话复利知识与内容寻址快照 | 同一权威技术文档在不同会话被反复重抓与重复转译；无法跨任务复用历史精炼片段与溯源记录 |
| **`crawl/crawl.py:fetch(engine="auto")`**（`L90-231`） | 每次均冷启动按固定路径 `http → scrapling → c4ai → browser` 串行尝试（带 cookie 时直接抢占 `_BROWSER_SEM`） | 生产级抓取具备**每域名引擎亲和力记忆（Domain Affinity）**与**常驻热进程 + 瞬时隔离 `BrowserContext` 池** | 已知长期依赖无头渲染的 SPA 每次仍浪费 1 次 HTTP + Scrapling 试错；已知反爬域反复冷拉浏览器，拉爆 `p95` 延迟 |
| **`crawl/models.py` 正文抽提**（`L16-32`, `L161-173`, `L203-223`） | `L165` 存在 `if len(cand) > len(md): md = cand` 逻辑（倾向选用字数更长的 `markdownify` 输出）；`JS_MARKERS` / `CHALLENGE_*` 依赖前缀正则 | `ScrapingHub` 与 `WCXB` 实测证明**未剪枝的 Markdown 会使精确率跌至 `0.347`（`0.513 F1`）**，高 F1 依赖 `Trafilatura`/`PruningContentFilter`/`BM25ContentFilter` 及网络层拦截 `self.__next_f` (RSC)/XHR；PDF 依赖 `Docling`/`PaddleOCR-VL-1.6` | **致命逆向选择漏洞：** 页面导航栏与页脚越臃肿，`markdownify` 字数越长，反而覆盖掉前面干净抽取的正文；React 19/Next.js 应用未能直取结构化 RSC/API 载荷 |
| **`crawl/frontier.py:Frontier` + `Robots`**（`L15-241`） | 单表 `urls`（`depth, status, attempts`）+ 单租约锁实现的 FIFO/BFS 队列与 `Protego` robots 检查 | 工业级前沿切分为**主题优先级队列（Front Queues）+ 单主机时间堆（Back Queues）**，融合 `/llms.txt` 嗅探、`Retry-After` 令牌桶、URL 陷阱熔断与 SimHash 内容去重 | 大站批量抓取缺少主机级速率平滑与防日历陷阱配额，极易触发主机 `429`/封 IP 或在分页分支耗尽预算 |
| **`research.py:run`**（`L497-1065`）与 **`browser_layer.py`** | `research.py` 是静态单轮 `validate_plan → search → read → _build_passages` 批处理器；`browser_layer.py` 主选带外部 Key 门控的 `CloakBrowser`（1 并发免费席位） | 前沿 Deep Research 为**预算封顶迭代回路**（`KV-Cache` 稳定前缀 + 双态文件卸载 + `SOARS`/`Jev` 有用性门控 + 解耦 `CitationAgent`）；无头浏览器池严格隔离 Windows 原生路线与 `Chrome 136+` 默认配置禁令 | 单轮计划无法依据阅读发现的引用或矛盾信息动态追索一手源；浏览器层受外部免费 Key 席位与 Playwright 版本漂移（`#962`）牵制 |
| **`scripts/selftest_all.py`** 与 **`adversarial_verify.py`** | `43/43` 自检与 `9/9` 对抗强于安全边界与连通性契约 | 缺少离线/在线量化评估矩阵（`Recall@K`, `NDCG@K`, 剥离格式后的 `Extraction F1`, `Useful-Tokens-per-ms`, 引用蕴含率）及遥测反馈回路 | 任何策略改动只能感知“代码没报错、接口通了”，无法量化“检索更准了多少、噪声降了多少、尾延迟少了几秒” |

---

## 1. 目标架构：六大核心工程子系统深度吸收设计

为避免引入 Linux 专属组件导致的 Windows 运行崩塌或商业许可雷区，目标架构严格锚定 **“Windows 原生主力 + 可选 WSL2 (`Ubuntu-24.04`) 隔离边界 + `MIT/Apache-2.0/BSD-3` 许可优先”** 原则，构建如下 6 大相互协同的工程子系统：

```mermaid
flowchart TD
    Q["User Query / Research Goal"] --> QI["Query Intelligence: Intent Route and Sub-Query Split"]
    QI -->|"Code and Docs"| MCP["Fast Native MCPs: GitHub, Context7, DeepWiki"]
    QI -->|"Web and Social"| ROUTER["Bandit Router: EWMA Health and Hedged Fan-out"]

    ROUTER --> TIER0["Tier-0 AI Search APIs: Exa, Parallel, Brave Context, Valyu"]
    ROUTER --> TIER1["Tier-1 Meta Race: open-websearch, ddgs, bing-cn"]
    ROUTER --> WALLED["4-Tier Walled-Garden Chain: Protocol, Headless CLI, Isolated Browser, Public Web"]

    TIER0 & TIER1 & WALLED --> DEDUP["2-Stage Dedup: URL Norm and MinHash or SimHash"]
    DEDUP --> FUSION["Convex Combination plus Rerank: FlashRank CPU or jina-reranker-v3.5 GPU"]

    FUSION -->|"Need Full Page or File"| COND["ETag 304 and Digest Cache Check"]
    COND -->|"Cache Hit 2 to 3 ms"| MEM["Compounding Memory: LanceDB plus SQLite FTS5"]
    COND -->|"Cache Miss or Stale"| AFFINITY["Domain Affinity Policy and Frontier Queue"]

    AFFINITY -->|"Tier 1 TLS HTTP"| TLS["curl_cffi, wreq 0.13.0, impit"]
    AFFINITY -->|"Tier 2 Non-Stealth Render"| T2["Windows Patchright Warm Pool or WSL2 Lightpanda"]
    AFFINITY -->|"Tier 3 Heavy Anti-Bot"| T3["Camoufox Isolated Context with Recycle Budget"]
    AFFINITY -->|"PDF and Office Documents"| DOC["Docling MIT, MarkItDown MIT, PaddleOCR-VL-1.6"]

    TLS & T2 & T3 -->|"Intercepted RSC or JSON or HTML"| EXTRACT["High-SNR Extractor: Trafilatura, Fit Markdown, njsparser"]
    EXTRACT & DOC --> MEM

    MEM --> LOOP["Iterative Deep Research v2: KV-Cache Prefix, Offload, SOARS Gate, Citation Audit"]
    LOOP --> OUT["Verified Report with Claim-Span Provenance"]

    ROUTER & AFFINITY & EXTRACT & LOOP -->|"Span and Outcome Telemetry"| LEDGER["SQLite Telemetry Ledger and OTel GenAI"]
    LEDGER -->|"Discounted UCB1 Reward and CI Gate"| ROUTER
    LEDGER -->|"Update Tier and TTL"| AFFINITY
```

---

### 1.1 子系统一：查询智能、凸组合融合、本地重排与 Bandit 路由器

**新增模块边界：**
- `search/agent-reach/agent_reach/reading/query_intel.py`：规则优先的轻量意图分类器（区分 `code_docs`、`academic`、`chinese_social`、`time_sensitive`、`general_web`）与有界子查询拆解（参考 `Collab-RAG` [arXiv:2504.04915v1](<https://arxiv.org/abs/2504.04915v1>) 思想，但严格限定默认拆解数 $N \le 3$ 与单路 `top-k` 预算，防止扇出放大；对含糊时政/实体查询保留结构化澄清钩子 [Clarify-Then-Search](<http://arxiv.org/abs/2608.20357v1>)）。
- `search/agent-reach/agent_reach/reading/dedup.py`：接入 [`ekzhu/datasketch` `2.0.0`](<https://github.com/ekzhu/datasketch>)（MIT，Windows 原生支持）执行两阶段近重复聚类——先做规范化 URL/DOI 硬去重，再对标题+摘要+正文切片计算 MinHash-LSH / 64-bit SimHash（依据 [H3D 基准](<https://arxiv.org/abs/2607.08382v1>) 参数标定）折叠镜像站与洗稿转载，仅保留权威度最高的一条主记录，同时保留多源聚合计数作为加分信号。
- `search/agent-reach/agent_reach/reading/rerank.py`：
  1. **分数融合：** 在本地知识库与多路重召回场景中，用基于验证集校准的 **Convex Combination**（$S = \alpha \cdot \text{minmax}(S_{\text{dense}}) + (1 - \alpha) \cdot \text{minmax}(S_{\text{lexical}})$）取代未加权 RRF（依据 [arXiv:2210.11934v2](<https://arxiv.org/abs/2210.11934v2>) 证明参数调优后的凸组合稳定优于对超参敏感的 RRF）。
  2. **本地精排：** 在纯 CPU 宿主节点自动挂载 [`FlashRank` `0.2.10`](<https://github.com/PrithivirajDamodaran/FlashRank>)（Apache-2.0，纯 ONNX 运行时，零 PyTorch/Transformers 冷启重负）；若宿主机配有 GPU，按需路由至 0.6B Listwise 模型 [`jina-reranker-v3.5`](<https://arxiv.org/abs/2607.18152v1>)（BEIR 63.20 nDCG@10，支持 131K 长窗口整组列表排序），并通过 [`AnswerDotAI/rerankers` `0.10.0`](<https://github.com/AnswerDotAI/rerankers>)（Apache-2.0）统一抽象后端接口（规避对元数据标为 `license: null` 且存在推理不一致 Issue 的 `Qwen3-Reranker` 的硬绑定）。
- `search/agent-reach/agent_reach/reading/router.py`：用 **Contextual Bandit（带时间衰减的 Thompson Sampling / Discounted UCB1）+ EWMA 健康度状态机** 替换 `platforms.py` 当前固定瀑布流。每次选路记录决策策略与倾向得分（Propensity），当如 Brave LLM Context（[Docs](<https://api-dashboard.search.brave.com/documentation/services/llm-context>)）、Exa（[Pricing Docs](<https://exa.ai/docs/admin/pricing>)）或 Parallel（[PyPI `parallel-web`](<https://pypi.org/project/parallel-web/>)）出现延时毛刺或返回空页时，无需等待 429 彻底触发即可在分钟级平滑切流，同时保留 `5%–10%` 探索配额探测恢复中的引擎（框架依据 [Latency-Quality Contextual Routing](<https://arxiv.org/abs/2605.14241v2>)）。对冲请求（Hedged Requests）作为受限可选特性，严格配置总请求令牌桶与仅面向“零单次额外计费”的无状态引擎开放，避免误放大付费搜索账单。

---

### 1.2 子系统二：域名亲和策略、常驻热浏览器池与 RSC/XHR 载荷拦截

**红队纠偏（硬约束）：**  
依据 [`_verification.md`](<file:///D:/workspace/research_notes/AI检索爬虫与深度研究工程架构调研/_verification.md>) 对上游发布资产的实时核验，**`Lightpanda 1.0.6` 仅发布 Linux 与 macOS 二进制包，官方明确无任何 Windows 原生包，且 Issue [`#882`](<https://github.com/lightpanda-io/browser/issues/882>) 确认其尚不支持多上下文/多页面隔离**。因此绝不将 Lightpanda 纳入 Windows 原生执行层；仅可将其作为**显式启用的 WSL2 (`Ubuntu-24.04`) / Linux 容器单任务隔离旁路**。

**新增模块设计：**
1. **域名引擎亲和表（`crawl/domain_policy.py`）**：
   在本地 SQLite 中持久化 `domain_affinity` 表，记录每个域名的历史最优层级（`tier1_tls` / `tier2_patchright` / `tier2_wsl_lightpanda` / `tier3_camoufox`）、是否支持 `rsc_flight`、典型失败状态、EWMA 耗时与过期时间（`ttl_until`）：
   ```sql
   CREATE TABLE IF NOT EXISTS domain_affinity (
       domain TEXT PRIMARY KEY,
       preferred_tier TEXT NOT NULL,       -- 'http_tls' | 'patchright' | 'wsl_lightpanda' | 'camoufox' | 'cloakbrowser'
       extraction_mode TEXT DEFAULT 'auto',-- 'trafilatura' | 'fit_md' | 'rsc_json' | 'xhr_api'
       challenge_rate REAL DEFAULT 0.0,
       first_try_ok_rate REAL DEFAULT 1.0,
       ewma_latency_ms REAL DEFAULT 0.0,
       sample_count INT DEFAULT 0,
       updated_at REAL NOT NULL,
       ttl_until REAL NOT NULL
   );
   ```
   当 `fetch(url, engine="auto")` 被调用时，优先查 `domain_affinity`：对已知 Tier-B SPA 域名直接跳过浪费时间的 `http` + `scrapling` 冷试错；对已知 Tier-C 高对抗域名直接路由至指纹隔离层；每隔固定样本保留 5% 探测率降级试水，防止域名永远滞留在昂贵浏览器层。
2. **TLS 拟真协议客户端升级（Tier 1）**：
   保留 [`curl_cffi` `0.17.0`](<https://github.com/lexiforest/curl_cffi/releases/tag/v0.17.0>)（MIT，`win=3` 原生轮子）为主力，同时引入同样原生态支持 Windows (`x86_64/i686/aarch64`) 的 Rust 引擎 **`wreq` `0.13.0`**（Apache-2.0，仓库 [`0x676e67/wreq-python`](<https://github.com/0x676e67/wreq-python>)——**严正提示：PyPI 安装名必须为 `wreq`，PyPI 上 `wreq-python` 为 `404`**）与 [`impit` `0.15.3`](<https://github.com/apify/impit>)（Apache-2.0，`win=6` 轮子），增强 Akamai HTTP/2 `SETTINGS`/伪头部顺序与 Firefox 家族 TLS 指纹拟真覆盖面，以应对 Cloudflare **JA4 / JA4H / `h2h3_ratio_1h`** 边缘流量关联检测（[Cloudflare JA4 Signals](<https://blog.cloudflare.com/ja4-signals>)）。
3. **常驻热池与资产/水合拦截（`browser/pool.py` + `crawl/hydration.py`）**：
   - **Windows 原生进程池：** 长期守护单一热进程（首选屏蔽 `Runtime.enable` 检测的 [`Patchright` `1.64.4`](<https://github.com/Kaliiiiiiiiii-Vinyzu/patchright>) Apache-2.0 或 [`Pydoll` `3.0.1`](<https://github.com/autoscrape-labs/pydoll>) MIT），为每次抓取创建全新的 [`BrowserContext`](<https://playwright.dev/docs/browser-contexts>) 实现 Cookie/IndexedDB/Service Worker 零成本瞬时隔离与销毁；Tier 3 对抗级回退至 Windows 原生 [`Camoufox` `v159.0-beta.43`](<https://github.com/daijro/camoufox/releases/tag/v159.0-beta.43>)（内置 1,532 字体对齐包 `font-bundle-v4` 与软件渲染诚实上报），并强制绑定任务计数进程重启阈值以缓解 Camoufox 长期运行内存泄露（[`#245`](<https://github.com/daijro/camoufox/issues/245>)、[`#1060`](<https://github.com/daijro/camoufox/issues/1060>)）；`CloakBrowser`（[`0.7.3`](<https://github.com/CloakHQ/CloakBrowser>)）因二进制首次运行受外部邮箱 Key 门控且曾随 Playwright `1.65` 出现断点（[`Agent-Reach #962`](<https://github.com/Panniantong/Agent-Reach/issues/962>)），仅作为显式授权的备选升级路径，不再独揽唯一核心路径。
   - **资产屏蔽与载荷直取：** 在热上下文中注册 `page.route()` 规则，默认中止 `image`/`stylesheet`/`font`/`media` 请求（非视觉截图模式下）以大幅削减带宽与渲染时间；同步挂接 `response` 监听器与 Next.js RSC Flight 解析路径（`self.__next_f.push(...)`、`text/x-component` `RSC: 1` 载荷参考 [`novitae/njsparser`](<https://github.com/novitae/njsparser>)、`__NEXT_DATA__` 与 JSON-LD），优先直取源结构化数据后再进入 Markdown 裁剪。
   - **Agent 交互接口瘦身：** 与现有 `agent-browser v0.45.0`（[GitHub](<https://github.com/vercel-labs/agent-browser>)）与 `PinchTab v0.15.2`（[GitHub](<https://github.com/pinchtab/pinchtab>)）对齐，面向 Agent 暴露无障碍树索引（`@e1` / `ref`）与轻量 CLI 技能指令，默认避免吐出完整 HTML 或全页截图（[Playwright CLI](<https://playwright.dev/agent-cli/introduction>)）。
   - **Chrome 136+ 围墙花园隔离不变量：** 贯彻 [Chrome Remote Debugging Changes](<https://developer.chrome.com/blog/remote-debugging-port>) 安全规范，严禁向用户日常默认 `--user-data-dir` 强注调试端口；保持 `opencli` 扩展标签租约与独立非默认沙盒配置双轨并行，并在所有状态探针中复刻 [`bilibili-cli #38`](<https://github.com/jackwener/bilibili-cli/issues/38>) 教训——仅当明确收到 `401`/`403`/登录重定向壁垒时方标记失效，严禁网络超时误删用户本地凭证。

---

### 1.3 子系统三：高信噪比抽取与 Permissive-First 复杂文档流水线

**核心 Bug 根治与抽取升级（`crawl/models.py` v2）：**
1. **立即移除 `if len(cand) > len(md): md = cand` 反向筛选缺陷（`crawl/models.py:L165`）：**  
   实证基准已给出铁证：在 `ScrapingHub`（181 页）与 `WCXB`（511 页独立测试集 / 2,008 总页）上，盲目保留最长 Markdown 文本相当于主动拥抱导航栏、侧边栏和 Cookie 横幅（`Crawl4AI raw` 精度跌至 `0.347`、`0.513 F1`；`Jina Reader` 在第三方样本跌至 `0.184 F1`）（[Rob's Lab](<https://robertz.co/knowledge/computer-science/ai-llm-engineering/web-scraper-extraction-quality>)；[WebCrawlerAPI](<https://webcrawlerapi.com/benchmarks/scrape-quality>)）。
   重构方案应构建**三级确定性抽取瀑布**：
   - **L1（通用文章/文档正文）：** [`Trafilatura` `2.4.0`](<https://github.com/adbar/trafilatura>)（Apache-2.0，Windows 原生，静态文章达 `0.955 F1` / `10 ms` 级解析）作为首选主解析器，并在传入前已由上层浏览器/TLS 层补齐 JS 渲染 DOM，兼顾精确率与动态站点可用率。
   - **L2（多栏目/检索聚焦页面）：** 复用与扩展已安装 [`Crawl4AI` `0.9.6`](<https://github.com/unclecode/crawl4ai>) 的 `PruningContentFilter`（按文字/标签密度动态裁剪模板区块，将 `F1` 从 `0.513` 拉升至 `0.790`）与基于当前检索词的 `BM25ContentFilter`（[Crawl4AI Markdown Generation](<https://docs.crawl4ai.com/core/markdown-generation/>)），按需保留高相关段落；辅以 [`Defuddle` `0.19.13`](<https://github.com/kepano/defuddle>)（MIT）提取结构化元信息（并规避其已知 Quarto 表格头问题 `#395`）。
   - **L3（结构化零 LLM 提取）：** 在站点重复采集场景采用 `JsonCssExtractionStrategy`（[Crawl4AI No-LLM Strategies](<https://docs.crawl4ai.com/extraction/no-llm-strategies/>)）与 Scrapling 元素自适应指纹自愈（[`Scrapling` `0.5.2`](<https://github.com/D4Vinci/Scrapling>) BSD-3-Clause）或 RSC/XHR 载荷直解。暂不引入 `ReaderLM-v2`（因其 `cc-by-nc-4.0` 非商业许可限制且单页推理高达 `10.4 s`）。
2. **Permissive-First 复杂文档解析旁路（`crawl/doc_pipeline.py`）：**
   鉴于 [`_verification.md`](<file:///D:/workspace/research_notes/AI检索爬虫与深度研究工程架构调研/_verification.md>) 揭露的重大许可与基准冲突——[`MinerU` `4.2.3`](<https://raw.githubusercontent.com/opendatalab/MinerU/master/LICENSE.md>) 采用 `LicenseRef-MinerU-Open-Source`（强制在线服务 UI/文档署名及 >1 亿 MAU 或 >2,000 万美元月收商业门槛），[`Marker` `2.2.1`](<https://github.com/datalab-to/marker>) 模型权重绑定 `OpenRAIL-M` 且其 `OmniParseBench` 与 OpenDataLab `OmniDocBench` 存在版本错位与厂商对立自测偏置（[Real5-OmniDocBench](<https://arxiv.org/abs/2603.04205>)）——本架构确立如下**分流路由**：
   - **默认零显存主通道（MIT）：** Office (`DOCX`/`PPTX`/`XLSX`)、轻量文本走已安装的 [`MarkItDown` `0.1.9`](<https://github.com/microsoft/markitdown>)（MIT）；数字原生 PDF、科研论文结构化解析升级为 Windows 原生纯 CPU 可运行的 [`IBM Docling` `2.155.0`](<https://github.com/docling-project/docling>)（MIT，RT-DETR + TableFormer，支持输出带精确层级区块的 JSON/Markdown，[arXiv:2501.17887](<https://arxiv.org/abs/2501.17887>)）。
   - **重型复杂公式/扫描件增强通道（Apache-2.0，按需可选）：** 仅当 Docling 检测到低文本密度（扫描影印 PDF）或高密度数学公式/跨页合并表时，定向路由至 [`PaddleOCR-VL-1.6`](<https://github.com/PaddlePaddle/PaddleOCR>)（`0.9B` 专用 VLM，`Apache-2.0`，OmniDocBench 综合 **`96.34`**、公式 CDM `97.53`、表格 TEDS `94.76`，原生兼容 Windows/Linux）。

---

### 1.4 子系统四：复利本地检索记忆与 Best-First 礼貌爬行前沿

**一、为什么不采用 `sqlite-vec` 作为核心向量引擎：**  
红队审计证实，截至 2026 年 12 月，PyPI 官方稳定包 **`sqlite-vec 0.1.9` 仅支持暴力全表向量扫描（无 ANN 索引）**；其具备 `IVF`/`DiskANN` ANN 索引的 [`v0.1.10-alpha.4`](<https://github.com/asg017/sqlite-vec/releases/tag/v0.1.10-alpha.4>) 停滞在半年以上未转正的 GitHub Pre-release，且在 Windows 默认 Python `sqlite3` 上受扩展加载限制（`#13`）。因此，我们设计 **双引擎协同存储（`memory/store.py`）**：
- **强一致性关系与关键词核心（SQLite WAL + FTS5）：** 负责所有结构化状态与精确证据溯源——存储规范化 URL、内容 `SHA-256`、`ETag`/`Last-Modified`、`expires_at`、域名亲和度、`claims` 证据链以及 `FTS5` 词法全文倒排索引（BM25）。
- **无守护进程多模态列式向量库（[`LanceDB` `0.42.1`](<https://github.com/lancedb/lancedb/releases/tag/v0.42.1>)，Apache-2.0，Windows 原生 `pip` 轮子）：** 持久化全部已清洗网页正文分块（Passages）、PDF 章节表图切片（Blob V2）与版本化标签（Tags），提供磁盘零服务化混合检索；若未来扩展至多 Agent 并发写或千万级以上语料规模，平滑切换至支持原生 Payload BM25 + HNSW 的 [`Qdrant` `v1.20.2`](<https://github.com/qdrant/qdrant/releases/tag/v1.20.0>)（Apache-2.0）。
- **条件缓存替代危险的直接语义缓存：** 不得基于余弦相似度（如常见经验值 `~0.86`）直接短路研究结论以防“版本号/年份/否定词误命中”投毒。将**内容寻址缓存绑定至 HTTP `ETag`/`If-None-Match` (`304 Not Modified`) 与内容 `SHA-256`**：未修改页面 `2–3 ms` 直接返回已切片索引，彻底跳过渲染与 Markdown 重生成；动态 SSR 站则比对归一化主正文 SimHash/Diff，仅在出现语义增量时重嵌向量。

**二、Focused Politeness Frontier v2（`crawl/frontier.py` 重构）：**
将单表 BFS `urls` 队列升级为工业级 **Front Queues（优先级评分队）+ Back Queues（单主机礼貌队）** 模型（吸收 [`Crawl4AI Deep Crawling`](<https://docs.crawl4ai.com/core/deep-crawling/>) 与 [`Spider-rs`](<https://github.com/spider-rs/spider>) 设计）：
1. **快速边界发现：** 整站探测启动时优先按序检查 `robots.txt`、`sitemap.xml` 与 [`/llms.txt`](<https://llmstxt.org/>)，缩小瞎爬半径。
2. **Front Priority：** 按查询关键词相关性得分（`KeywordRelevanceScorer`）、URL 深度、路径语义（如 `/docs/`、`/api/`、`/blog/` 高优，`/tag/`、`/page/`、`?sort=` 降权）动态定序（Best-First）。
3. **Back Politeness & Trap Guard：** 按标准化 `scheme://host:port` 分桶调度，每主机维护动态令牌桶（遵守 `Retry-After` 头与 `429`/`503` 指数退避抖动 [Crawl4AI Multi-URL](<https://docs.crawl4ai.com/advanced/multi-url-crawling/>)）；内建重复路径段深度上限与查询参数组合配额，强制截断日历翻页与分面检索蜘蛛陷阱（Spider Traps）。

---

### 1.5 子系统五：迭代式 Agentic Deep Research 运行时（`research.py` v2）

把目前单轮批处理的 `research.py:run()` 升级为具备显式预算与防上下文腐烂纪律的 **有界状态机引擎**：
1. **双态文件系统卸载与 KV-Cache 前缀锁死：** 借鉴 Anthropic（[Multi-Agent Research](<https://www.anthropic.com/research/multi-agent-research-system>)）与 Manus 实战经验（[Manus Context Engineering](<https://manus.im/blog/Context-Engineering-for-AI-Agents-Lessons-from-Building-Manus>)）：全部抓取原文、PDF 解析全表与长终端日志必须直接写入受限沙盒文件系统（`research_notes/<run_id>/sources/`），仅向主编排器返回**渐进披露句柄**（文件相对路径 + 结构化标题大纲 + 含绝对字符偏移量的高密度片段 `_build_passages`）；系统提示与历史追加保持确定性只读前缀以最大化 KV-Cache 命中率。
2. **动态迭代收敛与三道质量门控：**
   - **循环结构：** `Plan / Gap Queue → Parallel Search & Progressive Read → Usefulness Gate → Evidence Claim Graph Update → Stopping Check → Converge`。
   - **有用性取代余弦相似度：** 引入如 GPT-Researcher [`v3.7.0` `Jev`](<https://github.com/assafelovic/gpt-researcher/releases/tag/v3.7.0>) 与 [`SOARS`](<https://arxiv.org/pdf/2611.32917v1>) 的轻量相关/有用性估计门控，主动降权 SEO 营销列表与冗余博客，优先沿文内链接追踪一手 GitHub 代码仓库、官方 Changelog 或 arXiv 论文原文。
   - **硬预算截止与 Beast Mode 兜底：** 效仿 [`node-DeepResearch` `v1.4.0`](<https://raw.githubusercontent.com/jina-ai/node-DeepResearch/main/README.md>)，对每轮设置 `token_budget`、`max_bad_attempts` 与借鉴 [`Structured Stopping`](<http://arxiv.org/abs/2608.13237v1>) 的充分性检查；预算逼近上限前自动触发收束模式（禁止再发起新检索，仅基于已落盘事实账本生成答案）。
3. **强制解耦的引用核验与矛盾识别：** 报告/结论汇总末尾必须经独立核验阶段校验每一条关键主张（Claim）是否与一手原文片段存在语义蕴含（Entailment），标记冲突数据源而非静默掩盖，堵死长程推理步数拉长导致的引用漂移风险（[arXiv:2605.06635](<https://arxiv.org/abs/2605.06635>)）。

---

### 1.6 子系统六：量化评估集（`evals/`）与 OTel/SQLite 遥测反馈闭环

彻底弥补 `selftest_all.py`“只测接口联通与安全、不测检索与提取质量”的盲区，建立两层自动化闭环：
1. **结构化遥测账本（`telemetry/ledger.py`）：**
   每次 `search`、`crawl` 与 `research` 调用在现有状态目录外追加写入只增型 SQLite 表 `telemetry_events`（与 [OTel GenAI Semantic Conventions](<https://github.com/open-telemetry/semantic-conventions-genai>) 属性字段语义对齐，具体字段稳定性在编码前再逐一核对上游 YAML）：
   ```sql
   CREATE TABLE IF NOT EXISTS telemetry_events (
       id INTEGER PRIMARY KEY AUTOINCREMENT,
       ts REAL NOT NULL,
       trace_id TEXT NOT NULL,
       op TEXT NOT NULL,                  -- 'search' | 'fetch' | 'extract' | 'doc_parse' | 'research'
       domain_or_platform TEXT NOT NULL,
       domain_tier TEXT,                  -- 'tier_a_static' | 'tier_b_spa' | 'tier_c_antibot'
       engine TEXT NOT NULL,
       policy TEXT,                       -- e.g. 'ducb1_v1' | 'manual'
       propensity REAL DEFAULT 1.0,
       cache_hit INT DEFAULT 0,           -- 0 | 1 | 2 (304 conditional hit)
       challenge_detected INT DEFAULT 0,
       total_ms REAL NOT NULL,
       stage_ms_json TEXT,                -- {'search_ms':..., 'fetch_ms':..., 'extract_ms':...}
       extracted_tokens INT DEFAULT 0,
       usable INT DEFAULT 1,              -- 0 if empty/challenged/error
       cost_usd REAL DEFAULT 0.0
   );
   ```
   以复合奖励函数 $R = w_q \cdot \text{usable\_or\_F1} - w_l \cdot \log(1 + \text{latency\_ms}) - w_c \cdot \text{cost} - w_b \cdot \mathbb{I}[\text{block/empty}]$ 定时回写 `router.py`（权重调整）与 `domain_affinity`（层级升级/降级、按域名实际变更率动态收缩或延长缓存 TTL）。
2. **离线黄金评测集与 CI 回归门（`evals/run_evals.py`）：**
   - **检索集：** 抽取中文多域检索样本（对标 [BrowseComp-ZH](<https://arxiv.org/abs/2504.19314>) 的 20–50 题高难短答子集）与时变事实探针（对标 [FreshQA](<https://github.com/freshllms/freshqa>)），度量 `Recall@K`、`NDCG@K` 与时敏拒答/更新准确度。
   - **抽取集：** 构建跨静态技术博客、Next.js 文档、电商/新闻与复杂 PDF 的本地金标夹具（隔离离线可复现评估），剥离 Markdown 格式符后计算 **`Extraction F1`、`Boilerplate Ratio (1 - Precision)`** 与 **`Useful-Tokens-per-ms`**，严防再次出现 `len(cand) > len(md)` 式退化。
   - **延迟与可用性 SLI 报表：** 分域统计 `first_attempt_usable_rate` 与分阶段 `p50 / p95 / p99`（严禁让 `2–3 ms` 缓存命中掩盖 `5.4–8.3 s` 浏览器冷启动尾延迟）。

---

## 2. 开源复用 vs 自研评估矩阵（遵循 `d:\workspace\AGENTS.md`）

| 能力领域 | 候选上游项目 | 核验版本与许可协议 | Windows 原生 vs WSL2 兼容性 | 开销 / 账号与工程风险 | 决策结论 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **本地去重** | [`ekzhu/datasketch`](<https://github.com/ekzhu/datasketch>) | `2.0.0`, **MIT** | **Windows 原生纯 Python/NumPy** | 内存 <50MB，零网络与账号风险 | **Adopt（立即引入）** |
| **本地 CPU 重排** | [`FlashRank`](<https://github.com/PrithivirajDamodaran/FlashRank>) / [`rerankers`](<https://github.com/AnswerDotAI/rerankers>) | `0.2.10` / `0.10.0`, **Apache-2.0** | **Windows 原生 ONNX（免 PyTorch）** | 模型几十至百 MB；极低冷启延时 | **Adopt（CPU 默认重排器）** |
| **高精度 Listwise 重排** | [`jina-reranker-v3.5`](<https://arxiv.org/abs/2607.18152v1>) | 0.6B LBNL（以 HF 卡片/商业许可核对为准） | 需 GPU 推理发挥全速（Transformers/ONNX） | 占用 ~1.5GB 显存；无 GPU 机器过慢 | **Adapt（GPU 可选增强）** |
| **高精准静态抽取** | [`Trafilatura`](<https://github.com/adbar/trafilatura>)（已安装） | `2.4.0`, **Apache-2.0** | **Windows 原生纯 Python** | 仅 ~10 ms/页；单用无法处理客户端 SPA | **Adopt（与浏览器 DOM 串联主用）** |
| **HTML 剪枝与深爬策略** | [`Crawl4AI`](<https://github.com/unclecode/crawl4ai>)（已安装） | `0.9.6`, **Apache-2.0** | **Windows 原生运行** | `PruningContentFilter` 与 `BestFirst` 算法经实证有效 | **Adopt / Adapt（深入启用隐藏内核）** |
| **自愈选择器与 TLS 抓取** | [`Scrapling`](<https://github.com/D4Vinci/Scrapling>)（已安装） | `0.5.2`, **BSD-3-Clause** | **Windows 原生运行** | 主打元素追踪，需配合 `Trafilatura` 去噪 | **Adopt（定点规则/结构抽取场景）** |
| **全栈重容器对比** | [`Firecrawl`](<https://github.com/firecrawl/firecrawl>) | `v2.11.0`, **AGPL-3.0** | 强依赖 Docker Compose + NuQ PostgreSQL | AGPL 强传染；架构模式值得借鉴而非强绑定服务 | **Defer（仅吸收架构思路，不引入全套服务）** |
| **零成本数字 PDF 解析** | [`IBM Docling`](<https://github.com/docling-project/docling>) | `2.155.0`, **MIT** | **Windows 原生 CPU 友好** | 模型首次下载；处理速度约数秒/文档（CPU） | **Adopt（Phase 3 升级复杂文档主力）** |
| **高难度公式/扫描 OCR** | [`PaddleOCR-VL-1.6`](<https://github.com/PaddlePaddle/PaddleOCR>) | `3.7.0`, **Apache-2.0** | **Windows/Linux 原生（建议 GPU）** | 需匹配 Windows CUDA/Paddle 运行环境 | **Adopt（Phase 3 按需路由旁路）** |
| **受限 PDF 解析器对比** | [`MinerU`](<https://raw.githubusercontent.com/opendatalab/MinerU/master/LICENSE.md>) / [`Marker`](<https://github.com/datalab-to/marker>) | `4.2.3` (`LicenseRef`) / `2.2.1` (`OpenRAIL-M`) | Windows 原生可跑 | **在线服务强制署名与大规模商业/权重门槛** | **Reject 默认内置（仅供自用评测对照）** |
| **TLS 指纹 HTTP 客户端** | [`curl_cffi`](<https://github.com/lexiforest/curl_cffi>) + [`wreq`](<https://github.com/0x676e67/wreq-python>) + [`impit`](<https://github.com/apify/impit>) | `0.17.0` (MIT) / `0.13.0` / `0.15.3` (Apache-2.0) | **全员 Windows 原生预编译轮子** | PyPI 安装 `wreq`（非 404 的 `wreq-python`） | **Adopt（Tier 1 并行互补）** |
| **超轻量 JS 渲染引擎** | [`Lightpanda`](<https://github.com/lightpanda-io/browser>) | `1.0.6`, **AGPL-3.0** | **仅支持 Linux/macOS**，无 Windows 包 | 单上下文限制（`#882`）；须放 WSL2 单进程沙盒 | **Defer / WSL2 Optional（绝不放原生主链）** |
| **反爬隔离浏览器运行时** | [`Patchright`](<https://github.com/Kaliiiiiiiiii-Vinyzu/patchright>) + [`Camoufox`](<https://github.com/daijro/camoufox>) | `1.64.4` (Apache-2.0) / `v159` (`MIT`+`MPL-2.0`) | **Windows 原生运行** | `Camoufox` 须配任务计数重启防内存泄漏 | **Adopt（替换热池重心，摆脱 Key 门控单点）** |
| **多模态持久向量存储** | [`LanceDB`](<https://github.com/lancedb/lancedb>) + `SQLite FTS5` | `0.42.1`, **Apache-2.0** | **Windows 原生无守护进程嵌入** | 规避 `sqlite-vec 0.1.9` 纯暴力检索限制 | **Adopt（Phase 3 本地复利知识库核心）** |
| **高并发分布式向量库** | [`Qdrant`](<https://github.com/qdrant/qdrant>) | `v1.20.2`, **Apache-2.0** | 需独立守护进程或 Docker | 适合未来升级多 Agent 高并发服务 | **Defer（预留抽象接口，按需平滑升级）** |
| **社交生态与安全桥接** | [`Agent-Reach`](<https://github.com/Panniantong/Agent-Reach>) + [`OpenCLI`](<https://github.com/jackwener/OpenCLI>) + [`twitter-cli`](<https://github.com/jackwener/twitter-cli>) | `v1.6.1` (MIT) / `v2.0.3` / `v0.9.0` (Apache-2.0) | **Windows 原生 / Chrome 隔离配置目录** | 已集成；强化不误删令牌、不触碰 Chrome 默认配置 | **Retain & Harden（保持原有账号隔离不变）** |

---

## 3. 分阶段演进路线图（Phase 1 → Phase 4）

### Phase 1：零额外重型基建的高收益止血与可观测基线（优先落地）
- **核心动作：**
  1. 修复 `crawl/models.py:L165` 的 `len(cand) > len(md)` 逆向抽取 Bug，确立 `Trafilatura 2.4.0` + `Crawl4AI PruningContentFilter / BM25ContentFilter` 为正交去噪链路。
  2. 为 `http_engine.py` 与 `state.py` 增加 **`ETag` / `Last-Modified` / `304 Not Modified`** 条件缓存与 `SHA-256` 语义增量比对。
  3. 落地 `crawl/domain_policy.py`（SQLite 域名亲和缓存）与 `browser/pool.py`（Windows 原生 `Patchright` 热进程 + 瞬时 `BrowserContext` 池 + 静态资源中止），并在 `crawl/hydration.py` 加入 `__NEXT_DATA__` / RSC `self.__next_f` / `text/x-component` 载荷直取（[Crawl4AI No-LLM](<https://docs.crawl4ai.com/extraction/no-llm-strategies/>)）。
  4. 新建 `telemetry/ledger.py` 与首批 `evals/` 黄金测试集（重点测剥离格式后的 `Extraction F1`、`Boilerplate Ratio` 与分阶段 `p50/p95` 耗时）。
- **预期效果：** **0 新增重量级服务进程**，显著消减页面模板噪声与重复 SPA 冷启动长尾延迟，一切改动量化可见。

### Phase 2：检索排序与路由智能化跃升
- **核心动作：**
  1. 接入 `datasketch 2.0.0` 实现搜索结果两阶段近重复聚类（URL + SimHash/MinHash）。
  2. 引入 `query_intel.py` 与 `rerank.py`（纯 CPU 默认 `FlashRank 0.2.10` ONNX；GPU 可选挂载 `jina-reranker-v3.5`），并将多源融合升级为经校验集标定的 **Convex Combination**。
  3. 上线 `router.py`（基于 `telemetry_events` 的时间衰减 Thompson Sampling / Discounted UCB1 + EWMA 熔断健康度）替换静态瀑布流；补充 `wreq 0.13.0` + `impit 0.15.3` 至 Tier 1 HTTP 拟真梯队。
- **预期效果：** 在 `Recall@K`、`NDCG@K` 及异常引擎自动避险响应速度上实现质变，多引擎冗余与近重复网页不再污染下游。

### Phase 3：复利检索记忆、Best-First 礼貌爬行前沿与复杂文档解析
- **核心动作：**
  1. 落地 **`LanceDB 0.42.1` + `SQLite FTS5`** 双引擎复利知识库（网页切片、历史摘要与追溯图谱持久化）。
  2. 重构 `crawl/frontier.py` 为 **Front Priority + Back Per-Host Politeness Token Bucket**，接入 `/llms.txt` 与 `sitemap.xml` 优先发现、URL 陷阱熔断与 SimHash 内容去重。
  3. 集成 **Permissive-First** 文档解析通道：Windows 原生 [`IBM Docling 2.155.0`](<https://github.com/docling-project/docling>)（MIT）接管学术/财报 PDF，必要时路由至 `PaddleOCR-VL-1.6`（Apache-2.0）；如开启 WSL2 算力沙盒，挂载 `Lightpanda 1.0.6` 作为单任务非对抗高速渲染通道。
- **预期效果：** 跨会话研究形成复利积累，整站抓取不再盲目泛洪，复杂多栏表格和科研 PDF 的可用解析精度大幅跨越 `MarkItDown`。

### Phase 4：迭代式 Deep Research 运行时 v2 与多跳基准闭环
- **核心动作：**
  1. 升级 `research.py` 为带边界的状态机回路：强制 **KV-Cache 只读前缀 + Manus 式文件卸载与渐进式 `passages` 加载** + 有用性门控（`Jev` / `SOARS` 思路）+ 充分性截停 + 独立 `CitationAgent` 语义蕴含校验。
  2. 建立小规模可自动回归的多跳评测夹具（参考 `BrowseComp-ZH` / `FreshQA` 题型），在 Git CI / 本地 `selftest` 后门控运行并输出系统级质量趋势报告。

---

## 4. 进入 Phase 1 编码前必须共同拍板的 5 个核心架构权衡

1. **浏览器池常驻策略与内存预算：** 我们应当把 Windows 宿主常驻 `Patchright` 热浏览器进程（预计占用约 `250–450 MB` 常驻内存，实现百毫秒级瞬时 `BrowserContext` 切换）设为 MCP 常驻服务启动，还是仅在批量/多页研究会话期间懒启动并在空闲 $N$ 分钟后自动回收？
2. **Tier 2 高速渲染层是否启用 WSL2 `Lightpanda` 旁路：** 鉴于本机已具备 WSL2 `Ubuntu-24.04` 环境（且实证可跨文件互通），我们是否在 Phase 1 暂时纯用 Windows 原生 `Patchright`（简单零跨边界），等到 Phase 3 批量站爬并发上升时再通过单任务 WSL2 进程按需挂载 `Lightpanda`？
3. **本地重排器默认硬件档位（纯 CPU vs GPU 显存）：** 本机目标运行负载是否更倾向于“默认纯 CPU 秒级静默运行 **`FlashRank` ONNX**”，仅在显式声明复杂研究（如 Deep Research 精排）时才加载 `0.6B` 模型（`jina-reranker-v3.5` / `bge-reranker-v2-m3`）以避免长期占用约 `1.5 GB+` GPU 显存？
4. **Tier-0 商业 AI 搜索 API 组合策略：** 基于最新价格与子文档提取实证，在现有的 Exa 与免费元搜索之上，是否首选接入 **Brave LLM Context**（单次返回可控 Token 切片）与 **Parallel**（低门槛单次检索）或 **Valyu**（学术/SEC 专线），并在路由器层面设置严格的单日/单次预算上限与无密钥零依赖退化契约？
5. **复杂 PDF 解析管线的启动阈值：** `IBM Docling`（MIT，CPU 可运行）首次冷运行与常规文档解析耗时高于纯文本 `anymd` / `MarkItDown`（MIT），应将“轻量文本/HTML/短文档走 `anymd`/`MarkItDown`，复杂多栏 PDF 与论文手动或按文件大小/图片占比自动切至 `Docling`”定为触发边界，还是在研究模式中默认所有 PDF 均走 `Docling`？

---

## 5. 落地实现映射表（Phases 1–4）

已按照上述 5 项共同拍板结论完成全四阶段代码吸收与验证：

| Phase | 已拍板决策 | 落地核心模块 |
| :--- | :--- | :--- |
| **Phase 1** | 懒加载空闲回收热池（`180s` / `50` 上下文）+ OTel 遥测 + 无头负载抽取 | `telemetry/ledger.py`、`crawl/hydration.py`、`crawl/models.py`、`crawl/cond_cache.py`、`crawl/domain_policy.py`、`browser/pool.py`、`crawl/engines/pool_engine.py`、`crawl/engines/c4ai_engine.py`、`evals/run_evals.py` |
| **Phase 2** | CPU `FlashRank 0.2.10` ONNX + MinHash/SimHash 去重 + `BanditRouter` + Rust TLS | `search/agent-reach/agent_reach/reading/{query_intel,dedup,rerank,router}.py`、`state.py`、`platforms.py`（新增 `brave-context`/`valyu`）、`crawl/engines/http_engine.py`（`wreq 0.13.0` + `impit 0.15.3`） |
| **Phase 3** | `SQLite FTS5` 中文双字 + `LanceDB 0.42.1` + Best-First 前沿 + 隔离 `Docling 2.155.0` | `memory/store.py`、`crawl/frontier.py`、`crawl/doc_pipeline.py`、`crawl/docling_worker.py`（独立 venv on `D:`）、`crawl/engines/lightpanda_wsl_engine.py`（严格 opt-in）、`crawl/crawl.py` |
| **Phase 4** | 迭代式 Deep Research v2（保留 `schema_version=1`）+ 跨阶段量化闭环 | `search/agent-reach/agent_reach/reading/deep_loop.py`、`research.py`（`schema_version=2` 分发）、`evals/run_evals.py`（5 组定量基准） |
