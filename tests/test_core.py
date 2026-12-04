"""Unit tests for Layer 0 (core/) backbone."""

from __future__ import annotations

import json
import multiprocessing
from pathlib import Path
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import env, envelope, locking, net_guard, subproc  # noqa: E402


def _lock_worker(lock_path: str, out_path: str, loops: int) -> None:
    for _ in range(loops):
        with locking.file_lock(lock_path):
            p = Path(out_path)
            cur = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"count": 0}
            cur["count"] += 1
            locking.atomic_write_json(p, cur, indent=None)


def test_net_guard_blocks_ssrf_vectors():
    bad_urls = [
        "",
        "file:///C:/Windows/win.ini",
        "ftp://example.com/a",
        "http://user:pass@example.com/",
        "http://127.0.0.1:8080/",
        "http://localhost/admin",
        "http://sub.localhost/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://100.64.0.1/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://0x7f000001/",
        "http://2130706433/",
        "https://example.com\n/evil",
    ]
    for u in bad_urls:
        with pytest.raises(net_guard.NetGuardError):
            net_guard.validate_public_url(u, resolve_dns=False)

    # Explicit public IP literal allowed without DNS
    norm, ips = net_guard.validate_public_url("https://1.1.1.1/dns-query", resolve_dns=False)
    assert norm.startswith("https://1.1.1.1")
    assert ips == ["1.1.1.1"]

    # allow_private overrides loopback block
    norm_priv, _ = net_guard.validate_public_url("http://127.0.0.1:12345/", allow_private=True, resolve_dns=False)
    assert "127.0.0.1" in norm_priv


def test_scrub_credentials():
    raw = "Error fetching https://alice:secret123@example.com/path Authorization: Bearer tok_abc ghp_1234567890abcdef"
    cleaned = net_guard.scrub_credentials(raw)
    assert "secret123" not in cleaned
    assert "tok_abc" not in cleaned
    assert "ghp_1234567890abcdef" not in cleaned


def test_subproc_timeout_and_output_cap():
    # Timeout kills process tree
    t0 = time.monotonic()
    with pytest.raises(subproc.BoundedSubprocessError) as exc1:
        subproc.run_bounded([sys.executable, "-c", "import time; time.sleep(20)"], timeout=0.6)
    assert exc1.value.kind == "timeout"
    assert time.monotonic() - t0 < 5.0

    # Output cap kills noisy process
    with pytest.raises(subproc.BoundedSubprocessError) as exc2:
        subproc.run_bounded(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 500000); sys.stdout.flush()"],
            timeout=5.0,
            max_stdout=65536,
            max_total=65536,
        )
    assert exc2.value.kind == "output_limit"

    # Normal bounded run succeeds
    rc, out, err = subproc.run_bounded([sys.executable, "-c", "print('hello-core')"], timeout=5.0)
    assert rc == 0
    assert b"hello-core" in out
    assert err == b""


def test_file_lock_allows_nested_owner_and_bounds_contending_thread(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "nested.lock"

    def contend():
        with locking.file_lock(path, timeout=0.05):
            return True

    with ThreadPoolExecutor(max_workers=1) as pool:
        with locking.file_lock(path):
            with locking.file_lock(path, timeout=0):
                future = pool.submit(contend)
                with pytest.raises(TimeoutError, match="acquiring lock"):
                    future.result(timeout=2)
        assert pool.submit(contend).result(timeout=2)


def test_locking_multiprocess_no_lost_updates(tmp_path):
    lock_p = tmp_path / ".lock"
    data_p = tmp_path / "counter.json"
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_lock_worker, args=(str(lock_p), str(data_p), 15)) for _ in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=20)
        assert p.exitcode == 0
    assert json.loads(data_p.read_text(encoding="utf-8"))["count"] == 60


def test_env_and_envelope():
    port = env.free_port()
    assert 1 <= port <= 65535
    capped, trunc = envelope.cap_text("a" * 50, max_chars=20)
    assert trunc is True
    assert capped.startswith("a" * 20)
    assert envelope.ok_envelope({"x": 1}) == {"ok": True, "x": 1}
    assert envelope.err_envelope("boom", state="rejected")["ok"] is False
