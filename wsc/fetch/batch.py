"""Fixed-list browser crawls. Only requested, verified pages count as successes."""

from __future__ import annotations

from typing import Any

from wsc.fetch import http
from wsc.fetch.distill import assess_text_quality, is_waf_challenge_shell
from wsc.kernel.cache import check_robots_txt
from wsc.kernel.models import Page
from wsc.kernel.net_guard import NetGuardError, scrub_credentials, validate_public_url


def page_row(page: Page) -> dict[str, Any]:
    signals = page.meta.get("content_signals", {})
    if "ai-input=no" in signals.get("content_signal", "") or "noai" in signals.get("x_robots_tag", ""):
        page = Page(url=page.url, engine=page.engine, status=451, error="disallowed_by_content_policy")
    if not page.error:
        if not 200 <= page.status < 300:
            page.error = f"HTTP {page.status}" if page.status else "transport_error"
        elif is_waf_challenge_shell(page.status, page.html, page.markdown):
            page.error = "challenge_page"
        elif not page.markdown.strip():
            page.error = "empty_content"
        else:
            assess_text_quality(page)
    row = page.to_dict()
    row.update(ok=page.ok(), url=scrub_credentials(page.url), error=scrub_credentials(page.error)[:240])
    return row


def summarize(engine: str, pages: list[dict[str, Any]]) -> dict[str, Any]:
    succeeded = sum(p["ok"] for p in pages)
    return {
        "ok": bool(pages) and succeeded == len(pages),
        "engine": engine,
        "count": len(pages),
        "succeeded": succeeded,
        "failed": len(pages) - succeeded,
        "pages": pages,
    }


class Batch:
    """Keep the input slots separate from dispatch order and final redirect URLs."""

    def __init__(self, urls: list[str], engine: str, *, private: bool, proxy: str | None, disabled: str = ""):
        self.engine = engine
        self.private = private
        self.proxy = proxy
        self.error = disabled
        self.unexpected = 0
        self.requests: dict[int, str] = {}
        self.rows: list[dict[str, Any] | None] = [None] * len(urls)
        if disabled:
            return
        for index, url in enumerate(urls):
            try:
                self.requests[index] = self.check_url(url)
            except Exception as exc:
                # Never echo rejected input (credentials, local paths, control characters).
                denied = isinstance(exc, NetGuardError) and exc.state == "robots"
                error = str(exc) if isinstance(exc, NetGuardError) else f"validation_failed: {type(exc).__name__}"
                self.rows[index] = page_row(Page(url="", engine=engine, error=error, status=451 if denied else 0))
        if not self.requests:
            self.error = "no valid public URLs"

    def check_url(self, url: str) -> str:
        clean, _ = validate_public_url(url, allow_private=self.private)
        if not self.private:
            policy = check_robots_txt(clean, lambda u: http.fetch_robots_raw(u, proxy=self.proxy, timeout=6.0))
            if not policy.get("allowed"):
                raise NetGuardError("disallowed_by_robots_txt", state="robots")
        return clean

    def report(self) -> dict[str, Any]:
        pages = []
        for index, row in enumerate(self.rows):
            url = scrub_credentials(self.requests.get(index, ""))
            if row is None:
                row = page_row(Page(url=url, engine=self.engine, error=self.error or "missing_result"))
            pages.append(dict(row, input_index=index, input_url=url))
        report = summarize(self.engine, pages)
        if self.unexpected:
            report.update(ok=False, unexpected_results=self.unexpected, error="unexpected_result")
        if self.error:
            report.update(ok=False, error=scrub_credentials(self.error)[:240])
        return report
