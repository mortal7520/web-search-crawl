"""Async Write-Behind Event Bus decoupling SQLite/WARC/Memory/Graph I/O from the hot fetch path.

Fixes two major v2 bottlenecks simultaneously:
1. Eliminates 4 synchronous SQLite commits per URL on the fetch thread by micro-batching on a
   background daemon worker (with synchronous `flush()` for tests and `atexit` safety).
2. Connects the previously unwired `WarcArchiveStore` and `LocalKnowledgeGraph` (`memory/graph.py`)
   to real crawls while strictly enforcing `Content-Signal: use=immediate` / `ai-input=no` retention gates!
"""

from __future__ import annotations

import atexit
import contextlib
import os
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any

from .contracts import ContentSignals


@dataclass
class PostFetchEvent:
    page: Any
    raw_bytes: bytes
    headers: dict[str, str]
    signals: ContentSignals
    started_ts: float
    query: str | None = None
    policy: str = "auto"
    allow_memory: bool = True
    archive_warc: bool = True


class AsyncWriteBehindBus:
    """Bounded micro-batching post-fetch persistence bus."""

    def __init__(self, *, max_queue: int = 2048, batch_size: int = 32, flush_interval_sec: float = 0.15) -> None:
        self.batch_size = max(1, int(batch_size))
        self.flush_interval_sec = max(0.02, float(flush_interval_sec))
        self._q: queue.Queue[PostFetchEvent | None] = queue.Queue(maxsize=max_queue)
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._lock = threading.Lock()
        self._pending = 0
        self._processed = 0
        self._stopped = False
        self._worker = threading.Thread(target=self._loop, name="wsc-write-behind-bus", daemon=True)
        self._worker.start()

    def publish(self, event: PostFetchEvent, *, sync_override: bool | None = None) -> None:
        force_sync = sync_override if sync_override is not None else (os.environ.get("WSC_BUS_SYNC") == "1")
        if force_sync or self._stopped:
            self._process_batch([event])
            return
        overflow = False
        with self._lock:
            if self._stopped:
                overflow = True
            else:
                try:
                    self._q.put_nowait(event)
                    self._pending += 1
                    self._idle_event.clear()
                except queue.Full:
                    overflow = True
        if overflow:
            self._process_batch([event])

    def _loop(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                self._q.task_done()
                break
            batch = [item]
            deadline = time.monotonic() + self.flush_interval_sec
            while len(batch) < self.batch_size:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                try:
                    nxt = self._q.get(timeout=rem)
                except queue.Empty:
                    break
                if nxt is None:
                    self._process_batch(batch)
                    for _ in batch:
                        self._q.task_done()
                    self._q.task_done()
                    self._mark_done(len(batch))
                    return
                batch.append(nxt)
            self._process_batch(batch)
            for _ in batch:
                self._q.task_done()
            self._mark_done(len(batch))

    def _mark_done(self, n: int) -> None:
        with self._lock:
            self._pending = max(0, self._pending - n)
            self._processed += n
            if self._pending == 0:
                self._idle_event.set()

    def _process_batch(self, events: list[PostFetchEvent]) -> None:
        from crawl.models import domain_of, estimate_boilerplate_ratio, looks_challenged
        from telemetry import ledger as telemetry_ledger

        for ev in events:
            p = ev.page
            with contextlib.suppress(Exception):
                body = p.markdown or p.text or ""
                chal = looks_challenged(p.status, p.html, p.text)
                usable = bool(p.ok() and not chal and len(body.strip()) > 0)
                dom = domain_of(p.url) or "unknown"
                bp = estimate_boilerplate_ratio(p.markdown, p.text) if p.markdown else 0.0
                cache_hit = 2 if p.meta.get("cache_hit") == "304_not_modified" else (1 if p.meta.get("cache_hit") else 0)
                telemetry_ledger.record_event(
                    op="fetch",
                    domain_or_platform=dom,
                    domain_tier=str(p.meta.get("domain_tier") or ""),
                    engine=p.engine or "unknown",
                    policy=ev.policy,
                    cache_hit=cache_hit,
                    challenge_detected=chal,
                    total_ms=round(max(0.05, (time.time() - ev.started_ts) * 1000.0), 2),
                    extracted_tokens=max(0, len(body) // 4),
                    boilerplate_est=bp,
                    usable=usable,
                    quality_score=(max(0.1, 1.0 - bp) if usable else 0.0),
                )
                can_persist = usable and ev.allow_memory and ev.signals.allow_persistent_storage
                if can_persist and ev.policy not in {"cookie_browser", "cache_fresh"}:
                    if ev.archive_warc and os.environ.get("WSC_WARC_DISABLE") not in {"1", "true"} and not os.environ.get("PYTEST_CURRENT_TEST"):
                        from crawl.warc_store import get_warc_store

                        raw_payload = ev.raw_bytes or (p.html or body).encode("utf-8", "ignore")
                        if raw_payload:
                            get_warc_store().archive_response(
                                url=p.url,
                                status=p.status,
                                headers=ev.headers,
                                body=raw_payload,
                            )
                    from memory import store as memory_store

                    ing = memory_store.ingest_page(p)
                    if ing.get("ingested") and not os.environ.get("PYTEST_CURRENT_TEST"):
                        from memory.graph import LocalKnowledgeGraph

                        g = LocalKnowledgeGraph()
                        try:
                            g.ingest_chunk(
                                chunk_id=f"{ing.get('url_norm', p.url)}#0",
                                url=p.url,
                                title=p.title or p.url,
                                text=body[:2400],
                            )
                        finally:
                            g.close()

    def flush(self, timeout: float = 5.0) -> bool:
        return self._idle_event.wait(timeout=max(0.05, float(timeout)))

    def shutdown(self, timeout: float = 3.0) -> None:
        with self._lock:
            self._stopped = True
        self.flush(timeout=max(0.2, timeout * 0.7))
        with contextlib.suppress(Exception):
            self._q.put(None, timeout=0.5)
        self._worker.join(timeout=timeout)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"pending": self._pending, "processed": self._processed}


_BUS: AsyncWriteBehindBus | None = None
_BUS_LOCK = threading.Lock()


def get_bus() -> AsyncWriteBehindBus:
    global _BUS
    with _BUS_LOCK:
        if _BUS is None:
            _BUS = AsyncWriteBehindBus()
        return _BUS


def shutdown_bus() -> None:
    global _BUS
    with _BUS_LOCK:
        b = _BUS
        _BUS = None
    if b is not None:
        b.shutdown()


atexit.register(shutdown_bus)
