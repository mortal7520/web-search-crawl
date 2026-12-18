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

Activate a virtual environment with Python 3.11 or later and install from source.

```sh
git clone https://github.com/mortal7520/web-search-crawl.git
cd web-search-crawl
python -m pip install -e .
wsc-py --version
```

This installs `wsc-py` and both MCP servers. The example below needs an internet connection. It runs without a GPU, a model API key or the optional Go launcher.

## From a broken link to the original passage

You're cleaning up a reading list and one article returns a 404. **Should you delete the link?**

```sh
wsc-py research "RFC 9110 §15.5.5 Is a 404 permanent?" --max-reads 1 --cognition off
```

Look for this sentence in `research.anchors[0].excerpt`.

> A 404 status code does not indicate whether this lack of representation is temporary or permanent…
>
> [RFC 9110 §15.5.5 · 404 Not Found](https://www.rfc-editor.org/rfc/rfc9110.html#section-15.5.5)

Read a little further. If the server knows the condition is likely permanent, the standard prefers 410.

**I'd keep the link and check again in a few days.** That's my call. The command allows one read and turns off model judgment. The JSON gives you the passage and its position so you can check the reasoning yourself.

## Try your own material

| What you have | What to run |
| --- | --- |
| A project name | `wsc-py search "Local Deep Research" --platform github` |
| A web page | `wsc-py read https://example.org/ --engine http --respect-robots --json` |
| A phrase in the right column of a paper | `wsc-py doc paper.pdf --find "critical" --page 8 --column right` |

Replace `paper.pdf` with a local file. Open searches send the query to search providers, so use only public information. To read a fixed set of pages, repeat `--source URL` on a `research` command. Failed reads count toward `--max-reads`.

<details>
<summary>Found the page but missed the condition that matters?</summary>

A task submits another task to its own thread pool and waits for the result. What happens when the pool has just one worker?

```sh
wsc-py research "Waiting for another task in the same pool" --source https://docs.python.org/3/library/concurrent.futures.html --need "one worker thread" --cognition off
```

Follow the anchor ID in `research.criteria[0].anchors`. The phrase `worker thread` also appears in the instructions for initializing threads. Adding the number takes you to the [single-worker example in the Python manual](https://docs.python.org/3/library/concurrent.futures.html#threadpoolexecutor). The only worker is waiting, so the second task can never start. I'd move the wait outside the pool.

</details>

<details>
<summary>Want to revisit the version you read?</summary>

To keep evidence, add `--track new` and save `tracking.ref` from the JSON. Keep the original question, sources and checks, replacing `--track new` with `--recall REF` for offline review. For an archived web page, add `--check-saved "a phrase"` to locate more text. Missing captures are reported explicitly.

</details>

## MCP integration

Use either server or both. If your client can't find a command, use its absolute path in the virtual environment.

```json
{
  "mcpServers": {
    "agent-reach": { "command": "wsc-mcp-search" },
    "crawl-kit": { "command": "wsc-mcp-crawl" }
  }
}
```

| Server | Where to start |
| --- | --- |
| `agent-reach` | Call `research` for a complete run. In a dedicated stdio session, use `research_start` and `research_step` to let the host AI select leads and check proposals against the text. |
| `crawl-kit` | Use `crawl_fetch` with `respect_robots=true` for a page or `crawl_batch` for several URLs. Match each row by `input_index` and check `ok`, `error` and `meta.text_quality` before quoting it. |

## Further reading

[Research and offline recall](docs/research-usage.zh-CN.md) · [Architecture](docs/architecture.zh-CN.md) · [Evaluation](docs/research-evaluation.zh-CN.md) (Chinese)

[Security](SECURITY.md) · [Upstream projects](UPSTREAM-REUSE.md) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md)
