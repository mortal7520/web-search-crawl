# Installed commands and limits

`agent-reach` now provides the original installation/configuration commands and the integrated public reader. Use native `route/read/search/video/podcast/research/providers/adapter/batch/list/stats/cache` commands. `cap-platform` uses the same package; its `doctor` maps to `agent-reach doctor --public`. Default `agent-reach doctor` retains the original channel diagnostics. Native platform tools remain valid alternatives under the same policy. Use `--help` for installed flags.

## Public reads and discovery

```bash
agent-reach route 'https://www.youtube.com/watch?v=jNQXAC9IVRw'
agent-reach read https://example.com
agent-reach read URL --via auto --max-chars 12000
agent-reach read URL --offset 12000 --max-chars 12000
agent-reach read URL --format blocks
agent-reach read URL --format markdown
agent-reach read URL --section SECTION_ID
agent-reach read URL --via browser --selector main --wait-seconds 5 --scrolls 0
agent-reach read FEED_URL --kind rss
agent-reach read API_URL --kind json
agent-reach batch URL1 URL2 --workers 2
agent-reach search web 'official Python documentation' --site docs.python.org --limit 5
agent-reach search github 'repo:Panniantong/Agent-Reach' --page 1 --limit 5
agent-reach search bilibili Python --limit 5
agent-reach search papers 'retrieval augmented generation' --after 2024-01-01 --limit 5
agent-reach video 'https://www.youtube.com/watch?v=jNQXAC9IVRw'
agent-reach video YOUTUBE_URL --subtitles --language en
agent-reach podcast FEED_URL --limit 10
agent-reach podcast FEED_URL --previous episode-hashes.json --shownotes
agent-reach providers
agent-reach adapter direct read read-arguments.json
agent-reach research research-plan.json
```

`route` is local planning, not a successful read. `--via auto` uses suitable public fallbacks; explicit `--via browser` captures a bounded DOM through the existing isolated MCP session. Readiness does not prove completeness: inspect `browser.completeness/stop_reason`. Plain HTML remains `fetched_unverified`; examine the body. Author/date/canonical metadata are assertions. Continuation refers to the selected representation; block/section offsets refer to canonical Unicode text. Sections support text/blocks; unavailable Markdown section offsets are rejected. Refresh can change offsets. RSS/JSON have separate limits.

Research plans use schema_version=1, questions, queries and/or urls, optional claims with source_url/quote evidence, and budget seconds/requests/pages/chars (ceilings 180s/32/16/200000). Failed reads consume budgets; inspect missing coverage. Quote matching checks literal presence, not semantic support. Full and slice hashes are distinct. The installed platform README has a complete JSON example. Providers expose schemas, not readiness; dispatch uses known local handlers. Podcast summaries/shownotes/transcript references stay separate; optional shownotes read at most five pages, never implying a transcript/audio download. Previous IDs/hashes are caller-supplied, not silently persisted.

Web discovery uses the existing Exa service. Query/objective hints guide the backend, then local site/date/language filters exclude records with missing required metadata; a page can return fewer than the requested limit. `--official` requires an explicit `--site` and does not infer official identity. GitHub language means the repository's primary programming language and its date bounds refer to creation. Papers use Crossref public metadata, not publisher full text. Subtitle retrieval is separately verified; timestamped cues distinguish manual and automatic captions where the extractor reports that distinction. Missing captions do not trigger hidden cloud transcription.

## Diagnosis, performance and privacy

```bash
agent-reach list
agent-reach doctor --public             # local inventory; no network
agent-reach doctor --public --live --only web,rss,github,youtube
agent-reach stats
agent-reach cache clear
```

Local dependency readiness is not a sample retrieval and a successful sample is not whole-platform access. Probe results retain check time, scope, identity and expiry. Run only relevant live probes when diagnosis is needed; do not run all probes for every task. Known rate limits have a bounded cooldown rather than repeated retries.

Content caching is opt-in via the supported `--cache-ttl` flag; keep cached source time/expiry visible. Metrics contain aggregate operation/backend/state counts and bounded latency, not raw queries, URLs, page text or tokens. Cache data remains local and can contain fetched public page/feed/JSON content; use `cache clear` when no longer needed. Current scope does not include private account resources or cookie imports.

This machine's fake-IP network permits the reader to use reviewed exact public hosts in `network.json`; `network_policy_rejected` describes a local route restriction. Browser and other permitted tools remain available. Every direct redirect is checked with a bounded operation budget. Delegated yt-dlp and Jina requests have their own network behavior; this reader is not a global sandbox. Public URLs passed to Jina or queries to Exa leave this machine.

## MCP and shared maintenance

```bash
mcporter list exa --json
mcporter call exa.web_search_exa --args '{"query":"official Python documentation","objective":"Find official documentation; exclude tutorials","numResults":3}' --output json
mcporter call exa.web_fetch_exa --args '{"urls":["https://example.com"],"maxCharacters":1000}' --output json
```

The installed Exa search schema requires `query` and `objective`; the keyless endpoint is rate-limited. A schema handshake is not a search/fetch success. Use either native MCP or mcporter for a request, not both.

Managed source: `<capability-center>/web-tools/agent-reach-src/managed/`. Read its README for update, deployment verification and rollback; read the installed `<capability-center>/web-tools/platforms/README.md` for complete current CLI behavior and acceptance limits. Shared skill source stays `<capability-center>/skills/agent-reach` and is distributed with Skillshare.

MCP definitions come only from `<capability-center>/config/mcp.yaml`; `cap-mcp-sync --apply` distributes them when changes are actually needed. Do not run upstream `agent-reach uninstall`, `skill --install`, the broad installer, or a main.zip self-update: those bypass this managed deployment or replace Skillshare links. Credentials remain in each authorized client's private store, never this registry, skill or reports.
