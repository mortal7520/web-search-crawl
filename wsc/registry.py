"""Declarative Capsule Registry & Graceful Detachment Engine (`modules.toml` + `local/overlay.toml`).

Any capsule disabled in `modules.toml`, `local/overlay.toml`, or `WSC_DISABLE_CAPSULES`
is isolated with `SlotStatus(state="DETACHED")` and zero `ImportError` side effects.
"""

from __future__ import annotations

import importlib
import os
import threading
import tomllib
from pathlib import Path
from typing import Any

import pluggy

from core.env import APP_ROOT, SRC_ROOT
from .contracts import CapsuleManifest, SlotStatus
from .slots import PROJECT_NAME, WscSlotSpecs

_REG_LOCK = threading.RLock()
_DEFAULT_REGISTRY: "CapsuleRegistry | None" = None


def _count_loc(mod_obj: Any) -> int:
    fpath = getattr(mod_obj, "__file__", None)
    if not fpath:
        return 0
    try:
        return sum(1 for _ in Path(fpath).read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return 0


class CapsuleRegistry:
    """Manages pluggy capability slots, declarative toggles, fault isolation, and private overlay overrides."""

    def __init__(
        self,
        *,
        modules_toml: str | Path | None = None,
        overlay_toml: str | Path | None = None,
        disabled_ids: set[str] | None = None,
        enabled_ids: set[str] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.modules_path = Path(modules_toml) if modules_toml else (SRC_ROOT / "modules.toml")
        self._overlay_explicit = overlay_toml is not None
        self.overlay_path = Path(overlay_toml) if overlay_toml is not None else (APP_ROOT / "local" / "overlay.toml")
        self._explicit_disabled = set(disabled_ids or ())
        self._explicit_enabled = set(enabled_ids or ())
        self.pm = pluggy.PluginManager(PROJECT_NAME)
        self.pm.add_hookspecs(WscSlotSpecs)
        self.default_mcp_profile = "full"
        self._statuses: dict[str, SlotStatus] = {}
        self._plugins_by_id: dict[str, Any] = {}
        self._modules_by_id: dict[str, Any] = {}
        self._loaded_ids: set[str] = set()
        self._detached_plugins: list[Any] = []
        self._last_env_sig: tuple[str, str] = ("", "")
        self.reload()

    def _current_env_sig(self) -> tuple[str, str]:
        return (os.environ.get("WSC_DISABLE_CAPSULES", ""), os.environ.get("WSC_ENABLE_CAPSULES", ""))

    def _sync_env_if_changed(self) -> None:
        if self._current_env_sig() != self._last_env_sig:
            self.reload()

    def _ensure_loaded(self, cid: str) -> bool:
        """Lazily import and register one enabled capsule on first use (avoids eager 310ms import fan-out)."""
        with self._lock:
            st = self._statuses.get(cid)
            if st is None or not st.enabled or st.state in {"DETACHED", "DEGRADED", "ERROR"}:
                return False
            if cid in self._loaded_ids or self.pm.get_plugin(cid) is not None:
                self._loaded_ids.add(cid)
                return st.state == "ACTIVE"
            self._loaded_ids.add(cid)
            try:
                mod = importlib.import_module(st.module)
                factory = getattr(mod, "create_capsule", None)
                plugin = factory() if callable(factory) else mod
                manifest: CapsuleManifest | None = getattr(plugin, "MANIFEST", getattr(mod, "MANIFEST", None))
                ver = manifest.version if isinstance(manifest, CapsuleManifest) else "3.0.0"
                self._modules_by_id[cid] = mod
                if callable(factory):
                    self.pm.register(plugin, name=cid)
                    self._plugins_by_id[cid] = plugin
                st.version = ver
                st.reason = "ready"
                return True
            except ImportError as exc:
                st.state = "DETACHED"
                st.reason = f"optional_dep_missing: {exc}"
                return False
            except Exception as exc:
                st.state = "ERROR"
                st.reason = f"{type(exc).__name__}: {exc}"
                return False

    def _ensure_all_loaded(self) -> None:
        with self._lock:
            unloaded = [
                cid for cid, st in self._statuses.items()
                if st.enabled and st.state == "ACTIVE" and cid not in self._loaded_ids and self.pm.get_plugin(cid) is None
            ]
            if not unloaded:
                return
            # Preserve LIFO priority of manually registered plugins (e.g. test fault-injection hooks)
            manual: list[tuple[str | None, Any]] = [
                (self.pm.get_name(p), p) for p in self.pm.get_plugins() if p not in self._plugins_by_id.values()
            ]
            for cid in unloaded:
                self._ensure_loaded(cid)
            for name, plug in manual:
                if self.pm.is_registered(plug):
                    self.pm.unregister(plug)
                    self.pm.register(plug, name=name)

    def reload(self) -> dict[str, SlotStatus]:
        with self._lock:
            self._last_env_sig = self._current_env_sig()
            env_dis = {x.strip() for x in self._last_env_sig[0].split(",") if x.strip()}
            env_ena = {x.strip() for x in self._last_env_sig[1].split(",") if x.strip()}
            dis_set = self._explicit_disabled | env_dis
            ena_set = self._explicit_enabled | env_ena

            for cid, plug in list(self._plugins_by_id.items()):
                if self.pm.is_registered(plug):
                    self.pm.unregister(plug, name=cid)
            self._statuses.clear()
            self._plugins_by_id.clear()
            self._modules_by_id.clear()
            self._loaded_ids.clear()
            self._detached_plugins.clear()

            cfg: dict[str, Any] = {}
            if self.modules_path.is_file():
                cfg = tomllib.loads(self.modules_path.read_text(encoding="utf-8"))
            self.default_mcp_profile = str(cfg.get("default_mcp_profile") or "full")

            overlay_overrides: dict[str, bool] = {}
            overlay_cfg = cfg.get("overlay") or {}
            ov_path = self.overlay_path
            if not self._overlay_explicit and overlay_cfg.get("local_dir"):
                raw_ld = Path(str(overlay_cfg["local_dir"]))
                ld_resolved = raw_ld if raw_ld.is_absolute() else (APP_ROOT / raw_ld)
                cand = ld_resolved / "overlay.toml"
                if cand.is_file():
                    ov_path = cand
            if overlay_cfg.get("auto_mount", True) and ov_path.is_file():
                try:
                    ov_data = tomllib.loads(ov_path.read_text(encoding="utf-8"))
                    for k, v in (ov_data.get("capsules_override") or {}).items():
                        if isinstance(v, bool):
                            overlay_overrides[str(k)] = v
                except (OSError, ValueError):
                    overlay_overrides = {}

            capsules_cfg: dict[str, dict[str, Any]] = cfg.get("capsules") or {}
            ordered = sorted(capsules_cfg.items(), key=lambda kv: int((kv[1] or {}).get("priority", 100)))
            for cid, spec in ordered:
                slot = str(spec.get("slot") or "misc")
                mod_name = str(spec.get("module") or "")
                prio = int(spec.get("priority", 100))
                enabled = bool(spec.get("enabled", True))
                if cid in overlay_overrides:
                    enabled = overlay_overrides[cid]
                if cid in ena_set:
                    enabled = True
                if cid in dis_set:
                    enabled = False

                if not enabled:
                    self._statuses[cid] = SlotStatus(
                        id=cid, slot=slot, module=mod_name, state="DETACHED",
                        enabled=False, priority=prio, reason="disabled_in_config",
                    )
                    continue

                self._statuses[cid] = SlotStatus(
                    id=cid, slot=slot, module=mod_name, state="ACTIVE",
                    enabled=True, priority=prio, reason="ready_lazy", loc=0, version="3.0.0",
                )
            return dict(self._statuses)

    def hook(self, hook_name: str):
        self._sync_env_if_changed()
        self._ensure_all_loaded()
        return self.pm.subset_hook_caller(hook_name, remove_plugins=self._detached_plugins)

    def call_hook(self, hook_name: str, **kwargs: Any) -> Any:
        """Fault-isolated hook caller: catches per-capsule exceptions and degrades only the throwing capsule."""
        self._sync_env_if_changed()
        self._ensure_all_loaded()
        caller = self.pm.subset_hook_caller(hook_name, remove_plugins=self._detached_plugins)
        is_first = bool(getattr(caller.spec, "opts", {}).get("firstresult", False)) if caller.spec else True
        results: list[Any] = []
        for impl in reversed(caller.get_hookimpls()):
            plug = impl.plugin
            if plug in self._detached_plugins:
                continue
            try:
                call_args = {k: kwargs[k] for k in impl.argnames if k in kwargs}
                res = impl.function(**call_args)
                if is_first:
                    if res is not None:
                        return res
                else:
                    results.append(res)
            except Exception as exc:
                with self._lock:
                    self._detached_plugins.append(plug)
                    cid = self.pm.get_name(plug)
                    if cid and cid in self._statuses:
                        self._statuses[cid].state = "DEGRADED"
                        self._statuses[cid].reason = f"runtime_error:{type(exc).__name__}"
                        self._modules_by_id.pop(cid, None)
        return None if is_first else results

    def is_active(self, capsule_id: str) -> bool:
        self._sync_env_if_changed()
        st = self._statuses.get(capsule_id)
        return bool(st and st.state == "ACTIVE")

    def get_capsule_module(self, capsule_id: str) -> Any | None:
        """Return the loaded capsule module ONLY if `capsule_id` is currently ACTIVE; else `None`."""
        self._sync_env_if_changed()
        if not self._ensure_loaded(capsule_id):
            return None
        return self._modules_by_id.get(capsule_id)

    def get_plugin(self, capsule_id: str) -> Any | None:
        self._sync_env_if_changed()
        if not self._ensure_loaded(capsule_id):
            return None
        return self._plugins_by_id.get(capsule_id)

    def statuses(self, *, count_loc: bool = False) -> dict[str, dict[str, Any]]:
        self._sync_env_if_changed()
        if count_loc:
            self._ensure_all_loaded()
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for cid, s in self._statuses.items():
                loc = s.loc
                if count_loc and loc == 0 and cid in self._modules_by_id:
                    loc = s.loc = _count_loc(self._modules_by_id[cid])
                out[cid] = {
                    "id": s.id, "slot": s.slot, "module": s.module, "state": s.state,
                    "enabled": s.enabled, "priority": s.priority, "reason": s.reason,
                    "loc": loc, "version": s.version,
                }
            return out


def get_registry() -> CapsuleRegistry:
    global _DEFAULT_REGISTRY
    with _REG_LOCK:
        if _DEFAULT_REGISTRY is None:
            _DEFAULT_REGISTRY = CapsuleRegistry()
        return _DEFAULT_REGISTRY
