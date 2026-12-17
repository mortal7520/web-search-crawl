"""Acceptance on the same stdio path as the long-lived host, without a live website."""

from __future__ import annotations

import asyncio
import json
import os
import runpy
import shutil
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from wsc.fetch import distill
from wsc.kernel.models import Page

probe = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check_crawl_runtime.py"))
ENTRY, DENIED, matches = (probe[key] for key in ("ENTRY", "DENIED", "matches"))


@pytest.mark.parametrize("html", [
    "", "<head><title>只有标题</title></head><body></body>",
    "<body><nav>导航</nav></body>", "<script>var title=1</script>", "<p>\u200b\ufeff</p>",
])
def test_empty_content_cannot_become_success(html):
    title, md, _ = distill.html_to_md(html)
    page = distill.assess_text_quality(Page(url="", title=title, status=200, markdown=md))
    assert not page.ok() and page.error == "empty_content"


@pytest.mark.parametrize("text", ["\u200b\u3000\u200b", "\u200c\xa0\ufeff", "\u2060\n\u200f"])
def test_invisible_formatting_and_unicode_spaces(text):
    for body in (text, text + "字", text + "👩‍💻"):
        page = distill.assess_text_quality(Page(url="", status=200, markdown=body))
        assert page.ok() == (body != text)
        assert page.markdown == body


def test_short_article_still_readable():
    title, md, _ = distill.html_to_md("<title>标题</title><article>正文</article>")
    assert title == "标题" and "正文" in md


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js not installed")
def test_idle_worker_reloads_and_retains_handshake(tmp_path):
    # Mutate only a copy of the loaded package. A new worker must pick up its
    # contents on the same MCP session, even if a client pings while idle.
    source = ENTRY.parents[1]
    entry = tmp_path / "crawl/mcp_server.py"
    entry.parent.mkdir()
    shutil.copyfile(ENTRY, entry)
    shutil.copytree(source / "wsc", tmp_path / "wsc", ignore=shutil.ignore_patterns("__pycache__", ".fallow"))
    shutil.copyfile(source / "modules.toml", tmp_path / "modules.toml")
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ, WSC_APP_ROOT=str(tmp_path / "app"), WSC_SRC_ROOT=str(tmp_path),
               CRAWL4_AI_BASE_DIRECTORY=str(tmp_path / "app/cache/crawl4ai"),
               HOME=str(home), USERPROFILE=str(home), PYTHONPATH=str(tmp_path),
               WSC_MCP_TRANSPORT="stdio", WSC_MCP_PROXY_IDLE_MS="750", WSC_MCP_PROFILE="standard")
    env.pop("WSC_MCP_SUPERVISED", None)

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-B", str(entry)], cwd=tmp_path, env=env)
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()

            async def call(tool, **kwargs):
                res = await client.call_tool(tool, kwargs)
                assert not res.is_error
                return json.loads(res.content[0].text)

            before = await call("crawl_doctor", runtime_only=True)
            assert before["current"] and before["supervised"]
            (tmp_path / "wsc/test_generation.py").write_text("# change\n")
            assert not (await call("crawl_doctor", runtime_only=True))["current"]
            for _ in range(5):
                await asyncio.sleep(0.21)
                await client.send_ping()
                await client.list_tools()
            after = await call("crawl_doctor", runtime_only=True)
            assert after["current"] and after["source_id"] != before["source_id"]
            for engine in ("crawl4ai", "scrapling"):
                res = await call("crawl_batch", urls=DENIED, engine=engine, ingest_memory=False)
                assert matches(res)
            assert "crawl_memory_ingest" not in {tool.name for tool in (await client.list_tools()).tools}

    asyncio.run(asyncio.wait_for(run(), 45))
