"""Backward-compatible L0 re-export shim (`wsc.kernel.cache`)."""

from wsc.kernel.cache import (
    cached_http_get,
    check_robots_txt,
    close_all,
    domain_of,
    get_preferred_engine,
    get_search_cache,
    record_domain_affinity,
    set_search_cache,
    watch_add,
    watch_list,
    watch_update,
)

__all__ = [
    "cached_http_get",
    "check_robots_txt",
    "close_all",
    "domain_of",
    "get_preferred_engine",
    "get_search_cache",
    "record_domain_affinity",
    "set_search_cache",
    "watch_add",
    "watch_list",
    "watch_update",
]
