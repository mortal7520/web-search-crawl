"""Check the scoring protocol with synthetic inputs, never the sealed holdout."""
import json
from hashlib import sha256
from pathlib import Path
import runpy

import pytest

benchmark = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "benchmark_research.py"))
Replay, top_n = benchmark["Replay"], benchmark["top_n"]


def seal(path, obj):
    raw = json.dumps(obj).encode()
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


@pytest.fixture
def bundle(tmp_path):
    root = tmp_path / "snapshots"
    root.mkdir()
    urls = [f"https://example.org/{i}" for i in range(3)]
    files = {}
    for url, state, body in zip(urls, ["restricted", "ok", "ok"], ["", "A", "A and B"], strict=True):
        name = sha256(url.encode()).hexdigest() + ".json"
        files[name] = seal(root / name, dict(url=url, state=state, markdown=body, ms=1))
    files["q01-search.json"] = seal(root / "q01-search.json", dict(
        hits=[{"url": u} for u in urls], search_ms=2, state="usable"))
    files["q01.json"] = seal(root / "q01.json", dict(
        id="q01", budget=2, refs=["ok"], reads=["restricted", "ok", "ok"]))
    question = dict(id="q01", skill=4, query="Question withheld", negative=True,
                    urls=[urls[2]], keys=["A", "B"], rubric="secret rubric")
    questions = seal(tmp_path / "questions.json", dict(base="baseline", items=[question]))
    lock = seal(tmp_path / "manifest.json", dict(base="baseline", questions=questions, files=files))
    return tmp_path, lock


def test_baseline_charges_failure_without_answer_leakage(bundle):
    data = Replay(*bundle).run(top_n)
    totals = data["totals"]
    assert totals["attempts"] == 2 and totals["reference_url_in_pool_cases"] == 1
    assert totals["reference_url_read_cases"] == totals["all_terms_one_page_cases"] == 0
    assert "example.org" not in str(data) and "secret rubric" not in str(data)
    assert data["judgment"] == "ungraded"


def test_loop_only_reads_supplied_snapshots(bundle, monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: pytest.fail("network used in replay"))
    data = Replay(*bundle).run(benchmark["loop"])
    assert data["totals"]["attempts"] == 2
    assert data["judgment"] == "ungraded"


@pytest.mark.parametrize("mode", ["extra", "outside", "duplicate"])
def test_cannot_read_outside_frozen_pool_or_budget(bundle, mode):
    def select(query, hits, budget, read):
        assert all(set(h) == {"url"} for h in hits)
        read(hits[0]["url"])
        read(hits[1]["url"] if mode == "extra" else hits[0]["url"] if mode == "duplicate" else "unknown")
        read(hits[2]["url"])

    with pytest.raises(ValueError):
        Replay(*bundle).run(select)


@pytest.mark.parametrize("file", ["questions.json", "manifest.json", "snapshots/q01-search.json"])
def test_mutation_rejected(bundle, file):
    (bundle[0] / file).write_text("{}", encoding="utf8")
    with pytest.raises(ValueError):
        Replay(*bundle)


def test_controlled_isolates_selection_from_discovery(monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: pytest.fail("network used"))
    cases = benchmark["controlled"](benchmark["loop"])["runs"]
    read = {row["case"] for row in cases if row["read_original"]}
    cited = {row["case"] for row in cases if row["cited_original"]}
    assert {"early", "bait", "cited"} <= read == cited
    assert not {"blocked", "absent"} & cited
    assert next(row["picked"] for row in cases if row["case"] == "blocked") == [1, 2]
    assert next(row["picked"] for row in cases if row["case"] == "uncited") == [1, 2]
    assert all(len(row["picked"]) == 2 for row in cases)
    assert {row["case"] for row in benchmark["controlled"](top_n)["runs"]
            if row["read_original"]} == {"early", "bait", "title_collision"}


@pytest.mark.parametrize("bad", ["over", "invented_read", "unread", "blocked", "blank"])
def test_controlled_rejects_missing_and_fabricated_receipts(bad):
    def cheat(query, hits, budget, read):
        fetched = [read(row["url"]) for row in hits[:budget]]
        if bad == "over":
            read(hits[-1]["url"])
        if bad == "blank":
            return {}
        if bad == "invented_read":
            fetched[-1] = hits[-1]
        return {"citations": [hits[-1]] if bad == "unread" else fetched, "fetched": fetched}

    with pytest.raises(ValueError):
        benchmark["controlled"](cheat)
