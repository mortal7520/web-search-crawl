"""Compounding local retrieval memory combining SQLite WAL/FTS5 provenance with LanceDB columnar vectors."""

from .store import (
    MemoryStore,
    close_stores,
    default_memory_dir,
    get_store,
    hybrid_query,
    ingest_page,
    is_enabled,
)

__all__ = [
    "MemoryStore",
    "close_stores",
    "default_memory_dir",
    "get_store",
    "hybrid_query",
    "ingest_page",
    "is_enabled",
]
