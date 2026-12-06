"""Opt-in detachable Tailnet cross-machine offload capsule (jdcloud-win / netcore-n60pro / muse).

Offloads SearXNG metasearch and background fetches to already-online Tailscale peers
(`100.64.0.0/10` CGNAT) so the local 16 GB RAM laptop never hosts heavy search/crawl workers.
Read-only Tailscale status probe; never modifies routing or reads credential files.
"""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from core.net_guard import NetGuardError, scrub_credentials, validate_public_url
from core.subproc import BoundedSubprocessError, run_bounded
from wsc.contracts import CapsuleManifest, ContractCase
from wsc.slots import hookimpl

MANIFEST = CapsuleManifest(
    id="tailnet_offload",
    slot="remote_offload",
    version="3.0.0",
    spdx_license="MIT",
    description="Opt-in Tailscale peer offload (jdcloud-win SearXNG/worker, netcore-n60pro exit probe, muse descriptor).",
    optional_deps=(),
    contracts=(
        ContractCase(
            name="tailnet_cgnat_guard",
            url="http://100.112.161.6:8888/health",
            expect_status=200,
            min_chars=2,
        ),
    ),
)

_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def is_detached() -> bool:
    if os.environ.get("WSC_TAILNET_OFFLOAD_DISABLED", "").strip().lower() in {"1", "true"}:
        return True
    dis = {x.strip().lower() for x in os.environ.get("WSC_DISABLE_CAPSULES", "").split(",") if x.strip()}
    return bool({"tailnet_offload", "tailnet-offload"} & dis)


def is_tailnet_worker_url(url: str) -> bool:
    """Allow worker transport strictly to Tailscale CGNAT (100.64.0.0/10) HTTP(S) endpoints."""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return False
        ip = ipaddress.ip_address(parsed.hostname.strip("[]"))
        return ip in _TAILSCALE_CGNAT
    except ValueError:
        return False


def find_tailscale_bin() -> str | None:
    for cand in (Path(r"D:\Apps\Tailscale\tailscale.exe"),):
        if cand.is_file():
            return str(cand)
    return shutil.which("tailscale.exe") or shutil.which("tailscale")


def probe_tailnet_peers(timeout: float = 4.0) -> list[dict[str, Any]]:
    """Read-only list of online Tailscale peers (name, ip, os, exit_node_option)."""
    exe = find_tailscale_bin()
    if not exe or is_detached():
        return []
    try:
        rc, out, _ = run_bounded([exe, "status", "--json"], timeout=timeout)
        if rc != 0 or not out:
            return []
        data = json.loads(out.decode("utf-8", errors="replace"))
        peers = []
        for p in (data.get("Peer") or {}).values():
            if not isinstance(p, dict) or not p.get("Online"):
                continue
            ips = p.get("TailscaleIPs") or []
            ipv4 = next((x for x in ips if "." in str(x)), "")
            peers.append(
                {
                    "host": str(p.get("HostName") or ""),
                    "ip": ipv4,
                    "os": str(p.get("OS") or ""),
                    "exit_node_option": bool(p.get("ExitNodeOption")),
                }
            )
        return peers
    except (BoundedSubprocessError, OSError, ValueError):
        return []


def search_remote_searxng(
    query: str,
    *,
    worker_url: str | None = None,
    limit: int = 8,
    timeout: float = 12.0,
) -> list[dict[str, Any]]:
    """Query a self-hosted SearXNG running on a Tailnet peer (e.g., jdcloud-win `100.112.161.6`)."""
    if is_detached():
        return []
    base = (worker_url or os.environ.get("WSC_TAILNET_SEARXNG_URL") or "").strip().rstrip("/")
    if not base or not is_tailnet_worker_url(base):
        raise ValueError("WSC_TAILNET_SEARXNG_URL must be an http(s) Tailscale CGNAT (100.64.0.0/10) address")
    qs = urllib.parse.urlencode({"q": query, "format": "json"})
    req = urllib.request.Request(f"{base}/search?{qs}", headers={"Accept": "application/json", "User-Agent": "web-search-crawl/3.0"})
    if tok := os.environ.get("WSC_TAILNET_TOKEN", "").strip():
        req.add_header("Authorization", f"Bearer {tok}")
    with urllib.request.urlopen(req, timeout=max(3.0, float(timeout))) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    out: list[dict[str, Any]] = []
    for row in (data.get("results") or [])[: max(1, min(int(limit), 30))]:
        u = str(row.get("url") or "").strip()
        try:
            validate_public_url(u, allow_private=False, resolve_dns=False)
        except NetGuardError:
            continue
        out.append(
            {
                "title": str(row.get("title") or "").strip(),
                "url": scrub_credentials(u),
                "snippet": str(row.get("content") or row.get("snippet") or "").strip()[:500],
                "engine": str(row.get("engine") or "tailnet-searxng"),
            }
        )
    return out


def doctor_probe() -> tuple[bool, str]:
    if is_detached():
        return False, "DETACHED (env)"
    peers = probe_tailnet_peers()
    return (bool(peers), f"{len(peers)} online tailnet peers") if peers else (False, "no online tailnet peers or tailscale unavailable")


class TailnetOffloadCapsule:
    MANIFEST = MANIFEST

    @hookimpl
    def wsc_manifest(self) -> CapsuleManifest:
        return MANIFEST


def create_capsule() -> TailnetOffloadCapsule:
    return TailnetOffloadCapsule()
