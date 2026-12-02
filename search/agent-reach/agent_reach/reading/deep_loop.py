"""Phase 4 iterative Deep Research runtime (`schema_version=2`):
Gap-driven multi-round search/read loop, Usefulness Gate, primary-source outbound
link chasing, filesystem context offloading, Structured Stopping / Beast Mode,
and decoupled citation + numeric contradiction auditor.

Pure Python stdlib + lazy sibling imports so WSL and minimal environments run
cleanly alongside Windows-native `MemoryStore` and `FlashRank`.
"""

from __future__ import annotations

import hashlib
import inspect
import math
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from . import dedup, query_intel, rerank
from .research import (
    ALLOWED_BUDGET_KEYS,
    ALLOWED_CLAIM_KEYS,
    ALLOWED_EVIDENCE_KEYS,
    ALLOWED_QUERY_KEYS,
    ALLOWED_QUERY_OPTIONS_KEYS,
    ALLOWED_QUESTION_KEYS,
    ALLOWED_TOP_LEVEL_KEYS,
    ALLOWED_URL_ENTRY_KEYS,
    DEFAULT_BUDGET,
    MAX_BUDGET,
    ResearchError,
    _build_passages,
    _invoke_read,
    compute_cormack_rrf,
)

SCHEMA_VERSION_V2 = 2

ALLOWED_V2_TOP_LEVEL_KEYS = ALLOWED_TOP_LEVEL_KEYS | {
    "max_iterations",
    "mode",
    "chase_links",
    "max_chased_links",
    "min_usefulness",
    "offload_dir",
    "memory_dir",
}

_PRIMARY_CHASE_HINTS = (
    "arxiv.org",
    "github.com",
    "raw.githubusercontent.com",
    "huggingface.co",
    "rfc-editor.org",
    "ietf.org",
    "w3.org",
    "pypi.org",
    "npmjs.com",
    "docs.",
    "developer.",
    "spec.",
    "modelcontextprotocol.io",
    "opentelemetry.io",
)
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>)\"'\]]+")
_MD_LINK_RE = re.compile(r"\[[^\]]{1,120}\]\((https?://[^)\s<>\"']+)\)")
_METRIC_RE = re.compile(
    r"(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>%|ms|sec|seconds|s\b|x\b|gb|mb|kb|k\b|m\b)?",
    re.I,
)
_YEAR_RE = re.compile(r"\b(201\d|202\d|203\d)\b")
_STOP_TERMS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "into", "about", "over", "under", "more", "than", "using", "based", "when",
    "what", "which", "where", "how", "can", "will", "not", "only", "both",
})


def validate_plan_v2(plan: Dict[str, Any]) -> Dict[str, Any]:
    """Validate incoming `schema_version=2` iterative Deep Research plan."""
    if not isinstance(plan, dict):
        raise ResearchError("rejected", f"Plan must be a dictionary, got {type(plan).__name__}")

    extra_top = set(plan.keys()) - ALLOWED_V2_TOP_LEVEL_KEYS
    if extra_top:
        raise ResearchError("rejected", f"Unknown top-level key(s) in plan: {sorted(extra_top)}")

    version = plan.get("schema_version")
    if version != SCHEMA_VERSION_V2 or isinstance(version, bool):
        raise ResearchError("rejected", f"Plan schema_version must be {SCHEMA_VERSION_V2}, got {version}")

    raw_questions = plan.get("questions")
    if not isinstance(raw_questions, list) or len(raw_questions) == 0:
        raise ResearchError("rejected", "Plan must include at least one question in 'questions'")
    if len(raw_questions) > 16:
        raise ResearchError("rejected", f"Plan questions count ({len(raw_questions)}) exceeds maximum of 16")

    questions: List[Dict[str, str]] = []
    question_ids: Set[str] = set()
    for idx, q in enumerate(raw_questions):
        if not isinstance(q, dict):
            raise ResearchError("rejected", f"Question at index {idx} must be a dictionary")
        extra_q = set(q.keys()) - ALLOWED_QUESTION_KEYS
        if extra_q:
            raise ResearchError("rejected", f"Unknown key(s) in question at index {idx}: {sorted(extra_q)}")
        qid = q.get("id")
        qtext = q.get("text")
        if not isinstance(qid, str) or not (1 <= len(qid) <= 64):
            raise ResearchError("rejected", f"Question 'id' must be a string with length 1..64, got {qid!r}")
        if not isinstance(qtext, str) or not (1 <= len(qtext) <= 1000):
            raise ResearchError("rejected", f"Question 'text' must be a string with length 1..1000 for id '{qid}'")
        if qid in question_ids:
            raise ResearchError("rejected", f"Duplicate question id: '{qid}'")
        question_ids.add(qid)
        questions.append({"id": qid, "text": qtext})

    raw_queries = plan.get("queries", [])
    raw_urls = plan.get("urls", [])
    if not isinstance(raw_queries, list):
        raise ResearchError("rejected", f"'queries' must be a list, got {type(raw_queries).__name__}")
    if not isinstance(raw_urls, list):
        raise ResearchError("rejected", f"'urls' must be a list, got {type(raw_urls).__name__}")
    if len(raw_queries) > 32:
        raise ResearchError("rejected", f"Queries count ({len(raw_queries)}) exceeds maximum of 32")
    if len(raw_urls) > 32:
        raise ResearchError("rejected", f"Urls count ({len(raw_urls)}) exceeds maximum of 32")

    from . import search_registry

    valid_platforms = set(search_registry.PLATFORM_IDS)
    queries: List[Dict[str, Any]] = []
    query_ids: Set[str] = set()
    for idx, q in enumerate(raw_queries):
        if not isinstance(q, dict):
            raise ResearchError("rejected", f"Query at index {idx} must be a dictionary")
        extra_query_keys = set(q.keys()) - ALLOWED_QUERY_KEYS
        if extra_query_keys:
            raise ResearchError("rejected", f"Unknown key(s) in query at index {idx}: {sorted(extra_query_keys)}")
        qid = q.get("id")
        target_qid = q.get("question_id")
        platform = q.get("platform", "web")
        query_text = q.get("query")
        options = q.get("options", {})
        if not isinstance(qid, str) or not (1 <= len(qid) <= 64):
            raise ResearchError("rejected", f"Query 'id' must be a string with length 1..64, got {qid!r}")
        if qid in query_ids:
            raise ResearchError("rejected", f"Duplicate query id: '{qid}'")
        if not isinstance(target_qid, str) or target_qid not in question_ids:
            raise ResearchError("rejected", f"Query '{qid}' references unknown question_id '{target_qid}'")
        if not isinstance(platform, str) or platform not in valid_platforms:
            raise ResearchError("rejected", f"Query '{qid}' has unsupported platform '{platform}'", supported=sorted(valid_platforms))
        if not isinstance(query_text, str) or not (1 <= len(query_text) <= 2000):
            raise ResearchError("rejected", f"Query 'query' text must be a string with length 1..2000 for query '{qid}'")
        if not isinstance(options, dict):
            raise ResearchError("rejected", f"Query '{qid}' options must be a dictionary")
        if "timeout" in options or "remaining_seconds" in options:
            raise ResearchError("rejected", f"Query '{qid}' options cannot override 'timeout' or 'remaining_seconds'")
        extra_opt = set(options.keys()) - ALLOWED_QUERY_OPTIONS_KEYS
        if extra_opt:
            raise ResearchError("rejected", f"Query '{qid}' has unknown options key(s): {sorted(extra_opt)}")
        query_ids.add(qid)
        queries.append({
            "id": qid,
            "question_id": target_qid,
            "platform": platform,
            "query": query_text,
            "options": options,
        })

    urls: List[Dict[str, str]] = []
    for idx, u in enumerate(raw_urls):
        if isinstance(u, str):
            if not (1 <= len(u) <= 2048):
                raise ResearchError("rejected", f"URL string at index {idx} must have length 1..2048")
            urls.append({"url": u, "question_id": questions[0]["id"]})
        elif isinstance(u, dict):
            extra_u = set(u.keys()) - ALLOWED_URL_ENTRY_KEYS
            if extra_u:
                raise ResearchError("rejected", f"Unknown key(s) in URL entry at index {idx}: {sorted(extra_u)}")
            target_url = u.get("url")
            target_qid = u.get("question_id", questions[0]["id"])
            if not isinstance(target_url, str) or not (1 <= len(target_url) <= 2048):
                raise ResearchError("rejected", f"URL entry at index {idx} 'url' must be string length 1..2048")
            if not isinstance(target_qid, str) or target_qid not in question_ids:
                raise ResearchError("rejected", f"URL entry at index {idx} references unknown question_id '{target_qid}'")
            urls.append({"url": target_url, "question_id": target_qid})
        else:
            raise ResearchError("rejected", f"URL entry at index {idx} must be a string or dictionary")

    claims: List[Dict[str, Any]] = []
    claim_ids: Set[str] = set()
    raw_claims = plan.get("claims", [])
    if not isinstance(raw_claims, list):
        raise ResearchError("rejected", f"'claims' must be a list, got {type(raw_claims).__name__}")
    if len(raw_claims) > 32:
        raise ResearchError("rejected", f"Claims count ({len(raw_claims)}) exceeds maximum of 32")

    for idx, c in enumerate(raw_claims):
        if not isinstance(c, dict):
            raise ResearchError("rejected", f"Claim at index {idx} must be a dictionary")
        extra_c = set(c.keys()) - ALLOWED_CLAIM_KEYS
        if extra_c:
            raise ResearchError("rejected", f"Unknown key(s) in claim at index {idx}: {sorted(extra_c)}")
        cid = c.get("id")
        ctext = c.get("text")
        target_qid = c.get("question_id", questions[0]["id"])
        evidence_list = c.get("evidence", [])
        if not isinstance(cid, str) or not (1 <= len(cid) <= 64):
            raise ResearchError("rejected", f"Claim 'id' must be a string with length 1..64, got {cid!r}")
        if cid in claim_ids:
            raise ResearchError("rejected", f"Duplicate claim id: {cid}")
        claim_ids.add(cid)
        if not isinstance(ctext, str) or not (1 <= len(ctext) <= 1000):
            raise ResearchError("rejected", f"Claim 'text' must be a string with length 1..1000 for id '{cid}'")
        if not isinstance(target_qid, str) or target_qid not in question_ids:
            raise ResearchError("rejected", f"Claim '{cid}' references unknown question_id '{target_qid}'")
        if not isinstance(evidence_list, list) or len(evidence_list) > 32:
            raise ResearchError("rejected", f"Claim '{cid}' evidence must be a list of <= 32 items")
        validated_ev: List[Dict[str, Any]] = []
        for ev_idx, ev in enumerate(evidence_list):
            if not isinstance(ev, dict):
                raise ResearchError("rejected", f"Claim '{cid}' evidence at index {ev_idx} must be a dictionary")
            extra_ev = set(ev.keys()) - ALLOWED_EVIDENCE_KEYS
            if extra_ev:
                raise ResearchError("rejected", f"Unknown key(s) in claim '{cid}' evidence at index {ev_idx}: {sorted(extra_ev)}")
            src_url = ev.get("source_url")
            quote = ev.get("quote")
            if not isinstance(src_url, str) or not (1 <= len(src_url) <= 2048):
                raise ResearchError("rejected", "Evidence 'source_url' must be string length 1..2048")
            if not isinstance(quote, str) or not (1 <= len(quote) <= 5000):
                raise ResearchError("rejected", "Evidence 'quote' must be string length 1..5000")
            cstart = ev.get("char_start")
            cend = ev.get("char_end")
            if (cstart is None) != (cend is None):
                raise ResearchError("rejected", "Evidence character ranges require both start and end")
            if cstart is not None:
                if not isinstance(cstart, int) or isinstance(cstart, bool) or cstart < 0:
                    raise ResearchError("rejected", "Evidence 'char_start' must be non-negative int")
                if not isinstance(cend, int) or isinstance(cend, bool) or cend < cstart:
                    raise ResearchError("rejected", "Evidence 'char_end' must be int >= char_start")
            rel = ev.get("relation")
            if rel is not None and (not isinstance(rel, str) or not (1 <= len(rel) <= 64)):
                raise ResearchError("rejected", "Evidence 'relation' must be string length 1..64")
            validated_ev.append({
                "source_url": src_url,
                "quote": quote,
                "char_start": cstart,
                "char_end": cend,
                "relation": rel,
            })
        claims.append({"id": cid, "text": ctext, "question_id": target_qid, "evidence": validated_ev})

    budget = dict(DEFAULT_BUDGET)
    raw_budget = plan.get("budget", {})
    if not isinstance(raw_budget, dict):
        raise ResearchError("rejected", f"Budget must be a dictionary, got {type(raw_budget).__name__}")
    extra_b = set(raw_budget.keys()) - ALLOWED_BUDGET_KEYS
    if extra_b:
        raise ResearchError("rejected", f"Unknown key(s) in budget: {sorted(extra_b)}")
    for key, max_val in MAX_BUDGET.items():
        if key in raw_budget:
            val = raw_budget[key]
            if not isinstance(val, int) or isinstance(val, bool):
                raise ResearchError("rejected", f"Budget '{key}' must be finite integer, got {val!r}")
            min_val = 100 if key == "chars" else 1
            if val < min_val or val > max_val:
                raise ResearchError("rejected", f"Budget '{key}' must be in {min_val}..{max_val}, got {val}")
            budget[key] = val

    max_iterations = plan.get("max_iterations", 3)
    if not isinstance(max_iterations, int) or isinstance(max_iterations, bool) or not (1 <= max_iterations <= 6):
        raise ResearchError("rejected", f"'max_iterations' must be an integer in 1..6, got {max_iterations!r}")

    mode = plan.get("mode", "standard")
    if mode not in ("standard", "beast"):
        raise ResearchError("rejected", f"'mode' must be 'standard' or 'beast', got {mode!r}")

    chase_links = plan.get("chase_links", True)
    if not isinstance(chase_links, bool):
        raise ResearchError("rejected", f"'chase_links' must be a bool, got {chase_links!r}")

    max_chased_links = plan.get("max_chased_links", 4)
    if not isinstance(max_chased_links, int) or isinstance(max_chased_links, bool) or not (0 <= max_chased_links <= 12):
        raise ResearchError("rejected", f"'max_chased_links' must be int 0..12, got {max_chased_links!r}")

    min_usefulness = plan.get("min_usefulness", 0.15)
    if (
        not isinstance(min_usefulness, (int, float))
        or isinstance(min_usefulness, bool)
        or not math.isfinite(float(min_usefulness))
        or not (0.0 <= float(min_usefulness) <= 1.0)
    ):
        raise ResearchError("rejected", f"'min_usefulness' must be float in 0.0..1.0, got {min_usefulness!r}")

    offload_dir = plan.get("offload_dir")
    if offload_dir is not None and (not isinstance(offload_dir, str) or not offload_dir.strip() or len(offload_dir) > 512):
        raise ResearchError("rejected", "'offload_dir' must be a non-empty string path <= 512 chars")

    memory_dir = plan.get("memory_dir")
    if memory_dir is not None and (not isinstance(memory_dir, str) or not memory_dir.strip() or len(memory_dir) > 512):
        raise ResearchError("rejected", "'memory_dir' must be a non-empty string path <= 512 chars")

    return {
        "schema_version": SCHEMA_VERSION_V2,
        "questions": questions,
        "queries": queries,
        "urls": urls,
        "claims": claims,
        "budget": budget,
        "max_iterations": max_iterations,
        "mode": mode,
        "chase_links": chase_links,
        "max_chased_links": max_chased_links,
        "min_usefulness": float(min_usefulness),
        "offload_dir": offload_dir.strip() if offload_dir else None,
        "memory_dir": memory_dir.strip() if memory_dir else None,
    }


def _terms(text: str) -> Set[str]:
    low = (text or "").lower()
    words = {w for w in re.findall(r"[a-z0-9_]{3,}", low) if w not in _STOP_TERMS}
    cjk = [c for c in low if "\u4e00" <= c <= "\u9fff"]
    if len(cjk) >= 2:
        words.update(cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1))
    elif cjk:
        words.update(cjk)
    return words


def _token_overlap_ratio(query_text: str, candidate_text: str) -> float:
    qt = _terms(query_text)
    if not qt:
        return 0.0
    ct = _terms(candidate_text)
    if not ct:
        return 0.0
    return len(qt & ct) / max(1, len(qt))


def _invoke_search(search_fn: Callable[..., Any], platform: str, query: str, call_options: Dict[str, Any]) -> Any:
    try:
        sig = inspect.signature(search_fn)
        params = sig.parameters
        has_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (ValueError, TypeError):
        has_kw = True
        params = {}
    if has_kw:
        return search_fn(platform, query, **call_options)
    filtered = {k: v for k, v in call_options.items() if k in params}
    return search_fn(platform, query, **filtered)


def _extract_primary_outbound_links(
    body: str,
    *,
    base_domain: str,
    question_text: str,
    seen_canonical: Set[str],
    public_url: Optional[Callable[[str], str]] = None,
) -> List[Tuple[float, str]]:
    """Extract outbound URLs prioritizing primary sources (papers, repos, specs, official docs)."""
    raw_links: List[str] = []
    for m in _MD_LINK_RE.findall(body or ""):
        raw_links.append(m.rstrip(".,;:"))
    for m in _URL_IN_TEXT_RE.findall(body or ""):
        raw_links.append(m.rstrip(".,;:)]}"))

    q_terms = _terms(question_text)
    scored: List[Tuple[float, str]] = []
    local_seen: Set[str] = set()
    for raw in raw_links[:60]:
        resolved = raw
        if public_url:
            try:
                resolved = public_url(raw)
            except Exception:
                continue
        ck = dedup.canonical_url_key(resolved)
        if not ck or ck in seen_canonical or ck in local_seen:
            continue
        local_seen.add(ck)
        host = (urlsplit(resolved).hostname or "").lower().removeprefix("www.")
        if not host:
            continue
        is_primary = any(host == h or host.endswith("." + h) or host.startswith(h) for h in _PRIMARY_CHASE_HINTS)
        auth = dedup.domain_authority_score(resolved)
        if not is_primary and auth < 0.75:
            continue
        cross_host = 0.25 if host != base_domain else 0.0
        q_hit = 0.15 * sum(1 for t in q_terms if t in resolved.lower())
        prio = auth + cross_host + (0.4 if is_primary else 0.0) + min(0.45, q_hit)
        scored.append((round(prio, 4), resolved))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return scored


def _extract_fact_spans(text: str) -> List[Dict[str, Any]]:
    facts: List[Dict[str, Any]] = []
    for raw_line in re.split(r"(?<=[.!?。\n])\s+", text or ""):
        sent = raw_line.strip()
        if len(sent) < 12:
            continue
        sterms = _terms(sent)
        if len(sterms) < 2:
            continue
        for y_m in _YEAR_RE.finditer(sent):
            facts.append({
                "dim": "year",
                "val": float(y_m.group(1)),
                "val_str": y_m.group(1),
                "terms": sterms,
                "excerpt": sent[:220],
            })
        for m in _METRIC_RE.finditer(sent):
            unit = (m.group("unit") or "").lower().strip()
            if not unit:
                continue
            val_s = m.group("num")
            if len(val_s) == 4 and val_s.startswith("20") and unit == "":
                continue
            norm_unit = "s" if unit in {"s", "sec", "seconds"} else unit
            facts.append({
                "dim": norm_unit,
                "val": float(val_s),
                "val_str": f"{val_s}{unit}",
                "terms": sterms,
                "excerpt": sent[:220],
            })
    return facts[:80]


def audit_claims_and_contradictions(
    claims: List[Dict[str, Any]],
    documents: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Decoupled auditor: verify literal quote bindings & flag cross-domain numeric contradictions."""
    claims_results: List[Dict[str, Any]] = []
    for claim in claims:
        cid = claim["id"]
        ctext = claim["text"]
        target_qid = claim["question_id"]
        declared_evidences = claim.get("evidence", [])
        verified_evidences: List[Dict[str, Any]] = []
        unbound_reasons: List[str] = []

        if declared_evidences:
            for ev in declared_evidences:
                src_url = ev["source_url"]
                quote = ev["quote"]
                cstart = ev.get("char_start")
                cend = ev.get("char_end")
                rel = ev.get("relation")
                matched_doc = next(
                    (d for d in documents if d["source_url"] == src_url or d.get("resolved_url") == src_url),
                    None,
                )
                if matched_doc is None:
                    unbound_reasons.append(f"Evidence source_url '{src_url}' was not successfully read")
                    verified_evidences.append({
                        "source_url": src_url,
                        "quote": quote,
                        "status": "unbound",
                        "user_declared_relation": rel,
                        "unbound_reason": f"Source URL '{src_url}' was not read",
                    })
                    continue

                doc_body = matched_doc["text"]
                doc_offset = matched_doc.get("offset", 0)
                matched_range = None
                if cstart is not None and cend is not None:
                    rel_s, rel_e = cstart - doc_offset, cend - doc_offset
                    if 0 <= rel_s <= rel_e <= len(doc_body) and doc_body[rel_s:rel_e] == quote:
                        matched_range = [cstart, cend]
                    else:
                        unbound_reasons.append(f"Character range [{cstart}:{cend}] did not match quote in '{src_url}'")
                        verified_evidences.append({
                            "source_url": src_url,
                            "quote": quote,
                            "status": "unbound",
                            "user_declared_relation": rel,
                            "unbound_reason": f"Character range [{cstart}:{cend}] did not match quote",
                        })
                        continue
                else:
                    pos = doc_body.find(quote)
                    if pos != -1:
                        matched_range = [doc_offset + pos, doc_offset + pos + len(quote)]
                    else:
                        unbound_reasons.append(f"Quote not found verbatim in read body of '{src_url}'")
                        verified_evidences.append({
                            "source_url": src_url,
                            "quote": quote,
                            "status": "unbound",
                            "user_declared_relation": rel,
                            "unbound_reason": f"Quote not found verbatim in '{src_url}'",
                        })
                        continue

                matched_block_id = None
                if matched_range:
                    abs_s, abs_e = matched_range
                    for p in matched_doc.get("passages", []):
                        if (p.get("char_start", 0) <= abs_s and abs_e <= p.get("char_end", 0)) or quote in p.get("text", ""):
                            matched_block_id = p.get("block_id")
                            break
                ev_entry: Dict[str, Any] = {
                    "doc_id": matched_doc["doc_id"],
                    "source_url": src_url,
                    "quote": quote,
                    "char_range": matched_range,
                    "offset_unit": "unicode_codepoints",
                    "status": "quote_matched",
                    "user_declared_relation": rel,
                }
                if matched_block_id:
                    ev_entry["block_id"] = matched_block_id
                verified_evidences.append(ev_entry)
        else:
            relevant_docs = [d for d in documents if target_qid in d["question_ids"]]
            found = False
            for doc in relevant_docs:
                pos = doc["text"].find(ctext)
                if pos != -1:
                    doc_off = doc.get("offset", 0)
                    abs_s = doc_off + pos
                    abs_e = abs_s + len(ctext)
                    mp = next((p for p in doc["passages"] if p["char_start"] <= abs_s <= p["char_end"]), None)
                    ev_entry = {
                        "doc_id": doc["doc_id"],
                        "source_url": doc["source_url"],
                        "quote": doc["text"][pos:pos + len(ctext)],
                        "char_range": [abs_s, abs_e],
                        "offset_unit": "unicode_codepoints",
                        "passage_index": mp["index"] if mp else 1,
                        "status": "quote_matched",
                        "user_declared_relation": None,
                    }
                    if mp and mp.get("block_id"):
                        ev_entry["block_id"] = mp["block_id"]
                    verified_evidences.append(ev_entry)
                    found = True
                    break
            if not found:
                unbound_reasons.append("Claim text was not found verbatim in any read document body")

        has_match = any(e.get("status") == "quote_matched" for e in verified_evidences)
        cstatus = "quote_matched" if has_match else "unverified"
        claims_results.append({
            "claim_id": cid,
            "text": ctext,
            "question_id": target_qid,
            "status": cstatus,
            "verified_evidence": verified_evidences,
            "unverified_reason": "; ".join(unbound_reasons) if cstatus == "unverified" else None,
            "epistemic_warning": "quote_matched verifies verbatim string presence only; cross-source semantic truth requires synthesis review.",
        })

    # Cross-domain numeric/year contradiction scan per question
    doc_facts = []
    for doc in documents:
        dom = (urlsplit(doc.get("resolved_url") or doc["source_url"]).hostname or "").lower().removeprefix("www.")
        doc_facts.append((doc, dom, _extract_fact_spans(doc.get("text") or "")))

    contradictions: List[Dict[str, Any]] = []
    seen_pairs: Set[Tuple[str, str, str, str]] = set()
    for i in range(len(doc_facts)):
        da, doma, fa_list = doc_facts[i]
        for j in range(i + 1, len(doc_facts)):
            db, domb, fb_list = doc_facts[j]
            if not doma or not domb or doma == domb:
                continue
            shared_qids = set(da["question_ids"]) & set(db["question_ids"])
            if not shared_qids:
                continue
            qid = sorted(shared_qids)[0]
            for fa in fa_list:
                for fb in fb_list:
                    if fa["dim"] != fb["dim"]:
                        continue
                    overlap = sorted(fa["terms"] & fb["terms"])
                    if len(overlap) < 2:
                        continue
                    va, vb = fa["val"], fb["val"]
                    if fa["dim"] == "year":
                        conflict = abs(va - vb) >= 1.0
                    else:
                        hi = max(abs(va), abs(vb), 1e-9)
                        conflict = abs(va - vb) / hi >= 0.25 and abs(va - vb) >= 1.0
                    if not conflict:
                        continue
                    pair_key = (qid, fa["dim"], fa["val_str"], fb["val_str"])
                    if pair_key in seen_pairs:
                        continue
                    seen_pairs.add(pair_key)
                    contradictions.append({
                        "question_id": qid,
                        "dimension": fa["dim"],
                        "shared_terms": overlap[:8],
                        "source_a": {"url": da["source_url"], "domain": doma, "value": fa["val_str"], "excerpt": fa["excerpt"]},
                        "source_b": {"url": db["source_url"], "domain": domb, "value": fb["val_str"], "excerpt": fb["excerpt"]},
                    })
                    if len(contradictions) >= 16:
                        break
                if len(contradictions) >= 16:
                    break

    distinct_domains = {dom for _, dom, _ in doc_facts if dom}
    offloaded_cnt = sum(1 for d in documents if d.get("offload_path"))
    summary = {
        "claims_total": len(claims_results),
        "claims_quote_matched": sum(1 for c in claims_results if c["status"] == "quote_matched"),
        "claims_unverified": sum(1 for c in claims_results if c["status"] != "quote_matched"),
        "contradictions_count": len(contradictions),
        "independent_domains_count": len(distinct_domains),
        "offloaded_files_count": offloaded_cnt,
    }
    return claims_results, contradictions, summary


def _score_candidate_usefulness(cand: Dict[str, Any], question_text: str, rerank_meta: Dict[str, Any]) -> float:
    lex_ov = _token_overlap_ratio(
        question_text,
        f"{cand.get('title', '')} {cand.get('snippet') or cand.get('text') or ''}",
    )
    rr = float(cand.get("rerank_score") or 0.0)
    used_flash = str(rerank_meta.get("reranker") or "").startswith("flashrank:")
    if used_flash:
        return rr if lex_ov > 0 or rr >= 0.25 else min(0.10, rr)
    if lex_ov == 0.0:
        return round(min(0.10, rr * 0.4), 6)
    return round(max(rr, min(1.0, 0.35 + 0.5 * lex_ov)), 6)


def _followup_queries_for_questions(
    questions: List[Dict[str, str]],
    *,
    executed: Set[Tuple[str, str]],
    iteration: int,
    beast: bool,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    q_counter = 0
    for q in questions:
        qid = q["id"]
        qtext = q["text"]
        intent = query_intel.classify_intent(qtext)
        platforms = intent.get("suggested_platforms") or ["web"]
        subqueries = query_intel.decompose_query(qtext, max_subqueries=3)
        suffixes = (
            ["primary source specification", "benchmark architecture"]
            if not query_intel.has_cjk(qtext)
            else ["架构 原理 基准", "一手 实证 文档"]
        )
        candidates: List[Tuple[str, str]] = []
        for sq in subqueries:
            for plat in platforms[:2]:
                candidates.append((plat, sq))
        suf = suffixes[min(len(suffixes) - 1, max(0, iteration - 2))]
        candidates.append((platforms[0], f"{qtext} {suf}"))
        if beast:
            candidates.append(("web" if platforms[0] != "web" else platforms[-1], f"{qtext} evaluation trade-offs"))

        added_for_q = 0
        for plat, qstr in candidates:
            norm_q = re.sub(r"\s+", " ", qstr.strip().lower())
            key = (plat, norm_q)
            if not norm_q or key in executed:
                continue
            q_counter += 1
            out.append({
                "id": f"auto_r{iteration}_{q_counter}_{qid}",
                "question_id": qid,
                "platform": plat,
                "query": qstr,
                "options": {},
            })
            added_for_q += 1
            if added_for_q >= (2 if beast else 1):
                break
    return out


def run_iterative(
    plan: Dict[str, Any],
    *,
    search: Optional[Callable[..., Any]] = None,
    read: Optional[Callable[..., Any]] = None,
    public_url: Optional[Callable[[str], str]] = None,
    clock: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Execute iterative `schema_version=2` gap-driven Deep Research loop within strict budgets."""
    validated = validate_plan_v2(plan)
    budget = validated["budget"]
    questions = validated["questions"]
    explicit_queries = validated["queries"]
    explicit_urls = validated["urls"]
    claims = validated["claims"]
    max_iterations = validated["max_iterations"]
    mode = validated["mode"]
    chase_links = validated["chase_links"]
    max_chased_links = validated["max_chased_links"]
    min_usefulness = validated["min_usefulness"]
    offload_dir = validated["offload_dir"]
    memory_dir = validated["memory_dir"]

    if offload_dir:
        Path(offload_dir).resolve().mkdir(parents=True, exist_ok=True)

    question_text_map = {q["id"]: q["text"] for q in questions}
    start_time = clock()
    deadline = start_time + budget["seconds"]
    consumed_requests = 0
    consumed_pages = 0
    consumed_chars = 0
    stop_reason = "completed"

    # Optional Round-0 warm hit lookup from local MemoryStore
    memory_hits: Dict[str, List[Dict[str, Any]]] = {}
    if memory_dir:
        try:
            from memory import store as mem_store

            for q in questions:
                mq = mem_store.hybrid_query(q["text"], top_k=3, memory_dir=memory_dir)
                if mq.get("items"):
                    memory_hits[q["id"]] = [
                        {"url": it.get("url"), "title": it.get("title"), "score": it.get("score")}
                        for it in mq["items"]
                    ]
        except Exception:
            pass

    providers_status: Dict[str, Dict[str, Any]] = {}
    categorized_candidates: Dict[str, List[Dict[str, Any]]] = {}
    pruned_candidates: List[Dict[str, Any]] = []
    chased_links_log: List[Dict[str, Any]] = []
    read_attempts: List[Dict[str, Any]] = []
    documents: List[Dict[str, Any]] = []
    iterations_log: List[Dict[str, Any]] = []

    executed_queries: Set[Tuple[str, str]] = set()
    seen_canonical_urls: Set[str] = set()
    questions_covered: Set[str] = set()
    pending_chased: List[Dict[str, Any]] = []
    zero_gain_streak = 0

    for iteration in range(1, max_iterations + 1):
        if clock() >= deadline:
            stop_reason = "budget_exhausted_time"
            break
        if consumed_requests >= budget["requests"]:
            stop_reason = "budget_exhausted_requests"
            break
        if consumed_pages >= budget["pages"]:
            stop_reason = "budget_exhausted_pages"
            break
        if consumed_chars >= budget["chars"]:
            stop_reason = "budget_exhausted_chars"
            break

        # 1. Decide search queries for this round
        if iteration == 1:
            if explicit_queries:
                iter_queries = list(explicit_queries)
            elif search and callable(search):
                iter_queries = _followup_queries_for_questions(
                    questions,
                    executed=executed_queries,
                    iteration=1,
                    beast=(mode == "beast"),
                )
            else:
                iter_queries = []
            if not iter_queries and not explicit_urls:
                raise ResearchError("rejected", "search callback is required when queries or question-only plans are used")
        else:
            gap_qs = [q for q in questions if q["id"] not in questions_covered]
            if not gap_qs and mode == "beast" and not pending_chased:
                gap_qs = [
                    q
                    for q in questions
                    if sum(1 for d in documents if q["id"] in d["question_ids"] and not d.get("partial")) < 2
                ]
            if search and callable(search) and gap_qs:
                iter_queries = _followup_queries_for_questions(
                    gap_qs,
                    executed=executed_queries,
                    iteration=iteration,
                    beast=(mode == "beast"),
                )
            else:
                iter_queries = []

        if iter_queries and (not search or not callable(search)):
            raise ResearchError("rejected", "search callback is required when queries are specified")

        # 2. Execute search queries
        iter_raw: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
        q_to_qid = {q["id"]: q["question_id"] for q in iter_queries}
        for qspec in iter_queries:
            if clock() >= deadline:
                stop_reason = "budget_exhausted_time"
                break
            if consumed_requests >= budget["requests"]:
                stop_reason = "budget_exhausted_requests"
                break
            consumed_requests += 1
            platform = qspec["platform"]
            qid = qspec["id"]
            executed_queries.add((platform, re.sub(r"\s+", " ", qspec["query"].strip().lower())))
            rem_s = max(0.01, deadline - clock())
            call_opts = dict(qspec["options"])
            call_opts["timeout"] = min(rem_s, call_opts.get("timeout", rem_s))
            call_opts["remaining_seconds"] = rem_s
            p_entry = providers_status.setdefault(platform, {"queries": {}, "has_failure": False, "summary_state": "ok"})
            try:
                sres = _invoke_search(search, platform, qspec["query"], call_opts)  # type: ignore[arg-type]
                if not isinstance(sres, dict):
                    raise ResearchError("content_error", "Search callback returned non-dict")
                sstate = sres.get("state")
                if sstate and sstate not in {"read_ok", "search_ok", "ok"}:
                    raise ResearchError(sstate, sres.get("reason", "Search failure"))
                data = sres.get("data", [])
                if not isinstance(data, list) or any(not isinstance(it, dict) for it in data):
                    raise ResearchError("content_error", "Search callback returned invalid records")
                p_entry["queries"][qid] = {
                    "state": "ok",
                    "reason": None,
                    "returned": len(data),
                    "iteration": iteration,
                }
                for it in data:
                    it.setdefault("question_id", q_to_qid.get(qid))
                iter_raw.setdefault(platform, {})[qid] = data
            except Exception as exc:
                p_entry["has_failure"] = True
                p_entry["queries"][qid] = {
                    "state": getattr(exc, "state", type(exc).__name__),
                    "reason": getattr(exc, "reason", str(exc)),
                    "returned": 0,
                    "iteration": iteration,
                }

        for p_entry in providers_status.values():
            qs = [q["state"] for q in p_entry["queries"].values()]
            if all(s == "ok" for s in qs):
                p_entry["summary_state"] = "ok"
            elif any(s == "ok" for s in qs):
                p_entry["summary_state"] = "partial_failure"
            else:
                p_entry["summary_state"] = "failed"

        if stop_reason.startswith("budget_"):
            iterations_log.append({"iteration": iteration, "queries_run": len(iter_queries), "docs_read": 0, "stop_reason": stop_reason})
            break

        # 3. Fuse, Dedup & Usefulness Gate
        url_to_qids: Dict[str, Set[str]] = {}
        url_meta: Dict[str, Dict[str, Any]] = {}

        if iteration == 1:
            for u in explicit_urls:
                url_to_qids.setdefault(u["url"], set()).add(u["question_id"])
                url_meta.setdefault(u["url"], {"source_type": "explicit_url", "title": "", "bypass_gate": True})

        for ch in pending_chased:
            url_to_qids.setdefault(ch["url"], set()).update(ch["question_ids"])
            url_meta.setdefault(ch["url"], {"source_type": ch["source_type"], "title": "", "bypass_gate": True})
        pending_chased = []

        for platform, qresults in iter_raw.items():
            nonempty = {k: v for k, v in qresults.items() if v}
            if not nonempty:
                continue
            focus_q = question_text_map.get(q_to_qid.get(next(iter(nonempty)), questions[0]["id"]), questions[0]["text"])
            fused = rerank.convex_fuse(nonempty, query=focus_q)
            if not fused and len(nonempty) > 1:
                fused = compute_cormack_rrf(nonempty)
            deduped = dedup.deduplicate_results(fused)
            reranked, rmeta = rerank.rerank_items(focus_q, deduped, backend="auto")
            categorized_candidates.setdefault(platform, []).extend(reranked)

            for cand in reranked:
                u = cand.get("url") or cand.get("html_url")
                if not u:
                    continue
                qids = cand.get("question_ids") or ([cand["question_id"]] if cand.get("question_id") else [questions[0]["id"]])
                q_prompt = question_text_map.get(qids[0], focus_q)
                use_sc = _score_candidate_usefulness(cand, q_prompt, rmeta)
                if use_sc < min_usefulness:
                    pruned_candidates.append({
                        "iteration": iteration,
                        "platform": platform,
                        "url": u,
                        "question_id": qids[0],
                        "usefulness_score": use_sc,
                        "min_usefulness": min_usefulness,
                        "reason": "below_min_usefulness",
                    })
                    continue
                url_to_qids.setdefault(u, set()).update(qids)
                url_meta.setdefault(u, {"source_type": f"search_{platform}", "title": cand.get("title", ""), "bypass_gate": False})

        # 4. Validate URLs & round-robin target queue
        round_targets: List[Dict[str, Any]] = []
        for raw_u, qids in url_to_qids.items():
            resolved = raw_u
            if public_url:
                try:
                    resolved = public_url(raw_u)
                except Exception:
                    continue
            ck = dedup.canonical_url_key(resolved)
            if not ck or ck in seen_canonical_urls:
                continue
            seen_canonical_urls.add(ck)
            meta = url_meta.get(raw_u, {})
            round_targets.append({
                "url": resolved,
                "question_ids": qids,
                "source_type": meta.get("source_type", "unknown"),
                "title": meta.get("title", ""),
            })

        by_q: Dict[str, List[Dict[str, Any]]] = {q["id"]: [] for q in questions}
        for t in round_targets:
            for qid in t["question_ids"]:
                if qid in by_q:
                    by_q[qid].append(t)
        ordered_targets: List[Dict[str, Any]] = []
        seen_batch: Set[str] = set()
        max_len = max((len(v) for v in by_q.values()), default=0)
        for i in range(max_len):
            for q in questions:
                lst = by_q[q["id"]]
                if i < len(lst) and lst[i]["url"] not in seen_batch:
                    seen_batch.add(lst[i]["url"])
                    ordered_targets.append(lst[i])

        # 5. Bounded read + offloading + outbound primary link chasing
        docs_before = len(documents)
        if ordered_targets:
            if not read or not callable(read):
                raise ResearchError("rejected", "read callback is required to fetch content")
            for target in ordered_targets:
                if clock() >= deadline:
                    stop_reason = "budget_exhausted_time"
                    break
                if consumed_requests >= budget["requests"]:
                    stop_reason = "budget_exhausted_requests"
                    break
                if consumed_pages >= budget["pages"]:
                    stop_reason = "budget_exhausted_pages"
                    break
                if consumed_chars >= budget["chars"]:
                    stop_reason = "budget_exhausted_chars"
                    break
                consumed_requests += 1
                consumed_pages += 1
                url = target["url"]
                rem_chars = budget["chars"] - consumed_chars
                rem_secs = max(0.01, deadline - clock())
                try:
                    rres = _invoke_read(read, url, max_chars=rem_chars, remaining_secs=rem_secs)
                except Exception as exc:
                    read_attempts.append({"iteration": iteration, "url": url, "state": getattr(exc, "state", type(exc).__name__), "reason": str(exc), "success": False})
                    continue
                if not isinstance(rres, dict) or rres.get("state") not in {"read_ok", "fetched_unverified"}:
                    st = rres.get("state") if isinstance(rres, dict) else "rejected"
                    read_attempts.append({"iteration": iteration, "url": url, "state": st or "read_error", "reason": "Read failed", "success": False})
                    continue
                raw_text = rres.get("text")
                if not isinstance(raw_text, str) or not raw_text.strip():
                    read_attempts.append({"iteration": iteration, "url": url, "state": "empty_content", "reason": "Empty text", "success": False})
                    continue

                read_attempts.append({"iteration": iteration, "url": url, "state": rres.get("state"), "reason": None, "success": True})
                doc_text = raw_text[:rem_chars]
                consumed_chars += len(doc_text)
                actual_url = rres.get("resolved_url") or url
                if public_url and callable(public_url):
                    try:
                        actual_url = public_url(actual_url)
                    except Exception:
                        pass
                url_hash = hashlib.sha256(actual_url.encode("utf-8")).hexdigest()[:12]
                doc_id = f"doc_{url_hash}"
                offset = rres.get("offset", 0)
                total_chars = rres.get("total_chars", len(raw_text))
                truncated = rres.get("truncated", False) or (len(raw_text) > len(doc_text))
                partial = rres.get("partial", False) or truncated
                slice_hash = hashlib.sha256(doc_text.encode("utf-8")).hexdigest()
                full_hash = rres.get("content_hash") or (slice_hash if not truncated and not partial and offset == 0 else None)
                if not partial and not truncated:
                    questions_covered.update(target["question_ids"])

                offload_path_str: Optional[str] = None
                if offload_dir:
                    off_p = Path(offload_dir).resolve() / f"{doc_id}.txt"
                    off_p.write_text(doc_text, encoding="utf-8")
                    offload_path_str = str(off_p)

                passages = _build_passages(doc_text, base_offset=offset, blocks=rres.get("blocks"))
                doc_entry: Dict[str, Any] = {
                    "doc_id": doc_id,
                    "iteration": iteration,
                    "source_url": url,
                    "resolved_url": actual_url,
                    "canonical_url": rres.get("canonical_url"),
                    "title": target.get("title") or rres.get("title", ""),
                    "length": len(doc_text),
                    "offset": offset,
                    "offset_unit": "unicode_codepoints",
                    "total_chars": total_chars,
                    "truncated": truncated,
                    "partial": partial,
                    "slice_hash": slice_hash,
                    "full_hash": full_hash,
                    "question_ids": sorted(target["question_ids"]),
                    "passages": passages,
                    "text": doc_text,
                }
                if offload_path_str:
                    doc_entry["offload_path"] = offload_path_str
                if isinstance(rres.get("source"), dict):
                    doc_entry["source"] = rres["source"]
                documents.append(doc_entry)

                # Chase primary outbound links when permitted & budget remains
                if chase_links and iteration < max_iterations and len(chased_links_log) < max_chased_links:
                    bdom = (urlsplit(actual_url).hostname or "").lower().removeprefix("www.")
                    primary_q = question_text_map.get(doc_entry["question_ids"][0], "") if doc_entry["question_ids"] else ""
                    cand_chases = _extract_primary_outbound_links(
                        doc_text,
                        base_domain=bdom,
                        question_text=primary_q,
                        seen_canonical=seen_canonical_urls,
                        public_url=public_url,
                    )
                    already_queued = {c["url"] for c in pending_chased}
                    for prio, cu in cand_chases:
                        if len(chased_links_log) >= max_chased_links:
                            break
                        if cu in already_queued:
                            continue
                        already_queued.add(cu)
                        rec = {
                            "url": cu,
                            "from_doc_id": doc_id,
                            "question_ids": set(doc_entry["question_ids"]),
                            "priority": prio,
                            "source_type": "chased_primary_link",
                        }
                        pending_chased.append(rec)
                        chased_links_log.append({
                            "url": cu,
                            "from_url": actual_url,
                            "iteration": iteration,
                            "priority": prio,
                        })

        docs_gained = len(documents) - docs_before
        zero_gain_streak = (zero_gain_streak + 1) if docs_gained == 0 else 0
        iterations_log.append({
            "iteration": iteration,
            "queries_run": len(iter_queries),
            "targets_attempted": len(ordered_targets),
            "docs_read": docs_gained,
            "covered_questions": len(questions_covered),
            "pending_chased": len(pending_chased),
        })

        # 6. Structured stopping decision
        if stop_reason.startswith("budget_"):
            break
        all_covered = len(questions_covered) >= len(questions)
        if mode == "standard" and all_covered and not pending_chased:
            stop_reason = "all_questions_covered"
            break
        if iteration >= 2 and zero_gain_streak >= (2 if mode == "beast" else 1) and not pending_chased:
            stop_reason = "diminishing_returns"
            break
        if iteration >= max_iterations:
            stop_reason = "max_iterations_reached" if not all_covered else "all_questions_covered"
            break

    # Duplicate family grouping (v1 parity)
    full_hash_groups: Dict[str, List[Dict[str, Any]]] = {}
    slice_hash_groups: Dict[str, List[Dict[str, Any]]] = {}
    for doc in documents:
        if doc["full_hash"] and not doc["truncated"] and not doc["partial"] and doc["offset"] == 0:
            full_hash_groups.setdefault(doc["full_hash"], []).append(doc)
        slice_hash_groups.setdefault(doc["slice_hash"], []).append(doc)

    duplicate_families: List[Dict[str, Any]] = []
    exact_dup_ids: Set[str] = set()
    for fam_idx, (fh, docs) in enumerate(((k, v) for k, v in full_hash_groups.items() if len(v) > 1)):
        dids = [d["doc_id"] for d in docs]
        exact_dup_ids.update(dids)
        duplicate_families.append({
            "family_id": f"family_{fam_idx + 1}",
            "content_hash": fh,
            "doc_ids": dids,
            "urls": [d["source_url"] for d in docs],
            "type": "exact_duplicate",
            "independence": "unknown",
        })

    matching_excerpts: List[Dict[str, Any]] = []
    for exc_idx, (sh, docs) in enumerate(((k, v) for k, v in slice_hash_groups.items() if len(v) > 1)):
        dids = [d["doc_id"] for d in docs]
        if set(dids) - exact_dup_ids:
            matching_excerpts.append({
                "excerpt_id": f"excerpt_{exc_idx + 1}",
                "slice_hash": sh,
                "doc_ids": dids,
                "urls": [d["source_url"] for d in docs],
                "type": "matching_excerpt",
                "independence": "unknown",
            })

    claims_results, contradictions, audit_summary = audit_claims_and_contradictions(claims, documents)

    questions_status: List[Dict[str, Any]] = []
    uncovered_questions: List[Dict[str, Any]] = []
    for q in questions:
        qid = q["id"]
        is_cov = qid in questions_covered
        q_docs = [d for d in documents if qid in d["question_ids"]]
        q_complete = [d for d in q_docs if not d.get("partial") and not d.get("truncated")]
        questions_status.append({
            "id": qid,
            "text": q["text"],
            "covered": is_cov,
            "documents_count": len(q_docs),
            "complete_documents_count": len(q_complete),
        })
        if not is_cov:
            uncovered_questions.append({
                "id": qid,
                "text": q["text"],
                "reason": "No complete document with non-empty text read within budget",
            })

    elapsed = round(clock() - start_time, 3)
    return {
        "schema_version": SCHEMA_VERSION_V2,
        "mode": mode,
        "coverage_semantics": "Iterative gap-driven multi-round retrieval with Usefulness Gate and contradiction audit",
        "status": "completed" if not stop_reason.startswith("budget_") else "partial",
        "stop_reason": stop_reason,
        "budget": {
            "limits": budget,
            "consumed": {
                "seconds": elapsed,
                "requests": consumed_requests,
                "pages": consumed_pages,
                "chars": consumed_chars,
            },
            "remaining": {
                "seconds": max(0.0, round(deadline - clock(), 3)),
                "requests": max(0, budget["requests"] - consumed_requests),
                "pages": max(0, budget["pages"] - consumed_pages),
                "chars": max(0, budget["chars"] - consumed_chars),
            },
        },
        "iterations": iterations_log,
        "questions": questions_status,
        "uncovered_questions": uncovered_questions,
        "providers_status": providers_status,
        "categorized_candidates": categorized_candidates,
        "pruned_candidates": pruned_candidates,
        "chased_links": chased_links_log,
        "read_attempts": read_attempts,
        "documents": [{k: v for k, v in d.items() if k != "text"} for d in documents],
        "duplicate_families": duplicate_families,
        "matching_excerpts": matching_excerpts,
        "claims": claims_results,
        "contradictions": contradictions,
        "audit_summary": audit_summary,
        "memory_hits": memory_hits,
    }
