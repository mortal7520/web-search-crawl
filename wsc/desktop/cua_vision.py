"""L4b Desktop UIA (`CuaDriver`, 0 GPU) + strictly local loopback RTX 5070 Ti `Qwen3-VL-4B` vision fallback (NEVER overwrites caller's input screenshot)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from wsc.gpu import VulkanSidecar, get_sidecar
from wsc.kernel.config import find_bin, run_cmd, safe_is_file
from wsc.kernel.registry import is_module_enabled


def find_cua_driver() -> str | None:
    if not is_module_enabled("desktop_cua"):
        return None
    if env := os.environ.get("CUA_DRIVER_BIN", "").strip():
        return env if safe_is_file(env) else None
    extras = (Path(r"D:\Apps\CuaDriver\bin\cua-driver.exe"), Path(r"D:\Apps\CuaDriver\current\cua-driver.exe")) if os.name == "nt" else ()
    return find_bin("cua-driver.exe", "cua-driver", extra=extras) if os.name == "nt" else find_bin("cua-driver")


def cua_call(tool_name: str, args: dict[str, Any] | None = None, *, screenshot_out: Path | None = None, timeout: float = 10.0) -> dict[str, Any] | None:
    """Invoke a read-only CuaDriver daemon tool via `cua-driver.exe call <tool> <json>`."""
    exe = find_cua_driver()
    if not exe:
        return None
    cmd = [exe, "call", tool_name]
    if screenshot_out is not None:
        cmd.extend(["--screenshot-out-file", str(screenshot_out)])
    if args:
        cmd.append(json.dumps(args, ensure_ascii=True))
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
    label = " ".join(str(node.get(k) or "") for k in ("name", "title", "label", "text", "value", "help", "automation_id")).lower()
    bounds = node.get("screenshot_frame") or node.get("frame") or node.get("bounds") or node.get("rect")
    if needle and needle in label and isinstance(bounds, dict):
        bw = float(bounds.get("width") if bounds.get("width") is not None else bounds.get("w") or 0)
        bh = float(bounds.get("height") if bounds.get("height") is not None else bounds.get("h") or 0)
        if bw > 0 and bh > 0:
            cx = int(round(float(bounds.get("x", 0)) + bw / 2.0))
            cy = int(round(float(bounds.get("y", 0)) + bh / 2.0))
            out: dict[str, Any] = {"found": True, "x": cx, "y": cy, "matched_label": label.strip()[:120]}
            if tok := node.get("element_token"):
                out["element_token"] = str(tok)
            if role := node.get("role"):
                out["role"] = str(role)
            return out
    for child_key in ("elements", "observations", "children", "controls", "windows"):
        if child_key in node:
            if hit := _search_uia_tree(node[child_key], needle):
                return hit
    return None


def _pick_frontmost_window(wlist: list[dict[str, Any]]) -> dict[str, Any] | None:
    valid = [w for w in wlist if isinstance(w, dict) and w.get("pid") is not None and w.get("window_id") is not None]
    if not valid:
        return None
    return max(valid, key=lambda w: (w.get("z_index") if isinstance(w.get("z_index"), int) else -1, not bool(w.get("minimized"))))


def query_cua_uia(
    target_description: str,
    *,
    app: str = "",
    pid: int | None = None,
    window_id: int | None = None,
    screenshot_out: Path | None = None,
) -> dict[str, Any] | None:
    """Query live Windows UIA tree through running `cua-driver.exe` daemon (0 GPU cost, structured `tree_format='elements'`)."""
    if not is_module_enabled("desktop_cua"):
        return None
    eff_pid = int(pid) if (pid is not None and int(pid) > 0) else None
    eff_wid = int(window_id) if (window_id is not None and int(window_id) > 0) else None
    if eff_pid is None or eff_wid is None:
        list_args: dict[str, Any] = {"on_screen_only": True}
        if eff_pid is not None:
            list_args["pid"] = eff_pid
        elif app:
            list_args["app"] = app
        else:
            return None
        wins = cua_call("list_windows", list_args)
        wlist = (wins.get("windows") if isinstance(wins, dict) else wins) or []
        if not isinstance(wlist, list):
            return None
        if eff_wid is not None:
            wlist = [w for w in wlist if isinstance(w, dict) and w.get("window_id") is not None and int(w["window_id"]) == eff_wid]
        if eff_pid is not None:
            wlist = [w for w in wlist if isinstance(w, dict) and w.get("pid") is not None and int(w["pid"]) == eff_pid]
        top = _pick_frontmost_window(wlist)
        if not top:
            return None
        eff_pid = int(top["pid"])
        eff_wid = int(top["window_id"])
    needle = (target_description or "").strip()
    req: dict[str, Any] = {
        "pid": eff_pid,
        "window_id": eff_wid,
        "tree_format": "elements",
        "include_screenshot": screenshot_out is not None,
        "timeout_ms": 3000,
    }
    if needle:
        req["query"] = needle
    state = cua_call("get_window_state", req, screenshot_out=screenshot_out)
    if not state:
        return None
    hit = _search_uia_tree(state, needle.lower())
    if hit:
        hit["pid"] = eff_pid
        hit["window_id"] = eff_wid
        if sid := state.get("snapshot_id"):
            hit["snapshot_id"] = str(sid)
    return hit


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
    """Hybrid click target resolver: live CuaDriver UIA query first (0 GPU, read-only), else local RTX 5070 Ti Qwen3-VL loopback."""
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

    eff_pid = int(pid) if (pid is not None and int(pid) > 0) else None
    # Never pass caller's existing input `screenshot_path` as `screenshot_out` (prevents overwriting caller files!).
    if (app or eff_pid is not None) and (live_uia := query_cua_uia(
        target_description,
        app=app,
        pid=eff_pid,
        window_id=window_id,
        screenshot_out=None,
    )):
        out = {
            "source": "cua_driver_uia",
            "found": True,
            "x": int(live_uia["x"]),
            "y": int(live_uia["y"]),
            "confidence": 1.0,
            "reason": f"uia_live_match:{live_uia.get('matched_label', '')}",
        }
        for extra_k in ("element_token", "role", "pid", "window_id", "snapshot_id"):
            if extra_k in live_uia:
                out[extra_k] = live_uia[extra_k]
        return out

    if not screenshot_path or not safe_is_file(screenshot_path):
        return {"source": "none", "found": False, "x": 0, "y": 0, "confidence": 0.0, "reason": "screenshot_missing"}

    sc = VulkanSidecar(base_url=vision_url, timeout=30.0) if vision_url else get_sidecar("vision", timeout=45.0)
    if sc is None:
        return {"source": "none", "found": False, "x": 0, "y": 0, "confidence": 0.0, "reason": "local_vision_unavailable"}

    hit = sc.locate_ui_element(screenshot_path, target_description, width=width, height=height)
    return {"source": "rtx_vulkan:Qwen3-VL-4B", **hit}
