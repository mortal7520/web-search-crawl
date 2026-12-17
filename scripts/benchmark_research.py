"""Offline retrieval diagnostics. No question, reference or body is printed.

Use an independently sealed local capture. Freeze a digest outside that folder.
Nothing in this script judges truth, originality, or decision value.
"""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
from threading import Lock
from typing import Callable


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid or changed evaluation bundle")


def digest(raw: bytes) -> str:
    return sha256(raw).hexdigest()


def verified(path: Path, expected: str):
    require(not path.is_symlink() and path.is_file())
    raw = path.read_bytes()
    require(digest(raw) == expected)
    return json.loads(raw)


class Replay:
    """Keep answer files out of the candidate set; only reveal requested pages."""

    def __init__(self, directory: Path, manifest_sha256: str):
        self.root = directory.resolve()
        index = verified(self.root / "manifest.json", manifest_sha256)
        paper = verified(self.root / "questions.json", index["questions"])
        require(paper["base"] == index["base"])
        self.base = paper["base"]
        self.cases = paper["items"]
        require(len({c["id"] for c in self.cases}) == len(self.cases) > 0)
        self.files = index["files"]
        for name in self.files:
            require(re.fullmatch(r"(?:q[0-9]{2,4}(?:-search)?|[0-9a-f]{64})\.json", name) is not None)
            self.load(name)

    def load(self, name: str):
        require(name in self.files)
        return verified(self.root / "snapshots" / name, self.files[name])

    def page(self, url: str):
        row = self.load(digest(url.encode()) + ".json")
        require(row["url"] == url)
        return row

    def run(self, select: Callable) -> dict:
        totals = Counter()
        channels = Counter()
        references = Counter()
        outcomes = Counter()
        coverage = Counter()
        for item in self.cases:
            key = item["id"]
            card = self.load(key + ".json")
            search = self.load(key + "-search.json")
            hits = search["hits"]
            budget = card["budget"]
            require(card["id"] == key and type(budget) is int and 0 <= budget <= 2 and len(hits) <= 5)
            pool = {h["url"] for h in hits}
            require(len(pool) == len(hits))
            pages = []
            visited = set()
            lock = Lock()

            def read(url):
                with lock:
                    require(url in pool and url not in visited and len(pages) < budget)
                    visited.add(url)
                    page = self.page(url)
                    pages.append(page)
                return dict(page)

            select(item["query"], hits, budget, read)
            # Only the scorer can see the suggested references and literals.
            urls = set(item["urls"])
            require(len(card["refs"]) == len(item["urls"]) and len(card["reads"]) == len(hits))
            references.update(card["refs"])
            channels[search["state"]] += 1
            coverage[str(item["skill"])] += 1
            totals["questions"] += 1
            totals["negative_cases"] += int(item["negative"])
            totals["candidate_cases"] += bool(hits)
            totals["candidate_count"] += len(hits)
            totals["reference_readable_cases"] += "ok" in card["refs"]
            totals["all_references_readable_cases"] += bool(urls) and all(x == "ok" for x in card["refs"])
            totals["reference_url_in_pool_cases"] += bool(pool & urls)
            totals["search_ms"] += search["search_ms"]
            totals["read_budget"] += budget
            totals["attempts"] += len(pages)
            totals["read_ms"] += sum(p["ms"] for p in pages)
            outcomes.update(p["state"] for p in pages)
            readable = [p for p in pages if p["state"] == "ok" and p["markdown"].strip()]
            totals["readable_cases"] += bool(readable)
            totals["truncated_pages"] += sum(bool(p.get("truncated")) for p in readable)
            totals["reference_url_read_cases"] += any(p["url"] in urls for p in readable)
            terms = item["keys"]
            require(0 < len(terms) <= 3 and all(isinstance(t, str) and t.strip() for t in terms))
            totals["all_terms_one_page_cases"] += any(
                all(t.casefold() in p["markdown"].casefold() for t in terms) for p in readable)
        return {"capture_base": self.base, "arm": select.__name__, "coverage": dict(coverage),
                "totals": dict(totals), "search": dict(channels), "reads": dict(outcomes),
                "reference_checks": dict(references), "judgment": "ungraded"}


def top_n(query, hits, budget, read):
    for row in hits[:budget]:
        read(row["url"])


def loop(query, hits, budget, read):
    """Evaluate selection with real planning, no network, directory lookup or history."""
    from wsc.search.delivery import deliver
    from wsc.search.observation import Observation
    from wsc.search.planning import ResearchPlan, ResearchRequest
    from wsc.search.runtime import ResearchRun

    req = ResearchRequest(query, "web", "", (), 5, 1, budget, 15, read_ceiling=budget)
    run = ResearchRun(ResearchPlan(req, Observation(query), allow_directory=False))

    def discover(*args, **kwargs):
        return {"ok": bool(hits), "results": hits, "sources": ["capture"]}

    def fetch(url, *args, **kwargs):
        page = read(url)
        return {**page, "meta": {"final_url": url}, "engine": "snapshot",
                "error": "" if page["state"] == "ok" else page["state"]}

    result = deliver(run, run.execute(discover, fetch))
    require(len(result["fetched"]) <= budget)
    return result


def controlled(select: Callable) -> dict:
    """A public, deterministic pool. No answer keys in hits. Score access only."""
    urls = [f"https://publisher.example/{name}" for name in ("index", "paper", "note", "archive")]
    query = "estuary salinity seasonal uncertainty"
    runs = []
    for case, rank in (("early", 1), ("bait", 2), ("cited", 4), ("uncited", 4), ("blocked", 2),
                       ("unknown", 3), ("absent", 0), ("title_collision", 2)):
        hits = [{"url": url, "title": title, "source": "fixture"} for url, title in zip(
            urls, ("Estuary salinity", "Seasonal records", "Unrelated", "Archived newsletter"), strict=True)]
        if case == "title_collision":
            hits[-1]["title"] = query
        elif case not in {"cited", "uncited"}:
            hits[-1]["snippet"] = query
        original = urls[rank - 1] if rank else ""
        pages = {u: dict(url=u, status=200, state="ok", markdown="An estuary salinity bulletin, edition 1.")
                 for u in urls}
        if original:
            pages[original]["markdown"] = "Edition 2: estuary salinity seasonal uncertainty was remeasured."
        if case == "cited":
            pages[urls[0]]["links"] = [original]
        if case == "blocked":
            pages[original].update(status=403, state="restricted", markdown="")
        attempts = []

        def read(url):
            require(url in pages and url not in attempts and len(attempts) < 2)
            attempts.append(url)
            return dict(pages[url])

        result = select(query, hits, 2, read)
        cited = set()
        if result is not None:
            require(isinstance(result, dict) and "citations" in result and "fetched" in result)
            require(sorted(p["url"] for p in result["fetched"]) == sorted(attempts))
            cited = {row["url"] for row in result["citations"]}
        require(cited <= {u for u in attempts if pages[u]["state"] == "ok"})
        runs.append(dict(case=case, picked=sorted(urls.index(u) + 1 for u in attempts),
                         read_original=original in attempts and pages[original]["state"] == "ok",
                         cited_original=original in cited if result is not None else None))
    return {"arm": select.__name__, "runs": runs, "judgment": "selection_only"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?")
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--controlled", action="store_true", help="Run only the built-in synthetic pool")
    parser.add_argument("--arm", choices=("top", "loop"), default="top")
    args = parser.parse_args()
    select = top_n if args.arm == "top" else loop
    if args.controlled:
        if args.directory or args.manifest_sha256:
            parser.error("do not mix controlled and frozen inputs")
        print(json.dumps(controlled(select), sort_keys=True))
        return
    if not args.directory or not args.manifest_sha256:
        parser.error("directory and --manifest-sha256 are required for frozen inputs")
    try:
        report = Replay(args.directory, args.manifest_sha256).run(select)
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        parser.error("cannot verify frozen inputs or replay contract")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
