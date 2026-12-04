"""Unit tests for Layer 2 (crawl-kit) and Layer 3 (browser-layer)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
from threading import Barrier
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from browser import browser_layer as bl
from core.net_guard import NetGuardError
from crawl import mcp_server as crawl_mcp
from crawl.engines import http_engine
from crawl.frontier import Frontier, LeaseLost, PagePublicationError
from crawl.models import (
    extract_css,
    extract_jsonld,
    looks_challenged,
    looks_js_only,
    parse_css_spec,
    to_markdown,
)


def test_to_markdown_article_and_short_rust_fallback() -> None:
    article_html = (
        "<html><head><title>Deep Research</title></head><body>"
        "<article><h1>Windows Crawler Architecture</h1>"
        + ("<p>Unified five-layer extraction pipeline for Windows native tooling with clean markdown output. </p>" * 8)
        + "</article></body></html>"
    )
    md, txt = to_markdown(article_html, "https://example.com/post")
    assert "Windows Crawler Architecture" in md
    assert "Unified five-layer extraction pipeline" in txt

    short_html = "<div><h2>Quick Snippet</h2><p>Short <a href='https://example.com/a'>link</a>.</p></div>"
    short_md, short_txt = to_markdown(short_html, "https://example.com/")
    assert "Quick Snippet" in short_md
    assert "Short" in short_txt


def test_looks_js_only_detection() -> None:
    spa_shell = '<html><body><div id="root"></div><script id="__NEXT_DATA__" type="application/json">{}</script></body></html>'
    assert looks_js_only(spa_shell, "") is True

    populated = "<html><body><article>" + ("Content paragraph. " * 40) + "</article></body></html>"
    assert looks_js_only(populated, "Content paragraph. " * 40) is False


def test_looks_challenged_fake_200_cloudflare() -> None:
    fake_200 = (
        "<html><head><title>Just a moment...</title></head>"
        "<body><div id='cf-turnstile'></div><script src='/cdn-cgi/challenge-platform/h/b/orchestrate'></script>"
        "Checking if the site connection is secure.</body></html>"
    )
    assert looks_challenged(200, fake_200, "Checking if the site connection is secure.") is True
    assert looks_challenged(403, "<html><body>Forbidden</body></html>", "Forbidden") is True

    normal_html = "<html><head><title>Normal Docs</title></head><body><p>Documentation body</p></body></html>"
    assert looks_challenged(200, normal_html, "Documentation body " * 20) is False


def test_extract_css_and_jsonld() -> None:
    html = """
    <html><head>
      <script type="application/ld+json">{"@type": "SoftwareApplication", "name": "crawl-kit"}</script>
    </head><body>
      <div class="card"><h2>Alpha</h2><a href="/alpha">read</a></div>
      <div class="card"><h2>Beta</h2><a href="https://other.example/beta">read</a></div>
    </body></html>
    """
    rows = extract_css(html, parse_css_spec("title=.card h2; link=.card a@href"), "https://example.com/docs/")
    assert rows == [
        {"title": "Alpha", "link": "https://example.com/alpha"},
        {"title": "Beta", "link": "https://other.example/beta"},
    ]
    ld = extract_jsonld(html)
    assert ld == [{"@type": "SoftwareApplication", "name": "crawl-kit"}]


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1:8080/secret",
        "http://localhost/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:127.0.0.1]/",
        "file:///C:/Windows/win.ini",
    ],
)
def test_http_engine_blocks_ssrf_urls(blocked_url: str) -> None:
    page = http_engine.run(blocked_url, private=False, max_retries=0)
    assert not page.ok()
    assert page.error.startswith(("rejected:", "network_policy_rejected:"))


def test_http_engine_blocks_redirect_to_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    import curl_cffi.requests as cr

    def _fake_getaddrinfo(host, port, *args, **kwargs):
        ip = "93.184.216.34" if host == "example.com" else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, int(port or 80)))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

    class _FakeResp:
        status_code = 302
        headers = {"location": "http://127.0.0.1:5000/internal"}
        text = ""
        url = "https://example.com/redirect"

    monkeypatch.setattr(cr, "get", lambda *a, **kw: _FakeResp())
    page = http_engine.run("https://example.com/redirect", private=False, max_retries=0)
    assert not page.ok()
    assert page.error.startswith("network_policy_rejected:")


def test_frontier_wal_monotonic_index_and_resume(tmp_path: Path) -> None:
    db_path = tmp_path / ".crawl" / "state.sqlite"
    fr = Frontier(db_path)
    assert fr.db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert [fr.next_index(), fr.next_index(), fr.next_index()] == [1, 2, 3]
    fr.add("https://example.com/1", 0)
    fr.add("https://example.com/2", 0)
    fr.mark("https://example.com/1", "done", engine="http", title="One", digest="abc123")
    fr.save_page("https://example.com/1", "pages/0001.md", "abc123", 42)
    fr.close()

    fr2 = Frontier(db_path)
    try:
        assert fr2.next_index() == 4
        assert fr2.done_urls() == {"https://example.com/1"}
        assert fr2.pending(10) == [("https://example.com/2", 0)]
        assert fr2.stats() == {"done": 1, "pending": 1}
    finally:
        fr2.close()


def test_frontier_respects_limits_retries_and_longer_host_deadline(tmp_path: Path) -> None:
    frontier = Frontier(tmp_path / "state.sqlite")
    url = "https://example.org/article"
    try:
        frontier.add(url, 0)
        assert frontier.pending(-1) == frontier.claim_pending(-1) == []
        assert frontier.claim_pending(0) == []
        assert not frontier.requeue_if_retriable("missing")
        assert frontier.claim_pending(1) == [(url, 0)]
        assert frontier.requeue_if_retriable(url, max_attempts=2)
        assert frontier.claim_pending(1) == [(url, 0)]
        assert not frontier.requeue_if_retriable(url, max_attempts=2)
        assert not frontier.requeue_if_retriable(url, max_attempts=10)
        assert frontier.stats() == {"dead": 1}
        assert frontier.record_host_throttle(url, retry_after_sec=60, now=100) == 60
        assert frontier.record_host_throttle(url, retry_after_sec=2, now=110) == 50
    finally:
        frontier.close()


def test_frontier_concurrent_claims_and_rollback(tmp_path: Path) -> None:
    path = tmp_path / "queue.db"
    a, b = Frontier(path), Frontier(path)
    try:
        urls = [f"https://example.org/{i}" for i in range(20)]
        for i, url in enumerate(urls):
            a.add(url, 0, priority=20 - i)
        # Abort after the first update and confirm the whole batch is available again.
        a.db.execute(
            """CREATE TEMP TRIGGER abort_second BEFORE UPDATE ON urls
               WHEN NEW.url='https://example.org/1' BEGIN SELECT RAISE(ABORT, 'injected'); END"""
        )
        with pytest.raises(sqlite3.IntegrityError, match="injected"):
            a.claim_pending(2)
        a.db.execute("DROP TRIGGER abort_second")
        assert a.pending(2) == [(url, 0) for url in urls[:2]]

        barrier = Barrier(2)

        def claim(frontier):
            barrier.wait(timeout=5)
            return frontier.claim_pending(10), frontier.next_index()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(claim, (a, b))
        ordered = [(url, 0) for url in urls]
        assert sorted([first[0], second[0]]) == sorted([ordered[:10], ordered[10:]])
        assert {first[1], second[1]} == {1, 2}
        assert not a.pending(20)
        assert a.db.execute("SELECT DISTINCT attempts FROM urls").fetchall() == [(1,)]
    finally:
        a.close()
        b.close()


def test_frontier_dedup_uses_current_rows_after_migration_and_detach(tmp_path, monkeypatch):
    from crawl import frontier as frontier_module

    path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(path)
    legacy.execute("CREATE TABLE urls(url TEXT PRIMARY KEY, depth INT, status TEXT, engine TEXT,"
                   " title TEXT, sha TEXT, err TEXT, ts REAL, simhash TEXT)")
    old_url = "https://example.org/old"
    legacy.execute("INSERT INTO urls(url,status,ts,simhash) VALUES(?, 'done', 0, '1')", (old_url,))
    legacy.executemany(
        "INSERT INTO urls(url,status,ts,simhash) VALUES(?, 'done', ?, 'ffffffffffffffff')",
        ((f"https://example.org/{i}", i + 1) for i in range(80)),
    )
    legacy.commit()
    legacy.close()
    f = Frontier(path)
    try:
        target = "0000000000000001"
        assert f.db.execute("SELECT host FROM urls WHERE url=?", (old_url,)).fetchone() == ("example.org",)
        assert f.has_similar_content(target, max_hamming=0)
        f.mark(old_url, "done", simhash="A000B000C000D000")
        assert not f.has_similar_content(target)
        assert f.has_similar_content("a000b000c000d007")
        with monkeypatch.context() as m:
            m.setattr(frontier_module, "_bandit_mod", lambda: None)
            f.mark(old_url, "done", simhash=target)
            assert f.has_similar_content(target, max_hamming=4)
        assert not f.has_similar_content("a000b000c000d000")
        assert f.has_similar_content(target)
        f.mark(old_url, "skip")
        assert not f.has_similar_content(target)
    finally:
        f.close()


def test_batch_lease_skips_active_and_refuses_stale_token_after_reset(tmp_path, monkeypatch):
    from crawl import crawl as cli

    url = "https://corpus.example/doc"
    rows = [(url, 0)]
    a, b = Frontier(tmp_path / "state.db"), Frontier(tmp_path / "state.db")
    try:
        token, claimed = a.claim_explicit_batch(rows, resume=False)
        assert claimed == rows
        assert b.claim_explicit_batch(rows, resume=False)[1] == []
        b.reset_for_fresh()
        new_token, selected = b.claim_explicit_batch(rows, resume=False)
        assert selected == rows
        monkeypatch.setattr(cli, "fetch", lambda *a, **kw: pytest.fail("stale network attempt"))
        results = asyncio.run(cli._run_pool(
            rows, frontier=a, lease_token=token, robots=None, engine="fixture", conc=1, rate=0,
            outdir=tmp_path / "pages", quiet=True,
        ))
        assert results == [{"url": url, "lease_lost": True}]
        with b.publish_claim(url, new_token):
            b.mark(url, "done")
        assert b.claim_explicit_batch(rows, resume=True)[1] == []
        assert b.claim_explicit_batch(rows, resume=False)[1] == rows
    finally:
        a.close()
        b.close()


@pytest.mark.parametrize("result_kind", ["page", "retry", "dead", "exception", "robots"])
def test_reclaimed_worker_cannot_publish(tmp_path, monkeypatch, result_kind):
    from crawl import crawl as cli

    url = "https://corpus.example/document"
    child = "https://corpus.example/from-stale-worker"
    old, new = Frontier(tmp_path / "queue.db"), Frontier(tmp_path / "queue.db")
    output = tmp_path / "pages"
    try:
        old.add(url, 1)
        stale_token, rows = old.claim_pending_batch(1)
        replacement = []

        def take_over():
            new.db.execute("UPDATE urls SET started_at=0 WHERE url=?", (url,))
            assert new.reclaim_stale() == 1
            token, claimed = new.claim_pending_batch(1)
            assert claimed == rows
            replacement.append(token)

        def fetch(*args, **kwargs):
            take_over()
            if result_kind == "exception":
                raise ValueError("failed locally")
            status = {"page": 200, "retry": 429, "dead": 404}[result_kind]
            return cli.Page(url, status=status, engine="fixture", markdown="stale text", links=[child])

        class Deny:
            def allowed(self, _):
                take_over()
                return False

        monkeypatch.setattr(cli, "fetch", fetch)
        opts = dict(engine="fixture", conc=1, rate=0, outdir=output, quiet=True)
        rejected = asyncio.run(cli._run_pool(
            rows, frontier=old, lease_token=stale_token, robots=Deny() if result_kind == "robots" else None, **opts,
        ))
        assert rejected == [{"url": url, "lease_lost": True}]
        with pytest.raises(LeaseLost):
            old.mark(url, "dead")
        with pytest.raises(LeaseLost):
            old.requeue_if_retriable(url)
        with pytest.raises(LeaseLost):
            old.save_page(url, "stale.md", "stale", 123)
        assert new.stats() == {"running": 1}
        for table in ("pages", "host_politeness"):
            assert not new.db.execute(f"SELECT 1 FROM {table}").fetchone()
        assert not new.db.execute("SELECT val FROM meta WHERE key='counter'").fetchone()
        assert not output.exists() and not (tmp_path / "pages.jsonl").exists()

        monkeypatch.setattr(cli, "fetch", lambda *a, **k: cli.Page(url, status=200, markdown="accepted text"))
        accepted = asyncio.run(cli._run_pool(
            rows, frontier=new, lease_token=replacement[0], robots=None, **opts,
        ))
        assert len(accepted) == 1
        assert "accepted text" in Path(accepted[0]["path"]).read_text(encoding="utf8")
        index = (tmp_path / "pages.jsonl").read_text(encoding="utf8").splitlines()
        assert len(index) == 1 and json.loads(index[0])["url"] == url
        assert new.stats() == {"done": 1}
    finally:
        old.close()
        new.close()


@pytest.mark.parametrize("fault", ["markdown_error", "after_markdown", "partial_line", "after_line"])
def test_page_publication_recovers_after_writer_exit(tmp_path, fault):
    from crawl import crawl as cli

    output = tmp_path / "pages"
    output.mkdir()
    old_page = output / "legacy.md"
    old_page.write_bytes(b"original markdown")
    log = tmp_path / "pages.jsonl"
    prefix = b'{"legacy":true}\r\n'
    log.write_bytes(prefix)
    worker = r'''
import asyncio, os, sys
from pathlib import Path
from crawl import crawl as cli, frontier
root = Path(sys.argv[1])
fault = sys.argv[2]
url = "https://example.org/archive"
f = frontier.Frontier(root / ".crawl" / "state.sqlite")
f.add(url, 0)
token, rows = f.claim_pending_batch(1)
cli.fetch = lambda *a, **k: cli.Page(url, status=200, engine="fixture", markdown="verified text")
append_line = frontier._append_jsonl_at

def interrupted_append(path, offset, line):
    if fault == "partial_line":
        with path.open("ab") as stream:
            stream.write(line[:len(line)//2])
            stream.flush()
            os.fsync(stream.fileno())
    elif fault == "after_line":
        append_line(path, offset, line)
    os._exit(73)

def interrupted_markdown(*args):
    raise OSError("injected file error")

if fault == "markdown_error":
    frontier.atomic_write_text = interrupted_markdown
else:
    frontier._append_jsonl_at = interrupted_append
try:
    asyncio.run(cli._run_pool(rows, frontier=f, lease_token=token, robots=None, engine="fixture",
                              conc=1, rate=0, outdir=root / "pages", quiet=True))
except frontier.PagePublicationError:
    sys.exit(74)
'''
    result = subprocess.run([sys.executable, "-c", worker, str(tmp_path), fault], cwd=ROOT,
                            capture_output=True, timeout=30)
    assert result.returncode == (74 if fault == "markdown_error" else 73), result.stderr
    db_path = tmp_path / ".crawl" / "state.sqlite"
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT status FROM urls").fetchall() == [("done",)]
        assert db.execute("SELECT count(*) FROM page_publications").fetchone() == (1,)

    # Both restarts have a page budget of zero, so no HTTP requests can reconstruct this page.
    args = ["crawl", "https://example.org/archive", "--out", str(tmp_path), "--resume", "--max-pages", "0"]
    assert cli.main(args) == 0
    assert cli.main(args) == 0
    raw = log.read_bytes()
    assert raw.startswith(prefix) and len(raw.splitlines()) == 2
    page = json.loads(raw[len(prefix):])
    assert page["url"] == "https://example.org/archive"
    assert Path(page["md_path"]).read_text(encoding="utf8").endswith("verified text")
    assert old_page.read_bytes() == b"original markdown"
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT count(*) FROM page_publications").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM pages").fetchone() == (1,)


def test_page_journal_rollback_order_and_external_log_conflict(tmp_path):
    from crawl import crawl as cli
    from crawl.frontier import PagePublicationError

    out = tmp_path / "pages"
    log = tmp_path / "pages.jsonl"
    legacy = b'{"old":true}'
    log.write_bytes(legacy)
    f = Frontier(tmp_path / "state.db")
    pages = [cli.Page(f"https://example.org/{i}", status=200, markdown=f"page {i}") for i in range(2)]
    try:
        token, _ = f.claim_explicit_batch([(p.url, 0) for p in pages], resume=False)
        with pytest.raises(ValueError, match="abort"):
            with f.publish_claim(pages[0].url, token):
                cli._stage_page(f, out, pages[0], f.next_index())
                raise ValueError("abort")
        assert not f.db.execute("SELECT 1 FROM page_publications").fetchone()
        assert log.read_bytes() == legacy and not out.exists()
        for page in pages:
            with f.publish_claim(page.url, token):
                cli._stage_page(f, out, page, f.next_index())
                f.mark(page.url, "done")
        external = legacy + b"\nunrelated manual edit\n"
        log.write_bytes(external)
        with pytest.raises(PagePublicationError, match="different bytes"):
            f.flush_page_files(out)
        assert log.read_bytes() == external
        assert f.db.execute("SELECT count(*) FROM page_publications").fetchone() == (2,)
        log.write_bytes(legacy)
        f.flush_page_files(out)
        lines = log.read_bytes().splitlines()
        assert lines[0] == legacy
        assert [json.loads(row)["url"] for row in lines[1:]] == [page.url for page in pages]
        f.reset_for_fresh(clear_page_log=True)
    finally:
        f.close()
    # Simulate exit after committing --fresh but before applying its filesystem operation.
    reopened = Frontier(tmp_path / "state.db")
    try:
        reopened.flush_page_files(out)
        assert not log.exists() and len(list(out.glob("*.md"))) == 2
        assert reopened.stats() == {}
    finally:
        reopened.close()


@pytest.mark.parametrize("suffix", [b'{"url":', b'{"title":"\xe6\xb5', b'{"elapsed":NaN}'])
def test_damaged_unterminated_jsonl_tail_is_preserved(tmp_path, suffix, caplog):
    from crawl import crawl as cli

    f = Frontier(tmp_path / "state.db")
    log = tmp_path / "pages.jsonl"
    prefix = b'{"old":true}\r\n' * 4096
    log.write_bytes(prefix + suffix)
    p = cli.Page("https://example.org/doc", status=200, markdown="new text")
    try:
        token, _ = f.claim_explicit_batch([(p.url, 0)], resume=False)
        with f.publish_claim(p.url, token):
            cli._stage_page(f, tmp_path / "pages", p, f.next_index())
            f.mark(p.url, "done")
        assert log.read_bytes() == prefix + suffix
        assert not (tmp_path / "pages").exists()
        assert f.db.execute("SELECT damaged FROM jsonl_tail_repair").fetchall() == [(suffix,)]
        f.flush_page_files(tmp_path / "pages")
        f.flush_page_files(tmp_path / "pages")
        saved = tmp_path / f"pages.jsonl.tail-{len(prefix)}-{hashlib.sha256(suffix).hexdigest()}.bin"
        assert saved.read_bytes() == suffix and str(saved) in caplog.text
        raw = log.read_bytes()
        assert raw.startswith(prefix) and json.loads(raw[len(prefix):])["url"] == p.url
        assert not f.db.execute("SELECT 1 FROM jsonl_tail_repair").fetchone()
        assert not f.db.execute("SELECT 1 FROM page_publications").fetchone()
    finally:
        f.close()


def test_multiblock_unterminated_final_record(tmp_path):
    from crawl.frontier import _inspect_jsonl_tail

    log = tmp_path / "pages.jsonl"
    prefix = b"{}\n" * 10000
    tail = json.dumps({"title": "\u6587" * 9000}, ensure_ascii=False).encode()
    log.write_bytes(prefix + tail)
    result = _inspect_jsonl_tail(log)
    assert result.offset == len(prefix + tail) and result.separator == b"\n" and not result.damaged
    assert log.read_bytes() == prefix + tail


def test_oversized_unterminated_log_fails_without_changing_files(tmp_path):
    from crawl.frontier import _MAX_UNTERMINATED_RECORD

    log = tmp_path / "pages.jsonl"
    raw = b"{}\n" + b"x" * (_MAX_UNTERMINATED_RECORD + 1)
    log.write_bytes(raw)
    f = Frontier(tmp_path / "state.db")
    try:
        with pytest.raises(PagePublicationError, match="exceeds 1 MiB"):
            f.flush_page_files(tmp_path / "pages")
        assert log.read_bytes() == raw
        assert not list(tmp_path.glob("*.bin"))
        assert not f.db.execute("SELECT 1 FROM jsonl_tail_repair").fetchone()
    finally:
        f.close()


@pytest.mark.parametrize("interrupt", ["backup", "truncate"])
def test_jsonl_quarantine_survives_process_exit(tmp_path, interrupt):
    from crawl import crawl as cli

    log = tmp_path / "pages.jsonl"
    prefix, tail = b'{"ok":true}\r\n', b'{"partial":"\xff'
    log.write_bytes(prefix + tail)
    worker = r'''
import os, sys
from pathlib import Path
from crawl import frontier
root = Path(sys.argv[1])
helper = "_preserve_tail" if sys.argv[2] == "backup" else "_recover_jsonl_tail"
original = getattr(frontier, helper)
def interrupt(*args):
    original(*args)
    os._exit(82)
setattr(frontier, helper, interrupt)
frontier.Frontier(root / ".crawl" / "state.sqlite").flush_page_files(root / "pages")
'''
    result = subprocess.run([sys.executable, "-c", worker, str(tmp_path), interrupt], cwd=ROOT,
                            capture_output=True, timeout=30)
    assert result.returncode == 82, result.stderr
    [backup] = list(tmp_path.glob("pages.jsonl.tail-*.bin"))
    assert backup.read_bytes() == tail
    assert log.read_bytes() == (prefix + tail if interrupt == "backup" else prefix)
    args = ["crawl", "https://example.org/doc", "--out", str(tmp_path), "--resume", "--max-pages", "0"]
    if interrupt == "backup":
        log.write_bytes(prefix + b"?" * len(tail))
        assert cli.main(args) == 2
        assert log.read_bytes() == prefix + b"?" * len(tail) and backup.read_bytes() == tail
        log.write_bytes(prefix + tail)
    assert cli.main(args) == cli.main(args) == 0
    assert log.read_bytes() == prefix
    assert list(tmp_path.glob("pages.jsonl.tail-*.bin")) == [backup]
    with closing(sqlite3.connect(tmp_path / ".crawl" / "state.sqlite")) as db:
        assert not db.execute("SELECT 1 FROM jsonl_tail_repair").fetchone()


def test_conflicting_quarantine_is_never_replaced(tmp_path):
    log = tmp_path / "pages.jsonl"
    tail = b"{"
    log.write_bytes(tail)
    saved = tmp_path / f"pages.jsonl.tail-0-{hashlib.sha256(tail).hexdigest()}.bin"
    saved.write_bytes(b"external data")
    f = Frontier(tmp_path / "state.db")
    try:
        with pytest.raises(PagePublicationError, match="Conflicting quarantine file"):
            f.flush_page_files(tmp_path / "pages")
        assert log.read_bytes() == tail and saved.read_bytes() == b"external data"
        assert f.db.execute("SELECT damaged FROM jsonl_tail_repair").fetchall() == [(tail,)]
    finally:
        f.close()


def test_quarantine_must_not_alias_the_log(tmp_path):
    log = tmp_path / "pages.jsonl"
    broken = b'{"partial":'
    log.write_bytes(broken)
    backup = tmp_path / f"pages.jsonl.tail-0-{hashlib.sha256(broken).hexdigest()}.bin"
    os.link(log, backup)
    f = Frontier(tmp_path / "state.db")
    try:
        with pytest.raises(PagePublicationError, match="separate regular file"):
            f.flush_page_files(tmp_path / "pages")
        assert os.path.samefile(backup, log) and backup.read_bytes() == log.read_bytes() == broken
    finally:
        f.close()


@pytest.mark.parametrize("written", [0, 4, 1000])
def test_repair_legacy_journal_against_damaged_unterminated_log(tmp_path, written):
    prefix, tail = b'{"old":1}\n', b'{"lost":'
    lines = [b'\n{"page":1}\n', b'{"page":2}\n']
    log = tmp_path / "pages.jsonl"
    log.write_bytes(prefix + tail + lines[0][:written])
    f = Frontier(tmp_path / "state.db")
    try:
        offset = len(prefix + tail)
        for i, line in enumerate(lines):
            f.db.execute(
                "INSERT INTO page_publications(filename,markdown,line,log_offset) VALUES(?,?,?,?)",
                (f"{i:04d}_p_00000000.md", "accepted text", line, offset),
            )
            offset += len(line)
        f.flush_page_files(tmp_path / "pages")
        f.flush_page_files(tmp_path / "pages")
        assert log.read_bytes() == prefix + lines[0][1:] + lines[1]
        [quarantine] = list(tmp_path.glob("pages.jsonl.tail-*.bin"))
        assert quarantine.read_bytes() == tail
        assert not f.db.execute("SELECT 1 FROM page_publications").fetchone()
    finally:
        f.close()


def test_batch_publication_scope_is_bound_to_one_url(tmp_path):
    f = Frontier(tmp_path / "state.db")
    first, second = ("https://example.org/a", "https://example.org/b")
    try:
        token, _ = f.claim_explicit_batch([(first, 0), (second, 0)], resume=False)
        with pytest.raises(LeaseLost, match="publish_claim"):
            f.stage_page_file(tmp_path / "pages", "unclaimed.md", "oops", b"{}\n")
        with f.publish_claim(first, token):
            with pytest.raises(LeaseLost, match="publish_claim"):
                f.mark(second, "done")
            with pytest.raises(LeaseLost, match="publish_claim"):
                f.requeue_if_retriable(second)
            with pytest.raises(LeaseLost, match="publish_claim"):
                f.save_page(second, "wrong.md", "wrong", 1)
            with f.publish_claim(second, token):
                f.mark(second, "skip")
            f.mark(first, "done")
        assert f.stats() == {"done": 1, "skip": 1}
        assert not f.db.execute("SELECT 1 FROM pages").fetchone()
        assert not f.db.execute("SELECT 1 FROM page_publications").fetchone()
    finally:
        f.close()


def test_same_connection_legacy_claim_cannot_publish_to_new_generation(tmp_path):

    f = Frontier(tmp_path / "state.db")
    url = "https://example.org/article"
    try:
        f.add(url, 0)
        assert f.claim_pending(1) == [(url, 0)]
        f.db.execute("UPDATE urls SET started_at=0")
        assert f.reclaim_stale() == 1
        with pytest.raises(LeaseLost, match="claim_pending_batch"):
            f.claim_pending(1)
        token, rows = f.claim_pending_batch(1)
        assert rows == [(url, 0)]
        with pytest.raises(LeaseLost):
            f.mark(url, "dead")
        with pytest.raises(LeaseLost):
            f.requeue_if_retriable(url)
        with pytest.raises(LeaseLost):
            f.save_page(url, "stale.md", "bad", 1)
        assert f.stats() == {"running": 1}
        assert not f.db.execute("SELECT 1 FROM pages").fetchone()
        with f.publish_claim(url, token):
            f.mark(url, "done")
        assert f.stats() == {"done": 1}
    finally:
        f.close()


def test_concurrent_legacy_frontier_migration(tmp_path):
    path = tmp_path / "state.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE urls(url TEXT PRIMARY KEY, depth INT, status TEXT, engine TEXT,"
               " title TEXT, sha TEXT, err TEXT, ts REAL)")
    db.execute("INSERT INTO urls(url,status) VALUES('https://example.org/x','pending')")
    db.commit()
    db.close()
    barrier = Barrier(4)

    def open_and_check(_):
        barrier.wait(timeout=5)
        f = Frontier(path)
        try:
            return f.db.execute("SELECT host,lease_token FROM urls").fetchall()
        finally:
            f.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(open_and_check, range(4))) == [[("example.org", None)]] * 4


def test_crawl_mcp_server_registers_10_tools_and_blocks_ssrf() -> None:
    tools = crawl_mcp.mcp._tool_manager._tools  # type: ignore[attr-defined]
    expected = {
        "crawl_fetch",
        "crawl_batch",
        "crawl_site",
        "crawl_map",
        "crawl_extract",
        "crawl_doc",
        "crawl_media",
        "crawl_search_and_fetch",
        "crawl_browser_audit",
        "crawl_doctor",
    }
    assert expected.issubset(set(tools.keys()))
    raw = asyncio.run(crawl_mcp.crawl_fetch("http://127.0.0.1:8080/"))
    meta_json = raw.split("\n\n", 1)[0]
    payload = json.loads(meta_json)
    assert payload["ok"] is False
    assert "rejected:" in payload["error"]


def test_browser_layer_ssrf_and_default_cdp_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    for target in ("http://127.0.0.1/", "http://169.254.169.254/latest/meta-data/"):
        with pytest.raises(NetGuardError):
            bl.http_tls_probe(target, allow_private=False)

    # Verify default Browser dataclass does not expose CDP unless opted in
    default_browser = bl.Browser(engine="best", raw=object())
    assert default_browser.cdp_port is None

    # Verify _launch_fpchromium does not pass --remote-debugging-port when enable_cdp is omitted
    captured_args: list[str] = []

    class _FakeCtx:
        def set_default_timeout(self, _ms: int) -> None:
            pass

    class _FakePW:
        class _Chrom:
            @staticmethod
            def launch_persistent_context(_d: str, **kw):
                captured_args.extend(kw.get("args", []))
                return _FakeCtx()

        chromium = _Chrom()

    class _FakeSyncPW:
        def start(self):
            return _FakePW()

    fake_sync_mod = types.SimpleNamespace(sync_playwright=lambda: _FakeSyncPW())
    monkeypatch.setitem(sys.modules, "patchright", types.ModuleType("patchright"))
    monkeypatch.setitem(sys.modules, "patchright.sync_api", fake_sync_mod)
    monkeypatch.setattr(bl, "_find_fpchromium", lambda: r"C:\fake\chrome.exe")

    b = bl._launch_fpchromium(None, True, "test", "unit", False)
    assert b.cdp_port is None
    assert not any("--remote-debugging-port" in a for a in captured_args)


def test_cmd_media_and_cmd_doc_reject_injection_and_ssrf(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import types as _types
    from crawl import crawl as C

    for bad_url in ("file:///C:/Windows/win.ini", "http://127.0.0.1:8080/v.mp4", "--exec=calc.exe"):
        ns = _types.SimpleNamespace(url=bad_url, captions=False, langs="en.*", out=None, timeout=5)
        rc = C.cmd_media(ns)
        captured = capsys.readouterr().out
        assert rc == 1
        assert "rejected" in captured.lower()

    missing_doc = tmp_path / "does-not-exist.pdf"
    rc_doc = C.cmd_doc(_types.SimpleNamespace(src=str(missing_doc), out=None, timeout=5, backend="auto", private=False))
    captured_doc = capsys.readouterr().out
    assert rc_doc == 1
    assert "not found" in captured_doc.lower()


def test_p0_mcp_containment_cdp_block_and_security_fixes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.envelope import dumps_json
    from core.net_guard import scrub_credentials
    from crawl import crawl as C
    from recon.gh_recon import _safe_repo_artifact

    # P0-1: crawl_doc containment & extension allowlist + allowed file success
    doc_root = tmp_path / "docs"
    doc_root.mkdir()
    monkeypatch.setenv("WSC_DOC_ROOT", str(doc_root))
    for bad in (r"D:\Apps\WebSearchCrawl\config\.env", str(tmp_path / "outside.html"), str(doc_root / "secret.json")):
        payload = json.loads(asyncio.run(crawl_mcp.crawl_doc(bad)).split("\n\n", 1)[0])
        assert payload["ok"] is False and payload["state"] == "rejected"

    ok_html = doc_root / "ok.html"
    ok_html.write_text("<h1>Hello</h1><p>Contained fixture text.</p>", encoding="utf-8")
    raw_ok = asyncio.run(crawl_mcp.crawl_doc(str(ok_html), backend="anymd"))
    assert json.loads(raw_ok.split("\n\n", 1)[0])["ok"] is True
    assert "Contained fixture text." in raw_ok

    # P0-2 & P1-10: crawl_browser_audit rejects SSRF URLs and engine='cdp'
    for bad_url in ("file:///C:/Windows/win.ini", "http://127.0.0.1:8080/"):
        payload = json.loads(asyncio.run(crawl_mcp.crawl_browser_audit(url=bad_url, engine="best")))
        assert payload["ok"] is False and "rejected" in payload["state"]
    cdp_res = json.loads(asyncio.run(crawl_mcp.crawl_browser_audit(url="https://example.com/", engine="cdp")))
    assert cdp_res["ok"] is False and cdp_res["state"] == "rejected"

    # P1-13: crawl_batch / crawl_site clamp out_dir under WSC_OUT_ROOT
    monkeypatch.setenv("WSC_OUT_ROOT", str(tmp_path / "out_root"))
    b_res = json.loads(asyncio.run(crawl_mcp.crawl_batch(["https://example.com/"], out_dir=str(tmp_path / "escape"))))
    assert b_res["ok"] is False and b_res["state"] == "rejected"
    s_res = json.loads(asyncio.run(crawl_mcp.crawl_site("https://example.com/", out_dir=str(tmp_path / "escape"))))
    assert s_res["ok"] is False and s_res["state"] == "rejected"

    # P1-5: Frontier stale lease recovery
    db_path = tmp_path / "lease.sqlite"
    fr1 = Frontier(db_path, lease_sec=10.0)
    fr1.add("https://example.com/stuck", 0)
    claimed = fr1.claim_pending(1)
    assert claimed == [("https://example.com/stuck", 0)]
    fr1.db.execute("UPDATE urls SET started_at=? WHERE url=?", (0.0, "https://example.com/stuck"))
    fr1.db.execute("COMMIT") if fr1.db.in_transaction else None
    fr1.close()
    fr2 = Frontier(db_path, lease_sec=5.0)
    try:
        assert fr2.claim_pending(1) == [("https://example.com/stuck", 0)]
    finally:
        fr2.close()

    # P1-15: ReDoS guard
    with pytest.raises(ValueError):
        C._compile_safe_regex("(a+)+$")

    # P1-17: gh_recon Windows backslash traversal neutralization
    dest = _safe_repo_artifact(tmp_path, r"..\..\evil", ".md")
    assert dest.resolve().is_relative_to(tmp_path.resolve())

    # P2-1 & P2-10: scrub_credentials & valid bounded dumps_json
    scrubbed = scrub_credentials("socks5://user:pass@1.2.3.4:1080 Authorization: Basic dXNlcjpw github_pat_1234567890abcdef")
    assert "pass" not in scrubbed and "dXNlcjpw" not in scrubbed and "1234567890abcdef" not in scrubbed
    bounded = dumps_json({"ok": True, "big": "x" * 50000}, max_chars=400)
    parsed = json.loads(bounded)
    assert parsed["ok"] is True and parsed["_truncated"] is True


def test_phase2_windows_junction_acl_bom_and_quote_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    from agent_reach.utils import paths as ar_paths

    # Unprivileged NTFS directory junction blocking (cmd /c mklink /J)
    victim = tmp_path / "victim_dir"
    victim.mkdir()
    junction = tmp_path / "junc_dir"
    subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(junction), str(victim)], check=True, stdout=subprocess.DEVNULL)
    with pytest.raises(ar_paths.PrivatePathError):
        ar_paths.ensure_no_symlink_path(junction / "secret.txt")
    with pytest.raises(ar_paths.PrivatePathError):
        ar_paths.make_private_dir(junction / "sub")
    with pytest.raises(ar_paths.PrivatePathError):
        ar_paths.atomic_write_private_text(junction / "secret.txt", "leak")
    with pytest.raises(ar_paths.PrivatePathError):
        ar_paths.read_small_text_no_follow(junction / "secret.txt", max_bytes=1024)
    assert not (victim / "secret.txt").exists()

    # Protected owner-only Win32 SDDL DACLs & UTF-8 BOM fallback & PowerShell quote escape
    priv_file = tmp_path / "vault" / "cred.txt"
    ar_paths.atomic_write_private_text(priv_file, "secret-token")
    assert ar_paths.is_windows_owner_only(priv_file.parent)
    assert ar_paths.is_windows_owner_only(priv_file)

    bom_file = tmp_path / "bom.txt"
    bom_file.write_bytes(b"\xef\xbb\xbfhello-bom")
    assert ar_paths.read_small_text_no_follow(bom_file, max_bytes=128) == "hello-bom"

    monkeypatch.setattr(ar_paths.sys, "platform", "win32")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "O'Hara"))
    cmd_ps = ar_paths.render_ytdlp_fix_command()
    assert "O''Hara" in cmd_ps


def test_phase2_c4ai_browser_config_and_adapters(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from crawl.engines import c4ai_engine

    seen: dict = {}

    class _FakeBrowserConfig:
        def __init__(self, **kw):
            seen["browser_kw"] = kw

    class _FakeRunConfig:
        def __init__(self, **kw):
            seen["run_kw"] = kw

    class _FakeCrawler:
        def __init__(self, config=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def arun(self, url, config=None):
            return types.SimpleNamespace(
                success=True,
                redirected_url=url,
                html="<html><title>C4AI Mock</title><body><p>Body text</p></body></html>",
                markdown="Body text",
                metadata={"title": "C4AI Mock"},
            )

    fake_c4 = types.SimpleNamespace(
        AsyncWebCrawler=_FakeCrawler,
        BrowserConfig=_FakeBrowserConfig,
        CacheMode=types.SimpleNamespace(BYPASS="bypass"),
        CrawlerRunConfig=_FakeRunConfig,
    )
    monkeypatch.setitem(sys.modules, "crawl4ai", fake_c4)
    p = c4ai_engine.run("https://example.com/", cookies="sid=abc", headers={"X-Test": "1"})
    assert p.ok() and p.status == 200
    assert seen["browser_kw"]["cookies"] == [{"name": "sid", "value": "abc", "url": "https://example.com/"}]
    assert seen["browser_kw"]["headers"] == {"X-Test": "1"}
    assert "cookies" not in seen["run_kw"] and "extra_headers" not in seen["run_kw"]

    # CDP loopback binding in _launch_fpchromium when enable_cdp=True
    captured_args: list[str] = []

    class _FakeCtx:
        def set_default_timeout(self, _ms: int) -> None:
            pass

    class _FakePW:
        class _Chrom:
            @staticmethod
            def launch_persistent_context(_d: str, **kw):
                captured_args.extend(kw.get("args", []))
                return _FakeCtx()

        chromium = _Chrom()

    class _FakeSyncPW:
        def start(self):
            return _FakePW()

    monkeypatch.setitem(sys.modules, "patchright", types.ModuleType("patchright"))
    monkeypatch.setitem(sys.modules, "patchright.sync_api", types.SimpleNamespace(sync_playwright=lambda: _FakeSyncPW()))
    monkeypatch.setattr(bl, "_find_fpchromium", lambda: r"C:\fake\chrome.exe")
    b = bl._launch_fpchromium(None, True, "test", "cdp-pin", False, enable_cdp=True)
    assert "--remote-debugging-address=127.0.0.1" in captured_args
    assert any(a.startswith("--remote-debugging-port=") for a in captured_args)

    # _PydollPageAdapter.close and _ZendriverPageAdapter
    closed_flags = {"pydoll": False, "zd": False}
    loop = asyncio.new_event_loop()
    try:
        class _FakePydollTab:
            async def close(self):
                closed_flags["pydoll"] = True

        py_adp = bl._PydollPageAdapter(loop, _FakePydollTab())
        py_adp.close()
        assert closed_flags["pydoll"] is True

        class _FakeZDTab:
            target = types.SimpleNamespace(title="ZD Title", url="https://example.com/zd")

            async def evaluate(self, js, return_by_value=True):
                return "ZD Eval Title" if "document.title" in js else "https://example.com/zd"

            async def get_content(self):
                return "<html>zd</html>"

            async def close(self):
                closed_flags["zd"] = True

        class _FakeZDRaw:
            async def get(self, url):
                return _FakeZDTab()

        zd_br = bl.Browser(engine="zendriver", raw=_FakeZDRaw(), kind="zendriver", extra={"_loop": loop})
        zd_pg = zd_br.new_page()
        zd_pg.goto("https://example.com/zd")
        assert zd_pg.title() == "ZD Eval Title"
        assert zd_pg.url == "https://example.com/zd"
        assert zd_pg.content() == "<html>zd</html>"
        zd_pg.close()
        assert closed_flags["zd"] is True
    finally:
        loop.close()


def test_phase2_platforms_rerank_nat64_registry_and_mcp_guards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import ddgs.similarity
    from agent_reach.reading import platforms as ar_platforms, search_registry as ar_reg
    from agent_reach.integrations import mcp_server as ar_mcp

    # NAT64, 6to4, and IPv4-mapped SSRF unwrap
    for bad_ip in ("64:ff9b::127.0.0.1", "2002:7f00:0001::1", "::ffff:127.0.0.1"):
        monkeypatch.setattr(ar_platforms, "_resolve", lambda *_a, ip=bad_ip: {ip})
        with pytest.raises(ar_platforms.Failure) as exc_info:
            ar_platforms.validate_url("https://example.com/")
        assert exc_info.value.state == "network_policy_rejected"

    # _token_rerank handles canonicalized www. URLs rather than acting as no-op
    class _ReverseRanker:
        def rank(self, docs, _query):
            return list(reversed(docs))

    monkeypatch.setattr(ddgs.similarity, "SimpleFilterRanker", _ReverseRanker)
    order = ["example.com/a", "example.com/b"]
    catalog = {
        "example.com/a": {"url": "https://www.example.com/a", "title": "A", "snippet": "alpha"},
        "example.com/b": {"url": "https://www.example.com/b", "title": "B", "snippet": "beta"},
    }
    assert ar_platforms._token_rerank(order, catalog, "beta") == ["example.com/b", "example.com/a"]

    # Wikipedia URL encoding with ? and # + _ytdlp credential scrubbing
    monkeypatch.setattr(
        ar_reg,
        "_json",
        lambda *_a, **_kw: {"data": {"query": {"search": [{"title": "C# & FAQ?", "snippet": "x"}]}}},
    )
    rows, _ = ar_reg._wikipedia("C#", 5, 1, language="en")
    assert rows[0]["url"] == "https://en.wikipedia.org/wiki/C%23_%26_FAQ%3F"

    monkeypatch.setattr(
        ar_platforms,
        "run_command",
        lambda *_a, **_kw: (1, "", "ERROR: http://user:secretpass@proxy.local:8080 failed"),
    )
    with pytest.raises(ar_platforms.Failure) as yt_exc:
        ar_reg._ytdlp("python", 5, 1)
    assert "secretpass" not in yt_exc.value.reason

    # MCP research(plan) size/depth bounds & Path.home() scrubbing
    huge_plan = {"schema_version": 1, "blob": "x" * 70000}
    with pytest.raises(ValueError, match="maximum serialized size"):
        ar_mcp._validate_arguments("research", {"plan": huge_plan})
    nested: dict = {}
    cur = nested
    for _ in range(15):
        cur["k"] = {}
        cur = cur["k"]
    with pytest.raises(ValueError, match="maximum nesting depth"):
        ar_mcp._validate_arguments("research", {"plan": nested})

    scrubbed_err = ar_mcp._scrub_home(f"Cannot access {Path.home() / 'secret'}")
    assert str(Path.home()) not in scrubbed_err
    assert "~" in scrubbed_err

    # Sentinel rule upsert idempotency
    from scripts import sync_mcp_and_skills as sync_mod

    rule_file = tmp_path / "RULES.md"
    rule_file.write_text("# Top\n\nExisting custom line.\n", encoding="utf-8")
    sync_mod._upsert_sentinel_block(rule_file, "rule-v1")
    sync_mod._upsert_sentinel_block(rule_file, "rule-v2")
    txt = rule_file.read_text(encoding="utf-8")
    assert txt.count(sync_mod.SENTINEL_BEGIN) == 1
    assert txt.count(sync_mod.SENTINEL_END) == 1
    assert "rule-v2" in txt and "rule-v1" not in txt and "Existing custom line." in txt


def test_round2_remediation_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error
    import urllib.request
    from agent_reach.reading import browser as ar_browser, search_registry as ar_reg, state as ar_state
    from agent_reach.utils import paths as ar_paths
    from core import net_guard as ng
    from crawl import crawl as C
    from crawl.engines import http_engine as he
    from scripts import sync_mcp_and_skills as sync_mod

    # R2-P0-1: MCP audit rejects pydoll/zendriver and route guard returns False when .route is absent
    for disallowed in ("pydoll", "zendriver"):
        res = json.loads(asyncio.run(crawl_mcp.crawl_browser_audit(url="https://example.com/", engine=disallowed)))
        assert res["ok"] is False and res["state"] == "rejected"
    assert ng.install_playwright_route_guard(object(), allow_private=False) is False

    # R2-P2-1: obfuscated shorthand/octal/hex/Unicode-dot IPv4 forms are blocked
    for obf_url in ("http://127.1:8080/x", "http://0x7f.1/a", "http://0177.0.0.1/b", "http://127\u30020\u30020\u30021/c"):
        assert ng.is_safe_subresource_url(obf_url, allow_private=False) is False

    # R2-P0-2: http_engine strips Cookie and Authorization across cross-origin redirects
    import curl_cffi.requests as cr

    monkeypatch.setattr(
        he,
        "validate_public_url",
        lambda u, allow_private=False: (u, ["93.184.216.34"]),
    )
    seen_hdrs: list[dict] = []

    class _HopResp:
        def __init__(self, url, status, loc=None):
            self.url = url
            self.status_code = status
            self.headers = {"location": loc} if loc else {"content-type": "text/html"}
            self.content = b"<html><body><p>Final page</p></body></html>"

    def _fake_cr_get(cur, **kw):
        seen_hdrs.append(dict(kw.get("headers") or {}))
        if cur.startswith("https://origin-a.example"):
            return _HopResp(cur, 302, "https://origin-b.example/landing")
        return _HopResp(cur, 200)

    monkeypatch.setattr(cr, "get", _fake_cr_get)
    page = he.run(
        "https://origin-a.example/start",
        cookies="sid=secret",
        headers={"Authorization": "Bearer topsecret", "X-Keep": "ok"},
        max_retries=0,
    )
    assert page.ok() and len(seen_hdrs) == 2
    assert seen_hdrs[0].get("Cookie") == "sid=secret" and seen_hdrs[0].get("Authorization") == "Bearer topsecret"
    assert "Cookie" not in seen_hdrs[1] and "Authorization" not in seen_hdrs[1]
    assert seen_hdrs[1].get("X-Keep") == "ok"

    # R2-P1-1: browser.read_dom without cap-browser-mcp does not raise NameError for shutil
    empty_center = tmp_path / "empty_center"
    empty_center.mkdir()
    monkeypatch.setattr(ar_browser.shutil, "which", lambda _name: None)
    with pytest.raises(ar_browser.BrowserError) as br_exc:
        ar_browser.read_dom(
            "https://example.com/",
            center=empty_center,
            validate_url=lambda u: (u, "93.184.216.34"),
            deadline=1e12,
            session_factory=type("CustomSession", (), {}),
        )
    assert br_exc.value.state == "dependency_missing"

    # R2-P1-2 & P2-4: _safe_https_opener includes HTTPErrorProcessor and strips case-variant auth headers
    opener = ar_reg._safe_https_opener({"edith.xiaohongshu.com"})
    assert any(isinstance(h, urllib.request.HTTPErrorProcessor) for h in opener.handlers)
    redir = next(h for h in opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
    req = urllib.request.Request(
        "https://edith.xiaohongshu.com/a",
        headers={"Cookie": "s=1", "X-s": "sig", "X-s-common": "c", "X-Rap-Param": "r", "Accept": "application/json"},
    )
    next_req = redir.redirect_request(req, None, 302, "Found", {}, "https://edith.xiaohongshu.com/b")
    assert next_req is not None
    low_keys = {k.lower() for k in next_req.headers} | {k.lower() for k in getattr(next_req, "unredirected_hdrs", {})}
    assert not (low_keys & {"cookie", "x-s", "x-s-common", "x-rap-param"})
    with pytest.raises(urllib.error.HTTPError):
        redir.redirect_request(req, None, 302, "Found", {}, "https://edith.xiaohongshu.com:8443/b")

    # R2-P1-3: FILE_ATTRIBUTE_REPARSE_POINT (0x400) triggers _is_reparse_redirect even with unknown tag
    if sys.platform == "win32":
        fake_st = types.SimpleNamespace(st_mode=0, st_file_attributes=0x400, st_reparse_tag=0xA000001D)
        assert ar_paths._is_reparse_redirect(fake_st) is True

    # R2-P2-7: nested State.locked() on same thread does not deadlock
    st_obj = ar_state.State(tmp_path / "state-reenter")
    with st_obj.locked():
        with st_obj.locked():
            st_obj.cooldown("web", 5)

    # R2-P1-6: _upsert_sentinel_block ignores fenced code examples and fails closed on unbalanced markers
    fenced = tmp_path / "FENCED.md"
    fenced.write_text("# Doc\n\n```md\n<!-- BEGIN web-search-crawl-default -->\nexample\n<!-- END web-search-crawl-default -->\n```\n", encoding="utf-8")
    r_f = sync_mod._upsert_sentinel_block(fenced, "real-rule")
    assert r_f["ok"] is True and r_f["changed"] is True
    assert "```md\n<!-- BEGIN web-search-crawl-default -->\nexample\n<!-- END web-search-crawl-default -->\n```" in fenced.read_text(encoding="utf-8")

    broken = tmp_path / "BROKEN.md"
    orig_broken = "# User\n<!-- BEGIN web-search-crawl-default -->\nKeep this untouched\n"
    broken.write_text(orig_broken, encoding="utf-8")
    r_b = sync_mod._upsert_sentinel_block(broken, "should-not-write")
    assert r_b["ok"] is False and broken.read_text(encoding="utf-8") == orig_broken

    # R2-P2-18: alternation-quantifier regex rejected & gh_recon.load_token clean
    from recon import gh_recon
    with pytest.raises(ValueError):
        C._compile_safe_regex("(a|a?)+$")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    _tok = gh_recon.load_token()
    assert _tok is None or isinstance(_tok, str)


def test_cloakbrowser_launch_preserves_proxy_and_blocks_unsafe_args(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class _FakeCtx:
        def __init__(self) -> None:
            self.timeout_ms: int | None = None

        def set_default_timeout(self, ms: int) -> None:
            self.timeout_ms = ms

    def _fake_launch_persistent_context(**kw):
        captured.clear()
        captured.update(kw)
        return _FakeCtx()

    fake_cb = types.ModuleType("cloakbrowser")
    fake_cb.launch_persistent_context = _fake_launch_persistent_context  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cloakbrowser", fake_cb)

    b = bl._launch_cloakbrowser(
        "http://u:p@127.0.0.1:8888",
        True,
        None,
        "cb-unit",
        True,
        timezone="Asia/Shanghai",
        locale="en-US",
    )
    assert b.engine == "cloakbrowser"
    assert captured["proxy"] == {"server": "http://127.0.0.1:8888", "username": "u", "password": "p"}
    assert "user_data_dir" in captured
    assert captured["headless"] is True
    assert "--dns-prefetch-disable" in captured["args"]  # type: ignore[operator]
    assert captured["timezone"] == "Asia/Shanghai"
    assert captured["locale"] == "en-US"
    assert "fingerprint" not in captured

    def _raise_type_error(**_kw):
        raise TypeError("unexpected keyword argument")

    fake_cb.launch_persistent_context = _raise_type_error  # type: ignore[attr-defined]
    with pytest.raises(TypeError):
        bl._launch_cloakbrowser("http://127.0.0.1:8888", True, None, "cb-unit", True)

    with pytest.raises(ValueError):
        bl._launch_cloakbrowser(None, True, None, "cb-unit", True, extra_args=["--no-sandbox"])


def test_best_prefers_cloakbrowser_and_falls_back_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bl, "_ensure_win_fonts", lambda: 5)
    monkeypatch.setattr(bl, "_launch_fpchromium", lambda *a, **kw: bl.Browser("fingerprint-chromium", object()))
    monkeypatch.setattr(bl, "_launch_patchright", lambda *a, **kw: bl.Browser("patchright", object()))

    cb_calls = 0

    def _fake_cb_ok(*_a, **_kw):
        nonlocal cb_calls
        cb_calls += 1
        return bl.Browser("cloakbrowser", object())

    monkeypatch.setattr(bl, "_cloakbrowser_ready", lambda: (True, "", {}))
    monkeypatch.setattr(bl, "_launch_cloakbrowser", _fake_cb_ok)
    b1 = bl.best()
    try:
        assert b1.engine == "cloakbrowser"
    finally:
        b1.close()
    assert cb_calls == 1

    monkeypatch.setattr(bl, "_cloakbrowser_ready", lambda: (False, "not installed", {}))
    b2 = bl.best()
    try:
        assert b2.engine == "fingerprint-chromium"
    finally:
        b2.close()
    assert cb_calls == 1

    def _fake_cb_limit(*_a, **_kw):
        nonlocal cb_calls
        cb_calls += 1
        raise RuntimeError("session limit reached")

    monkeypatch.setattr(bl, "_cloakbrowser_ready", lambda: (True, "", {}))
    monkeypatch.setattr(bl, "_launch_cloakbrowser", _fake_cb_limit)
    b3 = bl.best()
    try:
        assert b3.engine == "fingerprint-chromium"
    finally:
        b3.close()
    assert cb_calls == 2


def test_twitter_wrapper_injects_saved_credentials_and_preserves_explicit_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import agent_reach.config as ar_cfg
    from scripts import twitter_wrapper as tw

    class _FakeCfg:
        def get(self, key: str):
            return {"twitter_auth_token": "cfg_tok", "twitter_ct0": "cfg_ct0"}.get(key)

    captured: dict[str, object] = {}

    def _fake_run(cmd, env=None):
        captured["cmd"] = list(cmd)
        captured["env"] = dict(env or {})
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(ar_cfg, "Config", _FakeCfg)
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.delenv("TWITTER_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TWITTER_CT0", raising=False)

    assert tw.main(["status"]) == 0
    assert captured["env"]["TWITTER_AUTH_TOKEN"] == "cfg_tok"  # type: ignore[index]
    assert captured["env"]["TWITTER_CT0"] == "cfg_ct0"  # type: ignore[index]

    monkeypatch.setenv("TWITTER_AUTH_TOKEN", "explicit_tok")
    assert tw.main(["likes", "-n", "2"]) == 0
    assert captured["env"]["TWITTER_AUTH_TOKEN"] == "explicit_tok"  # type: ignore[index]
    assert captured["env"]["TWITTER_CT0"] == "cfg_ct0"  # type: ignore[index]


def test_best_seat_semaphore_routes_concurrent_call_to_fpchromium_and_releases_on_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bl, "_ensure_win_fonts", lambda: 5)
    monkeypatch.setattr(bl, "_cloakbrowser_ready", lambda: (True, "", {}))
    monkeypatch.setattr(bl, "_launch_fpchromium", lambda *a, **kw: bl.Browser("fingerprint-chromium", object()))
    monkeypatch.setattr(bl, "_launch_patchright", lambda *a, **kw: bl.Browser("patchright", object()))

    cb_calls = 0

    def _fake_cb(*_a, **_kw):
        nonlocal cb_calls
        cb_calls += 1
        return bl.Browser("cloakbrowser", object())

    monkeypatch.setattr(bl, "_launch_cloakbrowser", _fake_cb)

    b1 = bl.best()
    try:
        assert b1.engine == "cloakbrowser"
        assert cb_calls == 1
        b2 = bl.best()
        try:
            assert b2.engine == "fingerprint-chromium"
            assert cb_calls == 1  # concurrent call did not even attempt CloakBrowser
        finally:
            b2.close()
    finally:
        b1.close()
        b1.close()  # idempotent double close must not over-release semaphore

    b3 = bl.best()
    try:
        assert b3.engine == "cloakbrowser"
        assert cb_calls == 2
    finally:
        b3.close()


def test_browser_engine_ephemeral_profile_isolation_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import crawl.engines.browser_engine as be

    seen_profiles: list[tuple[str, bool, Path]] = []

    def _fake_launch(engine, proxy=None, headless=True, profile="default", fresh=False, **_kw):
        pdir = tmp_path / f"prof-{len(seen_profiles)}"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "SingletonLock").write_text("lock", encoding="utf-8")
        seen_profiles.append((str(profile), bool(fresh), pdir))

        class _FakePage:
            url = "https://example.com/"

            def goto(self, _u, **_k):
                if len(seen_profiles) == 2:
                    raise RuntimeError("nav boom")
                return types.SimpleNamespace(status=200)

            def wait_for_timeout(self, _ms):
                pass

            def content(self):
                return "<html><head><title>Example</title></head><body><p>Hello world</p></body></html>"

            def title(self):
                return "Example"

            def close(self):
                pass

        class _FakeRawCtx:
            def new_page(self):
                return _FakePage()

            def route(self, _pat, _handler):
                pass

            def close(self):
                pass

        return bl.Browser("cloakbrowser", _FakeRawCtx(), extra={"_profile_dir": str(pdir)})

    monkeypatch.setattr(bl, "launch", _fake_launch)
    monkeypatch.setattr(be, "validate_public_url", lambda u, allow_private=False: (u, ["93.184.216.34"]))
    monkeypatch.setattr(be, "install_playwright_route_guard", lambda _pg, allow_private=False: True)

    p_ok = be.run("https://example.com/")
    p_err = be.run("https://example.com/")

    assert p_ok.status == 200 and p_ok.meta.get("browser_engine") == "cloakbrowser"
    assert "nav boom" in p_err.error
    assert len(seen_profiles) == 2
    assert seen_profiles[0][0] != seen_profiles[1][0]
    assert seen_profiles[0][1] is True and seen_profiles[1][1] is True
    assert not seen_profiles[0][2].exists()
    assert not seen_profiles[1][2].exists()





def test_cli_page_budget_and_normalized_batch(tmp_path, monkeypatch):
    from crawl import crawl as cli

    doc = "https://example.org/doc"
    root = tmp_path / "crawl"
    frontier = Frontier(root / ".crawl" / "state.sqlite")
    try:
        for i in range(4):
            frontier.add(doc + str(i), 0)
    finally:
        frontier.close()

    visits = []

    async def process(rows, **kw):
        for url, _ in rows:
            visits.append(url)
            with kw["frontier"].publish_claim(url, kw["lease_token"]):
                kw["frontier"].mark(url, "skip", err="robots")
        return []

    monkeypatch.setattr(cli, "_run_pool", process)
    assert cli.main(["crawl", doc, "--out", str(root), "--resume", "--max-pages", "2"]) == 0
    assert len(visits) == 2
    visits.clear()
    cli.main(["batch", doc, doc + "#section", "--out", str(tmp_path / "batch")])
    assert visits == [doc]
