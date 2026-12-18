"""Grammar limits generation. The kernel remains responsible for evidence."""
from __future__ import annotations

import json

import pytest

from wsc.gpu.sidecar import VulkanSidecar
from wsc.search.cognition import PURPOSES, SHAPES, response_format, valid
from wsc.surfaces.research import cli_cognition


def result(method):
    envelope = response_format(method, span_ids=("P1", "P2"))
    assert envelope["type"] == "json_schema"
    spec = envelope["json_schema"]
    assert spec["name"] == method
    root = spec["schema"]
    assert root["required"] == ["result"] and root["additionalProperties"] is False
    return root["properties"]["result"]


def test_generation_uses_the_host_contract_without_losing_optional_reviews():
    intent = result("compile_intent")["properties"]
    assert intent["purpose"]["enum"] == list(PURPOSES)
    assert intent["needs"]["maxItems"] == 8
    assert result("propose_leads")["maxItems"] == 8
    claims = result("extract_claims")
    assert claims["maxItems"] == 6
    assert claims["items"]["properties"]["span_id"]["enum"] == ["P1", "P2"]
    assert "quote" not in claims["items"]["properties"]
    assert claims["items"]["properties"]["inferred"] == {"type": "boolean"}
    delta = result("synthesize_delta")["properties"]
    for field, optional in (("reviews", {"effective_period", "mismatch"}), ("findings", {"connection"})):
        row = delta[field]["items"]
        required = SHAPES["synthesize_delta"][field][0].keys()
        assert set(row["required"]) == required
        assert row["properties"].keys() == required | optional
        assert not row["additionalProperties"]
    assert set(delta["findings"]["items"]["properties"]["connection"]["required"]) == {
        "kind", "shared", "requires", "boundary", "risk"}
    # A previous invocation must not be able to alter the next grammar.
    intent["purpose"]["enum"].append("post_message")
    assert "post_message" not in str(result("compile_intent"))
    assert not valid("compile_intent", {"purpose": "locate", "needs": ["term"], "url": "invented"})


def test_local_constraint_roundtrip_and_non_research_calls(monkeypatch):
    client = VulkanSidecar(base_url="http://127.0.0.1:32123")
    requests = []
    text = '{"result":{"purpose":"investigate","needs":["same host"]}}'

    def post(path, data):
        assert path == "/v1/chat/completions"
        requests.append(data)
        return {"choices": [{"message": {"content": text}}]}

    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr("wsc.gpu.get_sidecar", lambda mode, timeout: client)
    monkeypatch.delenv("WSC_GPU_DISABLED", raising=False)
    cog = cli_cognition("local")
    question = "A user value cannot insert a schema or change a channel"
    draft = cog.finish(cog.ask("compile_intent", raw_query=question, context={}))
    assert draft == json.loads(text)["result"] and cog.report()["tiers"] == ["local"]
    fmt = requests[0]["response_format"]
    assert question not in str(fmt) and fmt == response_format("compile_intent")
    assert client.chat_text("non-research") == text
    assert "response_format" not in requests[1]


@pytest.mark.parametrize("reason", ["length", "content_filter", "tool_calls"])
def test_incomplete_response_does_not_validate_even_when_parseable(monkeypatch, reason):
    from wsc.surfaces.research import _Gateway

    partial = '{"result":{"purpose":"locate","needs":[]}}'
    data = {"choices": [{"message": {"content": partial}, "finish_reason": reason}]}
    client = VulkanSidecar(base_url="http://127.0.0.1:32123")
    monkeypatch.setattr(client, "_post", lambda *args: data)
    assert client.chat_text("plain") == partial
    fmt = response_format("compile_intent")
    with pytest.raises(ValueError, match="incomplete_structured_output"):
        client.chat_text("research", response_format=fmt)

    class Response:
        status = 200

        def request(self, *args): pass
        def getresponse(self): return self
        def read(self, n): return json.dumps(data).encode()
        def close(self): pass

    monkeypatch.setattr("http.client.HTTPConnection", lambda *a, **kw: Response())
    gateway = _Gateway("http://127.0.0.1:32123", "local", 1)
    with pytest.raises(ValueError, match="incomplete_structured_output"):
        gateway("research", output=fmt)
    assert gateway.left == 0


@pytest.mark.parametrize("bad", [
    'unfinished {"result":{"purpose":"locate","needs":[]}}',
    '{"result":{"purpose":"new_route","needs":[]}}',
    '{"result":{"purpose":"locate","needs":["extra"],"scope":"external"}}',
    '{"result":{"purpose":"locate","needs":[]}',
])
def test_schema_is_not_authority(monkeypatch, bad):
    client = VulkanSidecar(base_url="http://127.0.0.1:32123")
    attempts = []

    def post(path, data):
        attempts.append(path)
        return {"choices": [{"message": {"content": bad}}]}

    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr("wsc.gpu.get_sidecar", lambda mode, timeout: client)
    monkeypatch.delenv("WSC_GPU_DISABLED", raising=False)
    cog = cli_cognition("local")
    assert cog.finish(cog.ask("compile_intent", raw_query="deploy", context={})) is None
    assert cog.finish(cog.ask("propose_leads", spec={}, evidence_summary={})) is None
    assert cog.report()["tiers"] == ["tier0"] and len(attempts) == 1


def test_select_real_sentence_by_id_without_echoing_private_metadata():
    from wsc.surfaces.research import _JsonProvider

    text = "This feature supports queues. It does not require a broker."
    chunk = {"artifact": {"url": "https://example.org/spec", "archive_ref": "private-ref"},
             "anchors": [{"anchor_id": "A8", "excerpt": text, "start": 55, "end": 55 + len(text)}]}
    response = {"span_id": "P2", "statement": "A broker is optional.",
                "relation": "limits", "inferred": False}

    def complete(prompt, *, output):
        data = json.loads(prompt.split("\n", 1)[1])["data"]
        assert "private-ref" not in prompt and data["passages"]["P2"] == "It does not require a broker."
        fields = output["json_schema"]["schema"]["properties"]["result"]["items"]["properties"]
        assert fields["span_id"]["enum"] == list(data["passages"]) == ["P1", "P2"]
        return {"result": [response]}

    provider = _JsonProvider(complete)
    proposals = provider.extract_claims({}, chunk)
    assert valid("extract_claims", proposals)
    assert proposals[0]["anchor_id"] == "A8" and proposals[0]["quote"] == "It does not require a broker."
    assert "span_id" not in proposals[0] and "entailment" not in proposals[0]
    assert "span_id" in response and "quote" not in response
    for conflict in ({"quote": "forged"}, {"anchor_id": "A9"}, {"span_id": "P3"}):
        bad = _JsonProvider(lambda *a, **kw: {"result": [{**response, **conflict}]})
        with pytest.raises(ValueError):
            bad.extract_claims({}, chunk)


def test_unknown_passage_never_degrades_into_a_quote_and_existing_quotes_stay_literal():
    from wsc.surfaces.research import _JsonProvider

    single = "One indivisible condition."
    chunk = {"artifact": {"url": "https://example.org/spec"},
             "anchors": [{"anchor_id": "A3", "excerpt": single}]}
    raw = {"anchor_id": "A3", "quote": "unrelated", "statement": "A copied claim",
           "relation": "supports", "inferred": False}
    provider = _JsonProvider(lambda *a, **kw: {"result": [raw]})
    # The kernel must see the original bad quote to reject it.
    assert provider.extract_claims({}, chunk) == [raw]
    assert provider.extract_claims({}, {"anchors": []}) == []
