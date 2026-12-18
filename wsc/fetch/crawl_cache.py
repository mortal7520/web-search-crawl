"""Keep Crawl4AI's optional cache inside WSC. Never run upstream data migrations."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from wsc.kernel.config import APP_ROOT, file_lock


def cache_root() -> Path:
    # Crawl4AI captures defaults at import time. Check before the first import,
    # including map/extract, which import the package but never need its SQL cache.
    configured = os.environ.get("CRAWL4_AI_BASE_DIRECTORY")
    if not configured or not configured.strip():
        raise RuntimeError("Crawl4AI cache directory is unset")
    base = Path(configured).resolve()
    directory = (base / ".crawl4ai").resolve()
    if not base.is_relative_to(APP_ROOT.resolve()) or directory.parent != base or base == Path.home().resolve():
        raise RuntimeError("Crawl4AI cache must be under WSC_APP_ROOT, outside the home cache")
    return directory


async def cache_mode(enabled: bool) -> Any:
    """Use the upstream schema helpers, excluding 0.9.6's unsafe run_migration().

    Its no-argument migration opens HOME instead of manager.db_path and hashes
    even existing blob IDs. An unversioned/outdated populated cache is left
    untouched. Fetch without SQL caching until it can be reviewed separately.
    """
    root = cache_root()
    from crawl4ai import CacheMode
    from crawl4ai.async_database import async_db_manager as manager

    if not enabled:
        return CacheMode.DISABLED
    db_path = root / "crawl4ai.db"
    version = manager.version_manager
    if Path(manager.db_path).resolve() != db_path or version.version_file.resolve() != root / "version.txt":
        return CacheMode.DISABLED
    # Crawl4AI 0.9.6 persists the body but omits the HTTP status and final
    # redirect URL. Keep the writes, require fresh transport evidence on reads.
    mode = CacheMode.WRITE_ONLY
    if manager._initialized:
        return mode

    def prepare() -> bool:
        # The singleton spans event loops (CLI daemon and MCP threads). Do
        # blocking file-lock acquisition off-loop and publish readiness last.
        with file_lock(root / ".wsc-init.lock"):
            if manager._initialized:
                return True
            fresh = not db_path.exists()
            if not fresh and version.needs_update():
                return False
            asyncio.run(manager.ainit_db())
            if fresh:
                asyncio.run(manager.update_db_schema())
                version.update_version()
            manager._initialized = True
            return True

    return mode if await asyncio.to_thread(prepare) else CacheMode.DISABLED
