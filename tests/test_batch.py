"""Offline batch contracts. Only browser I/O, robots bytes and memory writes are substituted."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import pytest

from wsc.fetch import browsers_crawl, browsers_stealth, http
from wsc.kernel import cache
from wsc.store import pipeline
from wsc.surfaces import cli, mcp_crawl

# Public literal passes the real top-level policy without requiring DNS.
BASE = "https://93.184.216.34/"
A, B, C, D = (BASE + path for path in "abcd")
BLOCKED = "http://127.0.0.1/"
DENIED = BASE + "denied"


def result(url=A, **fields):
    return Obj(**{"url": url, "success": True, "status_code": 200, "markdown": "自制中文正文", **fields})


class Browser:
    def __init__(self, **kwargs):
        self.crawler_strategy = Obj(set_hook=Mock())

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


@pytest.fixture(autouse=True)
def robots(monkeypatch):
    fetch = Mock(return_value="User-agent: *\nDisallow: /denied\n")
    monkeypatch.setattr(cache, "_ROBOTS_CACHE", {})
    monkeypatch.setattr(http, "fetch_robots_raw", fetch)
    return fetch


@pytest.fixture
def stream(monkeypatch):
    import crawl4ai

    stub = Obj(sent=[], responses=[], failure=None, as_list=False)

    class Crawler(Browser):
        async def arun_many(self, urls, config, dispatcher):
            self.crawler_strategy.set_hook.assert_called_once()
            stub.sent.append(urls)

            async def emit():
                for item in stub.responses:
                    yield item
                if stub.failure:
                    raise stub.failure

            return stub.responses if stub.as_list else emit()

    monkeypatch.setattr(crawl4ai, "AsyncWebCrawler", Crawler)
    return stub


def check(report, count, succeeded):
    assert report["count"] == len(report["pages"]) == count
    assert report["succeeded"] == sum(p["ok"] for p in report["pages"]) == succeeded
    assert report["failed"] == count - succeeded
    assert [p["input_index"] for p in report["pages"]] == list(range(count))
    assert all(p["ok"] == (not p["error"]) for p in report["pages"])


def test_cli_and_mcp_match_mixed_duplicates_and_redirects(stream, capsys, robots):
    urls = [A, BLOCKED, B, A, DENIED, C]
    stream.responses = [result(B, redirected_url=A), result(), result(A, success=False, error_message="timeout")]
    assert cli.main(["batch", *urls]) == 1
    report = json.loads(capsys.readouterr().out)
    stream.as_list = True
    assert json.loads(mcp_crawl.crawl_batch(urls)) == report
    assert stream.sent == [[A, B, A, C]] * 2
    robots.assert_called_once_with(BASE + "robots.txt", proxy=None, timeout=6.0)
    check(report, 6, 2)
    first, blocked, redirected, second, denied, missing = report["pages"]
    assert not report["ok"] and first["ok"] and not blocked["ok"]
    assert redirected["input_url"] == B and redirected["url"] == A
    assert second["error"] == "timeout" and missing["error"] == "missing_result"
    assert denied["status"] == 451 and denied["error"] == "disallowed_by_robots_txt"


def test_surplus_cannot_replace_or_hide_a_missing_result(stream):
    stream.responses = [result(B), result(B), result(C, markdown="foreign"), Obj(redirected_url=A)]
    report = pipeline.crawl_batch([A, B])
    check(report, 2, 1)
    assert not report["ok"] and report["unexpected_results"] == 3
    assert report["pages"][0]["error"] == "missing_result" and "foreign" not in str(report)
    report = pipeline.crawl_batch([B])
    check(report, 1, 1)
    assert not report["ok"] and report["unexpected_results"] == 3


def test_partial_stream_keeps_results_and_redacts_errors(stream):
    stream.responses = [result(B)]
    stream.failure = RuntimeError("stopped https://example.org/?token=not-for-output")
    report = pipeline.crawl_batch([A, B])
    check(report, 2, 1)
    assert report["pages"][1]["ok"] and "stopped" in report["pages"][0]["error"]
    assert "not-for-output" not in str(report)
    assert not pipeline.crawl_batch([B])["ok"]


@pytest.mark.parametrize("engine", ["crawl4ai", "scrapling"])
def test_no_dispatch_for_denials_disabled_or_empty(monkeypatch, engine, robots):
    module = browsers_crawl if engine == "crawl4ai" else browsers_stealth
    dispatch = Mock(side_effect=AssertionError("no pages should be dispatched"))
    monkeypatch.setattr(module, "run_async", dispatch)
    robots.return_value = None  # RFC 9309 unreachable
    report = pipeline.crawl_batch([A, BLOCKED, "https://acct:private-value@example.org/"], engine=engine)
    check(report, 3, 0)
    assert not report["ok"] and "private-value" not in str(report)
    assert report["pages"][0]["status"] == 451
    empty = pipeline.crawl_batch([], engine=engine)
    check(empty, 0, 0)
    assert not empty["ok"]
    monkeypatch.setattr(module, "is_module_enabled", lambda name: False)
    disabled = pipeline.crawl_batch([A, A], engine=engine)
    check(disabled, 2, 0)
    assert not disabled["ok"] and "detached" in disabled["error"]
    robots.assert_called_once()
    dispatch.assert_not_called()


def test_unverified_cannot_succeed_or_enter_memory(stream, monkeypatch):
    stream.responses = [
        result(status_code=None), result(status_code=0), result(status_code=503),
        result(success=False, error_message=""), result(success=None), result(status_code="oops"),
        result(redirected_url=BLOCKED), result(redirected_url=DENIED), result(redirected_status_code=403),
        result(markdown=Obj(raw_markdown="", fit_markdown="")), result(markdown="Verify you are human"),
        result(dispatch_result=Obj(error_message="dispatcher failed")),
        result(response_headers={"Content-Signal": "ai-input=no"}, markdown="nonpublic"),
    ]
    store = Mock()
    monkeypatch.setattr(pipeline, "MemoryStore", store)
    report = pipeline.crawl_batch([A] * len(stream.responses), ingest_memory=True)
    check(report, len(stream.responses), 0)
    assert not report["ok"] and not report["ingested_pages"]
    assert "nonpublic" not in str(report)
    store.assert_not_called()


def test_ingestion_failure_keeps_the_crawl_receipt(stream, monkeypatch):
    stream.responses = [result()]
    monkeypatch.setattr(pipeline, "MemoryStore", Mock(side_effect=RuntimeError("sensitive")))
    report = pipeline.crawl_batch([A], ingest_memory=True)
    check(report, 1, 1)
    assert not report["ok"] and "ingestion_failed" in report["error"] and "sensitive" not in str(report)


def test_quality_matches_structured_single_page_and_ingestion(monkeypatch, stream):
    import crawl4ai

    responses = {
        A: result(markdown=Obj(fit_markdown="", raw_markdown=""), html="<title>原文</title><p>自制中文正文</p>"),
        B: result(B, markdown="乱码" + "\ufffd" * 8),
        C: result(C, markdown="缺字" + "\U000f0001" * 8),
        D: result(D, response_headers={"X-Robots-Tag": "noarchive"}),
    }
    stream.responses = list(reversed(responses.values()))
    store = Mock()
    store.ingest.return_value = {"ok": True, "chunks": 1}
    store.rebuild_indexes.return_value = {"ok": True}
    monkeypatch.setattr(pipeline, "MemoryStore", lambda: store)
    report = json.loads(mcp_crawl.crawl_batch(list(responses), ingest_memory=True))
    check(report, 4, 2)
    assert report["ingested_pages"] == 1 and store.ingest.call_args.kwargs["url"] == A
    store.ingest.assert_called_once()
    store.rebuild_indexes.assert_called_once_with()
    assert [p["meta"].get("text_quality") for p in report["pages"]] == [None, "low", "incomplete", None]

    async def one(self, url, config):
        return responses[url]

    monkeypatch.setattr(crawl4ai.AsyncWebCrawler, "arun", one, raising=False)
    for url, row in zip(responses, report["pages"]):
        single = json.loads(mcp_crawl.crawl_fetch(url, engine="crawl4ai", respect_robots=True))
        for key in ("url", "title", "status", "markdown", "ok", "error"):
            assert row[key] == single[key]
        assert row["meta"].get("text_quality") == single["meta"].get("text_quality")


def test_scrapling_tracks_input_even_on_errors(monkeypatch):
    sent = []

    class Session(Browser):
        async def fetch(self, url, page_setup):
            await page_setup(Obj(route=AsyncMock()))
            sent.append(url)
            if url == B:
                raise TimeoutError("timeout")
            if url == C:
                return Obj(url=C, status=503, html_content="<p>unavailable</p>")
            if url == D:
                return Obj(url=A, status=200, html_content="<p>缺字" + "\ue123" * 20 + "</p>")
            return Obj(url=A, status=200, headers={"Content-Type": "text/html;charset=GBK"},
                       body="<p>自制中文正文</p>".encode("gbk"))

    monkeypatch.setitem(sys.modules, "scrapling.fetchers", Obj(AsyncStealthySession=Session))
    report = json.loads(mcp_crawl.crawl_batch([A, DENIED, B, C, D, A, BLOCKED], "scrapling"))
    check(report, 7, 2)
    assert sent == [A, B, C, D, A] and not report["ok"]
    assert "自制中文正文" in report["pages"][0]["markdown"]
    assert report["pages"][4]["meta"]["text_quality"] == "incomplete"


def test_installed_dispatcher_offline(monkeypatch):
    """Run the actual arun_many, MemoryAdaptiveDispatcher and result models without a browser."""
    import crawl4ai
    from crawl4ai.models import CrawlResult

    class OfflineCrawler(Browser):
        arun_many = crawl4ai.AsyncWebCrawler.arun_many

        async def arun(self, url, **kwargs):
            return CrawlResult(url=url, html="<p>合成测试正文</p>", status_code=200, success=True)

    monkeypatch.setattr(crawl4ai, "AsyncWebCrawler", OfflineCrawler)
    report = pipeline.crawl_batch([B, A, B], memory_threshold=100)
    check(report, 3, 3)
    assert report["ok"] and [p["url"] for p in report["pages"]] == [B, A, B]


def test_scrapling_setup_failure_closes_page_and_rejects_unverified_body(monkeypatch):
    page = Obj(route=AsyncMock(side_effect=RuntimeError("route unavailable")), close=AsyncMock())

    class Session(Browser):
        async def fetch(self, url, page_setup):
            if url == A:
                try:
                    await page_setup(page)
                except Exception:
                    pass  # Scrapling 0.5.2 logs a setup failure and continues.
            return Obj(url=url, status=200, html_content="<p>unverified</p>")

    monkeypatch.setitem(sys.modules, "scrapling.fetchers", Obj(AsyncStealthySession=Session))
    report = pipeline.crawl_batch([A, B], engine="scrapling")
    check(report, 2, 0)
    page.close.assert_awaited_once()
    assert "unverified" not in str(report)
