"""L5 Surfaces package (`cli`, `daemon`, `canary`, `mcp_crawl`, `mcp_search`, `bench`) with lazy exports to keep CLI/daemon startup fast."""

from __future__ import annotations

from typing import Any

__all__ = ["run_honest_bench"]


def __getattr__(name: str) -> Any:
    if name == "run_honest_bench":
        from wsc.surfaces.bench import run_honest_bench

        return run_honest_bench
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
