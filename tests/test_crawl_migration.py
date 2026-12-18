"""Exercise the installed DB manager in a fresh interpreter with two synthetic roots."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def test_cache_migration_isolation(tmp_path):
    root = Path(__file__).resolve().parents[1]
    home, app = tmp_path / "home", tmp_path / "app"
    home.mkdir()
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), WSC_APP_ROOT=str(app),
               CRAWL4_AI_BASE_DIRECTORY=str(app / "cache/crawl4ai"), PYTHONPATH=str(root),
               WSC_ARCHIVE_DIR=str(app / "archive"), WSC_MEMORY_DIR=str(app / "memory"),
               XDG_CACHE_HOME=str(app / "xdg"), TMP=str(tmp_path), TEMP=str(tmp_path))
    for phase in ("fresh", "repeat"):
        subprocess.run([sys.executable, "-B", __file__, str(tmp_path), phase], check=True,
                       timeout=90, cwd=tmp_path, env=env)


def exercise(root: Path, phase: str) -> None:
    # Refuse to use any inherited home or pre-existing database as test input.
    home = root / "home"
    app = root / "app"
    assert root == Path.cwd() and Path.home() == home and os.environ["HOME"] == str(home)
    assert Path(os.environ["WSC_APP_ROOT"]) == app
    assert Path(os.environ["CRAWL4_AI_BASE_DIRECTORY"]) == app / "cache/crawl4ai"
    from wsc.fetch import browsers_crawl as browser, http, router
    from wsc.fetch.crawl_cache import cache_mode, cache_root
    from wsc.surfaces import mcp_crawl
    from crawl4ai import CacheMode
    from crawl4ai.async_crawler_strategy import AsyncPlaywrightCrawlerStrategy as Strategy
    from crawl4ai.async_database import async_db_manager as db
    from crawl4ai.migrations import DatabaseMigration
    from crawl4ai.models import AsyncCrawlResponse

    legacy = home / ".crawl4ai/crawl4ai.db"
    target = cache_root() / "crawl4ai.db"
    assert target == Path(db.db_path) and target != legacy
    columns = "html,cleaned_html,markdown,extracted_content,screenshot"
    if phase == "fresh":
        assert not legacy.exists() and not target.exists()
        legacy.parent.mkdir(exist_ok=True)
        migration = DatabaseMigration(str(legacy))
        pointers = [asyncio.run(migration._store_content("fixture-" + name, name))
                    for name in ("html", "cleaned", "markdown", "extracted", "screenshots")]
        with sqlite3.connect(legacy) as conn:
            conn.execute(f"CREATE TABLE crawled_data(url TEXT PRIMARY KEY,{columns})")
            conn.execute("INSERT INTO crawled_data VALUES (?,?,?,?,?,?)", ("fixture", *pointers))
        (root / "protected.json").write_text(json.dumps(pointers))
    expected = json.loads((root / "protected.json").read_text())
    before = hashlib.sha256(legacy.read_bytes()).digest()
    initial = target.read_bytes() if phase == "repeat" else None
    if initial:
        # Simulate an upgrade or lost marker on a populated WSC cache.
        db.version_manager.version_file.unlink()
    mode = CacheMode.WRITE_ONLY if phase == "fresh" else CacheMode.DISABLED
    base = "https://93.184.216.34/"
    response = AsyncCrawlResponse(html="<p>" + "offline article body " * 40 + "</p>",
                                 response_headers={}, status_code=200)
    # Capture actual sqlite opens, including aiosqlite's worker threads.
    opened = []
    def audit(event, args):
        if event == "sqlite3.connect":
            opened.append(Path(args[0]).resolve())

    sys.addaudithook(audit)
    with patch("crawl4ai.migrations.run_migration", new_callable=AsyncMock) as migrate, \
            patch.object(Strategy, "__aenter__", new_callable=AsyncMock), \
            patch.object(Strategy, "__aexit__", new_callable=AsyncMock, return_value=False), \
            patch.object(Strategy, "crawl", new_callable=AsyncMock, return_value=response) as fetch, \
            patch.object(http, "fetch_robots_raw", return_value="User-agent: *\nAllow: /\n") as robot_bytes, \
            patch.object(router, "fetch_robots_raw", robot_bytes), \
            patch.dict(os.environ):
        os.environ.pop("PYTEST_CURRENT_TEST", None)
        assert asyncio.run(cache_mode(False)) == CacheMode.DISABLED
        one = json.loads(mcp_crawl.crawl_fetch(base + "one", engine="crawl4ai", respect_robots=True))
        assert one["ok"], one.get("error")
        batch = json.loads(mcp_crawl.crawl_batch([base + "two"], max_concurrency=1))
        assert batch["ok"], batch["pages"][0].get("error")
        site = browser.crawl_site_pages(base + "three", max_depth=0, max_pages=1, check_llms_txt=False)
        assert site["ok"]
        # Only the browser is substituted. On the second request the server
        # returns a different 2xx. The stored body alone cannot prove it.
        fetch.return_value = AsyncCrawlResponse(
            html=response.html, response_headers={}, status_code=201,
        )
        mixed = json.loads(mcp_crawl.crawl_batch([base + "two", "http://127.0.0.1/"], max_concurrency=1))
        public, denied = mixed["pages"]
        assert not mixed["ok"] and mixed["succeeded"] == mixed["failed"] == 1, public.get("error")
        assert public["status"] == 201 and public["ok"] and public["input_index"] == 0
        assert denied["input_index"] == 1 and not denied["ok"] and denied["error"].startswith("Blocked")
        again = json.loads(mcp_crawl.crawl_fetch(base + "one", engine="crawl4ai", respect_robots=True))
        assert again["ok"] and again["status"] == 201
        site = browser.crawl_site_pages(base + "three", max_depth=0, max_pages=1, check_llms_txt=False)
        assert site["ok"] and site["pages"][0]["status"] == 201
        missing = SimpleNamespace(url=base, success=True, status_code=None, html=response.html)
        with patch("crawl4ai.AsyncWebCrawler.arun", new_callable=AsyncMock, return_value=missing):
            unchecked = browser.fetch_crawl4ai(base)
            assert unchecked.status == 0 and unchecked.error == "transport_error" and not unchecked.ok()
            missing.status_code, missing.redirected_status_code = 200, 403
            denied_redirect = browser.fetch_crawl4ai(base)
            assert denied_redirect.status == 403 and not denied_redirect.ok()
        assert asyncio.run(cache_mode(True)) == mode
        migrate.assert_not_called()
        assert legacy not in opened
        assert (target in opened) == (phase == "fresh")
        cwd = Path.cwd()
        try:
            os.chdir(app)
            for empty in (None, "", " "):
                if empty is None:
                    os.environ.pop("CRAWL4_AI_BASE_DIRECTORY")
                else:
                    os.environ["CRAWL4_AI_BASE_DIRECTORY"] = empty
                rejected = browser.fetch_crawl4ai(base)
                assert not rejected.ok() and "cache directory is unset" in rejected.error
        finally:
            os.chdir(cwd)
        os.environ["CRAWL4_AI_BASE_DIRECTORY"] = str(home)
        rejected = browser.fetch_crawl4ai(base)
        assert not rejected.ok() and "cache" in rejected.error
    assert before == hashlib.sha256(legacy.read_bytes()).digest()
    with sqlite3.connect(legacy) as conn:
        assert list(conn.execute(f"SELECT {columns} FROM crawled_data").fetchone()) == expected
    if initial:
        assert initial == target.read_bytes()
    else:
        with sqlite3.connect(target) as conn:
            assert conn.execute("SELECT COUNT(*) FROM crawled_data").fetchone()[0] == 3
    print(phase, "three fetch paths, five protected pointers, no migration, zero legacy opens, missing root blocked")


if __name__ == "__main__":
    exercise(Path(sys.argv[1]), sys.argv[2])
