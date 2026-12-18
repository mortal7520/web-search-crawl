"""Bounded JSON proposals. Adapters cannot mutate the task or network permissions."""
from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Protocol, TypedDict

from wsc.kernel.net_guard import scrub_credentials
from wsc.search.sections import pdf_reading

PURPOSES = ("locate", "compare", "investigate", "counterexample", "transfer", "discover")
UNVERIFIED = "unverified_without_model"


class TaskSpecDraft(TypedDict):
    purpose: str
    needs: list[str]


class TypedLead(TypedDict):
    lead_id: str
    reason: str


class ProposedClaim(TypedDict):
    anchor_id: str
    quote: str
    statement: str
    relation: str
    inferred: bool


class DeliveryDraft(TypedDict):
    reviews: list[dict]
    findings: list[dict]


class CognitiveProvider(Protocol):
    def compile_intent(self, raw_query: str, context: dict) -> TaskSpecDraft: ...
    def propose_leads(self, spec: dict, evidence_summary: dict) -> list[TypedLead]: ...
    def extract_claims(self, spec: dict, artifact_chunk: dict) -> list[ProposedClaim]: ...
    def synthesize_delta(self, spec: dict, verified_graph: dict) -> DeliveryDraft: ...


# Hosted proposals and model adapters share these fields. Only the source
# verifier can bind a suggestion to the actual text.
SHAPES = {
    "compile_intent": {"purpose": "|".join(PURPOSES), "needs": ["criterion"]},
    "propose_leads": [{"lead_id": "L1", "reason": "gap this existing lead could resolve"}],
    "extract_claims": [{"anchor_id": "A1", "quote": "literal continuous substring",
                        "statement": "specific claim", "relation": "supports|limits|contradicts|unknown",
                        "inferred": False}],
    "synthesize_delta": {"reviews": [{"claim_id": "C1", "entailment": "supported|contradicted|unknown",
                                       "applies": True, "reason": "grounded explanation"}],
                         "findings": [{"kind": "original_detail|independent_delta", "main": "C1",
                                       "additional": "C2", "before": "choice without the additional passage",
                                       "changes_decision": "different choice and concrete reason",
                                       "independence": "why distinct observations, required for independent_delta"}]},
}


# Both text adapters get the same shape as the host. This only constrains
# decoding. A response still passes valid(), scope checks and anchor binding.
_LIST_LIMITS = {"needs": 8, "propose_leads": 8, "extract_claims": 6, "reviews": 24, "findings": 6}
_OPTIONAL = {
    "reviews": {"mismatch": "different_version|different_context|unresolved", "effective_period": ""},
    "findings": {"connection": {"kind": "transfer|bridge|combination", "shared": "",
                                "requires": "", "boundary": "", "risk": ""}},
}


def response_format(method: str, *, span_ids=()) -> dict:
    """Derive a decoding constraint from static protocol fields, never from page text."""
    def shape(value, name):
        if isinstance(value, list):
            return dict(type="array", items=shape(value[0], name), maxItems=_LIST_LIMITS[name])
        if isinstance(value, dict):
            fields = {**value, **_OPTIONAL.get(name, {})}
            return dict(type="object", additionalProperties=False, required=list(value),
                        properties={k: shape(v, k) for k, v in fields.items()})
        if isinstance(value, bool):
            return {"type": "boolean"}
        if "|" in value:
            return {"type": "string", "enum": value.split("|")}
        return {"type": "string"}

    result = shape(SHAPES[method], method)
    if method == "extract_claims":
        # The text adapters select a bounded, locally enumerated passage.
        # They cannot invent a quote or assign another page to its coordinates.
        if not span_ids:
            raise ValueError("passages_required")
        fields = result["items"]["properties"]
        fields.pop("quote")
        fields.pop("anchor_id")
        fields = {"span_id": {"type": "string", "enum": list(span_ids)}, **fields}
        result["items"].update(properties=fields, required=list(fields))
    output = dict(type="object", additionalProperties=False, required=["result"],
                  properties={"result": result})
    return {"type": "json_schema", "json_schema": {"name": method, "schema": output}}


def text(value: object, cap=480) -> bool:
    return (type(value) is str and 0 < len(value) <= cap and bool(value.strip())
            and all(c.isprintable() or c in "\n\t\r" for c in value)
            and scrub_credentials(value) == value)


def _rows(value, cap, keys, optional=()):
    return (type(value) is list and len(value) <= cap
            and all(type(row) is dict and keys <= row.keys() <= keys | set(optional) for row in value))


def _connection(row):
    return (type(row) is dict and row.keys() == {"kind", "shared", "requires", "boundary", "risk"}
            and row["kind"] in ("transfer", "bridge", "combination")
            and text(row["shared"], 240) and text(row["risk"])
            and all(row[key] == "" or text(row[key], 12) for key in ("requires", "boundary")))


def valid(method, value, *, pdf_ids=()) -> bool:
    if method == "compile_intent":
        return (type(value) is dict and value.keys() == SHAPES[method].keys()
                and value["purpose"] in PURPOSES and type(value["needs"]) is list
                and len(value["needs"]) <= _LIST_LIMITS["needs"] and all(text(n, 160) for n in value["needs"]))
    if method == "propose_leads":
        return (_rows(value, _LIST_LIMITS[method], SHAPES[method][0].keys()) and all(
            text(v["lead_id"], 12) and text(v["reason"], 240) for v in value))
    if method == "extract_claims":
        return (_rows(value, _LIST_LIMITS[method], SHAPES[method][0].keys()) and all(
            text(v["anchor_id"], 12) and type(v["quote"]) is str and len(v["quote"]) <= 1200
            and text(pdf_reading(v["quote"])[0] if v["anchor_id"] in pdf_ids else v["quote"], 1200)
            and text(v["statement"])
            and v["relation"] in ("supports", "limits", "contradicts", "unknown")
            and type(v["inferred"]) is bool for v in value))
    if method != "synthesize_delta" or type(value) is not dict or value.keys() != SHAPES[method].keys():
        return False
    return (_rows(value["reviews"], _LIST_LIMITS["reviews"], SHAPES[method]["reviews"][0].keys(), _OPTIONAL["reviews"])
            and _rows(value["findings"], _LIST_LIMITS["findings"], SHAPES[method]["findings"][0].keys(), _OPTIONAL["findings"])
            and all(text(r["claim_id"], 12) and type(r["applies"]) is bool
                    and ("effective_period" not in r or text(r["effective_period"], 160))
                    and ("mismatch" not in r or (not r["applies"]
                         and r["mismatch"] in ("different_version", "different_context", "unresolved")))
                    and r["entailment"] in ("supported", "contradicted", "unknown")
                    and text(r["reason"]) for r in value["reviews"])
            and all(r["kind"] in ("original_detail", "independent_delta")
                    and text(r["main"], 12) and text(r["additional"], 12)
                    and text(r["before"]) and text(r["changes_decision"])
                    and ("connection" not in r or _connection(r["connection"]))
                    and (r["independence"] == "" or text(r["independence"])) for r in value["findings"]))


@dataclass(slots=True)
class Cognition:
    """One provider policy per run. Same message exchange in CLI and MCP."""
    providers: tuple[tuple[str, CognitiveProvider], ...] = ()
    hosted: bool = False
    log: list[dict] = field(default_factory=list)
    disabled: set[str] = field(default_factory=set)
    calls: int = 0
    call_limit: int = 24

    def finish(self, runner):
        if self.hosted:
            raise ValueError("interactive_provider_requires_steps")
        try:
            next(runner)
        except StopIteration as done:
            return done.value
        raise RuntimeError("unexpected_host_request")

    def ask(self, method: str, **args):
        def record(tier, state):
            self.log.append(dict(method=method, tier=tier, state=state))

        pdf_ids = tuple(a["anchor_id"] for a in args.get("artifact_chunk", {}).get("anchors", ())
                        if a.get("locator", {}).get("kind") == "pdf_text")
        if self.hosted and self.calls < self.call_limit:
            self.calls += 1
            incoming = yield deepcopy({"method": method, "arguments": args, "expected": SHAPES[method]})
            if valid(method, incoming, pdf_ids=pdf_ids):
                record("host", "accepted")
                return deepcopy(incoming)
            record("host", "skipped" if incoming is None else "invalid")
        for tier, provider in self.providers:
            if tier in self.disabled or self.calls >= self.call_limit:
                continue
            self.calls += 1
            try:
                # No provider gets references into the mutable ledger.
                answer = getattr(provider, method)(**json.loads(json.dumps(args)))
                if valid(method, answer, pdf_ids=pdf_ids):
                    record(tier, "accepted")
                    return deepcopy(answer)
                record(tier, "invalid")
            except Exception:
                record(tier, "unavailable")
            self.disabled.add(tier)
        record("tier0", "budget" if self.calls >= self.call_limit else "deterministic")
        return None

    def report(self):
        tiers = list(dict.fromkeys(row["tier"] for row in self.log
                                   if row["state"] == "accepted" or row["tier"] == "tier0"))
        return dict(tiers=tiers or ["tier0"], calls=self.calls, limit=self.call_limit, steps=self.log)
