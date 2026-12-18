<picture><source media="(prefers-color-scheme: dark)" srcset="assets/masthead-dark.svg"><img src="assets/masthead-light.svg" alt="WebSearchCrawl"></picture>

<p align="center"><strong>Find what you’re looking for, even when you don’t yet know what to call it.</strong><br>Give AI agents the tools to search the web, read documents, and build a library of original sources.</p>

<p align="center"><a href="#installation">Start</a> · <a href="#mcp-integration">MCP</a> · <a href="https://github.com/mortal7520/web-search-crawl/releases/latest">Releases</a> · <a href="LICENSE">MIT</a> · <a href="README.zh-CN.md">中文</a></p>

## Why WebSearchCrawl

Sometimes the best search terms are buried in the very document you’re trying to find.

I want to describe what I’m after in my own words and trust an AI to follow even the faintest lead. A hundred pages may repeat the same story. What I’m looking for might be a single paragraph in a neglected source that changes how I read all the others.

## From a first lead to a research library

| Stage | How WebSearchCrawl helps |
| --- | --- |
| **Search** | Search across engines and content platforms, or focus on a particular source. |
| **Select** | Combine rankings and remove duplicate links. Optionally, rank the results again by how closely they match your question. |
| **Read** | Read web pages in batches and extract text from PDFs and Office files to examine the full context. |
| **Explore** | Follow new leads across search rounds. Review excerpts, citations, and a record of pages that failed to load. |
| **Recall** | Save each passage with its source. Search your local library by keyword or meaning, even if you’ve forgotten the exact wording. |

## Installation

Activate a virtual environment with Python 3.11 or later, then install from source.

```sh
git clone https://github.com/mortal7520/web-search-crawl.git
cd web-search-crawl
python -m pip install -e .
wsc-py --version
```

The Python package installs `wsc-py` and two MCP servers. You can run the example below without the optional Go launcher, a GPU or a model API key.

## Should I delete a link after one 404?

Suppose you’re cleaning up a reading list. You know the relevant section of the HTTP standard, but you want to check what it actually says.

```sh
wsc-py research "RFC 9110 §15.5.5 Is a 404 permanent?" --max-reads 1 --cognition off
```

Open `research.anchors[0].excerpt` in the JSON. [RFC 9110 §15.5.5](https://www.rfc-editor.org/rfc/rfc9110.html#section-15.5.5) leaves the duration of a 404 unspecified. If the server knows the condition is likely permanent, the standard prefers 410.

**I’d keep the link and flag it for another check.** That’s my decision after reading the passage. With `--cognition off`, the tool verifies the text location and leaves the interpretation to you.

## Start with what you have

| You have | Try |
|---|---|
| A project name | `wsc-py research "Local Deep Research" --platform github --max-reads 2` |
| A public URL | `wsc-py read https://example.org/ --engine http --respect-robots --json` |
| A phrase in a two-column PDF | `wsc-py doc paper.pdf --find "critical" --page 8 --column right` |

Replace `paper.pdf` with your local file. For open searches, send only public queries. To read a fixed set of pages, repeat `--source URL` on a research command. Failed reads count toward `--max-reads`.

<details>
<summary>Keep the original passage for later</summary>

Add `--track new` to a research command and save the returned `tracking.ref`. To reopen it offline, repeat the same question and scope with `--recall REF` in place of `--track new`. For ordinary web pages with an archived body, add `--check-saved "a phrase"` to look for additional wording. An unavailable capture is reported as a gap.

</details>

## MCP integration

Choose the server that fits the job. In a client that accepts `mcpServers`, the following configuration runs both over stdio. Use absolute executable paths if the client can’t see your virtual environment.

```json
{
  "mcpServers": {
    "agent-reach": { "command": "wsc-mcp-search" },
    "crawl-kit": { "command": "wsc-mcp-crawl" }
  }
}
```

- **Research** · Call `research` for a complete run. In a dedicated stdio session, use `research_start` and `research_step` to let your AI host choose leads and propose claims for checking.
- **Reading** · Use `crawl_fetch` with `respect_robots=true` or `crawl_batch` for several URLs. Match results by `input_index` and check each row’s `ok`, `error` and `meta.text_quality` before quoting it.

## Further reading

[Research examples and offline recall](docs/research-usage.zh-CN.md) · [Research architecture](docs/architecture.zh-CN.md) · [Evaluation](docs/research-evaluation.zh-CN.md) (Chinese)

[Security](SECURITY.md) · [Upstream projects](UPSTREAM-REUSE.md) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md)
