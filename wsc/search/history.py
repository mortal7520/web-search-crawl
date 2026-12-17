"""Opt-in, immutable receipts for observed web evidence. Never fetch stored URLs."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from wsc.kernel.archive import read_markdown_blob, store_markdown_blob
from wsc.kernel.config import ARCHIVE_DIR
from wsc.kernel.net_guard import scrub_credentials
from wsc.kernel.registry import is_module_enabled
from wsc.search.criteria import literal_spans

_ROOT = ARCHIVE_DIR / "research"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read(ref: str) -> dict:
    if not isinstance(ref, str) or not re.fullmatch("[a-f0-9]{64}", ref):
        raise ValueError("invalid_receipt")
    raw = read_markdown_blob(ref[:16], archive_dir=_ROOT)
    if not raw or _digest(raw) != ref:
        raise ValueError("unavailable_receipt")
    return json.loads(raw)


def prepare(query, platform, target, sources, track, recall):
    """Bind receipts before any network activity. A closed pool may grow, never shrink."""
    if not is_module_enabled("warc_io") or not is_module_enabled("search_oss"):
        raise ValueError("tracking_disabled")
    if track and recall:
        raise ValueError("conflicting_history_actions")
    scope = _digest(json.dumps([query, platform, target]))
    pool = sorted({_digest(url) for url in sources or ()})
    ref = recall or ("" if track == "new" else track)
    previous = _read(ref) if ref else {}
    if previous and (previous["scope"] != scope or not set(previous["pool"]).issubset(pool)):
        raise ValueError("different_research_scope")
    return {"scope": scope, "pool": pool, "previous": ref}, previous


def _points(evidence):
    assessment = evidence.get("assessment", {})
    if assessment.get("required") in {"signature", "target_text", "body_text", "document_terms"}:
        # A topic match outside the checked object cannot stand in for its evidence.
        # Keep each verified span once, even when it proves several conditions.
        for point, terms in literal_spans(assessment):
            yield point["url"], "passage", "、".join(terms), point
        return
    seen = set()
    if note := evidence.get("decision_note"):
        for key, role in (("context", "additional"), ("qualification", "qualification")):
            p = note[key]
            yield p["url"], role, note["subject"], p
    for item in [*evidence.get("options", ()), evidence.get("applicability", {}), *evidence.get("manuals", ())]:
        for role in ("qualification", "capability"):
            if role in item:
                point = item[role]
                key = point["url"], role, item.get("subject", ""), point["start"], point["end"]
                if key not in seen:
                    seen.add(key)
                    yield point["url"], role, item.get("subject", ""), point
    for item in evidence.get("method_links", ()):
        for p in [*item["passages"], *item.get("limits", ())]:
            yield p["url"], "additional", "、".join(item["terms"]), p
    for item in evidence.get("aligned_items", ()):
        for p in item["passages"]:
            yield p["url"], "additional", item["label"], p
    for p in evidence.get("other_scenarios", ()):
        yield p["url"], "additional", p["subject"], p
    for p in evidence["passages"]:
        yield p["url"], "passage", "", p
        if p.get("additional"):
            yield p["url"], "additional", "", p["additional"]


def _pages(originals, evidence):
    pages = {}
    for page in originals.values():
        url, body = page["url"], page["markdown"]
        digest = _digest(body)
        ref = page.get("body_sha") or (page.get("meta") or {}).get("archive_ref")
        pages[url] = {"url": scrub_credentials(url), "sha256": digest,
                      "archive_ref": ref if ref == digest[:16] else "", "points": []}
    for url, role, subject, p in _points(evidence):
        pages[url]["points"].append({"role": role, "subject": scrub_credentials(subject),
                                    "start": p["start"], "end": p["end"],
                                    "excerpt": scrub_credentials(p["excerpt"])})
    return {_digest(url): item for url, item in pages.items()}


def _changes(previous, pages, originals):
    bodies = {_digest(p["url"]): p["markdown"] for p in originals.values()}
    old = previous.get("pages", {})
    known = {p["subject"] for row in old.values() for p in row["points"] if p["role"] == "qualification"}
    for key in dict.fromkeys([*pages, *old]):
        before, after = old.get(key), pages.get(key)
        missing = []
        if not before:
            state = "added" if previous else "baseline"
        elif not after:
            state = "not_observed"
        elif before["sha256"] == after["sha256"]:
            state = "same" if before["points"] == after["points"] else "selection_changed"
        else:
            current = scrub_credentials(bodies[key])
            missing = [i for i, p in enumerate(before["points"]) if p["excerpt"] not in current]
            state = "passage_missing" if missing else "text_changed"
        added = {p["subject"] for p in (after or {}).get("points", []) if previous
                 and p["role"] == "qualification" and p["subject"] not in known}
        yield {"state": state, "before": before, "after": after, "missing": missing,
               "new_conditions": sorted(added - {""}), "new_general_condition": "" in added}


def record(binding, previous, originals, evidence):
    pages = _pages(originals, evidence)
    snapshot = {**binding, "time": datetime.now(timezone.utc).isoformat(),
                "pages": pages, "gaps": evidence["gaps"][:]}
    # Store only the evidence boundary, never the search text or an unredacted URL.
    if state := evidence.get("assessment"):
        snapshot["outcome"] = {
            "required": state["required"], "status": state["status"], "halt": evidence["halt"],
            "supported_by": [pages[_digest(u)]["url"] for u in state["supported_by"]],
        }
    raw = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
    ref = _digest(raw)
    if store_markdown_blob(raw, archive_dir=_ROOT) != ref[:16] or _read(ref) != snapshot:
        raise ValueError("receipt_write_failed")
    return {"ref": ref, "previous": binding["previous"], "time": snapshot["time"],
            "outcome": snapshot.get("outcome"), "previous_outcome": previous.get("outcome"),
            "previous_time": previous.get("time"), "changes": list(_changes(previous, pages, originals)),
            "previous_gaps": previous.get("gaps", []), "gaps": snapshot["gaps"]}


def recalled(ref, snapshot):
    return {"ref": ref, "previous": snapshot["previous"], "time": snapshot["time"],
            "outcome": snapshot.get("outcome"),
            "gaps": snapshot["gaps"], "recalled": True,
            "changes": [{"state": "saved", "after": row} for row in snapshot["pages"].values()]}
