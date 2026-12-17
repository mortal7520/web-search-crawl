"""Shared CLI/MCP coordination for typed searches and optional paper lookups."""
from __future__ import annotations

import re

from wsc.kernel.registry import is_module_enabled
from wsc.search.criteria import version_request
from wsc.search.deep_research import deep_research
from wsc.search.papers import lookup_title, paper_title, same_title


def research_result(query, *, find=None, column="full", **options):
    q = query.strip()
    if find is None:
        match = re.fullmatch(r'([^“"]{1,240}?)\s*中?\s*(?:“([^”]+)”|"([^"]+)")\s*在哪一?页[?？]?', q)
        if match and (version_request(match[1].strip()) or paper_title(match[1].strip())):
            q, find = match[1].strip(), match[2] or match[3]
    if find is None and column == "full":
        return deep_research(query, **options)
    version = version_request(q)
    title = paper_title(q)
    if (not (version or title) or not find or not find.strip() or len(find) > 256 or column not in {"left", "right", "full"}
            or options.get("platform", "web") != "web" or options.get("target")
            or options.get("schema_version", 2) != 2 or options.get("limit", 6) < 2
            or any(options.get(k) is not None for k in ("sources", "track", "recall"))):
        return {"ok": False, "error": "invalid_paper_lookup_scope"}

    if title:
        if options.get("limit", 6) < 3 or not is_module_enabled("search_oss"):
            return {"ok": False, "error": "paper_directory_requires_search_and_limit_3"}
        proof = lookup_title(*title)
        if "error" in proof:
            return {"ok": False, "error": proof["error"], "query": query, "paper_lookup": proof}
        version = q = proof["version"]
    result = deep_research(q, **options)
    result["query"] = query
    if not result.get("rounds"):
        return result
    evidence = result["evidence"]
    assessment = evidence["assessment"]
    assessment["status"] = "unresolved"
    turn = result["rounds"][0]
    turn["progress"] = "unresolved"
    if title:
        evidence["paper_lookup"] = proof
        turn["fetched"] += 1
        result["fetched"].insert(0, dict(url=proof["registry"], input_url=proof["registry"],
                                         engine="http", status=proof["status"], markdown=""))
        if result["ok"] and (not result["citations"] or not same_title(
                result["citations"][0]["title"].removeprefix(f"[{version}]"), title[0])):
            evidence["direct"] = []
            evidence["gaps"].append("paper_title_mismatch")
            evidence["stop"] = "paper_title_mismatch"
            return {**result, "ok": False, "error": "paper_title_mismatch"}
    if not result["ok"]:
        return result
    if not result["evidence"]["direct"]:
        return {**result, "ok": False, "error": "unverified_version"}

    from wsc.store.paper import read_paper

    pdf = read_paper(version, find, column)
    evidence["pdf"] = pdf
    if pdf.get("url") and pdf.get("error") != "paper_module_disabled":
        url = pdf["url"]
        read = dict(url=url, input_url=url, status=pdf["status"], engine="http", markdown=pdf.get("excerpt", ""))
        result["fetched"].append(read)
        turn["fetched"] += 1
        if pdf["ok"]:
            turn["cited"] += 1
            result["citations"].append(dict(index=len(result["citations"])+1, title=version, url=url,
                input_url=url, engine="http", status=pdf["status"], discovery={"sources": ["arxiv_pdf"]},
                chars=len(read["markdown"]), archive_ref=""))
        else:
            turn["failed"] += 1
            read["error"] = pdf["error"]
            result["failed_fetches"].append(read.copy())
    if not pdf["ok"]:
        result.update(ok=False, error=pdf["error"])
        evidence["gaps"].append("pdf_passage_unverified")
        evidence["stop"] = "pdf_passage_unverified"
    else:
        assessment["status"] = turn["progress"] = "passage_located"
        evidence["stop"] = "pdf_passage_found"
    if pdf.get("truncated") or pdf.get("empty_pages"):
        evidence["gaps"].append("pdf_partial")
    return result
