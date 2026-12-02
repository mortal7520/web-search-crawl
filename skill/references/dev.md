# 开发工具

GitHub CLI 

## 原生极速 MCP 与 GitHub / 文档通道（优先调用）

1. **`github` MCP**（官方 Go `github-mcp-server v2.3.0`，只读模式 + `gh auth token` 内存注入，`28` 个工具）：
   - 搜仓/搜代码/读源码/查 Issue 与 PR：`search_repositories`, `search_code`, `get_file_contents`, `get_repository_tree`, `list_commits`, `issue_read`, `pull_request_read`。
   - CLI 包装：`github-mcp.cmd`（包装器 `scripts/github_mcp_wrapper.py`，配置零硬编码凭据）。
2. **`context7` MCP**（`@upstash/context7-mcp@4.9.1`，实时库/SDK API 文档）：
   - `resolve-library-id(libraryName, query)` -> `query-docs(libraryId, query)`；CLI：`context7.cmd`。
3. **`deepwiki` MCP**（`https://mcp.deepwiki.com/mcp`，通过 `scripts/remote_mcp_stdio.py` SSRF 安全桥接）：
   - 仓库架构问答与 Wiki：`read_wiki_structure(repoName)`, `read_wiki_contents(repoName)`, `ask_wiki_question(repoName, question)`；CLI：`deepwiki-mcp.cmd`。
4. **`mcporter` 代码与检索 MCP**：
   - `mcporter call grep_app.searchGitHub`（GitHub 正则代码搜索）、`context7`、`deepwiki`、`jina`、`open-websearch`。

## 原生统一仓库搜索 (agent-reach search github)

```bash
# 匿名公开仓库搜索（支持语言与分页）
agent-reach search github "query" --limit 10
agent-reach search github "query" --language python --limit 10
```

## GitHub (gh CLI 官方工具)

GitHub 官方命令行工具，用于仓库、Issue、PR、Actions、Release 以及 API 访问。

```bash
# 认证
gh auth login
gh auth status

# 搜索
gh search repos "query" --sort stars --limit 10
gh search code "query" --language python

# 仓库
gh repo view owner/repo
gh repo clone owner/repo
gh repo create my-repo --private
gh repo fork owner/repo
gh repo fork owner/repo --clone
gh repo sync owner/repo

# Issues
gh issue list -R owner/repo --state open
gh issue view 123 -R owner/repo
gh issue create -R owner/repo --title "Title" --body "Body"

# Pull Requests
gh pr list -R owner/repo --state open
gh pr view 123 -R owner/repo
gh pr create -R owner/repo --title "Title" --body "Body"
gh pr checks 123 --repo owner/repo

# Actions / CI
gh run list --repo owner/repo --limit 10
gh run view <run-id> --repo owner/repo
gh run view <run-id> --repo owner/repo --log-failed
gh workflow list --repo owner/repo

# Releases
gh release list -R owner/repo
gh release create v1.0.0

# API
gh api /user
gh api repos/owner/repo

# JSON 输出
gh issue list --repo owner/repo --json number,title --jq '.[] | "\(.number): \(.title)"'
```


## 选择指南

| 工具 | 来源 | 用途 |
|-----|------|------|
| `github` MCP | `github-mcp.cmd` / 原生 MCP | 最快只读仓库/代码/Issue/PR 直连（优先） |
| `context7` MCP | `context7.cmd` / 原生 MCP | 最新框架与 SDK 文档直查（优先） |
| `deepwiki` MCP | `deepwiki-mcp.cmd` / 原生 MCP | 开源仓库 Wiki 架构解读（优先） |
| `grep_app` | `mcporter.json` | 跨公共 GitHub 正则代码搜索（免配 Key，高频注意节流） |
| `gh` CLI / `gh-recon` | 系统 `gh` / Layer 4 | 本地仓库操作、配额感知三通道取证 |
