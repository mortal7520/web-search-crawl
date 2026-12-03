"""WebSearchCrawl v3.0 — Modular Detachable Microkernel & 10x Capsule Architecture."""

from __future__ import annotations

__version__ = "3.0.0"

from .contracts import (
    CapsuleManifest,
    ContentSignals,
    ContractCase,
    FetchOutcome,
    FetchRequest,
    RouteRecipe,
    RowFieldSpec,
    RowSchemaAST,
    SlotStatus,
)

__all__ = [
    "__version__",
    "CapsuleManifest",
    "ContentSignals",
    "ContractCase",
    "FetchOutcome",
    "FetchRequest",
    "RouteRecipe",
    "RowFieldSpec",
    "RowSchemaAST",
    "SlotStatus",
]
