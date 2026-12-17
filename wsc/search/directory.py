"""Find documentation in publisher-maintained indexes. Never cite the index as a page read."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from threading import Event
from urllib.parse import urljoin

from wsc.fetch.router import fetch
from wsc.search.brief import _clean, _terms
from wsc.search.providers import clean_rows, target_sites

SOURCE = "firstparty:directory"
_INDEXES = {
    "docs.python.org": ("python", "/3/contents.html", r"(?:/3/)?(?:[\w-]+/)*[\w-]+(?:\.[\w-]+)*\.html"),
    "sqlite.org": ("sqlite", "/doclist.html", r"/?[\w-]+\.html"),
    "developer.mozilla.org": ("mdn", "/en-US/search-index.json", r"/en-US/docs/[\w./-]+"),
}
_COMMON = frozenset("and for the with from what how can does to is in of on or use".split())


def select_index(query: str) -> tuple[str, list[str]] | None:
    """Choose one known title index from the original search, never a page's outbound links."""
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


def search_directory(spec: tuple[str, list[str]], query: str, limit: int, cancel: Event) -> list[dict]:
    host, terms = spec
    _, path, allowed = _INDEXES[host]
    index = f"https://{host}{path}"
    if cancel.is_set() or limit <= 0:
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
