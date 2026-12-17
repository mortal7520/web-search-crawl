"""Surface shared operations as leads only. No new searches or inferred equivalence."""
from __future__ import annotations

import re
from collections import Counter
from itertools import combinations, islice
from urllib.parse import urlsplit

from wsc.kernel.net_guard import scrub_credentials
from wsc.search.qualifications import _BOUND, _CONDITION, _LIMIT, _matches, prose_sentences
from wsc.search.sections import terms, topic_terms

# Require an explicit operation in both passages. Do not match on a noun alone.
_ACTION = re.compile(
    r"\b(?:compare|calculate|compute|verify|measure|randomize|delay|filter|isolate|rotate|"
    r"replicate|sample|combine|partition|compress|encrypt|distribute|monitor|limit|prioritize)s?\b"
    r"|比对|比较|计算|验证|测量|随机化|延迟|过滤|隔离|轮换|复制|采样|合并|分区|压缩|加密|分配|监测|限制", re.I)
_NEGATIVE = re.compile(r"\b(?:not|never|cannot|no|\w+n['’]t|without|avoid)\b|不|未|无须|避免|禁止", re.I)
_WARNING = re.compile(r"\b(?:may|might|can) (?:change|fail|differ|vary)\b|可能(?:变化|改变|失效|失败|不同)", re.I)
_WORD = re.compile(r"\b[a-zA-Z]{5,36}\b|[\u3400-\u9fff]+")
_COMMON = set("these those there their using which should would because before after between during "
              "through other first following different value system change possible about against".split())


def _concepts(text):
    for token in _WORD.findall(text.casefold()):
        if token.isascii():
            if len(token) > 5 and token.endswith("s") and not token.endswith("ss"):
                token = token[:-1]
            if token not in _COMMON and not _ACTION.fullmatch(token):
                yield token
        else:
            for size in range(3, 6):
                for i in range(len(token) - size + 1):
                    term = token[i:i+size]
                    if not _ACTION.search(term) and not re.search("[的了把将与和在对用]", term):
                        yield term


def operation_profile(page, topic, query):
    text = page["markdown"]
    rows = list(islice(prose_sentences(text, topic, minimum=8), 600))
    matches = _matches(topic, rows)
    covered = set().union(*matches)
    if len(covered) < 2:
        return None
    known = set(_concepts(query[:512]))
    count, uses, limits = Counter(), {}, {}
    for (a, b, line), matched in zip(rows, matches, strict=True):
        if re.search(r"https?://|[<>]", line) or scrub_credentials(text[a:b]) != text[a:b]:
            continue
        concepts = set(_concepts(line)) - known
        count.update(concepts)
        point = dict(url=page["url"], start=a, end=b, excerpt=text[a:b])
        explicit = _WARNING.search(line)
        warning = explicit or _NEGATIVE.search(line) or _LIMIT.search(line)
        if warning or _CONDITION.search(line) or _BOUND.search(line):
            for word in concepts:
                if word not in limits or (explicit and not _WARNING.search(limits[word]["excerpt"])):
                    limits[word] = point
        if warning or line.endswith(("?", "？")):
            continue
        for action in islice(_ACTION.finditer(line), 8):
            verb = action[0].casefold().removesuffix("s")
            nearby = line[max(0, action.start()-72):action.end()+72]
            for word in concepts.intersection(_concepts(nearby)):
                key = verb, word
                if key not in uses or len(matched) > uses[key][0]:
                    uses[key] = len(matched), set(terms(line)), point
    return covered, count, uses, limits


def method_link(pages, groups, query, profiles_by_url):
    topic = topic_terms(query) - {"do", "did", "will", "如何", "怎样", "怎么"}
    if len(topic) < 3 or len(groups) < 2:
        return None
    profiles = []
    for group in groups[:8]:
        page = pages[group["citations"][0]-1]
        if (page.get("meta") or {}).get("final_url") != page["url"]:
            continue
        host = (urlsplit(page["url"]).hostname or "").removeprefix("www.")
        profile = profiles_by_url.get(page["url"]) or operation_profile(page, topic, query)
        if host and profile:
            profiles.append((host, *profile))
    best, result = (), None
    for (h, left, freq, uses, limits), (k, right, other, actions, bounds) in combinations(profiles, 2):
        if h == k or len(left | right) < 3:
            continue
        for key in sorted(uses.keys() & actions.keys()):
            verb, word = key
            n, tokens, p = uses[key]
            m, words, q = actions[key]
            # A copied passage does not show another application. Require
            # both sources to discuss the concept beyond a single sentence.
            support = min(freq[word], other[word])
            if support < 2 or n + m == 0 or len(tokens & words) >= .75 * min(len(tokens), len(words)):
                continue
            caveats = [d[word] for d in (limits, bounds) if word in d and d[word] not in (p, q)]
            score = (min(support, 10), n + m, len(caveats), len(word))
            if score > best:
                best = score
                result = dict(terms=[verb, word], passages=[p, q], limits=caveats,
                              basis="shared_words_and_action", applicability="unverified")
    return result
