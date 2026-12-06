"""Bounded background persistence for telemetry, WARC, memory and graph updates."""

from __future__ import annotations

import atexit
import contextlib
from collections import deque
import logging
import os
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


_GRAPH_LOCK = threading.Lock()
_GRAPH_CACHE: tuple[str, Any] | None = None


def _get_cached_graph():
    global _GRAPH_CACHE
    from memory.graph import DEFAULT_GRAPH_DB, LocalKnowledgeGraph

    target = str(os.environ.get("WSC_GRAPH_DB") or DEFAULT_GRAPH_DB)
    with _GRAPH_LOCK:
        if _GRAPH_CACHE is not None and _GRAPH_CACHE[0] == target:
            return _GRAPH_CACHE[1]
        if _GRAPH_CACHE is not None:
            with contextlib.suppress(Exception):
                _GRAPH_CACHE[1].close()
        g = LocalKnowledgeGraph(target)
        _GRAPH_CACHE = (target, g)
        return g


def _close_cached_graph() -> None:
    global _GRAPH_CACHE
    with _GRAPH_LOCK:
        if _GRAPH_CACHE is not None:
            with contextlib.suppress(Exception):
                _GRAPH_CACHE[1].close()
            _GRAPH_CACHE = None


class AsyncWriteBehindBus:
    """Bounded micro-batching post-fetch persistence bus."""

    def __init__(self, *, max_queue: int = 2048, batch_size: int = 32, flush_interval_sec: float = 0.15) -> None:
        self.batch_size = max(1, int(batch_size))
        self.flush_interval_sec = max(0.02, float(flush_interval_sec))
        self._queue: deque[PostFetchEvent] = deque()
        self._capacity = max_queue
        self._state = threading.Condition()
        self._pending = 0
        self._flushers = 0
        self._failed = 0
        self._processed = 0
        self._stopped = False
        self._worker = threading.Thread(target=self._loop, name="wsc-write-behind-bus", daemon=True)
        self._worker.start()

    def publish(self, event: PostFetchEvent, *, sync_override: bool | None = None) -> None:
        force_sync = sync_override if sync_override is not None else (os.environ.get("WSC_BUS_SYNC") == "1")
        with self._state:
            self._pending += 1
            if not (force_sync or self._stopped) and (self._capacity <= 0 or len(self._queue) < self._capacity):
                self._queue.append(event)
                self._state.notify_all()
                return
        self._process_batch([event])

    def _loop(self) -> None:
        while True:
            with self._state:
                self._state.wait_for(lambda: self._queue or self._stopped)
                if not self._queue:
                    return
                self._state.wait_for(
                    lambda: self._flushers or self._stopped or len(self._queue) >= self.batch_size,
                    timeout=self.flush_interval_sec,
                )
                batch = [self._queue.popleft() for _ in range(min(self.batch_size, len(self._queue)))]
            self._process_batch(batch)

    def _process_batch(self, events: list[PostFetchEvent]) -> None:
        failed = 0
        for event in events:
            try:
                self._process_event(event)
            except Exception as exc:
                failed += 1
                logging.getLogger(__name__).warning("Post-fetch persistence failed (%s)", type(exc).__name__)
        with self._state:
            self._pending -= len(events)
            self._processed += len(events)
            self._failed += failed
            if self._pending == 0:
                self._state.notify_all()

    @staticmethod
    def _process_event(ev: PostFetchEvent) -> None:
        from crawl.models import domain_of, estimate_boilerplate_ratio, looks_challenged
        from telemetry import ledger as telemetry_ledger

        p = ev.page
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
        can_persist = usable and ev.allow_memory and ev.signals.allow_persistent_storage and p.content_signals.allow_persistent_storage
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
                g = _get_cached_graph()
                g.ingest_chunk(
                    chunk_id=f"{ing.get('url_norm', p.url)}#0",
                    url=p.url,
                    title=p.title or p.url,
                    text=body[:2400],
                )

    def flush(self, timeout: float = 5.0) -> bool:
        with self._state:
            self._flushers += 1
            self._state.notify_all()
            try:
                return self._state.wait_for(lambda: self._pending == 0, timeout=max(0.0, timeout))
            finally:
                self._flushers -= 1

    def shutdown(self, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._state:
            self._stopped = True
            self._state.notify_all()
        self._worker.join(timeout=max(0.0, timeout))
        if not self.flush(timeout=max(0.0, deadline - time.monotonic())):
            logging.getLogger(__name__).warning("Bus shutdown timed out with %d pending events", self.stats()["pending"])
        _close_cached_graph()

    def stats(self) -> dict[str, int]:
        with self._state:
            return {"pending": self._pending, "processed": self._processed, "failed": self._failed}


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
