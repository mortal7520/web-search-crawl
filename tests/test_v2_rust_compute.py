"""TDD tests for Phase 5B-2: Prebuilt Rust/C compute upgrades (xxhash, selectolax+html-to-markdown, rensa, orjson)."""

from __future__ import annotations

import time


def test_xxh3_and_accelerated_simhash64():
    from crawl.cond_cache import simhash64, simhash_distance, xxh3_64_hex

    h1 = xxh3_64_hex("WebSearchCrawl V2 fast content hashing 中文测试")
    h2 = xxh3_64_hex("WebSearchCrawl V2 fast content hashing 中文测试")
    h3 = xxh3_64_hex("Different content")
    assert len(h1) == 16 and h1 == h2 and h1 != h3

    base_text = " ".join([f"token{i} 深度学习架构优化" for i in range(400)])
    near_text = base_text + " extra minor suffix"
    diff_text = " ".join([f"completely_unrelated_word_{i} 餐饮旅游攻略" for i in range(400)])

    t0 = time.perf_counter()
    s1 = simhash64(base_text)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    s2 = simhash64(near_text)
    s3 = simhash64(diff_text)

    assert len(s1) == 16
    assert simhash_distance(s1, s2) <= 10
    assert simhash_distance(s1, s3) > 10
    # Must be vastly faster than the 8.81 ms pure-Python blake2b baseline
    assert elapsed_ms < 5.0, f"simhash64 too slow: {elapsed_ms:.2f} ms"


def test_selectolax_pruned_html_to_markdown_strips_boilerplate():
    from crawl.models import fast_html_to_markdown

    html = """
    <html><body>
      <header><nav><a href="/">Home</a><a href="/pricing">Pricing</a></nav></header>
      <aside class="sidebar">Subscribe to our newsletter now!</aside>
      <main><article>
        <h1>Native Rust Pipeline</h1>
        <p>Using selectolax pruning before Rust html-to-markdown preserves high signal-to-noise ratio.</p>
      </article></main>
      <footer>Copyright 2026 Cookie Preferences Privacy Policy</footer>
      <script>window.__junk = 12345;</script>
    </body></html>
    """
    md = fast_html_to_markdown(html)
    assert "Native Rust Pipeline" in md
    assert "high signal-to-noise ratio" in md
    assert "Subscribe to our newsletter" not in md
    assert "Cookie Preferences" not in md
    assert "__junk" not in md


def test_orjson_fast_envelope_preserves_utf8_cjk():
    from core.envelope import dumps_json

    out = dumps_json({"msg": "百倍提速", "items": [1, 2, 3]})
    assert "百倍提速" in out
    assert r"\u" not in out


def test_rensa_accelerated_near_dedup():
    import sys
    from pathlib import Path

    ar_root = str(Path(__file__).resolve().parents[1] / "search" / "agent-reach")
    if ar_root not in sys.path:
        sys.path.insert(0, ar_root)
    from agent_reach.reading.dedup import dedup_items

    body = "Rust prebuilt wheels deliver dramatic local crawl speedups without MSVC build bloat on Windows 11 machines " * 5
    items = [
        {"url": "https://a.example.com/post", "title": "Rust Speedups", "snippet": body},
        {"url": "https://mirror.example.org/post-copy", "title": "Rust Speedups Copy", "snippet": body + " mirror"},
        {"url": "https://c.example.net/cooking", "title": "Sichuan Noodles", "snippet": "Boil fresh wheat noodles with chili oil garlic and sesame paste"},
    ]
    deduped, stats = dedup_items(items, near_threshold=0.55)
    assert len(deduped) == 2
    assert stats["collapsed_near"] >= 1


def test_simhash_persisted_values_across_backends(monkeypatch):
    from crawl import cond_cache

    documents = ["hello world", "数据 Open AI 中文", "aa " * 3999 + "乙甲二三", " \t\n "]
    if cond_cache._xxhash is not None:
        assert [cond_cache.simhash64(s) for s in documents] == [
            "d757ec755c7ffdff", "c93c8c62431bd987", "369242a646a19333", "0000000000000000",
        ]
    monkeypatch.setattr(cond_cache, "_xxhash", None)
    assert [cond_cache.simhash64(s) for s in documents] == [
        "ffb7efffa7f7b77f", "1fe559633fb00a73", "029f4c1ecb3a0972", "0000000000000000",
    ]
