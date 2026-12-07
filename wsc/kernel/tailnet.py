"""L0 Tailscale CGNAT peer discovery & remote SearXNG/Worker/Exit-Node client (zero upward dependencies)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from wsc.kernel.config import find_bin, run_cmd
from wsc.kernel.net_guard import is_tailnet_cgnat_url, scrub_credentials
from wsc.kernel.registry import is_module_enabled


def probe_tailnet_peers(timeout: float = 4.0) -> list[dict[str, Any]]:
    """Read-only list of online Tailscale peers (`jdcloud-win`, `netcore-n60pro`, `muse`)."""
    extras = (Path(r"D:\Apps\Tailscale\tailscale.exe"),) if os.name == "nt" else ()
    exe = find_bin("tailscale.exe", "tailscale", extra=extras) if os.name == "nt" else find_bin("tailscale")
    if not exe:
        return []
    try:
        rc, out_b, _ = run_cmd([exe, "status", "--json"], timeout=timeout)
        if rc != 0 or not out_b:
            return []
        data = json.loads(out_b.decode("utf-8", errors="replace"))
        peers: list[dict[str, Any]] = []
        for p in (data.get("Peer") or {}).values():
            if not isinstance(p, dict) or not p.get("Online"):
                continue
            ips = p.get("TailscaleIPs") or []
            ipv4 = next((str(x) for x in ips if "." in str(x)), "")
            peers.append({
                "host": str(p.get("HostName") or ""),
                "ip": ipv4,
                "os": str(p.get("OS") or ""),
                "exit_node_option": bool(p.get("ExitNodeOption")),
            })
        return peers
    except Exception:
        return []


def resolve_tailnet_endpoint(env_key: str) -> str:
    """Return validated Tailnet CGNAT (`100.64.0.0/10`) URL from environment or empty string."""
    if not is_module_enabled("desktop_tailnet"):
        return ""
    base = os.environ.get(env_key, "").strip().rstrip("/")
    return base if (base and is_tailnet_cgnat_url(base)) else ""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(newurl, code, "redirects disabled on tailnet requests", headers, fp)


def tailnet_get_json(url: str, *, timeout: float = 12.0, token_env: str = "WSC_TAILNET_TOKEN") -> dict[str, Any] | None:
    """Perform a read-only GET JSON request strictly to a Tailnet CGNAT (`100.64.0.0/10`) peer (redirects disabled)."""
    if not is_tailnet_cgnat_url(url):
        return None
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if tok := os.environ.get(token_env, "").strip():
        req.add_header("Authorization", f"Bearer {tok}")
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def tailnet_fetch_remote(target_url: str, *, timeout: float = 25.0) -> dict[str, Any] | None:
    """Offload a public fetch to an opted-in Tailnet worker (`WSC_TAILNET_WORKER_URL`, e.g. `jdcloud-win`)."""
    base = resolve_tailnet_endpoint("WSC_TAILNET_WORKER_URL")
    if not base:
        return None
    qs = urllib.parse.urlencode({"url": target_url})
    res = tailnet_get_json(f"{base}/fetch?{qs}", timeout=timeout)
    if res and res.get("ok"):
        res["offload"] = scrub_credentials(base)
        return res
    return None
