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
from wsc.search.cognition import UNVERIFIED
from wsc.search.evidence import iter_points as _points, saved_matches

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


def prepare(query, platform, target, sources, track, recall, *, needs=(), angles=()):
    """Bind receipts before any network activity. A closed pool may grow, never shrink."""
    if not is_module_enabled("warc_io") or not is_module_enabled("search_oss"):
        raise ValueError("tracking_disabled")
    if track and recall:
        raise ValueError("conflicting_history_actions")
    # Keep old receipt identities byte-for-byte for requests without a checklist.
    fields = [query, platform, target, *needs]
    if angles:
        fields.append({"public_angles": angles})
    scope = _digest(json.dumps(fields))
    pool = sorted({_digest(url) for url in sources or ()})
    ref = recall or ("" if track == "new" else track)
    previous = _read(ref) if ref else {}
    if previous and (previous["scope"] != scope or not set(previous["pool"]).issubset(pool)):
        raise ValueError("different_research_scope")
    return {"scope": scope, "pool": pool, "previous": ref}, previous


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


def _basis(result, pages, now):
    """Only source spans and local handles. No question, model prose or user checklist text."""
    if result is None:
        return

    def span(point):
        key = _digest(result.graph.artifacts[point["citation"]]["url"])
        item = pages[key]
        return dict(source=key, url=item["url"], sha256=item["sha256"], observed_at=now,
                    start=point["start"], end=point["end"], excerpt=point.get("quote") or point["excerpt"],
                    effective_period=point.get("effective_period"))

    for i, finding in enumerate(result.findings, 1):
        roles = {k: finding[k] for k in ("main", "additional")}
        link = finding.get("connection", {})
        roles.update((k, link[k]) for k in ("requires", "boundary") if link.get(k))
        for role, claim in roles.items():
            yield dict(item=f"D{i}", role=role, claim=claim, **span(result.graph.claims[claim]))
    for i, term in enumerate(result.spec.user_needs, 1):
        point = next((c for c in result.criteria if c["term"] == term and c["state"] == "located"), None)
        if point:
            for ref in point["anchors"]:
                yield dict(item=f"N{i}", role="criterion", **span(result.graph.anchors[ref]))


def _recheck(basis, pages, originals):
    """A changed extraction is a reason to inspect, not a new semantic judgment."""
    bodies = {_digest(p["url"]): p["markdown"] for p in originals.values()}
    for row in basis:
        key = row["source"]
        page = pages.get(key)
        if not page:
            state = "not_observed"
        elif row["sha256"] == page["sha256"]:
            state = "unchanged"
        elif row["excerpt"] in bodies[key]:
            state = "context_changed"
        else:
            state = "passage_missing"
        yield dict(**row, state=state, needs_review=state != "unchanged")


def record(binding, previous, originals, evidence, result=None):
    pages = _pages(originals, evidence)
    snapshot = {**binding, "time": datetime.now(timezone.utc).isoformat(),
                "pages": pages, "gaps": evidence["gaps"][:]}
    basis = previous.get("basis", [])
    fresh = list(_basis(result, pages, snapshot["time"]))
    # A later deterministic or blocked run cannot silently erase the last
    # reviewed decision. Replace decisions only as a set (receipt-local IDs).
    # Keep the first located span(s) per explicit criterion for later comparison.
    known = {p["item"] for p in basis}
    if any(p["item"].startswith("D") for p in fresh):
        known = {k for k in known if k.startswith("N")}
    snapshot["basis"] = [p for p in basis if p["item"] in known] + [p for p in fresh if p["item"] not in known]
    snapshot["recheck"] = list(_recheck(basis, pages, originals))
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
            "previous_gaps": previous.get("gaps", []), "gaps": snapshot["gaps"],
            "basis": snapshot["basis"], "recheck": snapshot["recheck"]}


def _inspect(page, row_id, terms, citation):
    digest, ref = page["sha256"], page.get("archive_ref")
    if not ref or ref != digest[:16] or _digest(page["url"]) != row_id:
        return {"state": "not_archived"}
    body = read_markdown_blob(ref)
    if not body:
        return {"state": "unavailable"}
    if _digest(body) != digest:
        return {"state": "digest_mismatch"}
    return saved_matches(body, terms, citation)


def recalled(ref, snapshot, *, terms=(), budget=0):
    report = {"ref": ref, "previous": snapshot["previous"], "time": snapshot["time"],
              "outcome": snapshot.get("outcome"),
              "gaps": snapshot["gaps"], "recalled": True,
              "basis": snapshot.get("basis", []), "recheck": snapshot.get("recheck", []),
              "changes": [{"state": "saved", "after": row} for row in snapshot["pages"].values()]}
    if not terms:
        return report
    # Keep pinned or specialised scopes limited to their original passages.
    allowed = (report["outcome"] or {}).get("required") in {"relevant_passages", "supplied_sources"}
    checked = 0
    for i, (row_id, change) in enumerate(zip(snapshot["pages"], report["changes"]), 1):
        if not allowed:
            result = {"state": "limited_scope"}
        elif i > budget:
            result = {"state": "budget"}
        else:
            result = _inspect(change["after"], row_id, terms, i)
        change["inspection"] = result
        checked += result["state"] == "checked"
    total = len(report["changes"])
    report["inspection"] = dict(terms=list(terms), checked=checked, total=total, entailment=UNVERIFIED,
                                state="unavailable" if not checked else "partial" if checked < total else "complete")
    return report
