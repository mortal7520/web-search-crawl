"""Opt-in detachable CuaDriver + RTX 5070 Ti Hybrid Local Vision Grounding Capsule.

Implements the UFO2/UFO3 hybrid desktop automation pattern:
  1. UIA-first via native Windows CuaDriver (fast, deterministic, zero GPU cost).
  2. When UIA fails (Canvas / custom-drawn / Electron shadow controls), falls back to
     local loopback Vulkan `llama-server.exe` (`mtmd.dll` vision) on RTX 5070 Ti VRAM
     so desktop screenshots NEVER leave the laptop and system RAM stays untouched.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from wsc.contracts import CapsuleManifest, ContractCase
from wsc.slots import hookimpl

MANIFEST = CapsuleManifest(
    id="cua_vision_bridge",
    slot="desktop_vision",
    version="3.0.0",
    spdx_license="MIT",
    description="Hybrid CuaDriver UIA-first + local Vulkan GPU vision coordinate fallback (strict loopback privacy).",
    optional_deps=(),
    contracts=(
        ContractCase(
            name="cua_vision_loopback_contract",
            url="http://127.0.0.1:18901/v1/chat/completions",
            expect_status=200,
            min_chars=10,
        ),
    ),
)


def is_detached() -> bool:
    if os.environ.get("CUA_DRIVER_DISABLED", "").strip().lower() in {"1", "true"}:
        return True
    dis = {x.strip().lower() for x in os.environ.get("WSC_DISABLE_CAPSULES", "").split(",") if x.strip()}
    return bool({"cua_vision_bridge", "cua-vision-bridge"} & dis)


def find_cua_driver() -> str | None:
    if is_detached():
        return None
    if env_bin := os.environ.get("CUA_DRIVER_BIN", "").strip():
        p = Path(env_bin)
        return str(p) if p.is_file() else None
    for cand in (
        Path(r"D:\Apps\CuaDriver\bin\cua-driver.exe"),
        Path(r"D:\Apps\CuaDriver\current\cua-driver.exe"),
    ):
        if cand.is_file():
            return str(cand)
    return shutil.which("cua-driver.exe") or shutil.which("cua-driver")


def resolve_click_target(
    *,
    uia_match: dict[str, Any] | None,
    screenshot_path: str | Path | None,
    target_description: str,
    screen_width: int,
    screen_height: int,
    vision_url: str | None = None,
) -> dict[str, Any]:
    """Return click coordinates: UIA hit immediately if present, else local RTX GPU vision fallback."""
    if uia_match and uia_match.get("found"):
        return {
            "source": "uia",
            "found": True,
            "x": int(uia_match["x"]),
            "y": int(uia_match["y"]),
            "confidence": 1.0,
            "reason": "uia_tree_match",
        }
    if is_detached():
        return {"source": "detached", "found": False, "x": 0, "y": 0, "confidence": 0.0, "reason": "cua_vision_bridge_detached"}
    if not screenshot_path or not Path(screenshot_path).is_file():
        return {"source": "none", "found": False, "x": 0, "y": 0, "confidence": 0.0, "reason": "screenshot_missing"}
    url = (vision_url or os.environ.get("WSC_LLAMA_VISION_URL") or "").strip()
    if not url:
        return {"source": "none", "found": False, "x": 0, "y": 0, "confidence": 0.0, "reason": "WSC_LLAMA_VISION_URL_unset"}

    from gpu.llama_sidecar import LlamaSidecarClient

    client = LlamaSidecarClient(base_url=url, timeout=20.0)
    hit = client.locate_ui_element(
        screenshot_path,
        target_description,
        screen_width=screen_width,
        screen_height=screen_height,
    )
    return {"source": "local_vulkan_vision", **hit}


def doctor_probe() -> tuple[bool, str]:
    if is_detached():
        return False, "DETACHED (env)"
    exe = find_cua_driver()
    if not exe:
        return False, "cua-driver binary missing"
    return True, exe


class CuaVisionBridgeCapsule:
    MANIFEST = MANIFEST

    @hookimpl
    def wsc_manifest(self) -> CapsuleManifest:
        return MANIFEST


def create_capsule() -> CuaVisionBridgeCapsule:
    return CuaVisionBridgeCapsule()
