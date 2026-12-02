"""Two-stage URL canonicalization and MinHash-LSH / SimHash near-duplicate clustering."""

from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_STRIP_PARAMS = frozenset({
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "ref", "ref_src",
    "spm", "spm_id_from", "vd_source", "from", "isappinstalled", "xsec_token", "xsec_source",
})
_HIGH_AUTHORITY_SUFFIXES = (".gov", ".edu", ".ac.uk", ".org")
_PRIMARY_HOSTS = frozenset({
    "github.com", "raw.githubusercontent.com", "arxiv.org", "docs.python.org",
    "pypi.org", "npmjs.com", "huggingface.co", "ietf.org", "rfc-editor.org",
    "w3.org", "developer.mozilla.org", "openai.com", "anthropic.com",
    "modelcontextprotocol.io", "opentelemetry.io", "playwright.dev", "lancedb.com", "qdrant.tech",
})
_LOW_PRIORITY_DOMAINS = frozenset({
    "pinterest.com", "quora.com", "ehow.com", "wikihow.com",
})


def canonical_url_key(url: str) -> str:
    """Normalize public URL by removing tracking parameters, fragments, www./m. prefixes."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        p = urlsplit(raw)
        if not p.hostname:
            return raw
        host = p.hostname.lower()
        for pref in ("www.", "m.", "mobile."):
            if host.startswith(pref) and len(host) > len(pref) + 3:
                host = host[len(pref) :]
                break
        q = [
            (k, v)
            for k, v in parse_qsl(p.query, keep_blank_values=True)
            if not k.lower().startswith("utm_") and k.lower() not in _STRIP_PARAMS
        ]
        path = p.path.rstrip("/") or "/"
        scheme = "https" if p.scheme.lower() in {"http", "https"} else p.scheme.lower()
        return urlunsplit((scheme, host, path, urlencode(sorted(q)), ""))
    except Exception:
        return raw


def _shingle_tokens(text: str, k: int = 3) -> list[str]:
    s = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if not s:
        return []
    words = re.findall(r"[a-z0-9_]{2,}", s)
    cjk = [ch for ch in s if "\u4e00" <= ch <= "\u9fff"]
    toks = list(words)
    if len(cjk) >= 2:
        toks.extend(cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1))
    elif cjk:
        toks.extend(cjk)
    if len(toks) >= k:
        toks.extend(" ".join(toks[i : i + k]) for i in range(len(toks) - k + 1))
    return toks or [s[:64]]


try:
    import xxhash as _xxhash
except Exception:
    _xxhash = None  # type: ignore[assignment]

_BYTE_BIT_WEIGHTS: tuple[tuple[int, ...], ...] = tuple(
    tuple(1 if ((b >> bit) & 1) else -1 for bit in range(8)) for b in range(256)
)


def simhash64(text: str) -> int:
    """Compute 64-bit deterministic CJK-aware SimHash integer accelerated via XXH3."""
    toks = _shingle_tokens(text, k=2)
    if not toks:
        return 0
    counts: dict[str, int] = {}
    for tok in toks[:2048]:
        counts[tok] = counts.get(tok, 0) + 1
    byte_hist = [[0] * 256 for _ in range(8)]
    if _xxhash is not None:
        fn = _xxhash.xxh3_64_intdigest
        for tok, w in counts.items():
            h = fn(tok.encode("utf-8"))
            byte_hist[0][h & 0xFF] += w
            byte_hist[1][(h >> 8) & 0xFF] += w
            byte_hist[2][(h >> 16) & 0xFF] += w
            byte_hist[3][(h >> 24) & 0xFF] += w
            byte_hist[4][(h >> 32) & 0xFF] += w
            byte_hist[5][(h >> 40) & 0xFF] += w
            byte_hist[6][(h >> 48) & 0xFF] += w
            byte_hist[7][(h >> 56) & 0xFF] += w
    else:
        for tok, w in counts.items():
            d = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
            for bi in range(8):
                byte_hist[bi][d[7 - bi]] += w
    out = 0
    for bi in range(8):
        hist = byte_hist[bi]
        accs = [0, 0, 0, 0, 0, 0, 0, 0]
        for bval, cnt in enumerate(hist):
            if cnt:
                w = _BYTE_BIT_WEIGHTS[bval]
                for off in range(8):
                    accs[off] += cnt * w[off]
        base = bi * 8
        for off, acc in enumerate(accs):
            if acc >= 0:
                out |= 1 << (base + off)
    return out


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def domain_authority_score(url: str) -> float:
    """Heuristic source quality prior (primary docs/repos > general web > SEO aggregators)."""
    try:
        host = (urlsplit(str(url or "")).hostname or "").lower().removeprefix("www.")
    except Exception:
        return 0.5
    if not host:
        return 0.3
    if host in _LOW_PRIORITY_DOMAINS:
        return 0.2
    if host in _PRIMARY_HOSTS or any(host.endswith("." + ph) for ph in _PRIMARY_HOSTS):
        return 0.95
    if host.startswith("docs.") or host.startswith("developer.") or host.startswith("api."):
        return 0.85
    if any(host.endswith(suf) for suf in _HIGH_AUTHORITY_SUFFIXES):
        return 0.80
    return 0.55


def _item_text(item: dict[str, Any]) -> str:
    title = str(item.get("title") or "").strip()
    snip = str(item.get("snippet") or item.get("text") or item.get("body") or "").strip()
    return f"{title}\n{snip}".strip()


def _best_representative(cluster: list[tuple[int, dict[str, Any]]]) -> tuple[int, dict[str, Any]]:
    """Keep earliest-ranked highest-authority item per near-duplicate cluster."""
    def _rank_key(pair: tuple[int, dict[str, Any]]):
        idx, item = pair
        auth = domain_authority_score(str(item.get("url") or ""))
        txt_len = min(400, len(_item_text(item)))
        return (-round(auth, 2), idx, -txt_len)

    return min(cluster, key=_rank_key)


def deduplicate_results(
    items: list[dict[str, Any]],
    *,
    jaccard_threshold: float = 0.78,
    simhash_hamming_max: int = 4,
) -> list[dict[str, Any]]:
    """Cluster exact URL duplicates and near-duplicate mirrors using MinHashLSH + SimHash."""
    if not items:
        return []

    # Stage 1: Exact canonical URL / DOI dedup
    url_clusters: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    first_order: list[str] = []
    for idx, raw in enumerate(items):
        if not isinstance(raw, dict):
            continue
        url = str(raw.get("url") or raw.get("html_url") or "").strip()
        doi = str(raw.get("DOI") or "").strip().lower()
        key = f"doi:{doi}" if doi else canonical_url_key(url) or f"row:{idx}"
        if key not in url_clusters:
            url_clusters[key] = []
            first_order.append(key)
        url_clusters[key].append((idx, dict(raw)))

    stage1: list[tuple[int, dict[str, Any]]] = []
    for key in first_order:
        cluster = url_clusters[key]
        rep_idx, rep = _best_representative(cluster)
        if len(cluster) > 1:
            rep["duplicate_count"] = len(cluster) - 1
            rep["merged_urls"] = [str(c[1].get("url") or "") for c in cluster if c[1].get("url") != rep.get("url")]
        stage1.append((rep_idx, rep))

    # Stage 2: Near-duplicate text clustering (Rust rensa MinHashLSH -> datasketch MinHashLSH -> SimHash)
    rensa_cls = None
    rensa_lsh = None
    try:
        from rensa import RMinHash, RMinHashLSH

        rensa_cls = RMinHash
        rensa_lsh = RMinHashLSH(threshold=max(0.45, min(0.95, float(jaccard_threshold))), num_perm=64, num_bands=16)
    except Exception:
        rensa_cls = None
        rensa_lsh = None

    use_lsh = False
    MinHash = None  # type: ignore[assignment]
    lsh = None
    if rensa_cls is None:
        try:
            from datasketch import MinHash, MinHashLSH

            lsh = MinHashLSH(threshold=max(0.45, min(0.95, float(jaccard_threshold))), num_perm=64)
            use_lsh = True
        except Exception:
            use_lsh = False

    n = len(stage1)
    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    sh_list: list[int] = []
    texts = [_item_text(it) for _, it in stage1]
    for idx, txt in enumerate(texts):
        sh = simhash64(txt)
        sh_list.append(sh)
        toks = _shingle_tokens(txt, k=3)
        if rensa_cls is not None and rensa_lsh is not None and len(toks) >= 4:
            mh = rensa_cls(num_perm=64, seed=42)
            mh.update(toks[:800])
            for h_key in rensa_lsh.query(mh):
                _union(idx, int(h_key))
            rensa_lsh.insert(idx, mh)
        elif use_lsh and MinHash is not None and lsh is not None and len(toks) >= 4:
            mh = MinHash(num_perm=64)
            for t in toks[:800]:
                mh.update(t.encode("utf-8"))
            hits = lsh.query(mh)
            for h_key in hits:
                j = int(h_key)
                _union(idx, j)
            lsh.insert(str(idx), mh)

    # Pure-Python SimHash verification / fallback pass (bounded to O(n^2) on small n <= 200)
    for i in range(n):
        if len(texts[i]) < 24:
            continue
        for j in range(i + 1, min(n, 200)):
            if len(texts[j]) < 24:
                continue
            if _find(i) == _find(j):
                continue
            if hamming_distance(sh_list[i], sh_list[j]) <= simhash_hamming_max:
                _union(i, j)

    grouped: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    group_order: list[int] = []
    for i, pair in enumerate(stage1):
        root = _find(i)
        if root not in grouped:
            grouped[root] = []
            group_order.append(root)
        grouped[root].append(pair)

    out: list[dict[str, Any]] = []
    for root in group_order:
        cluster = grouped[root]
        _rep_idx, rep = _best_representative(cluster)
        extra_dups = int(rep.get("duplicate_count") or 0) + (len(cluster) - 1)
        if extra_dups > 0:
            rep["duplicate_count"] = extra_dups
            merged = list(rep.get("merged_urls") or [])
            for _, citem in cluster:
                cu = str(citem.get("url") or "")
                if cu and cu != rep.get("url") and cu not in merged:
                    merged.append(cu)
            if merged:
                rep["merged_urls"] = merged[:10]
        out.append(rep)
    return out


def dedup_items(
    items: list[dict[str, Any]],
    *,
    near_threshold: float = 0.78,
    simhash_hamming_max: int = 4,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run two-stage deduplication and return (deduped_items, summary_stats)."""
    before = len(items or [])
    url_keys = {
        canonical_url_key(str(it.get("url") or it.get("html_url") or ""))
        for it in (items or [])
        if isinstance(it, dict)
    }
    exact_collapsed = max(0, before - len(url_keys))
    out = deduplicate_results(
        items or [],
        jaccard_threshold=near_threshold,
        simhash_hamming_max=simhash_hamming_max,
    )
    total_collapsed = max(0, before - len(out))
    near_collapsed = max(0, total_collapsed - exact_collapsed)
    return out, {
        "before": before,
        "after": len(out),
        "collapsed_exact": exact_collapsed,
        "collapsed_near": near_collapsed,
    }
