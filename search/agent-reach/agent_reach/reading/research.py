"""Research orchestration library for Agent Reach.

Accepts structured research plans from outer agents (questions, queries, optional URLs,
claims, bounded budgets) and executes them against caller-supplied search and read callbacks.

Features:
- Pure in-memory orchestration: zero disk side-effects by default.
- Strict budget enforcement (seconds <= 180, requests <= 32, pages <= 16, chars <= 200000).
- Categorized result deduplication and Cormack et al. 2009 RRF within same-type candidate sets.
- Strict isolation: never mixes heterogeneous platforms (web/github/papers) into a single score.
- Passage-level document decomposition with char offsets and content hashing.
- Exact-duplicate family grouping (shared content hash -> independence 'unknown').
- Claims binding to actual read passages with explicit quote_matched verification.
"""

import contextlib
import hashlib
import inspect
import math
import time
from typing import Any, Callable, Dict, List, Optional, Set

SCHEMA_VERSION = 1

DEFAULT_BUDGET = {
    "seconds": 120,
    "requests": 16,
    "pages": 8,
    "chars": 60000,
}

MAX_BUDGET = {
    "seconds": 180,
    "requests": 32,
    "pages": 16,
    "chars": 200000,
}

ALLOWED_TOP_LEVEL_KEYS = {"schema_version", "questions", "queries", "urls", "claims", "budget"}
ALLOWED_QUESTION_KEYS = {"id", "text"}
ALLOWED_QUERY_KEYS = {"id", "question_id", "platform", "query", "options"}
ALLOWED_QUERY_OPTIONS_KEYS = {"site", "after", "before", "language", "limit", "page", "official"}
ALLOWED_URL_ENTRY_KEYS = {"url", "question_id"}
ALLOWED_CLAIM_KEYS = {"id", "text", "question_id", "evidence"}
ALLOWED_EVIDENCE_KEYS = {"source_url", "quote", "char_start", "char_end", "relation"}
ALLOWED_BUDGET_KEYS = {"seconds", "requests", "pages", "chars"}


class ResearchError(Exception):
    """Structured research error conforming to platform error conventions."""

    def __init__(self, state: str, reason: str, **details: Any):
        super().__init__(f"{state}: {reason}")
        self.state = state
        self.reason = reason
        self.details = details

    def to_dict(self) -> Dict[str, Any]:
        return {"state": self.state, "reason": self.reason, **self.details}


def _validate_entry(value: Any, allowed: Set[str], location: str) -> None:
    if not isinstance(value, dict):
        label = location[0].upper() + location[1:]
        raise ResearchError("rejected", f"{label} must be a dictionary")
    extra = set(value) - allowed
    if extra:
        raise ResearchError("rejected", f"Unknown key(s) in {location}: {sorted(extra)}")


def _bounded_string(value: Any, limit: int) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= limit


def _validate_questions(raw_questions: Any) -> tuple[List[Dict[str, str]], Set[str]]:
    if not isinstance(raw_questions, list) or len(raw_questions) == 0:
        raise ResearchError("rejected", "Plan must include at least one question in 'questions'")
    if len(raw_questions) > 16:
        raise ResearchError("rejected", f"Plan questions count ({len(raw_questions)}) exceeds maximum of 16")

    questions: List[Dict[str, str]] = []
    question_ids: Set[str] = set()
    for idx, q in enumerate(raw_questions):
        _validate_entry(q, ALLOWED_QUESTION_KEYS, f"question at index {idx}")
        qid = q.get("id")
        qtext = q.get("text")
        if not _bounded_string(qid, 64):
            raise ResearchError("rejected", f"Question 'id' must be a string with length 1..64, got {qid!r}")
        if not _bounded_string(qtext, 1000):
            raise ResearchError("rejected", f"Question 'text' must be a string with length 1..1000 for id '{qid}'")
        if qid in question_ids:
            raise ResearchError("rejected", f"Duplicate question id: '{qid}'")
        question_ids.add(qid)
        questions.append({"id": qid, "text": qtext})
    return questions, question_ids


def _validate_queries(raw_queries: list, question_ids: Set[str], version: int) -> List[Dict[str, Any]]:
    from . import search_registry

    valid_platforms = set(search_registry.PLATFORM_IDS)
    queries: List[Dict[str, Any]] = []
    query_ids: Set[str] = set()
    for idx, q in enumerate(raw_queries):
        _validate_entry(q, ALLOWED_QUERY_KEYS, f"query at index {idx}")
        qid = q.get("id")
        target_qid = q.get("question_id")
        platform = q.get("platform", "web")
        query_text = q.get("query")
        options = q.get("options", {})
        if not _bounded_string(qid, 64):
            raise ResearchError("rejected", f"Query 'id' must be a string with length 1..64, got {qid!r}")
        if qid in query_ids:
            raise ResearchError("rejected", f"Duplicate query id: '{qid}'")
        if not isinstance(target_qid, str) or target_qid not in question_ids:
            raise ResearchError("rejected", f"Query '{qid}' references unknown question_id '{target_qid}'")
        if not isinstance(platform, str) or platform not in valid_platforms:
            raise ResearchError("rejected", f"Query '{qid}' has unsupported platform '{platform}'", supported=sorted(valid_platforms))
        if not _bounded_string(query_text, 2000):
            raise ResearchError("rejected", f"Query 'query' text must be a string with length 1..2000 for query '{qid}'")
        if not isinstance(options, dict):
            raise ResearchError("rejected", f"Query '{qid}' options must be a dictionary")
        if "timeout" in options or "remaining_seconds" in options:
            reason = f"Query '{qid}' options cannot override 'timeout' or 'remaining_seconds'"
            if version == 1:
                reason += "; budget timing is managed exclusively by the orchestrator"
            raise ResearchError("rejected", reason)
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
    return queries


def _validate_urls(raw_urls: list, default_id: str, question_ids: Set[str], version: int) -> List[Dict[str, str]]:
    urls: List[Dict[str, str]] = []
    for idx, u in enumerate(raw_urls):
        if isinstance(u, str):
            if not (1 <= len(u) <= 2048):
                raise ResearchError("rejected", f"URL string at index {idx} must have length 1..2048")
            urls.append({"url": u, "question_id": default_id})
        elif isinstance(u, dict):
            extra_u = set(u.keys()) - ALLOWED_URL_ENTRY_KEYS
            if extra_u:
                raise ResearchError("rejected", f"Unknown key(s) in URL entry at index {idx}: {sorted(extra_u)}")
            target_url = u.get("url")
            target_qid = u.get("question_id", default_id)
            if not _bounded_string(target_url, 2048):
                kind = "a string with length" if version == 1 else "string length"
                raise ResearchError("rejected", f"URL entry at index {idx} 'url' must be {kind} 1..2048")
            if not isinstance(target_qid, str) or target_qid not in question_ids:
                raise ResearchError("rejected", f"URL entry at index {idx} references unknown question_id '{target_qid}'")
            urls.append({"url": target_url, "question_id": target_qid})
        else:
            raise ResearchError("rejected", f"URL entry at index {idx} must be a string or dictionary")
    return urls


def _validate_evidence(cid: str, evidence_list: Any, version: int) -> List[Dict[str, Any]]:
    if not isinstance(evidence_list, list) or len(evidence_list) > 32:
        if version == 1:
            if not isinstance(evidence_list, list):
                raise ResearchError("rejected", f"Claim '{cid}' 'evidence' must be a list")
            raise ResearchError("rejected", "A claim permits at most 32 evidence entries")
        raise ResearchError("rejected", f"Claim '{cid}' evidence must be a list of <= 32 items")
    length_message = "string with length" if version == 1 else "string length"
    validated_ev: List[Dict[str, Any]] = []
    for ev_idx, ev in enumerate(evidence_list):
        _validate_entry(ev, ALLOWED_EVIDENCE_KEYS, f"claim '{cid}' evidence at index {ev_idx}")
        src_url = ev.get("source_url")
        quote = ev.get("quote")
        if not _bounded_string(src_url, 2048):
            raise ResearchError("rejected", f"Evidence 'source_url' must be {length_message} 1..2048")
        if not _bounded_string(quote, 5000):
            raise ResearchError("rejected", f"Evidence 'quote' must be {length_message} 1..5000")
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
        if rel is not None and not _bounded_string(rel, 64):
            raise ResearchError("rejected", f"Evidence 'relation' must be {length_message} 1..64")
        validated_ev.append({
            "source_url": src_url,
            "quote": quote,
            "char_start": cstart,
            "char_end": cend,
            "relation": rel,
        })
    return validated_ev


def _validate_claims(plan: dict, default_id: str, question_ids: Set[str], version: int) -> List[Dict[str, Any]]:
    claims: List[Dict[str, Any]] = []
    claim_ids: Set[str] = set()
    raw_claims = plan.get("claims", [])
    if not isinstance(raw_claims, list):
        raise ResearchError("rejected", f"'claims' must be a list, got {type(raw_claims).__name__}")
    if len(raw_claims) > 32:
        raise ResearchError("rejected", f"Claims count ({len(raw_claims)}) exceeds maximum of 32")

    for idx, c in enumerate(raw_claims):
        _validate_entry(c, ALLOWED_CLAIM_KEYS, f"claim at index {idx}")
        cid = c.get("id")
        ctext = c.get("text")
        target_qid = c.get("question_id", default_id)
        evidence_list = c.get("evidence", [])
        if not _bounded_string(cid, 64):
            raise ResearchError("rejected", f"Claim 'id' must be a string with length 1..64, got {cid!r}")
        if cid in claim_ids:
            raise ResearchError("rejected", f"Duplicate claim id: {cid}")
        claim_ids.add(cid)
        if not _bounded_string(ctext, 1000):
            raise ResearchError("rejected", f"Claim 'text' must be a string with length 1..1000 for id '{cid}'")
        if not isinstance(target_qid, str) or target_qid not in question_ids:
            raise ResearchError("rejected", f"Claim '{cid}' references unknown question_id '{target_qid}'")
        validated_ev = _validate_evidence(cid, evidence_list, version)
        claims.append({"id": cid, "text": ctext, "question_id": target_qid, "evidence": validated_ev})
    return claims


def _validate_budget(plan: dict, version: int) -> Dict[str, int]:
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
                kind = "a finite integer" if version == 1 else "finite integer"
                raise ResearchError("rejected", f"Budget '{key}' must be {kind}, got {val!r}")
            min_val = 100 if key == "chars" else 1
            if val < min_val or val > max_val:
                if version == 1:
                    bound = f"must be at least {min_val}" if val < min_val else f"cannot exceed {max_val}"
                    raise ResearchError("rejected", f"Budget '{key}' {bound}, got {val}")
                raise ResearchError("rejected", f"Budget '{key}' must be in {min_val}..{max_val}, got {val}")
            budget[key] = val
    return budget


def _validate_plan_fields(plan: Dict[str, Any], version: int, allowed_keys: Set[str]) -> Dict[str, Any]:
    if not isinstance(plan, dict):
        raise ResearchError("rejected", f"Plan must be a dictionary, got {type(plan).__name__}")

    extra_top = set(plan.keys()) - allowed_keys
    if extra_top:
        raise ResearchError("rejected", f"Unknown top-level key(s) in plan: {sorted(extra_top)}")

    actual_version = plan.get("schema_version")
    if actual_version != version or isinstance(actual_version, bool):
        raise ResearchError("rejected", f"Plan schema_version must be {version}, got {actual_version}")

    questions, question_ids = _validate_questions(plan.get("questions"))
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

    if version == 1 and not raw_queries and not raw_urls:
        raise ResearchError("rejected", "Plan must specify at least one query in 'queries' or one URL in 'urls'")

    queries = _validate_queries(raw_queries, question_ids, version)
    urls = _validate_urls(raw_urls, questions[0]["id"], question_ids, version)
    claims = _validate_claims(plan, questions[0]["id"], question_ids, version)
    budget = _validate_budget(plan, version)

    return {
        "schema_version": version,
        "questions": questions,
        "queries": queries,
        "urls": urls,
        "claims": claims,
        "budget": budget,
    }


def validate_plan(plan: Dict[str, Any]) -> Dict[str, Any]:
    """Validate incoming plan against schema_version=1 (or dispatch schema_version=2) specifications with strict bounds."""
    if isinstance(plan, dict) and plan.get("schema_version") == 2:
        from . import deep_loop

        return deep_loop.validate_plan_v2(plan)

    return _validate_plan_fields(plan, SCHEMA_VERSION, ALLOWED_TOP_LEVEL_KEYS)


def compute_cormack_rrf(
    candidates_by_query: Dict[str, List[Dict[str, Any]]],
    k: int = 60,
) -> List[Dict[str, Any]]:
    """Compute Reciprocal Rank Fusion (Cormack et al., SIGIR 2009) across queries.

    RRF_score(d) = sum_{q} 1 / (k + rank_q(d))
    Note: RRF score is a retrieval ranking heuristic across same-category queries,
    NOT an epistemic truth score.
    """
    scores: Dict[str, float] = {}
    items_by_identity: Dict[str, Dict[str, Any]] = {}
    query_ranks: Dict[str, Dict[str, int]] = {}
    associated_qids: Dict[str, Set[str]] = {}

    for qid, results in candidates_by_query.items():
        for rank, record in enumerate(results, start=1):
            url = record.get("url") or record.get("html_url")
            doi = str(record.get("DOI") or "").strip().lower()
            identity = f"doi:{doi}" if doi else str(url or "").strip()
            if not identity:
                continue

            scores[identity] = scores.get(identity, 0.0) + (1.0 / (k + rank))
            if identity not in items_by_identity:
                items_by_identity[identity] = dict(record)
                query_ranks[identity] = {}
                associated_qids[identity] = set()

            query_ranks[identity][qid] = rank
            if record.get("question_id"):
                associated_qids[identity].add(record["question_id"])

    ranked = []
    for identity, score in sorted(scores.items(), key=lambda item: item[1], reverse=True):
        entry = dict(items_by_identity[identity])
        entry["rrf_score"] = round(score, 6)
        entry["ranks_by_query"] = query_ranks[identity]
        entry["question_ids"] = sorted(associated_qids[identity])
        entry["scoring_metadata"] = {
            "method": "Cormack_RRF_2009",
            "k": k,
            "note": "RRF score is a ranking heuristic for same-category query fusion, NOT an epistemic truth score.",
        }
        ranked.append(entry)

    return ranked


def _build_passages(
    text: str,
    base_offset: int = 0,
    blocks: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Build structured passages with block id, type/kind, and absolute char offsets in unicode codepoints.

    Preserves original block text (without stripping leading whitespace/indentation), prioritizes
    visible_char_start/visible_char_end from clipped blocks, retains both type and kind, and bounds
    blocks strictly within the actual doc_text slice.
    """
    passages: List[Dict[str, Any]] = []
    doc_start = base_offset
    doc_end = base_offset + len(text)

    if blocks and isinstance(blocks, list):
        idx = 1
        for b in blocks:
            if not isinstance(b, dict):
                continue
            b_text = b.get("text", "")
            if not isinstance(b_text, str) or not b_text.strip():
                continue
            b_id = b.get("id") or f"b_{idx}"
            b_kind = b.get("kind") or b.get("type") or "block"
            b_type = b.get("type") or b.get("kind") or "block"

            # Prioritize visible_char_start/visible_char_end from clipped blocks
            char_start = b.get("visible_char_start")
            if char_start is None or not isinstance(char_start, int):
                char_start = b.get("char_start")
            if char_start is None or not isinstance(char_start, int):
                char_start = base_offset

            char_end = b.get("visible_char_end")
            if char_end is None or not isinstance(char_end, int):
                char_end = b.get("char_end")
            if char_end is None or not isinstance(char_end, int):
                char_end = char_start + len(b_text)

            # Clamp block strictly within the actual doc_text slice [doc_start, doc_end]
            clamped_start = max(doc_start, char_start)
            clamped_end = min(doc_end, char_end)
            if clamped_start >= clamped_end:
                continue

            # Preserve original text if unclipped, or slice from doc_text if clamped
            if clamped_start == char_start and clamped_end == char_end:
                block_content = b_text  # Preserve original indentation and whitespace!
            else:
                rel_s = clamped_start - doc_start
                rel_e = clamped_end - doc_start
                block_content = text[rel_s:rel_e]

            if not block_content.strip():
                continue

            passages.append({
                "index": idx,
                "block_id": str(b_id),
                "type": b_type,
                "kind": b_kind,
                "char_start": clamped_start,
                "char_end": clamped_end,
                "offset_unit": "unicode_codepoints",
                "text": block_content,
                "partial": b.get("partial", False) or (clamped_start > char_start or clamped_end < char_end),
            })
            idx += 1

    if not passages:
        paragraphs = text.split("\n\n")
        cursor = 0
        idx = 1
        for p in paragraphs:
            cleaned = p.strip()
            if cleaned:
                start = text.find(cleaned, cursor)
                if start == -1:
                    start = cursor
                end = start + len(cleaned)
                passages.append({
                    "index": idx,
                    "block_id": f"p_{idx}",
                    "type": "paragraph",
                    "kind": "paragraph",
                    "char_start": base_offset + start,
                    "char_end": base_offset + end,
                    "offset_unit": "unicode_codepoints",
                    "text": cleaned,
                    "partial": False,
                })
                idx += 1
                cursor = end
        if not passages and text.strip():
            passages.append({
                "index": 1,
                "block_id": "p_1",
                "type": "paragraph",
                "kind": "paragraph",
                "char_start": base_offset,
                "char_end": base_offset + len(text.strip()),
                "offset_unit": "unicode_codepoints",
                "text": text.strip(),
                "partial": False,
            })

    return passages


def _decompose_passages(text: str) -> List[Dict[str, Any]]:
    """Legacy compatibility helper for passage decomposition."""
    return _build_passages(text, base_offset=0, blocks=None)



def _invoke_read(read_fn: Callable[..., Any], url: str, max_chars: int, remaining_secs: float) -> Any:
    """Invoke read callback once based on signature inspection, avoiding any retry side effects."""
    try:
        sig = inspect.signature(read_fn)
        params = sig.parameters
        has_var_keyword = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        accepts_remaining = has_var_keyword or ("remaining_seconds" in params)
        accepts_timeout = has_var_keyword or ("timeout" in params)
        accepts_max_chars = has_var_keyword or ("max_chars" in params)
    except (ValueError, TypeError):
        # Fallback for callables that cannot be inspected (e.g. C-extensions or builtins)
        has_var_keyword = True
        accepts_remaining = True
        accepts_timeout = True
        accepts_max_chars = True

    kwargs: Dict[str, Any] = {}
    if accepts_max_chars:
        kwargs["max_chars"] = max_chars
    if accepts_remaining:
        kwargs["remaining_seconds"] = remaining_secs
    if accepts_timeout:
        kwargs["timeout"] = remaining_secs

    return read_fn(url, **kwargs)


def _document_slice(read_result, raw_text, doc_text):
    """Describe the returned Unicode slice and when it represents a whole document."""
    offset = read_result.get("offset", 0)
    truncated = read_result.get("truncated", False) or len(raw_text) > len(doc_text)
    partial = read_result.get("partial", False) or truncated
    slice_hash = hashlib.sha256(doc_text.encode("utf-8")).hexdigest()
    complete = not truncated and not partial and offset == 0
    return {
        "length": len(doc_text),
        "offset": offset,
        "offset_unit": "unicode_codepoints",
        "total_chars": read_result.get("total_chars", len(raw_text)),
        "truncated": truncated,
        "partial": partial,
        "slice_hash": slice_hash,
        "full_hash": read_result.get("content_hash") or (slice_hash if complete else None),
    }


def _exhausted_budget(budget, now, deadline, requests, pages, chars):
    """Check total limits before a read, in the API's documented precedence order."""
    if now >= deadline:
        return "budget_exhausted_time"
    for name, used in (("requests", requests), ("pages", pages), ("chars", chars)):
        if used >= budget[name]:
            return f"budget_exhausted_{name}"
    return None


def _budget_report(budget, elapsed, seconds_left, requests, pages, chars):
    counts = {"requests": requests, "pages": pages, "chars": chars}
    return {
        "limits": budget,
        "consumed": {"seconds": elapsed, **counts},
        "remaining": {
            "seconds": max(0.0, round(seconds_left, 3)),
            **{name: max(0, budget[name] - used) for name, used in counts.items()},
        },
    }


def _bind_claims(
    claims: List[Dict[str, Any]], documents: List[Dict[str, Any]], *, version: int,
) -> List[Dict[str, Any]]:
    """Bind declared or implicit quotes to document offsets in the versioned result schema."""
    missing_suffix = " in this plan" if version == 1 else ""
    warning = (
        "quote_matched indicates exact verbatim string presence in source text only; semantic truth, factual correctness, or user-declared relations cannot be verified without an LLM/human judge."
        if version == 1 else
        "quote_matched verifies verbatim string presence only; cross-source semantic truth requires synthesis review."
    )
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
                    unbound_reasons.append(f"Evidence source_url '{src_url}' was not successfully read{missing_suffix}")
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
            "epistemic_warning": warning,
        })
    return claims_results


def run(
    plan: Dict[str, Any],
    *,
    search: Optional[Callable[..., Any]] = None,
    read: Optional[Callable[..., Any]] = None,
    public_url: Optional[Callable[[str], str]] = None,
    clock: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Execute structured research plan with strict bounded budget and evidence provenance."""
    if isinstance(plan, dict) and plan.get("schema_version") == 2 and not isinstance(plan.get("schema_version"), bool):
        from . import deep_loop

        return deep_loop.run_iterative(plan, search=search, read=read, public_url=public_url, clock=clock)

    validated = validate_plan(plan)
    budget = validated["budget"]
    questions = validated["questions"]
    queries = validated["queries"]
    urls = validated["urls"]
    claims = validated["claims"]

    start_time = clock()
    deadline = start_time + budget["seconds"]

    consumed_requests = 0
    consumed_pages = 0
    consumed_chars = 0
    stop_reason = "completed"

    providers_status: Dict[str, Dict[str, Any]] = {}
    # Keyed by whatever platform the plan asks for.  A literal
    # {"web": {}, "github": {}, "papers": {}, "bilibili": {}} used to live here and
    # raised KeyError for every other platform — measured 2026-10-14:
    # `research` with `hackernews` returned providers_status
    # {"hackernews": {"state": "KeyError", "reason": "'hackernews'"}}.  The dict is
    # populated on demand now, so no platform list has to be kept in step.
    categorized_raw: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    query_question_map: Dict[str, str] = {q["id"]: q["question_id"] for q in queries}

    # 1. Search Phase
    if queries:
        if not search or not callable(search):
            raise ResearchError("rejected", "search callback is required when queries are specified")

        for query_spec in queries:
            now = clock()
            if now >= deadline:
                stop_reason = "budget_exhausted_time"
                break
            if consumed_requests >= budget["requests"]:
                stop_reason = "budget_exhausted_requests"
                break

            consumed_requests += 1
            platform = query_spec["platform"]
            q_id = query_spec["id"]
            remaining_secs = max(0.01, deadline - clock())

            call_options = dict(query_spec["options"])
            call_options["timeout"] = min(remaining_secs, call_options.get("timeout", remaining_secs))
            call_options["remaining_seconds"] = remaining_secs

            p_entry = providers_status.setdefault(platform, {
                "queries": {},
                "has_failure": False,
                "summary_state": "ok",
            })

            try:
                search_res = search(platform, query_spec["query"], **call_options)
                if not isinstance(search_res, dict):
                    raise ResearchError('content_error', 'Search callback returned no result envelope')
                search_state = search_res.get('state')
                if search_state and search_state not in {'read_ok', 'search_ok', 'ok'}:
                    raise ResearchError(search_state, search_res.get('reason', 'Search returned failure'))
                data = search_res.get("data", []) if isinstance(search_res, dict) else []
                if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
                    raise ResearchError('content_error', 'Search callback returned invalid records')
                returned_count = len(data)

                # Filter diagnostics
                diagnostics = None
                if returned_count == 0:
                    diagnostics = "Provider returned 0 search results or all records were excluded by local date/language/site filters"

                p_entry["queries"][q_id] = {
                    "state": "ok",
                    "reason": None,
                    "returned": returned_count,
                    "diagnostics": diagnostics,
                    "filter_diagnostics": search_res.get('filter_diagnostics'),
                }

                for item in data:
                    item.setdefault("evidence_level", "snippet_only")
                    item.setdefault("snippet_note", "Search result snippet is summary evidence, not full text body")
                    item.setdefault("question_id", query_question_map.get(q_id))

                categorized_raw.setdefault(platform, {})[q_id] = data

            except Exception as exc:
                p_entry["has_failure"] = True
                typed_state = getattr(exc, "state", type(exc).__name__)
                typed_reason = getattr(exc, "reason", str(exc))

                p_entry["queries"][q_id] = {
                    "state": typed_state,
                    "reason": typed_reason,
                    "error": str(exc),
                    "returned": 0,
                    "diagnostics": f"Search failed with {typed_state}: {typed_reason}",
                }

    # Update summary_state for all providers (preserve prior failure if any)
    for platform, p_entry in providers_status.items():
        q_states = [q["state"] for q in p_entry["queries"].values()]
        if all(s == "ok" for s in q_states):
            p_entry["summary_state"] = "ok"
        elif any(s == "ok" for s in q_states):
            p_entry["summary_state"] = "partial_failure"
        else:
            p_entry["summary_state"] = "failed"

    # 2. Categorized deduplication and Cormack et al. 2009 RRF fusion
    categorized_candidates: Dict[str, List[Dict[str, Any]]] = {}

    for platform, query_results in categorized_raw.items():
        if not query_results:
            categorized_candidates[platform] = []
            continue

        if len(query_results) == 1:
            single_qid = next(iter(query_results))
            dedup_list: List[Dict[str, Any]] = []
            seen_identities: Set[str] = set()
            for r in query_results[single_qid]:
                url = r.get("url") or r.get("html_url")
                doi = str(r.get("DOI") or "").strip().lower()
                identity = f"doi:{doi}" if doi else str(url or "").strip()
                if identity and identity not in seen_identities:
                    seen_identities.add(identity)
                    item_dict = dict(r)
                    item_dict["question_ids"] = [r["question_id"]] if r.get("question_id") else []
                    dedup_list.append(item_dict)
            categorized_candidates[platform] = dedup_list
        else:
            fused = compute_cormack_rrf(query_results)
            categorized_candidates[platform] = fused

    # Collect unique URLs with set of associated question_ids
    url_to_qids: Dict[str, Set[str]] = {}
    url_metadata: Dict[str, Dict[str, Any]] = {}

    for u in urls:
        raw_url = u["url"]
        qid = u["question_id"]
        url_to_qids.setdefault(raw_url, set()).add(qid)
        url_metadata.setdefault(raw_url, {"source_type": "explicit_url", "title": ""})

    for platform, candidates in categorized_candidates.items():
        for cand in candidates:
            url = cand.get("url") or cand.get("html_url")
            if url:
                qids = cand.get("question_ids") or ([cand["question_id"]] if cand.get("question_id") else [questions[0]["id"]])
                url_to_qids.setdefault(url, set()).update(qids)
                url_metadata.setdefault(url, {
                    "source_type": f"search_{platform}",
                    "title": cand.get("title", ""),
                })

    # Validate URLs with public_url if provided
    valid_candidates: List[Dict[str, Any]] = []
    seen_canonical: Set[str] = set()
    for raw_url, qids in url_to_qids.items():
        resolved_url = raw_url
        if public_url:
            try:
                resolved_url = public_url(raw_url)
            except Exception:
                continue
        if resolved_url not in seen_canonical:
            seen_canonical.add(resolved_url)
            meta = url_metadata.get(raw_url, {})
            valid_candidates.append({
                "url": resolved_url,
                "question_ids": qids,
                "source_type": meta.get("source_type", "unknown"),
                "title": meta.get("title", ""),
            })

    # Fair round-robin selection across questions
    by_question: Dict[str, List[Dict[str, Any]]] = {q["id"]: [] for q in questions}
    for cand in valid_candidates:
        for qid in cand["question_ids"]:
            if qid in by_question:
                by_question[qid].append(cand)

    round_robin_targets: List[Dict[str, Any]] = []
    seen_targets: Set[str] = set()
    max_len = max((len(lst) for lst in by_question.values()), default=0)
    for i in range(max_len):
        for q in questions:
            lst = by_question[q["id"]]
            if i < len(lst):
                item = lst[i]
                if item["url"] not in seen_targets:
                    seen_targets.add(item["url"])
                    round_robin_targets.append(item)

    # 3. Read Phase
    documents: List[Dict[str, Any]] = []
    questions_covered: Set[str] = set()
    read_attempts: List[Dict[str, Any]] = []

    if round_robin_targets:
        if not read or not callable(read):
            raise ResearchError("rejected", "read callback is required to fetch content")

        for target in round_robin_targets:
            now = clock()
            if exhausted := _exhausted_budget(budget, now, deadline, consumed_requests, consumed_pages, consumed_chars):
                stop_reason = exhausted
                break

            consumed_requests += 1
            consumed_pages += 1  # Every read attempt consumes pages budget
            url = target["url"]
            remaining_chars = budget["chars"] - consumed_chars
            remaining_secs = max(0.01, deadline - clock())

            try:
                read_res = _invoke_read(read, url, max_chars=remaining_chars, remaining_secs=remaining_secs)
            except Exception as exc:
                state = getattr(exc, "state", "network_error") if hasattr(exc, "state") else type(exc).__name__
                reason = getattr(exc, "reason", str(exc)) if hasattr(exc, "reason") else str(exc)
                read_attempts.append({
                    "url": url,
                    "state": state,
                    "reason": reason,
                    "success": False,
                })
                continue

            if not isinstance(read_res, dict):
                read_attempts.append({
                    "url": url,
                    "state": "rejected",
                    "reason": f"Expected dict from read callback, got {type(read_res).__name__}",
                    "success": False,
                })
                continue

            read_state = read_res.get("state")
            if read_state not in {"read_ok", "fetched_unverified"}:
                read_attempts.append({
                    "url": url,
                    "state": read_state or "read_error",
                    "reason": read_res.get("reason", f"Read returned non-success state '{read_state}'"),
                    "success": False,
                })
                continue

            raw_text = read_res.get("text")
            if not isinstance(raw_text, str) or not raw_text.strip():
                read_attempts.append({
                    "url": url,
                    "state": "empty_content",
                    "reason": "Document text was empty or whitespace",
                    "success": False,
                })
                continue

            # Successful read recorded
            read_attempts.append({
                "url": url,
                "state": read_state,
                "reason": None,
                "success": True,
            })

            doc_text = raw_text[:remaining_chars]
            consumed_chars += len(doc_text)

            # Document identity must be hashed strictly from actual resolved/requested URL or public_url, not unverified canonical metadata
            actual_url = read_res.get("resolved_url") or url
            if public_url and callable(public_url):
                with contextlib.suppress(Exception):
                    actual_url = public_url(actual_url)
            url_hash = hashlib.sha256(actual_url.encode("utf-8")).hexdigest()[:12]
            doc_id = f"doc_{url_hash}"

            slice_info = _document_slice(read_res, raw_text, doc_text)

            # Partial or truncated reads do NOT count as question coverage
            if not slice_info["partial"] and not slice_info["truncated"]:
                for qid in target["question_ids"]:
                    questions_covered.add(qid)

            passages = _build_passages(doc_text, base_offset=slice_info["offset"], blocks=read_res.get("blocks"))

            doc_entry = {
                "doc_id": doc_id,
                "source_url": url,
                "resolved_url": actual_url,
                "canonical_url": read_res.get("canonical_url"),
                "title": target.get("title") or read_res.get("title", ""),
                **slice_info,
                "question_ids": sorted(target["question_ids"]),
                "passages": passages,
                "text": doc_text,
            }
            if "source" in read_res and isinstance(read_res["source"], dict):
                doc_entry["source"] = read_res["source"]

            documents.append(doc_entry)

    # 4. Grouping: Exact-duplicate families (full page identical hash) vs matching excerpts (truncated/unknown fullhash)
    full_hash_groups: Dict[str, List[Dict[str, Any]]] = {}
    slice_hash_groups: Dict[str, List[Dict[str, Any]]] = {}

    for doc in documents:
        if doc["full_hash"] and not doc["truncated"] and not doc["partial"] and doc["offset"] == 0:
            full_hash_groups.setdefault(doc["full_hash"], []).append(doc)
        slice_hash_groups.setdefault(doc["slice_hash"], []).append(doc)

    duplicate_families: List[Dict[str, Any]] = []
    exact_dup_doc_ids: Set[str] = set()
    fam_idx = 1
    for fhash, docs in full_hash_groups.items():
        if len(docs) > 1:
            doc_ids = [d["doc_id"] for d in docs]
            exact_dup_doc_ids.update(doc_ids)
            duplicate_families.append({
                "family_id": f"family_{fam_idx}",
                "content_hash": fhash,
                "doc_ids": doc_ids,
                "urls": [d["source_url"] for d in docs],
                "type": "exact_duplicate",
                "independence": "unknown",
                "note": "Exact identical full content hash indicates full-page duplicate or mirrored text; sources cannot be assumed to be epistemically independent.",
            })
            fam_idx += 1

    matching_excerpts: List[Dict[str, Any]] = []
    exc_idx = 1
    for shash, docs in slice_hash_groups.items():
        if len(docs) > 1:
            doc_ids = [d["doc_id"] for d in docs]
            if len(set(doc_ids) - exact_dup_doc_ids) == 0:
                continue
            matching_excerpts.append({
                "excerpt_id": f"excerpt_{exc_idx}",
                "slice_hash": shash,
                "doc_ids": doc_ids,
                "urls": [d["source_url"] for d in docs],
                "type": "matching_excerpt",
                "independence": "unknown",
                "note": "Matching excerpt slice hash; full page content hash is unknown or truncated, so full-page exact duplicate cannot be assumed.",
            })
            exc_idx += 1

    # 5. Claims verification & evidence binding (default literal match is strictly quote_matched)
    claims_results = _bind_claims(claims, documents, version=1)

    # 6. Questions coverage tracking
    questions_status = []
    uncovered_questions = []
    for q in questions:
        qid = q["id"]
        is_covered = qid in questions_covered
        q_docs = [d for d in documents if qid in d["question_ids"]]
        q_complete_docs = [d for d in q_docs if not d.get("partial") and not d.get("truncated")]
        q_entry = {
            "id": qid,
            "text": q["text"],
            "covered": is_covered,
            "documents_count": len(q_docs),
            "complete_documents_count": len(q_complete_docs),
        }
        questions_status.append(q_entry)
        if not is_covered:
            uncovered_questions.append({
                "id": qid,
                "text": q["text"],
                "reason": "No complete (non-partial) document with non-empty text was successfully read for this question within budget",
            })

    elapsed = round(clock() - start_time, 3)

    return {
        "schema_version": SCHEMA_VERSION,
        "coverage_semantics": 'Complete nonempty retrieval for question ID; not semantic relevance or answer verification',
        "status": "completed" if not stop_reason.startswith("budget_") else "partial",
        "stop_reason": stop_reason,
        "budget": _budget_report(budget, elapsed, deadline - clock(), consumed_requests, consumed_pages, consumed_chars),
        "questions": questions_status,
        "uncovered_questions": uncovered_questions,
        "providers_status": providers_status,
        "categorized_candidates": categorized_candidates,
        "read_attempts": read_attempts,
        "documents": [
            {k: v for k, v in d.items() if k != "text"} for d in documents
        ],
        "duplicate_families": duplicate_families,
        "matching_excerpts": matching_excerpts,
        "claims": claims_results,
    }
