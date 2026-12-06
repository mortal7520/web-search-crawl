"""Desktop UIA + RTX 5070 Ti local loopback vision fallback (`CuaDriver` + `Qwen3VL-4B`) and read-only Tailscale peer discovery."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from wsc.config import find_bin, is_module_enabled, run_cmd
from wsc.gpu import get_sidecar


def find_cua_driver() -> str | None:
    if not is_module_enabled("desktop_cua"):
        return None
    if env := os.environ.get("CUA_DRIVER_BIN", "").strip():
        return env if Path(env).is_file() else None
    return find_bin(
        "cua-driver.exe",
        "cua-driver",
        extra=(Path(r"D:\Apps\CuaDriver\bin\cua-driver.exe"), Path(r"D:\Apps\CuaDriver\current\cua-driver.exe")),
    )


def resolve_click_target(
    *,
    uia_match: dict[str, Any] | None,
    screenshot_path: str | Path | None,
    target_description: str,
    width: int,
    height: int,
    vision_url: str = "",
) -> dict[str, Any]:
    """UFO2/UFO3 hybrid pattern: CuaDriver UIA hit first (0 GPU), else local RTX 5070 Ti Qwen3-VL loopback."""
    if uia_match and uia_match.get("found"):
        return {
            "source": "uia",
            "found": True,
            "x": int(uia_match["x"]),
            "y": int(uia_match["y"]),
            "confidence": 1.0,
            "reason": "uia_tree_match",
        }
    if not is_module_enabled("desktop_cua"):
        return {"source": "detached", "found": False, "x": 0, "y": 0, "confidence": 0.0, "reason": "desktop_cua_detached"}
    if not screenshot_path or not Path(screenshot_path).is_file():
        return {"source": "none", "found": False, "x": 0, "y": 0, "confidence": 0.0, "reason": "screenshot_missing"}

    if vision_url:
        from wsc.gpu import VulkanSidecar

        sc = VulkanSidecar(base_url=vision_url, timeout=30.0)
    else:
        sc = get_sidecar("vision", timeout=45.0)
    if sc is None:
        return {"source": "none", "found": False, "x": 0, "y": 0, "confidence": 0.0, "reason": "local_vision_unavailable"}

    hit = sc.locate_ui_element(screenshot_path, target_description, width=width, height=height)
    return {"source": "rtx_vulkan:Qwen3-VL-4B", **hit}


def probe_tailnet_peers(timeout: float = 4.0) -> list[dict[str, Any]]:
    """Read-only list of online Tailscale peers (`jdcloud-win`, `netcore-n60pro`, `muse`)."""
    exe = find_bin("tailscale.exe", "tailscale", extra=(Path(r"D:\Apps\Tailscale\tailscale.exe"),))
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
