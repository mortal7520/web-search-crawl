"""Shared CLI/MCP coordination for typed searches and optional paper lookups."""
from __future__ import annotations

import re

from wsc.search.criteria import version_request
from wsc.search.deep_research import deep_research


def research_result(query, *, find=None, column="full", **options):
    q = query.strip()
    if find is None:
        match = re.fullmatch(r'([^“"]{1,160}?)\s*中?\s*(?:“([^”]+)”|"([^"]+)")\s*在哪一?页[?？]?', q)
        if match and version_request(match[1].strip()):
            q, find = match[1].strip(), match[2] or match[3]
    if find is None and column == "full":
        return deep_research(query, **options)
    version = version_request(q)
    if (not version or not find or not find.strip() or len(find) > 256 or column not in {"left", "right", "full"}
            or options.get("platform", "web") != "web" or options.get("target")
            or options.get("schema_version", 2) != 2 or options.get("limit", 6) < 2
            or any(options.get(k) is not None for k in ("sources", "track", "recall"))):
        return {"ok": False, "error": "invalid_paper_lookup_scope"}

    result = deep_research(q, **options)
    result["query"] = query
    if not result["ok"]:
        return result
    if not result["evidence"]["direct"]:
        return {**result, "ok": False, "error": "unverified_version"}

    from wsc.store.paper import read_paper

    pdf = read_paper(version, find, column)
    evidence = result["evidence"]
    evidence["pdf"] = pdf
    if pdf.get("url") and pdf.get("error") != "paper_module_disabled":
        url = pdf["url"]
        read = dict(url=url, input_url=url, status=pdf["status"], engine="http", markdown=pdf.get("excerpt", ""))
        result["fetched"].append(read)
        result["rounds"][-1]["fetched"] += 1
        if pdf["ok"]:
            result["citations"].append(dict(index=len(result["citations"])+1, title=version, url=url,
                input_url=url, engine="http", status=pdf["status"], discovery={"sources": ["arxiv_pdf"]},
                chars=len(read["markdown"]), archive_ref=""))
        else:
            read["error"] = pdf["error"]
            result["failed_fetches"].append(read.copy())
    if not pdf["ok"]:
        result.update(ok=False, error=pdf["error"])
        evidence["gaps"].append("pdf_passage_unverified")
        evidence["stop"] = "pdf_passage_unverified"
    else:
        evidence["stop"] = "pdf_passage_found"
    if pdf.get("truncated") or pdf.get("empty_pages"):
        evidence["gaps"].append("pdf_partial")
    return result
