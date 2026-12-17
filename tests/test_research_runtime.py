"""Offline end-to-end examples. Run with python -m pytest tests/test_research_runtime.py."""
import pytest

from wsc.search.brief import render_brief
from wsc.search.delivery import deliver
from wsc.search.observation import Observation
from wsc.search.planning import ResearchPlan, ResearchRequest
from wsc.search.runtime import ResearchRun


@pytest.mark.parametrize("first_ok, ceiling, expected", [
    (True, 2, "text_located"),
    (False, 2, "text_located"),
    (False, 1, "total_read_limit"),
])
def test_one_spine(first_ok, ceiling, expected):
    question = "quartz"
    site = "lab.example"
    urls = ["https://lab.example/notice", "https://lab.example/report"]
    phrase = "sealed quartz sample"
    req = ResearchRequest(question, "web", "", (site,), limit=3, rounds=3, budget=1, timeout=5,
                          terms=(phrase,), required_text=(phrase,), read_ceiling=ceiling)
    run = ResearchRun(ResearchPlan(req, Observation(question)))
    attempts = []

    def discover(plan, step, *, fresh):
        assert plan is run.plan
        assert step.sites == (site,)
        return {"ok": True, "results": [{"url": url, "source": "example"}
                                         for url in ["https://lab.example.invalid/outside", *urls]]}

    def read(url, timeout, sites, *args, **kwargs):
        assert sites == (site,)
        attempts.append(url)
        if not first_ok and url == urls[0]:
            return {"url": url, "status": 404, "markdown": "", "error": "not_found"}
        return {"url": url, "status": 200, "markdown": "The sealed quartz sample survived."}

    halt = run.execute(discover, read)
    result = deliver(run, halt)
    brief = render_brief(result)
    assessment = result["evidence"]["assessment"]
    print(f"\n{attempts} -> {halt}\n{brief}")
    assert halt == expected
    assert attempts == urls[:1 if first_ok else ceiling]
    assert assessment["reads"] == len(attempts) == len(result["rounds"])
    assert assessment["failed_reads"] == int(not first_ok)
    if expected == "text_located":
        assert assessment["supported_by"] == [attempts[-1]]
        assert attempts[-1] in brief and phrase in brief
    else:
        assert not assessment["supported_by"] and not result["citations"]
        assert urls[-1] not in attempts
        assert result["failed_fetches"][0]["status"] == 404
