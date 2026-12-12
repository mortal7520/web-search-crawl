"""L0 declarative module registry: single spec (`modules.toml`), auto-derived `UsedBy` blast radius, transitive 4-state contracts, tombstones, and locked hash-chained changelog."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

from wsc.kernel.config import OVERLAY_PATH, SRC_ROOT, STATUS_DIR, file_lock

_ENV_DETACH_MAP = {
    "browser_ego": ("EGO_LITE_DISABLED",),
    "browser_cf": ("WSC_CF_OFFLOAD_DISABLED",),
    "desktop_cua": ("CUA_DRIVER_DISABLED",),
    "gpu_vulkan": ("WSC_GPU_DISABLED",),
}
_ALIAS_MAP = {
    "ego_lite": "browser_ego",
    "cf_browser_run": "browser_cf",
    "cua_vision_bridge": "desktop_cua",
    "tailnet_offload": "desktop_tailnet",
}
_MOD_CACHE_LOCK = threading.Lock()
_MOD_CACHE: tuple[tuple[Any, ...], tuple[tuple[str, bool], ...], dict[str, dict[str, Any]]] | None = None
_LAST_SPEC_ERROR: str = ""


def last_spec_error() -> str:
    return _LAST_SPEC_ERROR


def _mtime_sig(p: Path) -> int:
    try:
        return p.stat().st_mtime_ns
    except OSError:
        return -1


def load_spec_raw(modules_toml: Path | None = None) -> dict[str, Any]:
    global _LAST_SPEC_ERROR
    spec_path = modules_toml or (SRC_ROOT / "modules.toml")
    if not spec_path.is_file():
        _LAST_SPEC_ERROR = f"FileNotFoundError: missing module spec {spec_path}"
        return {}
    try:
        data = tomllib.loads(spec_path.read_text(encoding="utf-8"))
        if not isinstance(data.get("modules"), dict) or not data.get("modules"):
            _LAST_SPEC_ERROR = f"ValueError: missing or empty [modules] table in {spec_path}"
            return data if isinstance(data, dict) else {}
        _LAST_SPEC_ERROR = ""
        return data
    except (tomllib.TOMLDecodeError, OSError) as exc:
        _LAST_SPEC_ERROR = f"{type(exc).__name__}: {exc}"
        return {}


def load_modules(
    modules_toml: Path | None = None,
    overlay_toml: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Return a caller-owned copy. Nested metadata may be edited without changing later reads."""
    return copy.deepcopy(_module_snapshot(modules_toml, overlay_toml, repo_root=repo_root))


def _module_snapshot(
    modules_toml: Path | None = None,
    overlay_toml: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Load `modules.toml` merged with `local/overlay.toml` & env overrides, computing reverse `used_by` & transitive 4-state contracts."""
    global _MOD_CACHE, _LAST_SPEC_ERROR
    root = repo_root or SRC_ROOT
    spec_path = modules_toml or (root / "modules.toml")
    ov_path = overlay_toml or OVERLAY_PATH
    env_sig = (
        os.environ.get("WSC_DISABLE_MODULES", ""),
        os.environ.get("WSC_DISABLE_CAPSULES", ""),
        os.environ.get("WSC_ENABLE_MODULES", ""),
        os.environ.get("WSC_ENABLE_CAPSULES", ""),
        os.environ.get("EGO_LITE_DISABLED", ""),
        os.environ.get("WSC_CF_OFFLOAD_DISABLED", ""),
        os.environ.get("CUA_DRIVER_DISABLED", ""),
        os.environ.get("WSC_GPU_DISABLED", ""),
    )
    ckey = (str(root), str(spec_path), _mtime_sig(spec_path), str(ov_path), _mtime_sig(ov_path), env_sig)
    with _MOD_CACHE_LOCK:
        if _MOD_CACHE is not None and _MOD_CACHE[0] == ckey:
            req_sig = _MOD_CACHE[1]
            if all((root / rel).exists() == existed for rel, existed in req_sig):
                _LAST_SPEC_ERROR = ""
                return _MOD_CACHE[2]

    data = load_spec_raw(spec_path)
    raw_mods = dict(data.get("modules") or {})
    ov_overrides: dict[str, Any] = {}
    if ov_path.is_file():
        with contextlib.suppress(Exception):
            ov_data = tomllib.loads(ov_path.read_text(encoding="utf-8"))
            ov_overrides = dict(ov_data.get("modules_override") or ov_data.get("capsules_override") or {})

    for k, v in list(ov_overrides.items()):
        if k in _ALIAS_MAP and _ALIAS_MAP[k] not in ov_overrides:
            ov_overrides[_ALIAS_MAP[k]] = v

    dis_env = {x.strip().lower() for x in (env_sig[0] + "," + env_sig[1]).split(",") if x.strip()}
    en_env = {x.strip().lower() for x in (env_sig[2] + "," + env_sig[3]).split(",") if x.strip()}

    out: dict[str, dict[str, Any]] = {}
    used_by: dict[str, list[str]] = {mid: [] for mid in raw_mods}
    tracked_req_paths: list[tuple[str, bool]] = []

    for mid, meta in raw_mods.items():
        cfg = copy.deepcopy(dict(meta))
        enabled = bool(cfg.get("enabled", True))
        if mid in ov_overrides:
            enabled = bool(ov_overrides[mid])
        if mid.lower() in en_env:
            enabled = True
        if mid.lower() in dis_env:
            enabled = False
        for env_k in _ENV_DETACH_MAP.get(mid, ()):
            if os.environ.get(env_k, "").strip().lower() in {"1", "true", "yes"}:
                enabled = False

        req_paths = [str(p) for p in (cfg.get("required_paths") or [])]
        missing: list[str] = []
        for p in req_paths:
            exists = (root / p).exists()
            tracked_req_paths.append((p, exists))
            if not exists:
                missing.append(p)
        deps = [str(d) for d in (cfg.get("depends_on") or [])]
        unknown_deps = [d for d in deps if d not in raw_mods]
        for dep in deps:
            if dep in used_by:
                used_by[dep].append(mid)
        for udep in unknown_deps:
            missing.append(f"unknown_dependency:{udep}")

        if not enabled:
            state = "DETACHED"
        elif missing:
            state = "MISSING_CONTRACT"
        else:
            state = "ACTIVE"

        cfg["id"] = mid
        cfg["enabled"] = enabled
        cfg["state"] = state
        cfg["missing_paths"] = missing
        cfg["depends_on"] = deps
        out[mid] = cfg

    for mid, cfg in out.items():
        cfg["used_by"] = sorted(used_by.get(mid, []))

    # Fixed-point transitive propagation of DEGRADED / broken-dep status (order-independent)
    changed = True
    while changed:
        changed = False
        for mid, cfg in out.items():
            if cfg["state"] in {"ACTIVE", "DEGRADED"}:
                bad_deps = [d for d in cfg["depends_on"] if d in out and out[d]["state"] != "ACTIVE"]
                if bad_deps:
                    has_missing = any(out[d]["state"] == "MISSING_CONTRACT" or out[d].get("has_missing_dep") for d in bad_deps)
                    if (
                        cfg["state"] != "DEGRADED"
                        or cfg.get("degraded_deps") != bad_deps
                        or bool(cfg.get("has_missing_dep")) != has_missing
                    ):
                        cfg["state"] = "DEGRADED"
                        cfg["degraded_deps"] = bad_deps
                        cfg["has_missing_dep"] = has_missing
                        changed = True

    if not _LAST_SPEC_ERROR:
        with _MOD_CACHE_LOCK:
            _MOD_CACHE = (ckey, tuple(dict.fromkeys(tracked_req_paths)), out)
    return out


def is_module_enabled(module_id: str) -> bool:
    info = _module_snapshot().get(module_id)
    if not info or not info.get("enabled"):
        return False
    if info.get("state") == "MISSING_CONTRACT" or info.get("has_missing_dep"):
        return False
    return info.get("state") in {"ACTIVE", "DEGRADED"}


def check_tombstones(repo_root: Path | None = None, modules_toml: Path | None = None) -> list[str]:
    """Verify retired legacy monolith paths declared in `[tombstones]` have not resurrected."""
    root = repo_root or SRC_ROOT
    data = load_spec_raw(modules_toml or (root / "modules.toml"))
    tombstones = list((data.get("tombstones") or {}).get("forbidden_paths") or [])
    return [p for p in tombstones if (root / p).exists()]


def append_changelog(event: dict[str, Any], *, status_dir: Path | None = None) -> Path | None:
    """Append hash-chained record to out-of-tree `STATUS_DIR/modules-changelog.jsonl` under file lock."""
    sdir = status_dir or STATUS_DIR
    try:
        sdir.mkdir(parents=True, exist_ok=True)
        ledger = sdir / "modules-changelog.jsonl"
        lock = sdir / "modules-changelog.lock"
        with file_lock(lock, timeout=10.0):
            prev_hash = "0" * 16
            if ledger.is_file():
                lines = [ln for ln in ledger.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                if lines:
                    with contextlib.suppress(Exception):
                        prev_hash = str(json.loads(lines[-1]).get("entry_sha256") or prev_hash)
            rec = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "prev_sha256": prev_hash,
                **event,
            }
            body = json.dumps(rec, ensure_ascii=False, sort_keys=True)
            rec["entry_sha256"] = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
            with ledger.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return ledger
    except OSError:
        return None
