"""Shared JS probes, Chromium launch builders, and cookie helpers for async CDP & W3C WebMCP."""

from __future__ import annotations

import os
import urllib.parse
from typing import Any

from core.env import find_chrome
from crawl.models import parse_cookies

SETTLE_AND_WEBMCP_JS = """
async ({ quietMs = 140, maxWaitMs = 2000 }) => {
  const t0 = performance.now();
  await new Promise((resolve) => {
    let timer = null, cap = null, obs = null;
    const finish = () => {
      if (obs) obs.disconnect();
      if (timer) clearTimeout(timer);
      if (cap) clearTimeout(cap);
      resolve();
    };
    const arm = () => {
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => requestAnimationFrame(finish), quietMs);
    };
    obs = new MutationObserver(arm);
    if (document.documentElement) {
      obs.observe(document.documentElement, { childList: true, subtree: true, attributes: true });
    }
    cap = setTimeout(finish, maxWaitMs);
    if (document.readyState === 'complete' || document.readyState === 'interactive') arm();
    else window.addEventListener('DOMContentLoaded', arm, { once: true });
  });
  const webmcpTools = [];
  try {
    const mc = document.modelContext || navigator.modelContext;
    if (mc && typeof mc.getTools === 'function') {
      const reg = await Promise.race([
        Promise.resolve(mc.getTools()),
        new Promise((r) => setTimeout(() => r([]), 80))
      ]);
      for (const t of (reg || []).slice(0, 16)) {
        webmcpTools.push({ kind: 'imperative', name: String(t.name || '').slice(0, 80), description: String(t.description || '').slice(0, 240), untrusted: true });
      }
    }
      for (const f of Array.from(document.querySelectorAll('form[toolname]')).slice(0, 16)) {
        webmcpTools.push({ kind: 'declarative_form', name: String(f.getAttribute('toolname') || '').slice(0, 80), description: String(f.getAttribute('tooldescription') || '').slice(0, 240), action: String(f.getAttribute('action') || ''), untrusted: true });
      }
    } catch {
      webmcpTools.length = 0;
    }
    return { settle_ms: Math.round(performance.now() - t0), webmcp_tools: webmcpTools };
}
"""


def build_chromium_launch_kwargs(proxy: str | None = None) -> tuple[dict[str, Any], str | None]:
    eff_proxy = proxy or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or None
    launch_kw: dict[str, Any] = {
        "headless": True,
        "args": [
            "--disable-background-networking",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            "--enable-features=WebMCP,WebMCPTesting,DevToolsWebMCPSupport",
        ],
    }
    chrome_exe = find_chrome()
    if chrome_exe:
        launch_kw["executable_path"] = chrome_exe
    if eff_proxy:
        launch_kw["proxy"] = {"server": eff_proxy}
    return launch_kw, eff_proxy


def _same_site_host(host_a: str, host_b: str) -> bool:
    a, b = host_a.strip(".").lower(), host_b.strip(".").lower()
    if not a or not b:
        return False
    if a == b or a.endswith("." + b) or b.endswith("." + a):
        return True
    pa, pb = a.split("."), b.split(".")
    return len(pa) >= 2 and len(pb) >= 2 and pa[-2:] == pb[-2:]


def split_context_and_auth_headers(headers: dict[str, str] | None) -> tuple[dict[str, str], dict[str, str]]:
    """Separate safe global context headers from origin-scoped sensitive headers."""
    safe: dict[str, str] = {}
    auth: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if str(k).lower() in {"cookie", "authorization", "proxy-authorization"}:
            auth[str(k)] = str(v)
        else:
            safe[str(k)] = str(v)
    return safe, auth


def attach_page_network_observers(
    pg: Any,
    *,
    seed_url: str,
    private: bool,
    block_assets: bool,
    blocked_types: frozenset[str],
    is_safe_url_fn: Any,
    same_origin_auth_headers: dict[str, str] | None = None,
) -> tuple[list[str], list[dict[str, Any]], Any]:
    import contextlib

    seed_sp = urllib.parse.urlsplit(seed_url)
    seed_origin = (seed_sp.scheme.lower(), (seed_sp.hostname or "").lower(), seed_sp.port or (443 if seed_sp.scheme.lower() == "https" else 80))
    seed_host = seed_origin[1]
    captured_chunks: list[str] = []
    exchanges: list[dict[str, Any]] = []
    state = [0, 0]  # [captured_bytes, inflight]

    async def _route(route: Any) -> None:
        rurl = str(route.request.url or "")
        if not is_safe_url_fn(rurl, allow_private=private):
            await route.abort("accessdenied")
        elif block_assets and getattr(route.request, "resource_type", "") in blocked_types:
            await route.abort("blockedbyclient")
        elif same_origin_auth_headers:
            rsp = urllib.parse.urlsplit(rurl)
            rorigin = (rsp.scheme.lower(), (rsp.hostname or "").lower(), rsp.port or (443 if rsp.scheme.lower() == "https" else 80))
            if rorigin == seed_origin:
                merged = {**dict(getattr(route.request, "headers", {}) or {}), **same_origin_auth_headers}
                await route.continue_(headers=merged)
            else:
                await route.continue_()
        else:
            await route.continue_()

    def _track(delta: int):
        def _cb(r: Any) -> None:
            if getattr(r, "resource_type", "") in ("xhr", "fetch"):
                state[1] = max(0, state[1] + delta)
        return _cb

    async def _on_resp(resp: Any) -> None:
        if len(captured_chunks) >= 24 or state[0] >= 512 * 1024:
            return
        with contextlib.suppress(Exception):
            rurl, ctype = str(resp.url or ""), (resp.headers.get("content-type") or "").lower()
            rhost = (urllib.parse.urlsplit(rurl).hostname or "").lower()
            if _same_site_host(seed_host, rhost) and is_safe_url_fn(rurl, allow_private=private) and int(resp.status or 0) < 400 and ("x-component" in ctype or "json" in ctype):
                txt = await resp.text()
                if txt and len(txt) <= 200_000:
                    captured_chunks.append(txt)
                    state[0] += len(txt)
                    exchanges.append({"url": rurl, "method": getattr(resp.request, "method", "GET"), "content_type": ctype, "body": txt, "request_headers": dict(getattr(resp.request, "headers", {}) or {})})

    pg.on("request", _track(1))
    pg.on("requestfinished", _track(-1))
    pg.on("requestfailed", _track(-1))
    pg.on("response", _on_resp)
    return captured_chunks, exchanges, (_route, lambda: state[1])


def normalize_playwright_cookies(cookies: str | list[dict[str, Any]] | None, url: str) -> list[dict[str, Any]]:
    if not cookies:
        return []
    ck_list = parse_cookies(cookies) if isinstance(cookies, str) else cookies
    parsed = urllib.parse.urlsplit(url)
    origin = f"{parsed.scheme}://{parsed.netloc}/"
    out: list[dict[str, Any]] = []
    for c in ck_list:
        item = dict(c)
        if not item.get("domain"):
            item.pop("domain", None)
            item.pop("path", None)
            item["url"] = origin
        out.append(item)
    return out
