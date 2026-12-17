"""Resolve one exact paper title to a pinned arXiv candidate through DataCite."""
from __future__ import annotations

import json
import re
from urllib.parse import urlencode

from wsc.fetch.router import fetch
from wsc.kernel.net_guard import scrub_credentials
from wsc.search.criteria import version_request


def paper_title(q):
    match = re.fullmatch(r"(?:请)?(?:帮我找|查找|找)?(?:论文|arXiv)\s*《([^《》\r\n]{3,200})》"
                         r"(?:\s*的?第\s*([1-9][0-9]{0,5})\s*版)?", q, re.I)
    if not match:
        return None
    title = " ".join(match[1].split())
    if (not re.fullmatch(r"[\w .,'’:+()&!?/-]{3,200}", title) or "://" in title
            or scrub_credentials(title) != title):
        return None
    return title, match[2]


def same_title(a, b):
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def lookup_title(title, edition):
    # Send only the requested title. No quotation from inside the paper, and
    # no URLs supplied by a search response, ever enter a remote request.
    query = urlencode({"query": f'titles.title:"{title}"', "prefix": "10.48550",
                       "page[size]": 100, "fields[dois]": "titles,version"})
    url = "https://api.datacite.org/dois?" + query
    page = fetch(url, engine="http", respect_robots=True, exact_url=True, timeout=15,
                 headers={"Accept": "application/vnd.api+json"})
    proof = dict(title=title, registry=url, status=page.status, archive_ref=page.meta.get("archive_ref", ""))
    if (page.error or page.status != 200 or page.url != url or page.meta.get("final_url") != url
            or len(page.markdown) > 512000):
        return {**proof, "error": "paper_directory_unavailable"}
    try:
        data = json.loads(page.markdown)
        rows = data["data"]
        if not isinstance(rows, list) or data["meta"]["total"] != len(rows) or len(rows) > 100:
            return {**proof, "error": "incomplete_title_results"}
        proof["candidates"] = len(rows)
        matches = []
        for item in rows:
            attrs = item["attributes"]
            primary = attrs["titles"][0]
            if not primary.get("titleType") and same_title(primary["title"], title):
                matches.append((item["id"], attrs.get("version")))
        proof["exact"] = len(matches)
        if len(matches) != 1:
            return {**proof, "error": "ambiguous_paper_title" if matches else "no_exact_paper_title"}
        doi, listed = matches[0]
        m = re.fullmatch(r"10\.48550/arxiv\.([0-9]{4}\.[0-9]{4,5})", doi, re.I)
        version = version_request(m[1] + "v" + str(edition or listed)) if m else ""
        if not version or len(version) > 17:
            return {**proof, "error": "unverified_paper_identifier"}
        return {**proof, "doi": doi, "version": version, "edition_source": "user" if edition else "directory"}
    except (ValueError, AttributeError, KeyError, IndexError, TypeError, RecursionError):
        return {**proof, "error": "invalid_paper_directory"}
