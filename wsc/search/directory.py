"""Find documentation in publisher-maintained indexes. Never cite the index as a page read."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from threading import Event
from urllib.parse import urljoin

from wsc.fetch.router import fetch
from wsc.kernel.registry import is_module_enabled
from wsc.search.brief import _clean, _terms
from wsc.search.catalog import PLATFORM_CATALOG
from wsc.search.providers import clean_rows, target_sites

SOURCE = "firstparty:directory"
_INDEXES = {
    "docs.python.org": ("python", "/3/contents.html", r"(?:/3/)?(?:[\w-]+/)*[\w-]+(?:\.[\w-]+)*\.html"),
    "sqlite.org": ("sqlite", "/doclist.html", r"/?[\w-]+\.html"),
    "developer.mozilla.org": ("mdn", "/en-US/search-index.json", r"/en-US/docs/[\w./-]+"),
}
_COMMON = frozenset("and for the with from what how can does to is in of on or use".split())

# A versioned navigation tree is useful for checking references, not an
# unqualified answer to "latest". Keep it out of ordinary title searches.
_REFERENCE_INDEXES = {
    "duckdb.org": ("duckdb", "/docs/2.0/", r"/docs/2\.0/[\w/-]+"),
}
_MANUALS = {name: host for host, (name, *_) in {**_INDEXES, **_REFERENCE_INDEXES}.items()}
_MANUALS.update({k.removesuffix("_docs"): v["domain"] for k, v in PLATFORM_CATALOG.items()
                 if v["category"] == "docs"})


def publishers(query: str, subjects: tuple[str, ...]) -> dict[str, str]:
    """Route only plain paired requests to documentation hosts we know."""
    if not is_module_enabled("research_directories"):
        return {}
    if (len(subjects) != 2 or re.search(r"[^\w\s?？，,。]|\d|(?:^|\s)(?:AND|OR|NOT)\b|版本|最新版", query)
            or len(query) > 512):
        return {}
    hosts = {}
    for name in subjects:
        host = _MANUALS.get(name.casefold())
        if not host and name == subjects[0]:
            # A feature such as WAL can be the subject of a named product.
            if m := re.match(rf"([A-Za-z]+)\s+{re.escape(name)}\s", query):
                host = _MANUALS.get(m[1].casefold())
        if not host or host in hosts.values():
            return {}
        hosts[name] = host
    return hosts


def manual(url: str, host: str) -> bool:
    """A documentation location, never a claim about topic or version."""
    if not url.startswith(f"https://{host}/"):
        return False
    path = url[len("https://") + len(host):].partition("#")[0]
    if ".." in path or "//" in path or not re.fullmatch(r"/[\w./-]+", path, re.ASCII):
        return False
    if host == "sqlite.org":
        return bool(re.fullmatch(r"/[\w-]+\.html", path))
    if host == "duckdb.org":
        return path.startswith("/docs/")
    return True


def has_index(host: str) -> bool:
    return host in _INDEXES or host in _REFERENCE_INDEXES


def references(host: str, pages, statements: list[dict], subject: str) -> dict[str, dict]:
    """Local alignment hints only. Never request a URL from extracted text."""
    if not has_index(host):
        return {}
    _, path, allowed = _INDEXES.get(host) or _REFERENCE_INDEXES[host]
    refs = {}
    pattern = re.compile(rf"\]\((https://{re.escape(host)}/[\w./-]{{1,280}})(?=#|\))", re.ASCII)
    for page in pages:
        points = [p for row in statements if row["url"] == page["url"]
                  for role in ("qualification", "capability") for p in row.get(role, ())
                  if p["subject"] == subject and p["topic_matches"]]
        if not points:
            continue
        for match in pattern.finditer(page["markdown"][:96000]):
            url = match[1]
            if not manual(url, host) or not any(p["start"] - 720 <= match.start(1) <= p["end"] + 720
                                                for p in points):
                continue
            key = url
            if host == "duckdb.org":
                # A moving alias and the indexed edition are distinct leads.
                key = re.sub(r"^/docs/(stable|current)/", path, url.removeprefix(f"https://{host}"))
                key = f"https://{host}{key}"
            route = key.removeprefix(f"https://{host}")
            if route.endswith("/") or not re.fullmatch(allowed, route, re.ASCII):
                continue
            refs.setdefault(key, {"from": page["url"], "mentioned": url, "start": match.start(1)})
            if len(refs) >= 32:
                return refs
    return refs


def paired_indexes(hosts: list[str]) -> bool:
    return len(hosts) == 2 and all(h in _INDEXES for h in hosts)


def covers_pair(publishers):
    indexes = _INDEXES | _REFERENCE_INDEXES
    return len(publishers) == 2 and all(h in indexes and indexes[h][0] == n.casefold()
                                        for n, h in publishers.items())


def companion_document(host: str, other: str, query: str, cancel: Event, topics=()) -> list[dict]:
    """One lead from this publisher: a joint entry or a close topical filename."""
    indexes = _INDEXES | _REFERENCE_INDEXES
    name, path, _ = indexes[host]
    partner = indexes[other][0]
    if topics:
        # A whole index label is a lookup lead, never evidence of a capability.
        docs = _documents(host, cancel)
        for topic in topics:
            matches = {(title, url) for title, _, url in docs if title.casefold() == topic}
            if len(matches) == 1:
                title, url = matches.pop()
                return [dict(url=url, title=title, snippet=topic, directory=f"https://{host}{path}",
                             entry=title, source=SOURCE)]
        return []
    words = set(_terms(query)) - _COMMON - {name, partner, "vs", "versus"}
    best = None
    high = (False, 0, 0)
    for title, slug, url in _documents(host, cancel):
        key = slug.casefold()
        joint = bool(re.fullmatch(re.escape(partner) + r"\d*", key) and partner in _terms(title))
        # Allow a short suffix on a long stem. Never use it for identity.
        shared = max((min(len(key), len(w)) for w in words if abs(len(key)-len(w)) <= 3
                      and (key.startswith(w) or w.startswith(key))), default=0)
        if not joint and key not in words and shared < 7:
            continue
        score = (joint, int(key in words), shared)
        if score > high:
            high = score
            best = dict(url=url, title=title, snippet=slug, directory=f"https://{host}{path}",
                        entry=title, source=SOURCE)
    return [best] if best else []


def select_index(query: str) -> tuple[str, list[str]] | None:
    """Choose one known title index from the original search, never a page's outbound links."""
    if not is_module_enabled("research_directories"):
        return None
    sites = target_sites(query)
    text = re.sub(r"(?:^|\s)site:[\w.-]+(?=\s|$)", " ", query, flags=re.I)
    if (len(sites) > 1 or re.search(r"[^\w\s.?!，。？-]|(?:^|\s)-|\b(?:AND|OR|NOT)\b", text)
            or re.search(r"\b[vV]?\d|\d\.\d", text)):
        return None
    words = dict.fromkeys(_terms(text))
    hosts = sites or tuple(host for host, (name, *_) in _INDEXES.items() if name in words)
    if len(hosts) != 1 or hosts[0] not in _INDEXES:
        return None
    host = hosts[0]
    terms = [w for w in words if w != _INDEXES[host][0] and w not in _COMMON]
    if 1 <= len(terms) <= 24 and set(terms) - {"web", "api"}:
        return host, terms
    return None


def _entries(page, index: str):
    if index.endswith(".json"):
        try:
            rows = json.loads(page.markdown)
        except (ValueError, TypeError):
            return
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    yield row.get("url"), row.get("title")
    else:
        from selectolax.lexbor import LexborHTMLParser

        tree = LexborHTMLParser(page.html)
        if tree.css_first("base[href]"):
            return
        selector = "[role=main] a[href]" if index.endswith("/contents.html") else "a[href]"
        for link in tree.css(selector):
            yield link.attributes.get("href"), link.text(separator=" ", strip=True)


def _documents(host: str, cancel: Event) -> list[tuple[str, str, str]]:
    _, path, allowed = (_INDEXES.get(host) or _REFERENCE_INDEXES[host])
    index = f"https://{host}{path}"
    if cancel.is_set() or not is_module_enabled("research_directories"):
        return []
    page = fetch(index, engine="http", archive=False, respect_robots=True, exact_url=True,
                 prefer_html=True, timeout=8)
    if (cancel.is_set() or page.error or page.status != 200 or page.meta.get("final_url") != index
            or page.meta.get("text_quality") in {"low", "incomplete"}):
        return []
    entries = []
    for i, (href, title) in enumerate(_entries(page, index)):
        if i >= 30000 or cancel.is_set():
            return []
        if not isinstance(href, str) or not isinstance(title, str):
            continue
        ref = href.partition("#")[0]
        if (len(ref) > 300 or ".." in ref or "//" in ref or not re.fullmatch(allowed, ref, re.ASCII)
                or not (label := _clean(title[:180]))):
            continue
        url = urljoin(index, ref)
        if url == index:
            continue
        slug = ref.rsplit("/", 1)[-1].removesuffix(".html")
        entries.append((label, slug, url))
    return entries


def cited_documents(host: str, refs: dict, limit: int, heading: dict | None = None) -> list[dict]:
    """Intersect locally with URLs obtained independently from a fixed index."""
    index = f"https://{host}" + (_INDEXES.get(host) or _REFERENCE_INDEXES[host])[1]
    found = {}
    matching = {}
    for title, slug, url in _documents(host, Event()):
        if url in refs:
            found.setdefault(url, dict(url=url, title=title, snippet=slug, source=SOURCE,
                                       directory=index, entry=title, reference=refs[url]))
        if heading and heading["topic"].casefold() == title.casefold() and manual(url, host):
            matching[url] = dict(url=url, title=title, snippet=slug, source=SOURCE,
                                 directory=index, entry=title, shared_heading=heading)
    if not found and len(matching) == 1:
        return list(matching.values())[:limit]
    return [found[key] for key in refs if key in found][:limit]


def search_directory(spec: tuple[str, list[str]], query: str, limit: int, cancel: Event) -> list[dict]:
    host, terms = spec
    if limit <= 0:
        return []
    index = f"https://{host}" + _INDEXES[host][1]
    entries = _documents(host, cancel)
    if not entries:
        return []

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE VIRTUAL TABLE docs USING fts5(label,slug,url UNINDEXED, tokenize='porter unicode61')")
        db.executemany("INSERT INTO docs VALUES(?,?,?)", entries)
        hits = db.execute("SELECT label,slug,url FROM docs WHERE docs MATCH ? "
                          "ORDER BY bm25(docs, 2, 1), rowid", (" OR ".join(f'"{w}"' for w in terms),))
        # Keep BM25 as the tie-breaker. A literal filename can be the only
        # mention of an acronym, and stemming can conflate distinct names.
        best = {}
        wanted = set(terms)
        for label, slug, url in hits:
            if cancel.is_set():
                return []
            common = wanted.intersection(_terms(f"{label} {slug}"))
            if not common - {"web", "api"}:
                continue
            score = len(common) + int(slug.casefold() in wanted)
            if url not in best or score > best[url][0]:
                best[url] = score, {"title": label, "url": url, "snippet": slug}
    ranked = sorted(best.values(), key=lambda pair: -pair[0])
    rows = clean_rows([row for _, row in ranked[:min(limit, 6)]], query=query, source=SOURCE)
    return [dict(row, directory=index, entry=row["title"]) for row in rows]


def strong_lead(row: dict, terms: list[str]) -> bool:
    """A filename match or several literal terms can justify one protected read."""
    common = set(terms).intersection(_terms(f"{row['entry']} {row['snippet']}"))
    return row["snippet"].casefold() in terms or len(common - {"web", "api"}) >= 2 or set(terms) == common
