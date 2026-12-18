"""L3 search providers: Tier-0 `.env` APIs (Tavily/Brave/Perplexity/Serper/Bocha/Jina/Valyu), `mcporter` (Node direct, fixed Exa `objective`), `openserp` (fixed JSON object parsing), `ddgs`, Tailnet `SearXNG`, and direct platform CLIs — ZERO `.cmd` shell execution."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import threading
import time
import urllib.parse
import urllib.request
from functools import lru_cache
from typing import Any

import idna

from wsc.fetch.http import fetch_http
from wsc.kernel.config import APP_ROOT, SRC_ROOT, find_bin, find_node, read_runtime_secret, run_cmd, safe_is_file
from wsc.kernel.net_guard import NetGuardError, scrub_credentials, validate_public_url
from wsc.kernel.tailnet import resolve_tailnet_endpoint, tailnet_get_json
from wsc.search.catalog import resolve_platform

import xml.etree.ElementTree as ET

_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_ASCII_TOK_RE = re.compile(r"[a-z0-9]{2,}")
_CN_NOISE_DOMAINS = frozenset({
    "baidu.com",
    "zhidao.baidu.com",
    "baike.baidu.com",
    "baijiahao.baidu.com",
    "sohu.com",
    "163.com",
    "sina.com.cn",
    "360doc.com",
    "360.cn",
    "so.com",
    "sogou.com",
    "wenkuxiazai.com",
    "csdn.net",
    "blog.csdn.net",
    "cnblogs.com",
    "jianshu.com",
    "jb51.net",
})


def is_cjk_query(q: str) -> bool:
    return bool(_CJK_RE.search(q or ""))


_URL_SCHEME_STOP = frozenset({
    "http", "https", "www", "com", "org", "net", "html",
    "the", "for", "and", "with", "from", "that", "this", "use", "app", "web", "how", "what", "why",
})


_SEARCH_OP_RE = re.compile(r"\b(?:site|inurl|intitle|filetype|ext|cache):[^\s]+", re.I)


def target_sites(query: str) -> tuple[str, ...]:
    """Positive host filters, including subdomains but never lookalike suffixes."""
    return tuple(re.findall(r"(?:^|\s)site:([\w.-]+)(?=/|\s|$)", (query or "").lower()))


@lru_cache(maxsize=512)
def _domain(host: str) -> str:
    try:
        return idna.encode(host, uts46=True).decode("ascii").removesuffix(".")
    except (UnicodeError, ValueError):
        return ""


def matches_site(host: str, sites: tuple[str, ...]) -> bool:
    if not sites or not (name := _domain(host)):
        return False
    return any(site and (name == site or name.endswith("." + site)) for site in map(_domain, sites))


class ProviderRows(list):
    """List-compatible output. Never retain exceptions, response text or rejected URLs."""

    def __init__(self, rows=(), *, state="", filtered=0):
        super().__init__(rows)
        self.lookups = []
        self.filtered = filtered
        self.state = state or ("usable" if self else "filtered" if filtered else "empty")

    @classmethod
    def failure(cls, exc):
        code = getattr(exc, "code", None)
        if code in (401, 403, 429):
            return cls(state="restricted")
        return cls(state="timeout" if isinstance(exc, TimeoutError) else "failed")


def clean_rows(rows: list[dict[str, Any]], *, query: str, source: str, platform: str = "web") -> list[dict[str, Any]]:
    is_cjk = is_cjk_query(query)
    semantic_query = _SEARCH_OP_RE.sub(" ", query or "")
    # An explicit site request takes precedence over the generic noise filter.
    sites = target_sites(query)
    q_tokens = {t for t in _ASCII_TOK_RE.findall(semantic_query.lower()) if t not in _URL_SCHEME_STOP}
    out: list[dict[str, Any]] = []
    for r in rows:
        url = str(r.get("url") or r.get("href") or r.get("link") or "").strip()
        if not url:
            continue
        try:
            validate_public_url(url, allow_private=False, resolve_dns=False)
        except NetGuardError:
            continue
        sp = urllib.parse.urlsplit(url)
        host = (sp.hostname or "").lower()
        # Keep the resolved destination supplied by the engine. An ad or
        # opaque relay is neither an original nor a URL to decode and visit.
        path = urllib.parse.unquote(sp.path).rstrip("/").casefold()
        if (r.get("ad") is True or r.get("type") == "ad"
                or path == "/ck/a" and matches_site(host, ("bing.com",))
                or path in {"/link", "/baidu.php"} and _domain(host) in {"baidu.com", "www.baidu.com", "m.baidu.com"}):
            continue
        targeted = matches_site(host, sites)
        host_mentioned = targeted or any(tok in host.split(".") for tok in q_tokens)
        if not is_cjk and platform == "web" and not host_mentioned and (host in _CN_NOISE_DOMAINS or any(host.endswith("." + d) for d in _CN_NOISE_DOMAINS)):
            continue
        title = str(r.get("title") or r.get("name") or "").strip()
        snippet = str(r.get("snippet") or r.get("body") or r.get("content") or r.get("description") or r.get("summary") or "").strip()[:500]
        if not is_cjk and platform == "web" and (q_tokens or not targeted):
            sample = f"{title} {snippet}".strip()
            non_ws = re.sub(r"\s+", "", sample)
            if len(non_ws) >= 12:
                cjk_ratio = len(_CJK_RE.findall(non_ws)) / len(non_ws)
                if cjk_ratio > 0.55:
                    sample_tokens = set(_ASCII_TOK_RE.findall(f"{sample} {sp.path}".lower()))
                    if not q_tokens or not (q_tokens & sample_tokens):
                        continue
        out.append({"title": title, "url": scrub_credentials(url), "snippet": snippet, "source": source, "platform": platform})
    return ProviderRows(out, filtered=len(rows) - len(out))


def _http_json_post(url: str, payload: dict[str, Any], headers: dict[str, str], *, timeout: float = 12.0) -> Any:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers={"Content-Type": "application/json", "Accept": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace"))


def _http_json_get(url: str, headers: dict[str, str], *, timeout: float = 12.0) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json", **headers}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace"))


# --- Tier-0 Optional .env Paid/API Providers (auto-enabled only when key exists in env or APP_ROOT/config/.env) ---

def search_tavily(query: str, limit: int) -> list[dict[str, Any]]:
    key = read_runtime_secret("TAVILY_API_KEY")
    if not key:
        return ProviderRows(state="unavailable")
    try:
        data = _http_json_post("https://api.tavily.com/search", {"api_key": key, "query": query, "max_results": limit}, {})
        return clean_rows(data.get("results") or [], query=query, source="tier0:tavily")
    except Exception as exc:
        return ProviderRows.failure(exc)


def search_brave(query: str, limit: int) -> list[dict[str, Any]]:
    key = read_runtime_secret("BRAVE_API_KEY")
    if not key:
        return ProviderRows(state="unavailable")
    try:
        qs = urllib.parse.urlencode({"q": query, "count": min(limit, 20)})
        data = _http_json_get(f"https://api.search.brave.com/res/v1/web/search?{qs}", {"X-Subscription-Token": key})
        items = ((data.get("web") or {}).get("results") or []) if isinstance(data, dict) else []
        return clean_rows(items, query=query, source="tier0:brave")
    except Exception as exc:
        return ProviderRows.failure(exc)


def search_serper(query: str, limit: int) -> list[dict[str, Any]]:
    key = read_runtime_secret("SERPER_API_KEY")
    if not key:
        return ProviderRows(state="unavailable")
    try:
        data = _http_json_post("https://google.serper.dev/search", {"q": query, "num": min(limit, 20)}, {"X-API-KEY": key})
        return clean_rows(data.get("organic") or [], query=query, source="tier0:serper")
    except Exception as exc:
        return ProviderRows.failure(exc)


def search_bocha(query: str, limit: int) -> list[dict[str, Any]]:
    key = read_runtime_secret("BOCHA_API_KEY")
    if not key:
        return ProviderRows(state="unavailable")
    try:
        data = _http_json_post("https://api.bochaai.com/v1/web-search", {"query": query, "count": min(limit, 20), "summary": True}, {"Authorization": f"Bearer {key}"})
        items = (((data.get("data") or {}).get("webPages") or {}).get("value") or []) if isinstance(data, dict) else []
        return clean_rows(items, query=query, source="tier0:bocha")
    except Exception as exc:
        return ProviderRows.failure(exc)


def search_perplexity(query: str, limit: int) -> list[dict[str, Any]]:
    key = read_runtime_secret("PERPLEXITY_API_KEY")
    if not key:
        return ProviderRows(state="unavailable")
    try:
        data = _http_json_post(
            "https://api.perplexity.ai/search",
            {"query": query, "max_results": min(limit, 20)},
            {"Authorization": f"Bearer {key}"},
        )
        return clean_rows(data.get("results") or [], query=query, source="tier0:perplexity")
    except Exception as exc:
        return ProviderRows.failure(exc)


def search_jina(query: str, limit: int) -> list[dict[str, Any]]:
    key = read_runtime_secret("JINA_API_KEY")
    if not key:
        return ProviderRows(state="unavailable")
    try:
        qs = urllib.parse.urlencode({"q": query})
        data = _http_json_get(f"https://s.jina.ai/?{qs}", {"Authorization": f"Bearer {key}"})
        items = (data.get("data") or []) if isinstance(data, dict) else []
        return clean_rows(items[:limit], query=query, source="tier0:jina")
    except Exception as exc:
        return ProviderRows.failure(exc)


def available_tier0_providers() -> list[tuple[str, Any]]:
    cands = (
        ("tier0:tavily", "TAVILY_API_KEY", search_tavily),
        ("tier0:brave", "BRAVE_API_KEY", search_brave),
        ("tier0:serper", "SERPER_API_KEY", search_serper),
        ("tier0:bocha", "BOCHA_API_KEY", search_bocha),
        ("tier0:perplexity", "PERPLEXITY_API_KEY", search_perplexity),
        ("tier0:jina", "JINA_API_KEY", search_jina),
    )
    return [(name, fn) for name, env_k, fn in cands if read_runtime_secret(env_k)]


# --- Free OSS Providers (Zero .cmd Shell Execution) ---

def search_ddgs(query: str, limit: int) -> list[dict[str, Any]]:
    try:
        from ddgs import DDGS
        from ddgs import exceptions
    except ImportError:
        return ProviderRows(state="unavailable")
    try:
        raw = list(DDGS().text(query, max_results=max(1, min(limit, 20))))
        return clean_rows(raw, query=query, source="ddgs")
    except exceptions.DDGSException as exc:
        # The aggregator can wrap its last provider exception. Only inspect
        # types and its explicit empty sentinel, never retain response text.
        cause = exc.args[0] if len(exc.args) == 1 and isinstance(exc.args[0], Exception) else exc
        if isinstance(exc, exceptions.TimeoutException) or isinstance(cause, exceptions.TimeoutException):
            return ProviderRows(state="timeout")
        if isinstance(exc, exceptions.RatelimitException) or isinstance(cause, exceptions.RatelimitException):
            return ProviderRows(state="restricted")
        if exc.args == ("No results found.",):
            return ProviderRows(state="empty")
        return ProviderRows.failure(cause)
    except Exception as exc:
        return ProviderRows.failure(exc)


def _safe_cli_query(query: str) -> str:
    """Prevent downstream CLIs from misparsing a leading '-' query as a CLI option flag."""
    q = str(query or "").strip()
    return f" {q}" if q.startswith("-") else q


def search_openserp(query: str, limit: int, engine: str = "bing", cancel_event: threading.Event | None = None) -> list[dict[str, Any]]:
    """Invoke `openserp.exe` directly and parse its JSON object `{"results": [...]}` properly (fixes greedy regex bug)."""
    exe = find_bin("openserp.exe", "openserp")
    if not exe or exe.lower().endswith((".cmd", ".bat")):
        return ProviderRows(state="unavailable")
    try:
        rc, out_b, _ = run_cmd(
            [exe, "search", engine, _safe_cli_query(query), "--limit", str(limit), "--log_level", "error"],
            timeout=20.0,
            cancel_event=cancel_event,
        )
        if rc != 0:
            return ProviderRows(state="failed")
        txt = out_b.decode("utf-8", errors="replace").strip()
        items = None
        try:
            obj = json.loads(txt)
            if isinstance(obj, dict) and isinstance(obj.get("results"), list):
                items = [x for x in obj["results"] if isinstance(x, dict)]
            elif isinstance(obj, list):
                items = [x for x in obj if isinstance(x, dict)]
        except ValueError:
            # Handle occasional leading log line before JSON object
            start = txt.find("{")
            if start != -1:
                obj = json.loads(txt[start:])
                if isinstance(obj, dict) and isinstance(obj.get("results"), list):
                    items = [x for x in obj["results"] if isinstance(x, dict)]
        if items is None:
            return ProviderRows(state="invalid_response")
        return clean_rows(items, query=query, source=f"openserp:{engine}")
    except Exception as exc:
        return ProviderRows.failure(exc)


def _mcporter_cmd() -> list[str] | None:
    node = find_node()
    cli_js = APP_ROOT / "node-tools" / "node_modules" / "mcporter" / "dist" / "cli.js"
    if node and safe_is_file(cli_js):
        return [str(node), str(cli_js)]
    exe = find_bin("mcporter.exe", "mcporter")
    if exe and not exe.lower().endswith((".cmd", ".bat")):
        return [exe]
    return None


def search_mcporter(
    query: str,
    limit: int,
    tool: str = "open-websearch.search",
    cancel_event: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """Invoke `mcporter` directly via `node cli.js` (no `.cmd` RCE!) and pass Exa's required `objective` parameter."""
    base = _mcporter_cmd()
    if not base:
        return ProviderRows(state="unavailable")
    try:
        if "open-websearch" in tool:
            payload: dict[str, Any] = {"query": query, "limit": limit}
        elif "web_search_exa" in tool:
            payload = {
                "query": query,
                "numResults": limit,
                "objective": f"Return authoritative, directly relevant documents and exact facts answering: {query}",
            }
        else:
            payload = {"query": query, "numResults": limit}
        rc, out_b, _ = run_cmd([*base, "call", tool, "--args", json.dumps(payload, ensure_ascii=False)], timeout=22.0, cancel_event=cancel_event)
        if rc != 0:
            return ProviderRows(state="failed")
        txt = out_b.decode("utf-8", errors="replace").strip()
        rows: list[dict[str, Any]] = []
        try:
            obj = json.loads(txt)
            items = obj.get("results") if isinstance(obj, dict) else obj
            if isinstance(items, list):
                rows = [x for x in items if isinstance(x, dict)]
            else:
                return ProviderRows(state="invalid_response")
        except ValueError:
            # Exa often formats results as structured markdown blocks (`Title: ...`, `URL: https://...`, `Text: ...`)
            cur_title = ""
            for line in txt.splitlines():
                s = line.strip()
                if s.lower().startswith("title:"):
                    cur_title = s.split(":", 1)[1].strip()
                elif m := re.search(r"https?://[^\s)\"'>]+", s):
                    u = m.group(0).rstrip(".,;")
                    rows.append({"title": cur_title or u, "url": u, "snippet": s[:300]})
                    cur_title = ""
                    if len(rows) >= limit:
                        break
            if not rows:
                return ProviderRows(state="invalid_response")
        return clean_rows(rows, query=query, source=f"mcporter:{tool}")
    except Exception as exc:
        return ProviderRows.failure(exc)


def fetch_via_exa(urls: list[str], *, max_chars: int = 4000) -> str:
    """Leverage Exa's free `web_fetch_exa` batch markdown reader directly via `node mcporter/dist/cli.js`."""
    base = _mcporter_cmd()
    if not base or not urls:
        return ""
    try:
        payload = {"urls": urls[:5], "maxCharacters": int(max_chars)}
        rc, out_b, _ = run_cmd([*base, "call", "exa.web_fetch_exa", "--args", json.dumps(payload)], timeout=25.0)
        return out_b.decode("utf-8", errors="replace").strip() if rc == 0 else ""
    except Exception:
        return ""


def search_github(query: str, limit: int, cancel_event: threading.Event | None = None, *, source: str = "gh_cli") -> list[dict[str, Any]]:
    exe = find_bin("gh.exe", "gh")
    if not exe or exe.lower().endswith((".cmd", ".bat")):
        return ProviderRows(state="unavailable")
    try:
        # gh quotes each argument separately. Keep user phrases together, but
        # do not turn every multi-term search into an exact phrase.
        lexer = shlex.shlex(query, posix=True)
        lexer.whitespace_split = True
        lexer.quotes, lexer.commenters, lexer.escape = '"', "", ""
        try:
            terms = [word for word in lexer if word]
        except ValueError:
            # Unpaired inch marks and unfinished quotes are still searchable.
            terms = query.split()
        if not terms:
            return []
        deadline = time.monotonic() + 15.0

        def search(*extra: str, words: list[str] | None = None) -> ProviderRows:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (cancel_event is not None and cancel_event.is_set()):
                return ProviderRows(state="timeout" if remaining <= 0 else "skipped")
            count = max(limit, 10) if extra and limit > 0 else limit
            cmd = [exe, "search", "repos", "--limit", str(count), "--json",
                   "fullName,url,description,stargazersCount,isFork", *extra, "--", *(words or terms)]
            rc, out_b, err = run_cmd(cmd, timeout=remaining, cancel_event=cancel_event)
            if (rc == 4 and not extra and source == "gh_cli" and not out_b
                    and err.startswith(b"To get started with GitHub CLI") and b"gh auth login" in err):
                # gh's local preflight, not a remote auth error. Do not retain stderr.
                return ProviderRows(state="login_required")
            if rc != 0:
                return ProviderRows(state="failed")
            hits = json.loads(out_b.decode("utf-8", "replace"))
            rows = [{"title": r.get("fullName", ""), "url": r.get("url", ""),
                     "snippet": f"[stars:{r.get('stargazersCount', 0)}] {r.get('description') or ''}"}
                    for r in hits]
            cleaned = clean_rows(rows, query=query, source=source, platform="github")
            forks = {r.get("url") for r in hits if r.get("isFork")}
            for row in cleaned:
                if row["url"] in forks:
                    row["is_fork"] = True
                if extra:
                    row["match_scope"] = extra[-1]
            return cleaned

        primary = search()
    except Exception as exc:
        return ProviderRows.failure(exc)
    if (source != "gh_cli" or limit <= 0 or primary.state in {"skipped", "failed", "restricted", "timeout", "login_required"} or any(
            t in {"AND", "OR", "NOT"} or not re.fullmatch(r"\w[\w.\-]*", t) for t in terms) or '"' in query):
        return primary

    # A project-shaped token or repeated family of names is a lead, never proof of authorship.
    name = repository_hint(terms, primary)
    lookups = [dict(scope="query", state=primary.state, hits=len(primary))]
    exact = [r for r in primary if name and repository_matches(r["url"], name)]
    if len(terms) > 1 and (not primary or (name and not any(not r.get("is_fork") for r in exact))):
        # Keep the full use case and a separate identity lead if the user
        # supplies non-Latin context around one unambiguous project token.
        # No extra call, no dropped version/flag, no relaxed name matching.
        identity = primary and limit >= 2 and cross_script_context(name, terms)
        scope = "name" if identity else "name,description,readme"
        try:
            expanded = search("--match", scope, words=[name] if identity else terms)
        except Exception as exc:
            expanded = ProviderRows.failure(exc)
        lookups.append(dict(scope=scope, state=expanded.state, hits=len(expanded)))
        if not primary:
            primary = ProviderRows(expanded[:limit]) if expanded else expanded
            name = name or repository_hint(terms, expanded)
        exact.extend(r for r in expanded if name and repository_matches(r["url"], name)
                     and (not identity or not r.get("is_fork")))
    if name:
        for row in primary:
            row["repository_hint"] = name
        for row in exact:
            row.update(repository_hint=name, repo_match="name")
    # Preserve alternate owners; let the normal ranker choose between them.
    matches = {}
    for row in exact:
        if not row.get("is_fork"):
            matches.setdefault(row["url"], row)
    front = list(matches.values())[:limit]
    # When alternatives outnumber slots, retain a non-fork from the
    # narrower search alongside the first name match if space permits.
    retained = next((r for r in primary if not r.get("is_fork")), None)
    if (retained and len(front) >= limit > 1
            and all(row["url"] != retained["url"] for row in front)):
        front[-1] = matches.get(retained["url"], retained)
    merged = {}
    for row in [*front, *primary, *exact]:
        merged.setdefault(row["url"], row)
    result = ProviderRows(list(merged.values())[:limit]) if merged else primary
    result.lookups = lookups
    return result


def search_public_repositories(query: str, limit: int) -> ProviderRows:
    """One exact public catalog request, with no credentials or readme expansion."""
    terms = query.split()
    configured = ("GH_HOST", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
    if (limit <= 0 or any(k in os.environ for k in configured) or len(query) > 256
            or scrub_credentials(query) != query or {"AND", "OR", "NOT"}.intersection(terms)
            or not re.fullmatch(r"\w[\w.-]*(?: +\w[\w.-]*)*", query)):
        return ProviderRows(state="skipped")
    from wsc.fetch.router import fetch

    count = min(limit, 100)
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode({"q": query, "per_page": count})
    try:
        page = fetch(url, engine="http", exact_url=True, respect_robots=True, timeout=9,
                     archive=False, use_cache=False,
                     headers={"Accept": "application/vnd.github+json", "User-Agent": "WebSearchCrawl/4.2"})
        if page.status in (401, 403, 429, 451):
            return ProviderRows(state="restricted")
        if page.status != 200 or not page.ok() or page.meta.get("final_url") != url:
            return ProviderRows(state="failed")
        data = json.loads(page.markdown)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            return ProviderRows(state="failed")
    except Exception as exc:
        return ProviderRows.failure(exc)

    rows, forks = [], set()
    items = data["items"][:count]
    for item in items:
        if (not isinstance(item, dict) or item.get("private") is not False or type(item.get("fork")) is not bool
                or item.get("visibility", "public") != "public"):
            continue
        name = item.get("full_name")
        if (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][\w-]{0,38}/(?!\.{1,2}$)[\w.-]{1,100}", name, re.ASCII)
                or item.get("html_url") != "https://github.com/" + name):
            continue
        description = item.get("description")
        rows.append({"title": name, "url": item["html_url"],
                     "snippet": scrub_credentials(description) if isinstance(description, str) else ""})
        if item["fork"]:
            forks.add(item["html_url"])
    results = clean_rows(rows, query=query, source="github:public", platform="github")
    hint = repository_hint(terms, results)
    # Compare every word of a spaced name with the slug, keeping known identifiers first.
    if len(terms) > 1 and not any(distinctive_project(t) for t in terms):
        full = "-".join(terms)
        if any(r["url"] not in forks and repository_matches(r["url"], full) for r in results):
            hint = full
    for row in results:
        if row["url"] in forks:
            row["is_fork"] = True
        if hint and repository_matches(row["url"], hint):
            row.update(repository_hint=hint, repo_match="name")
    if not rows and items:
        return ProviderRows(state="filtered", filtered=len(items))
    results.filtered += len(items) - len(rows)
    if data.get("incomplete_results"):
        results.lookups = [dict(scope="query", state="incomplete", hits=len(results))]
    return results


def cross_script_context(name: str, terms: list[str]) -> bool:
    """Only a single identifier with otherwise non-ASCII words. Never elide qualifiers."""
    return bool(name and terms.count(name) == 1
                and all(t == name or (t.isalpha() and not any(c.isascii() for c in t)) for t in terms))


def repository_matches(url: str, name: str) -> bool:
    match = re.fullmatch(r"https://github\.com/(?!topics/)[\w.-]+/([\w.-]+)/?", url, re.I | re.ASCII)
    return bool(match and match[1].casefold() == name.casefold())


def _project_token(term):
    return re.fullmatch(r"[a-zA-Z][a-zA-Z0-9._-]{2,99}", term)


def _distinctive(term):
    return re.search(r"[a-z][A-Z]|[a-zA-Z]\d|[-_.][a-zA-Z]", term)


def distinctive_project(term: str) -> bool:
    return bool(_project_token(term) and _distinctive(term))


def web_project_name(terms: list[str]) -> str:
    """Avoid guessing between two products, names and versions or query operators."""
    if len(terms) < 2:
        return ""
    names = [w for w in terms if distinctive_project(w)]
    if len(names) == 1 and all(w == names[0] or (w.isalpha() and w not in {"AND", "OR", "NOT"}) for w in terms):
        return names[0]
    return ""


def repository_hint(terms: list[str], rows: list[dict[str, Any]]) -> str:
    slugs = [row["title"].rsplit("/", 1)[-1].casefold() for row in rows]
    for term in terms:
        if not _project_token(term):
            continue
        if len(terms) == 1 or _distinctive(term):
            return term
        if term == terms[0] and term.istitle():
            family = re.compile(r"(?:^|[-_.])" + re.escape(term.casefold()) + r"(?:$|[-_.])")
            if sum(bool(family.search(slug)) for slug in slugs) >= 2:
                return term
    return ""


_ARXIV_STOP = frozenset({
    "and", "or", "not", "the", "for", "with", "from", "that", "this", "into",
    "is", "are", "was", "were", "be", "to", "of", "in", "on", "at", "by", "as", "an",
    "all", "you", "your", "we", "our", "how", "what", "why", "via",
})


def search_arxiv(query: str, limit: int = 10, *, timeout: float = 12.0, cancel_event: threading.Event | None = None) -> list[dict[str, Any]]:
    """Zero-key first-party academic search via official arXiv Atom API routed through SSRF-pinned `fetch_http` (supports Unicode terms)."""
    q = (query or "").strip()
    if not q or (cancel_event is not None and cancel_event.is_set()):
        return []
    raw_terms = [t for t in re.findall(r"[A-Za-z0-9_-]{2,}|[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]{2,}", q) if t.upper() not in {"AND", "OR", "NOT"}]
    terms = [t for t in raw_terms if t.lower() not in _ARXIV_STOP][:8] or raw_terms[:8]
    if not terms:
        return []
    search_expr = " AND ".join(f"all:{t}" for t in terms)
    try:
        qs = urllib.parse.urlencode({"search_query": search_expr, "start": 0, "max_results": max(1, min(int(limit), 20))})
        pg = fetch_http(
            f"https://export.arxiv.org/api/query?{qs}",
            timeout=timeout,
            headers={"Accept": "application/atom+xml", "User-Agent": "WebSearchCrawl/4.2"},
            use_cache=False,
            follow_alt_md=False,
            probe_rsc=False,
        )
        if not pg.ok() or (cancel_event is not None and cancel_event.is_set()):
            return ProviderRows(state="restricted" if pg.status in (401, 403, 429) else "failed")
        return parse_arxiv_atom(pg.markdown, query=q)
    except Exception as exc:
        return ProviderRows.failure(exc)


def parse_arxiv_atom(raw_xml: str, *, query: str) -> list[dict[str, Any]]:
    if not (raw_xml or "").strip() or "<!DOCTYPE" in raw_xml.upper() or "<!ENTITY" in raw_xml.upper():
        return []
    ns = {"a": "http://www.w3.org/2005/Atom"}
    rows: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return []
    for entry in root.findall("a:entry", ns):
        url = (entry.findtext("a:id", default="", namespaces=ns) or "").strip()
        if "/api/errors" in url or "/abs/" not in url:
            continue
        title = re.sub(r"\s+", " ", (entry.findtext("a:title", default="", namespaces=ns) or "")).strip()
        summary = re.sub(r"\s+", " ", (entry.findtext("a:summary", default="", namespaces=ns) or "")).strip()
        pub = (entry.findtext("a:published", default="", namespaces=ns) or "").strip()[:10]
        authors = [a.text.strip() for a in entry.findall("a:author/a:name", ns) if a.text and a.text.strip()][:3]
        prefix = f"[{pub} | {', '.join(authors)}] " if (pub or authors) else ""
        if url and title:
            rows.append({"title": title, "url": url, "snippet": (prefix + summary)[:500]})
    return clean_rows(rows, query=query, source="firstparty:arxiv", platform="arxiv")


def search_tailnet_searxng(query: str, limit: int) -> list[dict[str, Any]]:
    base = resolve_tailnet_endpoint("WSC_TAILNET_SEARXNG_URL")
    if not base:
        return ProviderRows(state="unavailable")
    qs = urllib.parse.urlencode({"q": query, "format": "json"})
    data = tailnet_get_json(f"{base}/search?{qs}", timeout=12.0)
    if not data or not isinstance(data.get("results"), list):
        return ProviderRows(state="failed")
    return clean_rows((data.get("results") or [])[:limit], query=query, source="tailnet:searxng")


def _unwrap_items(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("tweets", "items", "results", "data", "posts", "videos", "notes"):
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                for sub in ("items", "results", "list", "tweets"):
                    if isinstance(val.get(sub), list):
                        return [x for x in val[sub] if isinstance(x, dict)]
    return []


def _normalize_twitter_item(item: dict[str, Any]) -> dict[str, Any]:
    if item.get("url") and item.get("title"):
        return item
    tid = str(item.get("id") or item.get("tweetId") or "").strip()
    author = item.get("author") if isinstance(item.get("author"), dict) else {}
    handle = str(author.get("screenName") or author.get("username") or item.get("username") or "i").strip().lstrip("@")
    text = str(item.get("text") or item.get("content") or item.get("full_text") or "").strip()
    url = str(item.get("url") or "").strip() or (f"https://x.com/{handle}/status/{tid}" if tid else "")
    first_line = (text.splitlines() or [""])[0].strip()
    title = str(item.get("title") or "").strip() or (f"@{handle}: {first_line[:100]}" if first_line else f"@{handle} status {tid}")
    return {"title": title, "url": url, "snippet": text[:400]}


def search_platform_cli(platform: str, query: str, limit: int, cancel_event: threading.Event | None = None) -> list[dict[str, Any]]:
    """Delegate social/vertical search directly to native `.exe` or Python wrapper scripts (ZERO `.cmd` injection!)."""
    canon, meta = resolve_platform(platform)
    if canon == "github":
        return search_github(query, limit, cancel_event=cancel_event)
    if canon == "arxiv":
        return search_arxiv(query, limit, cancel_event=cancel_event)

    if canon == "twitter":
        wrapper = SRC_ROOT / "scripts" / "twitter_wrapper.py"
        if safe_is_file(wrapper):
            try:
                rc, out_b, _ = run_cmd([sys.executable, str(wrapper), "search", _safe_cli_query(query), "--json"], timeout=25.0, cancel_event=cancel_event)
                if rc == 0:
                    data = json.loads(out_b.decode("utf-8", "replace"))
                    items = [_normalize_twitter_item(x) for x in _unwrap_items(data)[:limit]]
                    return clean_rows(items, query=query, source="twitter_cli", platform=canon)
            except Exception:
                pass

    for plat_name, bins in (("xiaohongshu", ("xhs.exe", "xhs")), ("bilibili", ("bili.exe", "bili")), ("boss", ("boss.exe", "boss"))):
        if canon == plat_name and (exe := find_bin(*bins)) and not exe.lower().endswith((".cmd", ".bat")):
            try:
                rc, out_b, _ = run_cmd([exe, "search", _safe_cli_query(query), "--json"], timeout=25.0, cancel_event=cancel_event)
                if rc == 0:
                    data = json.loads(out_b.decode("utf-8", "replace"))
                    items = _unwrap_items(data)
                    return clean_rows(items[:limit], query=query, source=f"{plat_name}_cli", platform=canon)
            except Exception:
                pass

    if meta.get("transport") == "mcporter_exa":
        return search_mcporter(f"{canon} {query}", limit, tool="exa.web_search_exa", cancel_event=cancel_event)

    if meta.get("transport") == "opencli" and canon != "linkedin":
        opencli_py = SRC_ROOT / "scripts" / "opencli_wrapper.py"
        if safe_is_file(opencli_py):
            try:
                rc, out_b, _ = run_cmd([sys.executable, str(opencli_py), canon, "search", _safe_cli_query(query), "-f", "json"], timeout=28.0, cancel_event=cancel_event)
                if rc == 0:
                    data = json.loads(out_b.decode("utf-8", "replace"))
                    items = _unwrap_items(data)
                    return clean_rows(items[:limit], query=query, source=f"opencli:{canon}", platform=canon)
            except Exception:
                pass
    return []
