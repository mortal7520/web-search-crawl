"""Warm single-process Patchright engine wrapping `browser.pool` for fast ephemeral-context JS rendering."""

from __future__ import annotations

from ..models import Page


def run(
    url: str,
    *,
    timeout: int = 60,
    wait: str | float | None = None,
    proxy: str | None = None,
    screenshot: str | None = None,
    cookies=None,
    headers: dict[str, str] | None = None,
    private: bool = False,
    block_assets: bool = True,
    capture_xhr: bool = True,
    query: str | None = None,
    **_kw,
) -> Page:
    from browser.pool import fetch_with_pool

    return fetch_with_pool(
        url,
        timeout=timeout,
        wait=wait,
        proxy=proxy,
        screenshot=screenshot,
        cookies=cookies,
        headers=headers,
        private=private,
        block_assets=block_assets,
        capture_xhr=capture_xhr,
        query=query,
    )
