# 搜索工具

Exa AI 搜索引擎。

## Exa AI 搜索

高质量 AI 搜索引擎，适合查找技术文档、官方示例和相关网页。

```bash
# Agent Reach 原生搜索（统一封装，支持 site/date/language 过滤）
agent-reach search web "query" --limit 5
agent-reach search web "library API code example" --site docs.python.org --limit 5
agent-reach search papers "retrieval augmented generation" --after 2024-01-01 --limit 5

# 底层直接通过 mcporter 调用 Exa
mcporter call exa.web_search_exa query="query" numResults=5
mcporter call exa.web_search_exa query="library API code example" numResults=5
```

### 使用场景

| 场景 | 参数 |
|-----|------|
| 网页搜索 | `web_search_exa(query: "...", numResults: 5)` |
| 技术/代码资料 | `web_search_exa(query: "框架名 API 示例", numResults: 5)` |

> Exa MCP 的 `get_code_context_exa` 已弃用且默认不注册。代码问题也使用
> `web_search_exa`；需要精确搜索仓库内容时，改用 `dev.md` 中的 GitHub 搜索。

### 特点

- 擅长英文内容和技术文档
- 可通过查询词定位官方文档和代码示例
- 结果质量高

## 与其他搜索工具对比与自动提速回退

1. **可选 Tier-0 API-Key 快速通道**（`D:\Apps\WebSearchCrawl\config\.env` 或环境变量配置即生效，未配置零开销）：
   - 中文优先：`bocha` (`BOCHA_API_KEY`)；英文/精度优先：`parallel` (`PARALLEL_API_KEY`)、`perplexity` (`PERPLEXITY_API_KEY`)、`tavily` (`TAVILY_API_KEY`)、`serper` (`SERPER_API_KEY`)、`brave` (`BRAVE_API_KEY`)、`jina` (`JINA_API_KEY`)。
2. **默认免密钥加速回退链** + **`cache_ttl` 缓存（MCP `search` 默认 `120s`）** + **本机 CLI / OpenCLI 兜底**：
   - `exa` ->（X/Twitter 直跳 `twitter-cli`）-> 并行竞速回退 (`open-websearch`、`ddgs` [CJK 自动 `cn-zh`]、`bing-cn`，`0.8s` 优先宽限 `open-websearch`) -> `searxng` -> 本机只读 CLI 兜底 (`twitter-cli` / `xhs-cli` / `bili-cli` 及清单驱动的只读 `opencli` 站点，严格排除 LinkedIn；使用本地登录态时如实标记 `identity: authenticated_local_cli`)。
3. **代码库 / 文档直连 MCP**（绕过网页抓取，直达官方结构化结果）：
   - `github` (`github-mcp-server v2.3.0` 只读工具集)、`context7` (最新库文档)、`deepwiki` (仓库架构 Wiki)、`mcporter` 注册 `grep_app` / `jina` / `open-websearch`。

| 工具 | 来源 | 适用场景 |
|-----|------|---------|
| Exa | `agent-reach` / `mcporter` | 英文/技术/官方文档首跳检索 |
| Bocha / Parallel / Perplexity | `agent-reach` Tier-0 (`.env`) | 高精度低延迟 API 检索（按中英文自动排优） |
| `open-websearch` + `ddgs` + `bing-cn` | `agent-reach` 并发竞速回退 | 免 Key 网页/站内检索秒级兜底 |
| GitHub / Context7 / DeepWiki / grep.app | 原生 MCP / `mcporter` | 仓库源码/Issue/PR、最新 SDK 文档与项目 Wiki |
