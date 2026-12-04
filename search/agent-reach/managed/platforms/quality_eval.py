"""Offline, hashed synthetic quality corpus; never downloads or installs code.

The optional baseline executes only the explicitly requested LOCAL Git version
of this repository's content.py. F1 is a token-bag metric, not structure/truth.
"""

import argparse
from collections import Counter, defaultdict
import hashlib
from html.parser import HTMLParser
import json
import math
from pathlib import Path
import re
import statistics
import subprocess
import time
import types
from urllib.parse import urlsplit

import content


EVALUATOR_VERSION = "quality-eval/1"
TOKENIZER_VERSION = "latin_words+cjk_codepoints/1"
FIXTURES = Path(__file__).parent / "fixtures" / "quality"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def gold_digest(gold):
    return digest(json.dumps(gold, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


class _InputText(HTMLParser):
    """Audit marker presence against decoded input, independent of extract_html."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ignored = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template"}:
            self.ignored += 1
        elif tag in {"p", "div", "br", "tr", "td", "th", "li", "h1", "h2", "h3", "section"} and not self.ignored:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "template"}:
            self.ignored = max(0, self.ignored - 1)
        elif tag in {"p", "div", "tr", "td", "th", "li", "h1", "h2", "h3", "section"} and not self.ignored:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)


def load_corpus(directory=FIXTURES):
    directory = Path(directory)
    manifest_raw = (directory / "manifest.json").read_bytes()
    manifest = json.loads(manifest_raw)
    if manifest.get("schema") != "agent-reach.quality-corpus/1":
        raise ValueError("Unsupported corpus schema")
    if manifest.get("tokenizer_version") != TOKENIZER_VERSION:
        raise ValueError("Tokenizer and corpus disagree")
    fixtures, ids, seen_inputs, seen_golds, domains = [], set(), {}, {}, {}
    entries = manifest.get("fixtures", [])
    if not 1 <= len(entries) <= 200:
        raise ValueError("Invalid corpus size")
    for entry in entries:
        name = entry["file"]
        if not re.fullmatch(r"[a-z0-9_-]+\.json", name) or name == "manifest.json":
            raise ValueError("Unsafe fixture path")
        path = directory / name
        if path.is_symlink() or path.stat().st_size > 256 * 1024:
            raise ValueError("Fixture symlink/size rejected")
        raw = path.read_bytes()
        if digest(raw) != entry["file_sha256"]:
            raise ValueError("Fixture bytes changed: " + name)
        fixture = json.loads(raw)
        html, gold = fixture["html"], fixture["gold"]
        if digest(html.encode()) != entry["html_sha256"] or gold_digest(gold) != entry["gold_sha256"]:
            raise ValueError("Input/gold hash changed: " + name)
        if fixture["id"] != entry["id"] or fixture["split"] != entry["split"]:
            raise ValueError("Fixture identity changed")
        if fixture["id"] in ids or fixture["split"] not in {"dev", "holdout"}:
            raise ValueError("Duplicate identity/invalid split")
        ids.add(fixture["id"])
        if not isinstance(gold.get("text"), str):
            raise ValueError("Missing gold text")
        if any(s not in gold["text"] for s in gold.get("with", [])):
            raise ValueError("Required marker absent from gold")
        if any(s in gold["text"] for s in gold.get("without", [])):
            raise ValueError("Noise marker present in gold")
        audit = _InputText()
        audit.feed(html)
        audit.close()
        source_text = "".join(audit.parts)
        normalize = lambda s: re.sub(r"\s+", " ", s).strip()
        if any(normalize(s) not in normalize(source_text) for s in gold.get("with", [])):
            raise ValueError("Required gold marker absent from HTML input")
        for key, mapping in ((entry["html_sha256"], seen_inputs), (gold_digest({"text": gold["text"]}), seen_golds), (urlsplit(fixture["url"]).hostname, domains)):
            if key in mapping and mapping[key] != fixture["split"]:
                raise ValueError("Cross-split input/gold/domain leakage")
            mapping[key] = fixture["split"]
        fixtures.append(fixture)
    if {f["split"] for f in fixtures} != {"dev", "holdout"}:
        raise ValueError("A separate holdout split is required")
    return manifest, fixtures, digest(manifest_raw)


def token_f1(predicted, reference):
    # CJK is counted per codepoint; this is explicitly not WCXB's tokenizer.
    pattern = r"[\u3400-\u9fff]|[a-zA-Z0-9_]+|[^\W\d_\u3400-\u9fff]+"
    pred = Counter(re.findall(pattern, predicted.casefold()))
    ref = Counter(re.findall(pattern, reference.casefold()))
    if not pred or not ref:
        score = float(not pred and not ref)
        return {"precision": score, "recall": score, "f1": score}
    common = sum((pred & ref).values())
    p, r = common / sum(pred.values()), common / sum(ref.values())
    return {"precision": p, "recall": r, "f1": 2 * p * r / (p + r) if p + r else 0.0}


def score(result, gold):
    text = result.get("text", "")
    metrics = token_f1(text, gold["text"])
    required, noise = gold.get("with", []), gold.get("without", [])
    metrics.update(coverage=sum(s in text for s in required) / len(required) if required else 1.0,
                   noise=sum(s in text for s in noise) / len(noise) if noise else 0.0,
                   text_exact=text == gold["text"])
    checks = {}
    if "codes" in gold:
        checks["code_whitespace"] = all(code in text for code in gold["codes"])
        checks["code_blocks"] = [b["text"] for b in result.get("blocks", []) if b["type"] == "code"] == gold["codes"]
    if "tables" in gold:
        actual = [b["table"] for b in result.get("blocks", []) if b["type"] == "table"]
        checks["table_grid"] = [t["grid"] for t in actual] == [t["grid"] for t in gold["tables"]]
        checks["table_cells"] = len(actual) == len(gold["tables"]) and all(
            len(a["cells"]) == len(g["cells"]) and all(all(cell.get(k) == v for k, v in expected.items()) for cell, expected in zip(a["cells"], g["cells"]))
            for a, g in zip(actual, gold["tables"]))
    if "links" in gold:
        anchors = [a for b in result.get("blocks", []) for a in b.get("links", [])]
        checks["inline_link_ranges"] = [{"url": a["url"], "text": a["text"]} for a in anchors] == gold["links"] and all(text[a["char_start"]:a["char_end"]] == a["text"] for a in anchors)
    if "sections" in gold:
        checks["sections"] = [s["title"] for s in result.get("sections", [])] == gold["sections"]
    for key, value in gold.get("metadata", {}).items():
        checks["metadata:" + key] = result.get(key) == value
    if "published_precision" in gold:
        checks["published_precision"] = result.get("extraction", {}).get("published_precision") == gold["published_precision"]
    if "conflict_fields" in gold:
        checks["metadata_conflicts"] = set(gold["conflict_fields"]) <= set(result.get("extraction", {}).get("metadata_conflicts", {}))
    if result.get("blocks") is not None:
        checks["block_ranges"] = all(0 <= b["char_start"] <= b["char_end"] <= len(text) and text[b["char_start"]:b["char_end"]] == b["text"] for b in result["blocks"])
        checks["unverified"] = result["extraction"].get("metadata_verified") is False
    metrics["checks"] = checks
    return metrics


def local_git_baseline(ref, repo=None):
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", ref):
        raise ValueError("Baseline must be a local hexadecimal commit ID")
    repo = Path(repo) if repo else Path(__file__).resolve().parents[2]
    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, timeout=10).stdout
    commit = git("rev-parse", "--verify", ref + "^{commit}").decode().strip()
    # New snapshots package the implementation natively; older trusted local
    # snapshots retain the pre-merge location. Never execute a compatibility shim
    # as the baseline, since that would import the current extractor instead.
    prefix = git("rev-parse", "--show-prefix").decode().strip()
    native_path = "agent_reach/reading/content.py"
    legacy_path = "managed/platforms/content.py"
    paths = git("ls-tree", "-r", "--name-only", commit, "--", native_path, legacy_path).decode().splitlines()
    baseline_path = native_path if native_path in paths else legacy_path
    source = git("show", commit + ":" + prefix + baseline_path)
    if len(source) > content.MAX_HTML_BYTES:
        raise ValueError("Baseline module size rejected")
    module = types.ModuleType("local_content_baseline")
    module.__file__ = "git:" + commit + ":" + baseline_path
    exec(compile(source, module.__file__, "exec"), module.__dict__)
    return module.extract_html, {"commit": commit, "content_source_sha256": digest(source), "execution": "trusted_local_git_snapshot"}


def evaluate(extractor, fixtures, repeat=3):
    if not isinstance(repeat, int) or not 1 <= repeat <= 20:
        raise ValueError("repeat must be 1..20")
    pages, groups = [], defaultdict(list)
    for fixture in fixtures:
        durations, result, error = [], None, None
        try:
            for _ in range(repeat):
                start = time.perf_counter()
                observed = extractor(fixture["html"], fixture["url"])
                durations.append((time.perf_counter() - start) * 1000)
                if result is not None and observed != result:
                    raise ValueError("Non-deterministic extractor result")
                result = observed
            metrics = score(result, fixture["gold"])
        except Exception as exc:
            # Failed pages remain in denominators; no optimistic dropping.
            error = type(exc).__name__
            metrics = {"precision": 0.0, "recall": 0.0, "f1": 0.0, "coverage": 0.0, "noise": 1.0, "text_exact": False, "checks": {"extraction_succeeded": False}}
        page = {"id": fixture["id"], "split": fixture["split"], "page_type": fixture["page_type"], "metrics": metrics,
                "parse_ms_median": statistics.median(durations) if durations else None,
                "error": error, "content_kind": fixture.get("content_kind", "body")}
        pages.append(page)
        groups[(fixture["split"], fixture["page_type"])].append(page)
    summaries = []
    for (split, page_type), items in sorted(groups.items()):
        summaries.append({"split": split, "page_type": page_type, "count": len(items),
                          **{k: statistics.mean(p["metrics"][k] for p in items) for k in ("precision", "recall", "f1", "coverage", "noise")}})
    times = sorted(p["parse_ms_median"] for p in pages if p["parse_ms_median"] is not None)
    return {"pages": pages, "by_type": summaries, "count": len(pages), "failures": sum(p["error"] is not None for p in pages),
            "macro_type_f1": statistics.mean(s["f1"] for s in summaries) if summaries else None,
            "performance": {"scope": "synthetic_html_parse_only", "repeats_per_page": repeat,
                            "page_median_ms_p50": statistics.median(times) if times else None,
                            "page_median_ms_p95": times[math.ceil(len(times) * .95) - 1] if times else None}}


def gate(report, manifest, baseline=None):
    failures = []
    floors = manifest.get("gate", {}).get("f1_floors", {})
    if not floors:
        failures.append("missing_measured_floors")
    for summary in report["by_type"]:
        key = summary["split"] + ":" + summary["page_type"]
        if key not in floors or summary["f1"] + 1e-12 < floors[key]:
            failures.append("f1_floor:" + key)
    base = {p["id"]: p for p in baseline["pages"]} if baseline else {}
    for page in report["pages"]:
        m = page["metrics"]
        if m["coverage"] < 1 or m["noise"] > 0 or page["error"]:
            failures.append("coverage_noise:" + page["id"])
        failures.extend(page["id"] + ":" + k for k, passed in m["checks"].items() if not passed)
        if page["id"] in base and m["f1"] + 1e-12 < base[page["id"]]["metrics"]["f1"]:
            failures.append("baseline_f1_regression:" + page["id"])
    return {"passed": not failures, "failures": failures}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("dev", "holdout", "all"), default="all")
    parser.add_argument("--baseline-ref", help="Explicit local Git snapshot, e.g. d316efa; no fetch")
    parser.add_argument("--baseline-repo", type=Path, help="Local checkout containing the requested historical ref")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--gate", action="store_true")
    args = parser.parse_args(argv)
    manifest, fixtures, manifest_hash = load_corpus()
    selected = [f for f in fixtures if args.split == "all" or f["split"] == args.split]
    current = evaluate(content.extract_html, selected, args.repeat)
    result = {"evaluator_version": EVALUATOR_VERSION, "tokenizer_version": TOKENIZER_VERSION,
              "manifest_sha256": manifest_hash, "corpus_version": manifest["version"],
              "current": current, "content_source_sha256": digest(Path(content.__file__).read_bytes()),
              "parser_version": content.PARSER_VERSION,
              "limitations": ["synthetic corpus, not web-wide quality", "F1 ignores structure/order/whitespace", "holdout is synthetic, not an independently audited blind set", "no network or browser performance measured"]}
    baseline = None
    if args.baseline_ref:
        extractor, identity = local_git_baseline(args.baseline_ref, args.baseline_repo)
        baseline = evaluate(extractor, selected, args.repeat)
        result["baseline"] = dict(baseline, **identity)
    if args.gate:
        result["gate"] = gate(current, manifest, baseline)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return int(args.gate and not result["gate"]["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
