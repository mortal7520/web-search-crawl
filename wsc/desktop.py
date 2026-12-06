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


def cua_call(tool_name: str, args: dict[str, Any] | None = None, *, screenshot_out: Path | None = None, timeout: float = 10.0) -> dict[str, Any] | None:
    """Invoke a read-only CuaDriver daemon tool via `cua-driver.exe call <tool> <json>`."""
    exe = find_cua_driver()
    if not exe:
        return None
    cmd = [exe, "call", tool_name]
    if screenshot_out is not None:
        cmd.extend(["--screenshot-out-file", str(screenshot_out)])
    if args:
        cmd.append(json.dumps(args, ensure_ascii=False))
    try:
        rc, out_b, _ = run_cmd(cmd, timeout=timeout)
        if rc != 0 or not out_b:
            return None
        return json.loads(out_b.decode("utf-8", errors="replace"))
    except Exception:
        return None


def _search_uia_tree(node: Any, needle: str) -> dict[str, Any] | None:
    if isinstance(node, list):
        for item in node:
            if hit := _search_uia_tree(item, needle):
                return hit
        return None
    if not isinstance(node, dict):
        return None
    label = " ".join(str(node.get(k) or "") for k in ("name", "title", "label", "text", "value")).lower()
    bounds = node.get("bounds") or node.get("rect") or node.get("frame")
    if needle and needle in label and isinstance(bounds, dict) and bounds.get("width", 0) > 0 and bounds.get("height", 0) > 0:
        cx = int(round(float(bounds.get("x", 0)) + float(bounds.get("width", 0)) / 2.0))
        cy = int(round(float(bounds.get("y", 0)) + float(bounds.get("height", 0)) / 2.0))
        return {"found": True, "x": cx, "y": cy, "matched_label": label.strip()[:120]}
    for child_key in ("children", "elements", "controls", "windows"):
        if child_key in node:
            if hit := _search_uia_tree(node[child_key], needle):
                return hit
    return None


def query_cua_uia(
    target_description: str,
    *,
    app: str = "",
    pid: int | None = None,
    window_id: int | None = None,
    screenshot_out: Path | None = None,
) -> dict[str, Any] | None:
    """Query live Windows UIA tree through running `cua-driver.exe` daemon (0 GPU cost)."""
    if not is_module_enabled("desktop_cua"):
        return None
    if pid is None and app:
        wins = cua_call("list_windows", {"app": app, "on_screen_only": True})
        wlist = (wins.get("windows") if isinstance(wins, dict) else wins) or []
        if isinstance(wlist, list) and wlist:
            top = wlist[0]
            pid = top.get("pid")
            window_id = top.get("window_id")
    if pid is None:
        return None
    req: dict[str, Any] = {"pid": int(pid)}
    if window_id is not None:
        req["window_id"] = int(window_id)
    state = cua_call("get_window_state", req, screenshot_out=screenshot_out)
    if not state:
        return None
    return _search_uia_tree(state, (target_description or "").strip().lower())


def resolve_click_target(
    *,
    uia_match: dict[str, Any] | None,
    screenshot_path: str | Path | None,
    target_description: str,
    width: int,
    height: int,
    app: str = "",
    pid: int | None = None,
    window_id: int | None = None,
    vision_url: str = "",
) -> dict[str, Any]:
    """UFO2/UFO3 hybrid pattern: live CuaDriver UIA query first (0 GPU), else local RTX 5070 Ti Qwen3-VL loopback."""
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

    # Try live CuaDriver UIA tree before invoking RTX GPU vision
    if (app or pid is not None) and (live_uia := query_cua_uia(
        target_description,
        app=app,
        pid=pid,
        window_id=window_id,
        screenshot_out=Path(screenshot_path) if screenshot_path else None,
    )):
        return {
            "source": "cua_driver_uia",
            "found": True,
            "x": int(live_uia["x"]),
            "y": int(live_uia["y"]),
            "confidence": 1.0,
            "reason": f"uia_live_match:{live_uia.get('matched_label', '')}",
        }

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
