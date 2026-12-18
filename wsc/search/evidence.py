"""Project proposals from exact spans. The graph owns all materials and claims."""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import ip_address
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from wsc.kernel.net_guard import scrub_credentials
from wsc.search.aliases import locate_conditions, locate_title
from wsc.search.brief import passage
from wsc.search.cognition import Cognition, ProposedClaim, UNVERIFIED
from wsc.search.comparison import compare_full_pair, source_relations
from wsc.search.criteria import literal_spans
from wsc.search.decisions import check_contrasts, grounded_connection, matrix
from wsc.search.providers import _domain
from wsc.search.sections import label_span, main_heading, pdf_reading

if TYPE_CHECKING:
    from wsc.search.observation import EvidenceGraph
    from wsc.search.planning import TaskSpec


def iter_points(evidence):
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


def task_view(spec: TaskSpec) -> dict:
    return dict(question=scrub_credentials(spec.question), purpose=spec.purpose, needs=list(spec.needs),
                **({"public_angles": list(spec.angles)} if spec.angles else {}),
                sites=list(spec.sites), platform=spec.platform, version=spec.version, target=spec.target,
                closed_pool=bool(spec.sources), required_text=list(spec.required_text), rounds=spec.rounds,
                first_read_limit=spec.budget, total_read_limit=spec.read_ceiling,
                **({"find": scrub_credentials(spec.find), "column": spec.column, "page": spec.pdf_page} if spec.find else {}))


def _anchor(page, point, citation, role):
    body = page["markdown"]
    start, end = point.get("start"), point.get("end")
    if not (type(start) is int and type(end) is int and 0 <= start < end <= len(body)):
        return
    raw = body[start:end]
    if not raw.strip() or raw != point.get("excerpt") or raw != scrub_credentials(raw):
        return
    return dict(citation=citation, start=start, end=end, excerpt=raw,
                role="link_label" if point.get("link_only") or label_span(body, start, end) else role,
                coordinate="extracted_text", anchor_verified=True)


def saved_matches(body, terms, citation):
    """Group the same literal spans as a live read, without asking for a verdict."""
    head = main_heading(body)
    points = locate_conditions(body, terms, head["end"] if head else 0)
    anchors, located = {}, set()
    for term, point in points.items():
        item = _anchor({"markdown": body}, point, citation, "criterion")
        if not item:
            continue
        pos = (item["start"], item["end"])
        hit = anchors.setdefault(pos, dict(**item, terms=[]))
        for label in (term, *point.get("also", ())):
            if label not in hit["terms"]:
                hit["terms"].append(label)
                located.add(label)
    return dict(state="checked", anchors=list(anchors.values()),
                unlocated=[term for term in terms if term not in located])


def _pdf_points(pdf):
    """Cross-check literal excerpts before projecting page/column offsets."""
    if not pdf.get("ok") or not pdf.get("file_verified"):
        return
    for hit in pdf["matches"]:
        a, b = hit.get("rendered_start"), hit.get("rendered_end")
        if not (type(a) is int and type(b) is int and 0 <= a < b <= len(pdf["excerpt"])):
            continue
        text = pdf["excerpt"][a:b]
        lo, hi = hit["excerpt_start"], hit["excerpt_end"]
        if (sha256(text.encode()).hexdigest() != hit["excerpt_sha256"] or len(text) != hi - lo
                or not 0 <= lo <= hit["start"] < hit["end"] <= hi):
            continue
        locator = dict(kind="pdf_text", file_sha256=pdf["sha256"], text_sha256=hit["text_sha256"],
                       page=hit["page"], column=hit["column"], start=lo, end=hi,
                       match_start=hit["start"], match_end=hit["end"])
        yield pdf["url"], "pdf_passage", "", dict(excerpt=text, start=a, end=b, locator=locator)


@dataclass
class ResearchResult:
    spec: TaskSpec
    graph: EvidenceGraph
    evidence: dict
    cognition: Cognition
    findings: list[dict] = field(default_factory=list)
    criteria: list[dict] = field(default_factory=list)
    contrasts: list[dict] = field(default_factory=list)
    pair_checks: dict[tuple[int, int], str] = field(default_factory=dict)
    rejected: int = 0

    def _locate(self):
        pages = {p["url"]: (i, p) for i, p in enumerate(self.graph.originals.values(), 1)}
        supported = self.evidence["assessment"].get("supported_by", ())
        # Reuse the same addresses and offsets as opt-in offline receipts.
        points = list(_pdf_points(self.evidence.get("pdf", {})))
        points.extend(iter_points(self.evidence))
        for check in self.graph.checks:
            for point in check.get("points", ()):
                if "url" in point and "excerpt" in point:
                    points.append((point["url"], check["kind"], "", point))
        for term, matches in self.graph.conditions.items():
            points.extend((p["url"], "criterion", term, p) for p in matches)
            found = {p["url"] for p in matches if not p.get("link_only")}
            if not found or self.spec.purpose == "compare":
                for url, (_, page) in pages.items():
                    if url in found:
                        continue
                    point = passage(page["markdown"], term)
                    if point and "error" not in point:
                        points.append((url, "related", term, point))
        # A pinned abstract can support a checklist term outside the version
        # header, but only on the exact landing that passed the version check.
        if self.spec.version and not self.spec.find:
            for url in supported:
                if url in pages:
                    for term in self.spec.needs:
                        if point := locate_title(pages[url][1]["markdown"], term, exact=True, whole=True):
                            points.append((url, "criterion", term, point))
        positions, mentions, related, shared = {}, {}, {}, {}
        texts = {i: p for i, p in pages.values()}

        def bind(i, role, point):
            item = _anchor(texts[i], point, i, role)
            if not item:
                return
            pos = (i, item["start"], item["end"])
            if pos not in positions:
                if "locator" in point:
                    item["locator"] = point["locator"]
                key = positions[pos] = f"A{len(self.graph.anchors) + 1}"
                self.graph.anchors[key] = dict(anchor_id=key, **item)
            return positions[pos]

        for url, role, subject, point in points:
            if url not in pages or not (key := bind(pages[url][0], role, point)):
                continue
            if role in ("related", "criterion"):
                refs = related if role == "related" or self.graph.anchors[key]["role"] == "link_label" else mentions
                keys = refs.setdefault(subject, [])
                if key not in keys:
                    keys.append(key)
                if refs is mentions:
                    for term in point.get("also", ()):
                        shared.setdefault((term, pages[url][0]), key)
        allowed = {i for url, (i, _) in pages.items() if url in supported}
        for term in self.spec.needs:
            # With a hard target, check only already-scoped passages, never
            # a string from a different edition or from a search result.
            exact = mentions.get(term, [])
            if shared and term in self.graph.conditions:
                # Keep one lead per source before showing other occurrences.
                leads = [shared.get((term, self.graph.anchors[k]["citation"]), k) for k in exact]
                exact = list(dict.fromkeys([*leads, *exact]))
            if term not in self.graph.conditions:
                exact = [k for k, a in self.graph.anchors.items()
                         if a["citation"] in allowed and a["role"] != "link_label"
                         and (match := locate_title(a["excerpt"], term, exact=True, whole=True))
                         and not match.get("link_only")]
            refs = exact or related.get(term, [])
            links = refs and all(self.graph.anchors[k]["role"] == "link_label" for k in refs)
            self.criteria.append(dict(term=term, origin="user" if term in self.spec.user_needs else "proposal",
                                      state="located" if exact else "link_only" if links else "related" if refs else "missing",
                                      scope="read_text" if term in self.graph.conditions else "selected_passages",
                                      anchors=refs, entailment=UNVERIFIED,
                                      **({"nearby": related[term]} if exact and related.get(term) else {})))
        # Provenance is additional context, never evidence for a hard target.
        claim_anchors = {k for k, v in self.graph.anchors.items() if v["role"] != "link_label"}
        self.graph.relations = list(source_relations(self.evidence, {u: p[0] for u, p in pages.items()}, bind))
        groups = self.evidence.get("source_comparison", {}).get("groups", ())
        digests = {i: g["sha256"] for g in groups for i in g["citations"]}
        for url, (i, page) in pages.items():
            digest = digests.get(i) or sha256(page["markdown"].encode("utf8", "surrogatepass")).hexdigest()
            self.graph.artifacts[i] = dict(citation=i, url=url, text_sha256=digest,
                                           status=page.get("status"), archive_ref=page.get("body_sha")
                                           or (page.get("meta") or {}).get("archive_ref", ""),
                                           chars=len(page["markdown"]), input_url=page.get("input_url", url))
        return claim_anchors

    def _bind(self, proposal, batch):
        point = batch.get(proposal["anchor_id"])
        if not point:
            return False
        quote = proposal["quote"]
        excerpt = point["excerpt"]
        loc = point.get("locator", {})
        if loc.get("kind") == "pdf_text":
            view, coordinates = pdf_reading(excerpt)
            visible, _ = pdf_reading(quote)
            i = view.find(visible)
            if not visible or i < 0 or view.find(visible, i + 1) >= 0:
                return False
            offset = coordinates[i]
            raw = excerpt[offset:coordinates[i + len(visible) - 1] + 1]
            # Explicitly reject inserting a break where the source did not have one.
            if quote not in (raw, visible):
                return False
            quote = raw
        else:
            offset = excerpt.find(quote)
            if offset < 0 or excerpt.find(quote, offset + 1) >= 0 or label_span(excerpt, offset, offset + len(quote)):
                return False
        start = point["start"] + offset
        citation = point["citation"]
        item = self.graph.artifacts[citation]
        source = item["url"]
        direct = next((d["basis"] for d in self.evidence["direct"] if d["url"] == source), "")
        primary = direct in ("rfc_section", "verified_version", "manual_entry")
        secondary = any(t.get("from") == source and t.get("state") == "matched_url"
                        and t.get("to") != source and t.get("kind") in ("isBasedOn", "dc.source")
                        for t in self.evidence.get("source_traces", ()))
        key = f"C{len(self.graph.claims) + 1}"
        self.graph.claims[key] = dict(**{name: proposal[name] for name in ProposedClaim.__annotations__},
                                      claim_id=key, start=start, end=start + len(quote),
                                      citation=citation, anchor_verified=True, entailment=UNVERIFIED,
                                      proposed_by=self.cognition.log[-1]["tier"],
                                      origin="primary" if primary else "secondary" if secondary else "unknown",
                                      version_condition="unknown", conflicts=[], state="candidate")
        if point.get("context_truncated"):
            self.graph.claims[key]["context_truncated"] = True
        if loc.get("kind") == "pdf_text":
            self.graph.claims[key].update(quote=quote, reading_text=visible)
            page_start = loc["start"] + offset
            self.graph.claims[key]["locator"] = {**loc, "start": page_start, "end": page_start + len(quote)}
        return True

    def _review(self, draft):
        claims = self.graph.claims
        ids = [r["claim_id"] for r in draft["reviews"]]
        for review in draft["reviews"]:
            key = review["claim_id"]
            if key not in claims or ids.count(key) != 1 or claims[key].get("context_truncated"):
                self.rejected += 1
                continue
            claim = claims[key]
            claim.update(entailment=review["entailment"], judgment=review["reason"],
                         judged_by=self.cognition.log[-1]["tier"],
                         version_condition="applies" if review["applies"] else review.get("mismatch", "unresolved"))
            if not review["applies"] or claim["inferred"] or claim["relation"] == "unknown":
                continue
            period = review.get("effective_period")
            if period and claim["entailment"] == "supported":
                i = claim["quote"].find(period)
                if i >= 0 and claim["quote"].find(period, i + 1) < 0:
                    start = claim["start"] + i
                    claim["effective_period"] = dict(excerpt=period, start=start, end=start + len(period),
                                                       basis="proposed_from_quote")
                else:
                    self.rejected += 1
            if (claim["origin"] == "secondary" and claim["entailment"] == "supported"
                    and claim["relation"] == "supports"):
                claim["state"] = "observed_secondary"
            # A proposer cannot independently confirm its own paraphrase.
            if (claim["origin"] == "primary" and claim["entailment"] == "supported"
                    and claim["statement"] == claim["quote"]
                    and claim["relation"] == "supports"):
                claim["state"] = "verified_primary"
        self.contrasts = list(check_contrasts(claims))
        for finding in draft["findings"]:
            a, b = claims.get(finding["main"]), claims.get(finding["additional"])
            if a and b and self._admits(finding, a, b) and finding not in self.findings:
                self.findings.append(finding)
            else:
                self.rejected += 1

    def _admits(self, finding, a, b):
        if not grounded_connection(finding, self.graph.claims, self.spec.purpose):
            return False
        if (finding["before"].strip() == finding["changes_decision"].strip()
                or a["quote"].strip() == b["quote"].strip()):
            return False
        i, j = a["citation"], b["citation"]
        if finding["kind"] == "original_detail":
            # Two hit windows can contain the same physical text. Use page coordinates.
            x, y = a.get("locator", a), b.get("locator", b)
            return (i == j and (x.get("page") != y.get("page")
                                or x["end"] <= y["start"] or y["end"] <= x["start"]))
        if (finding["kind"] != "independent_delta" or not finding["independence"].strip()
                or self.spec.purpose == "locate" or i == j):
            return False
        left, right = self.graph.artifacts[i], self.graph.artifacts[j]
        if left["text_sha256"] == right["text_sha256"]:
            return False
        # Distinct sites alone never establish independence. Require a reason
        # and exclude known shared origins or text, even across mirrors.
        # Shared parent domains (including sibling subdomains) are too weak
        # to count here. Abstain for ambiguous suffixes and numeric hosts.
        # Apply every origin check to the complete identical-text groups.
        # A mirror can use a different host from the original publisher.
        families = {left["text_sha256"]: set(), right["text_sha256"]: set()}
        urls = set()
        for item in self.graph.artifacts.values():
            if item["text_sha256"] not in families:
                continue
            urls.add(item["url"])
            host = _domain(urlsplit(item["url"]).hostname or "")
            if not host or "." not in host:
                return False
            try:
                ip_address(host)
            except ValueError:
                families[item["text_sha256"]].add(tuple(host.split(".")[-2:]))
            else:
                return False
        first, second = families.values()
        if first.intersection(second):
            return False
        if any(t.get("from") in urls for t in self.evidence.get("source_traces", ())):
            return False
        comparison = self.evidence.get("source_comparison", {})
        pair = {g["citations"][0] for g in comparison.get("groups", ()) if g["sha256"] in families}
        if len(pair) != 2 or pair.intersection(comparison.get("not_aligned", ())):
            return False
        ends = ()
        for common in comparison.get("overlaps", ()):
            if pair <= set(common["citations"]):
                ends = common.get("index_ends")
                if not ends or len(urls) != 2:
                    return False
                starts = dict(zip(common["citations"], ends, strict=True))
                if any(c["start"] < starts.get(c["citation"], 0) for c in self.graph.claims.values()):
                    return False
        # The short alignment and displayed references can both be clipped.
        # Check the actual pair only after the other gates. Max six proposals.
        key = tuple(sorted(pair))
        if key not in self.pair_checks:
            material = list(self.graph.originals.values())
            pages = tuple(material[n-1] for n in key)
            self.pair_checks[key] = compare_full_pair(*(p["markdown"] for p in pages), index_pages=pages if ends else ())
        return self.pair_checks[key] in {"no_overlap_detected", "shared_index_only"}

    def evaluate(self):
        eligible = self._locate()
        spec = task_view(self.spec)
        for item in self.graph.artifacts.values():
            batch = {k: v for k, v in self.graph.anchors.items()
                     if k in eligible and v["citation"] == item["citation"]}
            if not batch or len(self.graph.claims) >= 24:
                continue
            shown = {k: {**v, "excerpt": v["excerpt"][:1200]} for k, v in list(batch.items())[:6]}
            for key, v in shown.items():
                if len(batch[key]["excerpt"]) > len(v["excerpt"]):
                    batch[key]["context_truncated"] = v["context_truncated"] = True
                v["end"] = v["start"] + len(v["excerpt"])
                if v.get("locator", {}).get("kind") == "pdf_text":
                    v["reading_text"] = scrub_credentials(pdf_reading(v["excerpt"])[0])
            draft = yield from self.cognition.ask("extract_claims", spec=spec,
                                                 artifact_chunk={"artifact": item, "anchors": list(shown.values())})
            for proposal in draft or ():
                if len(self.graph.claims) >= 24 or not self._bind(proposal, shown):
                    self.rejected += 1
        reviewable = [c for c in self.graph.claims.values() if not c.get("context_truncated")]
        if reviewable:
            # A literal subquote can omit a condition. Let the judge see the
            # same bounded context as extraction, without altering the quote.
            context = {}
            for claim in reviewable:
                key = claim["anchor_id"]
                excerpt = self.graph.anchors[key]["excerpt"][:1200]
                if claim["quote"] != excerpt:
                    context[key] = excerpt
            draft = yield from self.cognition.ask("synthesize_delta", spec=spec, verified_graph={
                **({"quote_context": context} if context else {}),
                "artifacts": list(self.graph.artifacts.values()), "proposals": reviewable,
                "gaps": self.evidence["gaps"], "criteria": self.criteria, "basis": "anchors_only",
                "relations": self.graph.relations, "independence": "unverified",
                "optional_review_field": "When applies=false, mismatch=different_version|different_context|unresolved",
                "optional_effective_period": ("A review may add effective_period only as a literal, unique "
                                              "validity phrase inside that claim's quote. Omit if unknown."),
                "optional_finding_field": {"connection": {
                    "kind": "transfer|combination|bridge", "shared": "mechanism or exact shared bridge phrase",
                    "requires": "C3", "boundary": "C4", "risk": "what could fail, or integration cost"}},
                "connection_rules": ("For transfer and combination, cite applicable supported claims for both "
                                     "a prerequisite and a distinct limitation from the two texts. "
                                     "Transfer mode requires this for independent findings. For bridge, leave "
                                     "requires and boundary empty and quote the bridge phrase on both sides.")})
            if draft:
                self._review(draft)

    def as_dict(self):
        graph = self.graph
        claims = list(graph.claims.values())
        assessed = [c for c in claims if c.get("judged_by")]
        state = ("conflicted" if any(c["conflicts"] for c in claims) else
                 "verified_primary" if any(c["state"] == "verified_primary" for c in claims) else
                 "observed_secondary" if any(c["state"] == "observed_secondary" for c in claims) else
                 "candidate" if graph.anchors or graph.artifacts else "missing")
        return dict(task=task_view(self.spec), frontier=graph.frontier.snapshot(),
                    reads=graph.read_ledger(self.spec), criteria=self.criteria,
                    relations=graph.relations, independence="unverified", contrasts=self.contrasts,
                    pair_checks=[dict(citations=list(pair), result=outcome)
                                 for pair, outcome in self.pair_checks.items()],
                    matrix=list(matrix(self.criteria, graph)) if self.spec.purpose == "compare" else [],
                    distinct_texts=len({a["text_sha256"] for a in graph.artifacts.values()}),
                    cognition=self.cognition.report(), state=state,
                    entailment="per_claim" if assessed else UNVERIFIED,
                    artifacts=list(graph.artifacts.values()), anchors=list(graph.anchors.values()),
                    claims=claims, findings=self.findings, rejected_proposals=self.rejected,
                    missing=list(self.evidence["gaps"]), halt=self.evidence["halt"])
