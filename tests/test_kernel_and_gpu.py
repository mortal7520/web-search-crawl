"""L0 Kernel & L1 GPU tests: lock-free concurrent hishel cache, protego robots.txt, SSRF/DNS-rebinding/secret-scrubbing, UsedBy registry, and non-commercial GPU model firewall."""

from __future__ import annotations

import concurrent.futures
import json
import socket
import threading
import time
from pathlib import Path

import pytest


def test_ssrf_guard_nat64_rebinding_and_runtime_secret_scrubbing(monkeypatch):
    from wsc.kernel.net_guard import (
        NetGuardError,
        is_tailnet_cgnat_url,
        register_runtime_secret,
        scrub_credentials,
        strip_cross_origin_headers,
        validate_public_url,
    )

    for bad in (
        "http://127.0.0.1:8080/x",
        "http://[::ffff:127.0.0.1]/x",
        "http://[64:ff9b::127.0.0.1]/x",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.goog/computeMetadata/v1/",
        "http://user:pass@example.org/",
        "file:///etc/passwd",
    ):
        with pytest.raises(NetGuardError):
            validate_public_url(bad)

    ips = iter(["93.184.216.34", "127.0.0.1"])
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(ips), p))])
    _, first = validate_public_url("https://rebind.example.test/")
    assert first == ["93.184.216.34"]
    with pytest.raises(NetGuardError):
        validate_public_url("https://rebind.example.test/")

    hdrs = {"Authorization": "Bearer secret", "X-API-Key": "k", "X-Auth-Token": "t", "Cookie": "a=1", "Accept": "text/html"}
    assert strip_cross_origin_headers(hdrs, ("https", "b.example", 443), ("https", "a.example", 443)) == {"Accept": "text/html"}
    assert is_tailnet_cgnat_url("http://100.112.161.6:8795") is True
    assert is_tailnet_cgnat_url("http://127.0.0.1:8795") is False

    register_runtime_secret("sk-super-secret-token-9988")
    assert "sk-super-secret-token-9988" not in scrub_credentials("failed with sk-super-secret-token-9988")


def test_hishel_cache_is_concurrent_across_network_io_and_respects_content_signal(tmp_path: Path):
    from wsc.kernel.cache import (
        cached_http_get,
        check_robots_txt,
        get_preferred_engine,
        get_search_cache,
        record_domain_affinity,
        set_search_cache,
        watch_add,
        watch_list,
        watch_update,
    )

    hdb = tmp_path / "hishel.db"
    barrier = threading.Barrier(2, timeout=2.0)
    both_entered = [0]

    def _slow_send(req_hdrs: dict[str, str]):
        # If a global lock wrapped network I/O, the second thread could NEVER reach this barrier -> BrokenBarrierError!
        barrier.wait()
        both_entered[0] += 1
        return 200, {"content-type": "text/html", "cache-control": "public, max-age=120"}, b"<h1>OK</h1>"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(cached_http_get, "https://a.example.org/1", headers={}, send_raw=_slow_send, db_path=hdb)
        f2 = ex.submit(cached_http_get, "https://b.example.org/2", headers={}, send_raw=_slow_send, db_path=hdb)
        r1, r2 = f1.result(timeout=5.0), f2.result(timeout=5.0)
    assert both_entered[0] == 2 and r1[0] == 200 and r2[0] == 200

    # Cache hit on repeat
    _, _, b2, m2 = cached_http_get("https://a.example.org/1", headers={}, send_raw=lambda h: (500, {}, b"err"), db_path=hdb)
    assert b2 == b"<h1>OK</h1>" and m2["cache_hit"] is True

    # Content-Signal: ai-input=no forces no-store
    ns_calls = [0]

    def _send_noai(req_hdrs):
        ns_calls[0] += 1
        return 200, {"content-type": "text/html", "content-signal": "ai-input=no"}, b"private"

    cached_http_get("https://a.example.org/noai", headers={}, send_raw=_send_noai, db_path=hdb)
    cached_http_get("https://a.example.org/noai", headers={}, send_raw=_send_noai, db_path=hdb)
    assert ns_calls[0] == 2

    # Protego RFC 9309 robots.txt
    robots = "User-agent: *\nDisallow: /admin/\nAllow: /docs/\nSitemap: https://docs.example.org/sitemap.xml\n"
    assert check_robots_txt("https://docs.example.org/admin/x", lambda u: robots)["allowed"] is False
    assert check_robots_txt("https://docs.example.org/docs/x", lambda u: robots)["allowed"] is True

    db = tmp_path / "wsc_cache.db"
    record_domain_affinity("https://protected.example.org/p", "obscura", db_path=db)
    assert get_preferred_engine("https://protected.example.org/q", db_path=db) == "obscura"

    set_search_cache("k1", {"ok": True, "count": 2}, ttl=60.0, db_path=db)
    assert get_search_cache("k1", db_path=db) == {"ok": True, "count": 2}

    watch_add("https://docs.example.org/changelog", label="Changelog", db_path=db)
    assert any(w["label"] == "Changelog" for w in watch_list(db_path=db))
    u1 = watch_update("https://docs.example.org/changelog", markdown="v1.0", db_path=db)
    u2 = watch_update("https://docs.example.org/changelog", markdown="v1.0", db_path=db)
    u3 = watch_update("https://docs.example.org/changelog", markdown="v2.0", db_path=db)
    assert u1["change_status"] == "new" and u2["change_status"] == "same" and u3["change_status"] == "changed"


def test_registry_used_by_transitive_degraded_and_locked_changelog(tmp_path: Path):
    from wsc.kernel.registry import append_changelog, check_tombstones, load_modules

    (tmp_path / "a.py").write_text("", encoding="utf-8")
    (tmp_path / "b.py").write_text("", encoding="utf-8")
    (tmp_path / "c.py").write_text("", encoding="utf-8")
    spec = tmp_path / "modules.toml"
    spec.write_text(
        """
[tombstones]
forbidden_paths = ["dead_legacy.py"]

[modules.a]
enabled = false
depends_on = []
required_paths = ["a.py"]

[modules.b]
enabled = true
depends_on = ["a"]
required_paths = ["b.py"]

[modules.c]
enabled = true
depends_on = ["b"]
required_paths = ["c.py"]
""",
        encoding="utf-8",
    )
    mods = load_modules(modules_toml=spec, overlay_toml=tmp_path / "no_overlay.toml", repo_root=tmp_path)
    assert mods["a"]["state"] == "DETACHED" and mods["a"]["used_by"] == ["b"]
    assert mods["b"]["state"] == "DEGRADED" and mods["b"]["used_by"] == ["c"]
    # Transitive depth-2 propagation
    assert mods["c"]["state"] == "DEGRADED"
    assert check_tombstones(repo_root=tmp_path, modules_toml=spec) == []

    p1 = append_changelog({"event": "e1"}, status_dir=tmp_path / "st")
    p2 = append_changelog({"event": "e2"}, status_dir=tmp_path / "st")
    assert p1 is not None and p1 == p2
    recs = [json.loads(ln) for ln in p1.read_text(encoding="utf-8").splitlines()]
    assert len(recs) == 2 and recs[1]["prev_sha256"] == recs[0]["entry_sha256"]


def test_gpu_model_discovery_blocks_noncommercial_weights_and_enforces_loopback(tmp_path: Path, monkeypatch):
    from wsc.gpu import VulkanSidecar, check_model_allowed, discover_models, get_sidecar

    with pytest.raises(ValueError, match="Blocked"):
        check_model_allowed("jinaai/readerlm-v2")

    # Fake blocked CC-BY-NC files must NEVER be mislabeled as Apache-2.0
    mdir = tmp_path / "models"
    mdir.mkdir()
    (mdir / "jina-reranker-v2-base-multilingual.gguf").write_bytes(b"0" * 1_100_000)
    (mdir / "Qwen2.5-VL-3B-Instruct-Q4.gguf").write_bytes(b"0" * 1_100_000)
    (mdir / "Qwen3-Embedding-0.6B-Q8_0.gguf").write_bytes(b"0" * 1_100_000)
    found = discover_models(mdir)
    assert "embed" in found and "rerank" not in found and "vision" not in found

    img = tmp_path / "s.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    with pytest.raises(ValueError, match="loopback"):
        VulkanSidecar(base_url="https://remote.example.org").locate_ui_element(img, "OK", width=800, height=600)

    # Detached gpu_vulkan must override even WSC_LLAMA_EMBED_URL
    monkeypatch.setenv("WSC_GPU_DISABLED", "1")
    monkeypatch.setenv("WSC_LLAMA_EMBED_URL", "http://127.0.0.1:9999")
    assert get_sidecar("embed") is None
