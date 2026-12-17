"""Turn a stopped run into the shared library, CLI and MCP result."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from wsc.search.runtime import ResearchRun


def assess(run: ResearchRun, halt: str) -> dict:
    """Seal the single evidence projection before any display truncation."""
    plan = run.plan
    task, req = plan.task, plan.request
    q, catalogue = task.question, task.catalogue
    version, locator = plan.version, plan.locator
    standard, registry, proof, pdf = run.standard, run.registry, run.proof, run.pdf
    limit, fetch_budget, schema_version = req.limit, req.budget, req.schema_version
    target, sources = req.target, req.sources or None
    evidence = task.summary(version, fetch_budget) if int(schema_version) > 1 else {}
    if evidence:
        evidence["halt"] = halt
    if registry:
        evidence["registry"] = registry
        if "error" in registry:
            evidence["gaps"].append("unverified_reference")
    if standard:
        if not task.originals:
            evidence["gaps"].append("section_unverified")
        else:
            evidence["direct"] = [{"url": standard.url, "basis": "rfc_section"}]
            if task.passages[0]["partial"]:
                evidence["gaps"].append("section_partial")
    if sources is not None and len(sources) > 1 and len(task.originals) < 2:
        evidence["gaps"].append("insufficient_comparable_sources")
    if locator and task.aliases:
        evidence["gaps"].append("identity_unverified")
        if catalogue.get("error") == "title_not_resolved":
            from wsc.search.catalogue import lookup

            catalogue = lookup(q, limit, title_leads=task.aliases)
    if catalogue:
        evidence["catalogue"] = catalogue
        if catalogue.get("error"):
            code = catalogue["error"]
            evidence["gaps"].append(code if code in {"title_not_resolved", "no_catalogue_record"}
                                    else "catalogue_unavailable")
        elif catalogue.get("counts"):
            if not catalogue["counts"]["match"]:
                evidence["gaps"].append("no_verified_catalogue_match")
            elif catalogue["counts"]["match"] > 1:
                evidence["gaps"].append("ambiguous_catalogue_records")
            if catalogue["counts"]["unknown"]:
                evidence["gaps"].append("unverified_catalogue_records")
        elif catalogue.get("more") or len(catalogue["records"]) > 1:
            evidence["gaps"].append("ambiguous_catalogue_records")
    if proof:
        evidence["paper_lookup"] = proof
        if "error" in proof or run.error == "paper_title_mismatch":
            evidence["gaps"].append(run.error)
            evidence["stop"] = run.error
    if pdf and pdf.get("error") != "paper_title_mismatch":
        evidence["pdf"] = pdf
        if pdf["ok"]:
            evidence["stop"] = "pdf_passage_found"
        else:
            evidence["gaps"].append("pdf_passage_unverified")
            evidence["stop"] = "pdf_passage_unverified"
        if pdf.get("truncated") or pdf.get("empty_pages"):
            evidence["gaps"].append("pdf_partial")
    if evidence:
        evidence["assessment"] = plan.assess(evidence)
        if req.manual:
            support = evidence["assessment"]["supported_by"]
            evidence["direct"] = [{"url": u, "basis": "manual_entry"} for u in support]
            task.rounds[-1]["progress"] = evidence["assessment"]["status"]
        if req.required_text and (req.symbol or target):
            support = evidence["assessment"]["supported_by"]
            evidence["direct"] = [d for d in evidence["direct"] if d["url"] in support]
            if target and not support and evidence["stop"] == "name_matched":
                evidence["stop"] = "target_terms_missing"
        if req.find or req.terms or plan.origin_topic or "writer_limits" in evidence:
            task.rounds[-1]["progress"] = evidence["assessment"]["status"]
    return evidence


def deliver(run: ResearchRun, halt: str, binding=None, previous=None) -> dict:
    """Read the stopped graph only. No discovery, new reads or inference."""
    plan = run.plan
    task, req = plan.task, plan.request
    q = task.question
    standard, proof, locator = run.standard, run.proof, plan.locator
    limit, schema_version = req.limit, req.schema_version
    target, track, sources = req.target, req.track, req.sources or None
    any_round_ok = any(r["ok"] for r in task.rounds)
    evidence = run.result.evidence if run.result is not None else assess(run, halt)
    catalogue = evidence.get("catalogue", {})
    tracking = {}
    if track:
        from wsc.search import history

        try:
            tracking = history.record(binding, previous, task.originals, evidence, run.result)
        except (ValueError, OSError):
            tracking = {"error": "receipt_write_failed"}
    previews = []
    for page in task.readings:
        body = page.get("markdown") or ""
        previews.append({**page, "markdown": body[:6000] if body[:6000].strip() else body.lstrip()[:6000]})

    if int(schema_version) <= 1:
        out_v1: dict[str, Any] = {
            "ok": any_round_ok,
            "schema_version": 1,
            "query": q,
            "search": {"count": len(run.hits), "results": run.hits[:limit]},
            "fetched": previews,
        }
        if not any_round_ok:
            out_v1["error"] = run.error or "all search rounds failed"
        return out_v1

    citations = [
        {
            "index": i,
            "url": p.get("url"),
            "input_url": p["input_url"],
            "discovery": task.discovery[p["input_url"]],
            "title": p.get("title"),
            "engine": p.get("engine"),
            "status": p.get("status"),
            "chars": len(p.get("markdown") or ""),
            "archive_ref": p.get("body_sha") or (p.get("meta") or {}).get("archive_ref", ""),
        }
        for i, p in enumerate(task.originals.values(), 1)
    ]
    out_v2: dict[str, Any] = {
        "ok": any_round_ok or bool(catalogue.get("counts", {}).get("match", catalogue.get("records"))),
        "schema_version": 2,
        "query": req.question,
        "rounds": task.rounds,
        "evidence": evidence,
        "citations": citations,
        "failed_fetches": task.failures,
        "fetched": previews,
        "search_hits": run.hits[: limit * 2],
    }
    if run.result is not None:
        out_v2["research"] = run.result.as_dict()
    if proof and "error" in proof:
        out_v2["paper_lookup"] = proof  # v2 callers predating round accounting
    if standard and not citations:
        out_v2.update(ok=False, error="section_unverified")
    elif req.find and run.error:
        out_v2.update(ok=False, error=run.error)
    elif sources is not None and not citations:
        out_v2.update(ok=False, error="no_readable_sources")
    elif task.unmatched and not citations:
        out_v2.update(ok=False, error="topic_unverified")
    elif not out_v2["ok"]:
        out_v2["error"] = run.error or "all search rounds failed"
    elif locator and not citations:
        out_v2.update(ok=False, error="no_readable_sources")
    elif target and not task.matches:
        out_v2.update(ok=False, error="target_not_found")
    elif req.manual and not evidence["assessment"]["supported_by"]:
        out_v2.update(ok=False, error="manual_entry_missing")
    elif plan.origin_topic and not evidence.get("proposals"):
        out_v2.update(ok=False, error="proposal_unverified")
    elif req.required_text and (req.symbol or target) and not evidence["assessment"]["supported_by"]:
        out_v2.update(ok=False, error="signature_missing" if req.symbol else "target_terms_missing")
    if track:
        out_v2["tracking"] = tracking
        if tracking.get("error"):
            out_v2["ok"] = False
            out_v2.setdefault("error", tracking["error"])
    return out_v2
