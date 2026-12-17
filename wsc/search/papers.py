"""Resolve one exact paper title to a pinned arXiv candidate through DataCite."""
from __future__ import annotations

import json
import re
from datetime import date
from urllib.parse import urlencode

from wsc.fetch.router import fetch
from wsc.kernel.net_guard import scrub_credentials
from wsc.search.criteria import version_request


def origin_topic(text):
    """Consume only requests for a named method's original paper."""
    term = r"([A-Za-z][A-Za-z0-9-]*(?: [A-Za-z0-9-]+){0,7})"
    match = re.fullmatch(r"(?:请)?(?:帮我|给我)?(?:查找|找|查)?\s*(?:最早提出|首次提出|提出)?\s*" +
                         term + r"\s*(?:的)?(?:原始论文|首篇论文|首发论文|开山论文)[。？?]?", text)
    if not match:
        match = re.fullmatch(r"(?i)(?:find )?(?:the )?original paper (?:introducing|on|for) " + term + r"[.?]?", text)
    if match and not re.search(r"(?i)\b(?:not|or|and|without|except|excluding)\b| -", match[1]):
        return match[1]
    return ""


def first_versions(hits):
    """Use only validated identifiers from research results, one attempt per paper."""
    unique = {}
    for rank, hit in enumerate(hits, 1):
        match = re.fullmatch(r"https://arxiv\.org/(?:abs|pdf|html)/([0-9]{4}\.[0-9]{4,5})(?:v[1-9]\d*)?(?:\.pdf)?",
                             str(hit.get("url") or ""))
        if match and (version := version_request(match[1] + "v1")):
            unique.setdefault(version, dict(url=f"https://arxiv.org/abs/{version}", source="arxiv",
                                            edition_of=hit["url"], result_rank=rank))
    return list(unique.values())


def proposal(page, topic):
    """A pinned abstract may contain a proposal. It cannot establish historical priority."""
    text = page["markdown"][:12000]
    title = re.search(r"(?m)^# Title:\s*([^\n]+)", text)
    submitted = re.search(r"(?m)^\[Submitted on (\d{1,2} [A-Za-z]{3} \d{4})\b", text)
    authors = re.search(r"(?m)^Authors?:([^\n]+)", text)
    abstract = re.search(r"(?m)^> Abstract:[ \t]*([^\n]+)", text)
    if not (title and submitted and authors and abstract):
        return
    if not same_title(page["title"].partition("]")[2], title[1]):
        return
    try:
        day, month, year = submitted[1].split()
        number = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split().index(month) + 1
        posted = date(int(year), number, int(day)).isoformat()
    except ValueError:
        return
    names = re.findall(r"\[([^\]\n]{1,120})\]\(https://arxiv\.org/search/", authors[1])
    if not names:
        return
    for sentence in re.finditer(r"[^.!?]+[.!?]?", abstract[1]):
        claim = sentence[0].strip()
        if len(claim) > 600 or scrub_credentials(claim) != claim:
            continue
        # A method used as a baseline or a component is not the proposed object.
        if re.search(r"(?i)\b(?:we|this paper)\s+(?:propose|present|introduce)s?\s+"
                     r"(?:[^.!?]{1,150}?(?:called |named |termed |, |: |\())?(?:the )?"
                     + re.escape(topic) + r"(?=[,:;.)]|\s+(?:which|that|for|as)\b|$)", claim):
            start = abstract.start(1) + sentence.start() + len(sentence[0]) - len(sentence[0].lstrip())
            return dict(url=page["url"], title=scrub_credentials(title[1]), submitted=posted,
                        authors=[scrub_credentials(n) for n in names], start=start, end=start+len(claim),
                        excerpt=claim)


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
