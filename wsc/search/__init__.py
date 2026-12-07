"""L3 Federated & 59-Platform Search package (`catalog`, `providers`, `bandit`, `fusion`, `deep_research`)."""

from wsc.search.bandit import BanditRouter
from wsc.search.catalog import PLATFORM_ALIASES, PLATFORM_CATALOG, list_all_platforms, resolve_platform, route_url
from wsc.search.deep_research import deep_research, federated_search
from wsc.search.fusion import fuse_and_deduplicate, rerank
from wsc.search.providers import available_tier0_providers, fetch_via_exa

# Backward-compatible alias
deduplicate = fuse_and_deduplicate

__all__ = [
    "PLATFORM_ALIASES",
    "PLATFORM_CATALOG",
    "BanditRouter",
    "available_tier0_providers",
    "deduplicate",
    "deep_research",
    "federated_search",
    "fetch_via_exa",
    "fuse_and_deduplicate",
    "list_all_platforms",
    "rerank",
    "resolve_platform",
    "route_url",
]
