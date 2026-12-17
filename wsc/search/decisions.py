"""Decision views over an existing evidence graph. No retrieval or model calls."""
from __future__ import annotations

from itertools import combinations

from wsc.search.aliases import locate_title


def check_contrasts(claims):
    """Different versions can disagree without contradicting one another."""
    for a, b in combinations(claims.values(), 2):
        if (a["inferred"] or b["inferred"] or a["statement"] != b["statement"]
                or a["quote"] == b["quote"]
                or {a["entailment"], b["entailment"]} != {"supported", "contradicted"}):
            continue
        yes, no = (a, b) if a["entailment"] == "supported" else (b, a)
        where = {a["version_condition"], b["version_condition"]}
        if where == {"applies"}:
            state = "conflicted"
            for claim, other in ((a, b), (b, a)):
                claim["conflicts"].append(other["claim_id"])
                claim["state"] = state
        elif where == {"applies", "different_version"}:
            state = "different_version"
        elif where == {"applies", "different_context"}:
            state = "different_context"
        else:
            state = "scope_unresolved"
        yield dict(support=yes["claim_id"], challenge=no["claim_id"], state=state)


def matrix(criteria, graph):
    """An exact phrase or a nearby passage is not a vote for a product."""
    groups = {}
    for i, item in graph.artifacts.items():
        groups.setdefault(item["text_sha256"], []).append(i)
    for term in criteria:
        by_text = {}
        for key in [*term["anchors"], *term.get("nearby", ())]:
            index = graph.anchors.get(key, {}).get("citation")
            if index in graph.artifacts:
                by_text.setdefault(graph.artifacts[index]["text_sha256"], []).append(key)
        cells = []
        for digest, citations in groups.items():
            keys = by_text.get(digest, [])
            claims = [k for k, c in graph.claims.items() if c["anchor_id"] in keys]
            state = term["state"] if any(k in term["anchors"] for k in keys) else "related" if keys else "missing"
            if keys and all(graph.anchors[k]["role"] == "link_label" for k in keys):
                state = "link_only"
            cells.append(dict(citations=citations, anchors=keys, claims=claims, state=state))
        yield dict(term=term["term"], cells=cells)


def supported(claim):
    return (claim and claim["entailment"] == "supported" and claim["version_condition"] == "applies"
            and not claim["inferred"] and claim["state"] != "conflicted" and claim["relation"] != "unknown")


def grounded_connection(change, claims, purpose):
    """Transfer needs a constraint on use. A named bridge must occur on both ends."""
    left, right = claims[change["main"]], claims[change["additional"]]
    if not (supported(left) and supported(right)):
        return False
    link = change.get("connection")
    if not link:
        return purpose != "transfer" or change["kind"] == "original_detail"
    if change["kind"] != "independent_delta" or purpose == "locate":
        return False
    if purpose == "transfer" and link["kind"] != "transfer":
        return False
    if link["kind"] == "bridge":
        shared = link["shared"].strip().casefold()
        marks = (locate_title(c["quote"].casefold(), shared, exact=True, whole=True) for c in (left, right))
        return (not link["requires"] and not link["boundary"] and sum(c.isalnum() for c in shared) >= 2
                and all(m and not m.get("link_only") for m in marks))
    required, boundary = claims.get(link["requires"]), claims.get(link["boundary"])
    ends = {left["citation"], right["citation"]}
    return bool(supported(required) and supported(boundary)
                and required["citation"] in ends and boundary["citation"] in ends
                and required["quote"].strip() != boundary["quote"].strip() and boundary["relation"] == "limits")
