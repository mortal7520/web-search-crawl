"""L4b Desktop package (`cua_vision` + L0 `tailnet` re-exports)."""

from wsc.desktop.cua_vision import _search_uia_tree, cua_call, find_cua_driver, query_cua_uia, resolve_click_target
from wsc.kernel.tailnet import probe_tailnet_peers, resolve_tailnet_endpoint, tailnet_fetch_remote

__all__ = [
    "_search_uia_tree",
    "cua_call",
    "find_cua_driver",
    "probe_tailnet_peers",
    "query_cua_uia",
    "resolve_click_target",
    "resolve_tailnet_endpoint",
    "tailnet_fetch_remote",
]
