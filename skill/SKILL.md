---
name: web-search-crawl
description: Use when searching the public web, reading URLs, crawling documentation or JS-heavy/Cloudflare sites, bypassing anti-bot checks cleanly with anti-detect Windows browsers, doing GitHub deep recon, or converting PDF/Office/video/audio media to text on Windows.
---

# Web Search & Crawl Stack v3.0 (Windows Native, Detachable Microkernel + 5-Layer Architecture)

Source root: `D:\workspace\web-search-crawl\` | Runtime, venv, browsers, node-tools, binaries, private `local\overlay.toml`, cache & logs: `D:\Apps\WebSearchCrawl\`.
CLI wrappers on Windows `PATH` (`32` total in `D:\Apps\WebSearchCrawl\bin\`): `wsc.exe`, `agent-reach.cmd`, `cloakbrowser.cmd`, `linkedin-login.cmd`, `crawl.cmd`, `browser-layer.cmd`, `gh-recon.cmd`, `github-mcp.cmd`, `github-mcp-server.exe`, `context7.cmd`, `deepwiki-mcp.cmd`, `mcporter.cmd`, `opencli.cmd`, `douyin.cmd`, `zhihu.cmd`, `weibo.cmd`, `tiktok.cmd`, `anymd.cmd`, `defuddle.cmd`, `open-websearch.cmd`, `agent-browser.cmd`, `twitter.cmd`, `ddgs.exe`, `pinchtab.exe`, `xhs.exe`, `bili.exe`, `boss.exe`, `scrapling.cmd`, `yt-dlp.cmd`, `gallery-dl.cmd`, `markitdown.cmd`, `openserp.exe`.

## 1. Quick Routing: Which Layer to Call

| Need | Primary Tool / MCP | CLI Equivalent |
| --- | --- | --- |
| Search across 59 public platforms or keyless/API-key web metasearch | MCP `agent-reach`: `search` (`cache_ttl=120`), `federated_search`, `list_platforms`; `mcporter`: `open-websearch` | `agent-reach.cmd search web "<kw>"` (optional `.env` Tier-0 APIs `bocha`/`parallel`/`perplexity`/`tavily`/`serper`/`brave`/`brave-context`/`valyu`/`jina` via `BanditRouter` -> `exa` -> parallel race `open-websearch`/`ddgs`/`bing-cn` -> `searxng`) / `ddgs.exe text -q "<kw>"` / `open-websearch.cmd search "<kw>" --json` |
| Read one public article/feed/JSON or clean HTML->Markdown | MCP `agent-reach`: `read_url` or MCP `crawl-kit`: `crawl_fetch`; `defuddle.cmd` | `agent-reach.cmd read "<url>"` / `defuddle.cmd parse <url_or_file> --md --json` / `crawl.cmd fetch "<url>"` |
| Live library & API documentation | MCP `context7`: `resolve-library-id`, `query-docs` | `context7.cmd` / `mcporter.cmd call context7.resolve-library-id` |
| GitHub repository search/read/code/issues/PRs & architecture wiki | MCP `github` (`github-mcp-server v2.3.0`, read-only via `gh` token); MCP `deepwiki` (`read_wiki_structure`, `read_wiki_contents`, `ask_wiki_question`); `mcporter`: `grep_app` | `github-mcp.cmd` / `deepwiki-mcp.cmd` / `gh-recon.cmd repos <owner/repo>` / `mcporter.cmd call grep_app.searchGitHub` |
| Auto-escalating crawl (Edge Markdown / RSC:1 / Shadow-API Replay / Pooled H2 -> Async CDP Pool -> CloakBrowser / fp-chromium) | MCP `crawl-kit`: `crawl_fetch`, `crawl_extract` | `wsc.exe fetch "<url>"` / `wsc.exe modular-fetch "<url>"` / `crawl.cmd fetch "<url>" --engine auto` (`modular` / `pool` / `lightpanda-wsl`) |
| Detachable v3 capsule inspection, AST boundary & SPDX audit, offline WARC contracts & Shadow A/B bench | Unified `/mcp`: `wsc_capsules`, `wsc_audit`, `wsc_canary`, `wsc_bench_ab` (`WSC_MCP_PROFILE=core\|standard\|full`) | `wsc.exe capsules` / `wsc.exe audit` / `wsc.exe canary` / `wsc.exe bench ab` (`WSC_DISABLE_CAPSULES=<id>`) |
| AI Agent browser & accessibility tree automation | `agent-browser.cmd` / `pinchtab.exe` | `agent-browser.cmd open "<url>" && agent-browser.cmd snapshot -i` / `pinchtab.exe server` (`nav`, `snap`, `capture`, `mcp`) |
| Site crawl / batch URLs with SQLite WAL frontier & resume | MCP `crawl-kit`: `crawl_site`, `crawl_batch`, `crawl_map` | `crawl.cmd crawl "<seed>" --out .\out --depth 1 --query "<kw>"` / `crawl.cmd memory stats` / `crawl.cmd memory search "<kw>"` |
| Convert public URL or contained `WSC_DOC_ROOT` doc -> Markdown | MCP `crawl-kit`: `crawl_doc` | `crawl.cmd doc "<path_or_url>"` (Node `@sylphx/anymd` -> `markitdown`; `--doc-deep` -> isolated `IBM Docling`) |
| YouTube / video metadata & captions (no video download) | MCP `crawl-kit`: `crawl_media` | `crawl.cmd media "<url>" --captions` |
| Search + automatically crawl top N hits | MCP `crawl-kit`: `crawl_search_and_fetch` | `crawl.cmd search <platform> "<query>" --fetch-top 3` |
| Anti-detect browser audit / Cloudflare / TLS JA3 check | MCP `crawl-kit`: `crawl_browser_audit` | `browser-layer.cmd audit --engine best --headless --url "<url>"` / `browser-layer.cmd tls-probe` |
| Quota-aware 3-channel GitHub repo research (API + raw + HTML) | `recon\gh_recon.py` | `gh-recon.cmd doctor` / `gh-recon.cmd repos <owner/repo>` / `gh-recon.cmd search "<query>"` |
| X / Twitter (`status`, `likes`, `bookmarks`, `search`, `tweet` + replies, `article`) | `twitter.cmd` (auto-auth; **do NOT call anonymous `agent-reach read` on `x.com`**) | `twitter.cmd status --json`, `twitter.cmd likes <handle> -n 20 --json`, `twitter.cmd tweet <url_or_id> --json` |
| 小红书 (`search`, `read`, `comments`, `feed`) & B站 (`search`, `user`, `video`) | `xhs.exe`, `bili.exe`, `opencli.cmd` | `xhs.exe search "<kw>" --json`, `bili.exe search "<kw>" --json`, `opencli.cmd ...` |
| 知乎 / 微博 / 抖音 / TikTok & 171 站点（复用 Chrome 登录态） | `zhihu.cmd` (22), `weibo.cmd` (13), `douyin.cmd` (17), `tiktok.cmd` (18), `opencli.cmd` | `zhihu.cmd hot -f json`, `zhihu.cmd search "<kw>"`, `weibo.cmd hot`, `douyin.cmd search "<kw>"`, `opencli.cmd list <site>` (`references/opencli-sites.md`) |
| Exa / multi-engine SERP / Boss直聘 | `mcporter`, `openserp`, `boss` | `openserp.exe ...`, `mcporter.cmd ...`, `boss.exe ...` |

- **Social & Search auth**: `twitter.cmd` automatically injects saved `TWITTER_AUTH_TOKEN`/`TWITTER_CT0` from `~/.agent-reach/config.yaml`; `xhs.exe` uses saved cookies at `~/.xiaohongshu-cli/cookies.json`; `bili.exe`, `ddgs.exe`, `defuddle.cmd`, `open-websearch.cmd`, `agent-browser.cmd`, and `pinchtab.exe` run standalone headlessly even when Chrome is closed. `zhihu.cmd`, `weibo.cmd`, `douyin.cmd`, `tiktok.cmd`, and `opencli.cmd <site>` (171 built-in site adapters) reuse running Chrome (`Default` + OpenCLI extension) or auto-launch Chrome on demand when a browser-backed command runs while Chrome is closed (`WSC_OPENCLI_AUTO_LAUNCH=0` disables; `WSC_OPENCLI_CLOSE_BROWSER=auto|always|never` controls shutdown; `yt-dlp.cmd` also has a built-in `Douyin` extractor).

## 2. MCP Tool Inventory

### `agent-reach` MCP (`7` tools)
- `get_status` — Channel installation and readiness status.
- `route_url(url)` — Classify a public URL locally without fetching it.
- `read_url(url, via="direct", kind="auto", format="text", max_chars=24000, offset=0, section?, cache_ttl=0)` — Read public HTML/text/JSON/RSS (`via`: `direct`, `auto`, `jina`, `browser`).
- `search(query, platform="web", limit=5, page=1, site?, after?, before?, language?, official=false, cache_ttl=120)` — Search across 58 MCP-selectable platforms from the 59-platform registry (`youtube` handled via CLI or `crawl_media`). Cascades optional `.env` Tier-0 engines (`bocha`/`parallel`/`perplexity`/`tavily`/`serper`/`brave`/`brave-context`/`valyu`/`jina`, ordered by adaptive `BanditRouter` w/ `WSC_DAILY_PAID_BUDGET_USD`) -> `exa`/protocol -> headless local CLIs (`twitter-cli`, `xhs-cli`, `bili-cli`) -> parallel race (`open-websearch`/`ddgs`/`bing-cn`) -> `searxng` -> read-only `opencli` site adapters (excluding LinkedIn).
- `research(plan)` — Structured `schema_version=1` bounded evidence plan OR `schema_version=2` iterative gap-driven Deep Research loop (`max_iterations`, `mode="standard"|"beast"`, `chase_links`, `min_usefulness` Usefulness Gate, `offload_dir`, `memory_dir`, and numeric/year contradiction audit).
- `federated_search(query, platforms?, limit=5, after?, before?, language?, rerank=false, dedup=false)` — Concurrent multi-platform search with calibrated Convex Combination fusion, optional MinHashLSH/SimHash `dedup`, and CPU `FlashRank` ONNX / CJK BM25 `rerank`.
- `list_platforms(tier="all")` — Inventory all 59 registered platforms (`protocol`, `site`, `browser`).

### `crawl-kit` MCP (`10` tools)
- `crawl_fetch(url, engine="auto", wait?, stealth=false, cookie?, headers?, max_chars=20000, query?, use_cache=true)` — Engines: `auto` (SQLite domain affinity + `ETag`/`304` + hydration extraction), `http` (`curl_cffi` + `wreq`/`impit` TLS fallback), `scrapling`, `stealth`, `c4ai`, `pool` (lazy-warm `Patchright` context pool), `lightpanda-wsl` (opt-in WSL2 sandbox), `browser`, `pw`, `obscura`.
- `crawl_batch(urls, out_dir, engine="auto", concurrency=4, rate=0.0, resume=true, ignore_robots=false, cookie?)` — `out_dir` is contained under `WSC_OUT_ROOT` (default `D:\Apps\WebSearchCrawl\work`).
- `crawl_site(seed, out_dir, depth=1, max_pages=30, engine="auto", concurrency=3, rate=0.5, include?, exclude?, resume=true, fresh=false, ignore_robots=false, cookie?, query?)` — Best-First priority scoring, `/llms.txt` discovery, URL trap breaker, per-host `429` exponential backoff, and SimHash near-duplicate filtering.
- `crawl_map(url, max_urls=200, same_domain=true)` — Discover URLs via `/llms.txt`, `robots.txt`, `sitemap.xml`, and page links.
- `crawl_extract(url, css?, jsonld=false, engine="auto", wait?)` — Extract structured CSS selector tables (`title=h1; link=a@href`) and JSON-LD.
- `crawl_doc(src, backend="auto", max_chars=20000, doc_deep=false)` — Convert public URLs or allowed document extensions inside `WSC_DOC_ROOT` (`anymd` / `markitdown` default; isolated `IBM Docling` venv via `--doc-deep` / `backend="docling"`).
- `crawl_media(url, captions=false, langs="zh.*,en.*")` — Inspect media JSON or captions (`--` separator + public initial URL guard).
- `crawl_search_and_fetch(query, platform="all", limit=5, fetch_top=3, engine="auto")`
- `crawl_browser_audit(url="https://example.com/", engine="best")` — Engines: `best`, `cloakbrowser`, `fingerprint-chromium`, `patchright`, `camoufox`, or `tls` (`cdp`, `pydoll`, `zendriver` are CLI-only).
- `crawl_doctor()` — Health matrix across Python/Node/browser/Docling backends and `evals/run_evals.py` offline regression suite.

### `github` / `context7` / `deepwiki` MCP (`33` read/docs tools total)
- `github` (`28` read-only tools from official `github-mcp-server v2.3.0`): `search_repositories`, `search_code`, `search_issues`, `search_pull_requests`, `search_commits`, `search_users`, `get_file_contents`, `get_repository_tree`, `get_commit`, `issue_read`, `pull_request_read`, `list_branches`, `list_commits`, `list_issues`, `list_pull_requests`, `list_releases`, etc. Token is injected in memory from env or active `gh` keyring (`--read-only --toolsets context,repos,issues,pull_requests,git,users`).
- `context7` (`2` tools from `@upstash/context7-mcp@4.9.1`): `resolve-library-id(libraryName, query)` and `query-docs(libraryId, query, language?, version?)`.
- `deepwiki` (`3` tools via HTTPS stdio bridge `remote_mcp_stdio.py`): `read_wiki_structure(repoName)`, `read_wiki_contents(repoName)`, and `ask_wiki_question(repoName, question)`.

## 3. Anti-Detect Browser Engines (Layer 3)

- `best`: **CloakBrowser 0.7.3 primary** (87 C++ source-level stealth patches; Free tier 1 concurrent session with automatic fallback to `fingerprint-chromium` 150 + `patchright` 1.64.4) + Windows font consistency verification.
- `fingerprint-chromium`, `patchright`, `camoufox` (v158 + GeoIP), `pydoll` (v3.0.1 zero-WebDriver CDP), `zendriver` (v0.18.0 async CDP successor to `nodriver`), `cdp` (CLI-only debug Chrome attach at `127.0.0.1:9222`).
- `cloakbrowser`: active primary engine (`cloakbrowser.cmd` manages license key and signed binary under `D:\Apps\WebSearchCrawl\browsers\cloakbrowser`).

## 4. Safety & Operational Rules

1. **SSRF, DNS-Pinning & Containment (`core.net_guard`)**: `http://` and `https://` public IPs only by default; loopback/RFC1918/CGNAT/link-local/metadata/obfuscated IPv4 & NAT64 addresses are blocked on initial requests and redirect hops. `http_engine` and `agent-reach` pin validated IPs via `CurlOpt.RESOLVE` / `--resolve`, Playwright engines guard subresources via `page.route`, and MCP `crawl_doc`/`crawl_site`/`crawl_batch` restrict local paths to `WSC_DOC_ROOT`/`WSC_OUT_ROOT`.
2. **CDP Port Off by Default**: Remote debugging is only opened when `enable_cdp=True`, bound strictly to `127.0.0.1` (`--remote-allow-origins=http://127.0.0.1,http://localhost,devtools://devtools`) and disallowed on MCP `crawl_browser_audit`.
3. **Never Expose Private Cookies / Tokens**: Secrets stay in `D:\Apps\WebSearchCrawl\config\.env` or user browser profiles, never in logs or MCP responses (`scrub_credentials` strips URL userinfo, Bearer/Basic auth, Cookie headers, and `gh*`/`github_pat_*` tokens; `pydoll`/`zendriver` refuse inline CLI proxy credentials).
4. **Domain Deep-Dive References** (`skill/references/`): [commands.md](references/commands.md), [platforms.md](references/platforms.md), [search.md](references/search.md), [web.md](references/web.md), [dev.md](references/dev.md), [social.md](references/social.md), [video.md](references/video.md), [finance.md](references/finance.md), [career.md](references/career.md).
