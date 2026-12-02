#!/usr/bin/env python3
"""True NTFS physical footprint auditor, safe zero-loss pruner, Camoufox relocator, and WOF compactor."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.env import APP_ROOT, BROWSERS_DIR, CACHE_DIR, find_chrome, find_fpchromium

MIB = 1024 * 1024

_WOF_EXCLUDED_DIR_NAMES = frozenset({
    "state",
    "work",
    "memory",
    "logs",
    "backups",
    "config",
    "geoip",
    "user data",
    "profiles",
})
_WOF_EXCLUDED_SUFFIXES = frozenset({
    ".db",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".sqlite-wal",
    ".sqlite-shm",
    ".lance",
    ".mmdb",
    ".log",
    ".lock",
    ".sock",
})
_WOF_EXCLUDED_SUBPATHS = (
    ("cache", "docling"),
    ("cache", "flashrank"),
    ("cache", "browser-layer"),
)

_STALE_PROFILE_MARKERS = (
    "-probe-",
    "-st-",
    "-t-",
    "-adv-",
    "-audit-",
    "-dbg-",
    "-unit",
)


def _get_compressed_size(path_str: str, fallback_size: int) -> int:
    if os.name != "nt":
        return fallback_size
    try:
        kernel32 = ctypes.windll.kernel32
        get_comp = kernel32.GetCompressedFileSizeW
        get_comp.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
        get_comp.restype = ctypes.c_uint32
        high = ctypes.c_uint32(0)
        low = get_comp(path_str, ctypes.byref(high))
        if low == 0xFFFFFFFF and ctypes.GetLastError() != 0:
            return fallback_size
        return (high.value << 32) | low
    except Exception:
        return fallback_size


def is_wof_excluded(path: Path) -> bool:
    """Return True if `path` must NEVER be WOF-compressed (SQLite WAL, profiles, dense caches)."""
    parts_low = [p.lower() for p in path.parts]
    if any(part in _WOF_EXCLUDED_DIR_NAMES for part in parts_low):
        return True
    name_low = path.name.lower()
    if any(name_low.endswith(suf) for suf in _WOF_EXCLUDED_SUFFIXES):
        return True
    for i in range(len(parts_low) - 1):
        pair = (parts_low[i], parts_low[i + 1])
        if pair in _WOF_EXCLUDED_SUBPATHS:
            return True
    return False


def measure_physical_tree(roots: Iterable[Path]) -> dict[str, Any]:
    """Audit NTFS logical vs inode-deduplicated physical & WOF-allocated sizes using os.lstat()."""
    seen_inodes: set[tuple[int, int]] = set()
    logical_bytes = 0
    phys_uncomp_bytes = 0
    phys_alloc_bytes = 0
    files = 0

    for root in roots:
        if not root.exists():
            continue
        stack = [str(root)]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                # Use os.lstat (NOT entry.stat) so Windows fills real NTFS st_ino
                                st = os.lstat(entry.path)
                                files += 1
                                logical_bytes += st.st_size
                                key = (st.st_dev, st.st_ino)
                                if st.st_ino == 0 or key not in seen_inodes:
                                    if st.st_ino != 0:
                                        seen_inodes.add(key)
                                    phys_uncomp_bytes += st.st_size
                                    phys_alloc_bytes += _get_compressed_size(entry.path, st.st_size)
                        except OSError:
                            continue
            except OSError:
                continue

    hardlink_saved = max(0, logical_bytes - phys_uncomp_bytes)
    wof_saved = max(0, phys_uncomp_bytes - phys_alloc_bytes)
    return {
        "files": files,
        "logical_bytes": logical_bytes,
        "phys_uncomp_bytes": phys_uncomp_bytes,
        "phys_alloc_bytes": phys_alloc_bytes,
        "hardlink_saved_bytes": hardlink_saved,
        "wof_saved_bytes": wof_saved,
        "logical_mib": round(logical_bytes / MIB, 2),
        "phys_uncomp_mib": round(phys_uncomp_bytes / MIB, 2),
        "phys_alloc_mib": round(phys_alloc_bytes / MIB, 2),
        "hardlink_saved_mib": round(hardlink_saved / MIB, 2),
        "wof_saved_mib": round(wof_saved / MIB, 2),
    }


def _camoufox_local_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local_app) / "camoufox"


def _active_measurement_roots(app_root: Path) -> list[Path]:
    roots = [app_root]
    camo_c = _camoufox_local_dir()
    # Avoid double-counting when C:\...\camoufox is a junction pointing into app_root
    if camo_c.exists() and not camo_c.is_symlink():
        try:
            is_reparse = bool(os.lstat(camo_c).st_file_attributes & 0x0400) if os.name == "nt" else False
        except OSError:
            is_reparse = False
        if not is_reparse:
            roots.append(camo_c)
    return roots


def collect_prune_targets(app_root: Path = APP_ROOT, *, aggressive_browser_share: bool = True) -> list[Path]:
    """Identify zero-loss dead caches, obsolete browser builds, and ephemeral test profiles."""
    targets: list[Path] = []
    browsers = app_root / "browsers"
    cache = app_root / "cache"

    # 1. Stale CloakBrowser version (keep latest chromium-158.*)
    cb_dir = browsers / "cloakbrowser"
    if cb_dir.is_dir():
        pro_builds = sorted([p for p in cb_dir.iterdir() if p.is_dir() and p.name.startswith("chromium-")])
        if len(pro_builds) > 1:
            targets.extend(pro_builds[:-1])

    # 2. Stale Playwright builds & headless shells
    pw_dir = browsers / "playwright"
    if pw_dir.is_dir():
        has_shared_chrome = bool(find_chrome() or find_fpchromium())
        for child in sorted(pw_dir.iterdir()):
            if not child.is_dir():
                continue
            name = child.name
            if name.startswith("chromium_headless_shell-"):
                targets.append(child)
            elif name == "chromium-1234" or name == "ffmpeg-1011":
                targets.append(child)
            elif aggressive_browser_share and has_shared_chrome and (
                name.startswith("chromium-") or name.startswith("ffmpeg-") or name.startswith("winldd-")
            ):
                targets.append(child)

    # 3. Unreferenced build/installer caches
    for rel in ("fp-chromium-win64.zip", "go", "go-build", "npm"):
        p = cache / rel
        if p.exists():
            targets.append(p)

    # 4. Ephemeral probe/selftest browser profiles under cache/browser-layer/profiles
    prof_dir = cache / "browser-layer" / "profiles"
    if prof_dir.is_dir():
        for child in sorted(prof_dir.iterdir()):
            if child.is_dir() and any(m in child.name.lower() for m in _STALE_PROFILE_MARKERS):
                targets.append(child)

    return targets


def relocate_camoufox_to_d(app_root: Path = APP_ROOT, *, dry_run: bool = True) -> dict[str, Any]:
    """Move C:\\Users\\...\\AppData\\Local\\camoufox -> D:\\Apps\\WebSearchCrawl\\browsers\\camoufox via NTFS junction."""
    src = _camoufox_local_dir()
    dst = app_root / "browsers" / "camoufox"
    if not src.exists():
        return {"status": "missing_src", "src": str(src), "dst": str(dst)}
    try:
        is_reparse = bool(os.lstat(src).st_file_attributes & 0x0400) if os.name == "nt" else src.is_symlink()
    except OSError:
        is_reparse = False
    if is_reparse:
        return {"status": "already_junction", "src": str(src), "dst": str(dst)}
    if dry_run:
        return {"status": "would_relocate", "src": str(src), "dst": str(dst)}

    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        return {"status": "dst_exists_skip", "src": str(src), "dst": str(dst)}

    shutil.move(str(src), str(dst))
    rc = subprocess.run(["cmd", "/c", "mklink", "/J", str(src), str(dst)], capture_output=True, text=True)
    if rc.returncode != 0:
        # Roll back cleanly if junction failed
        shutil.move(str(dst), str(src))
        return {"status": "junction_failed_rolled_back", "stderr": rc.stderr.strip()}
    return {"status": "relocated_with_junction", "src": str(src), "dst": str(dst)}


def run_wof_compact(app_root: Path = APP_ROOT, *, dry_run: bool = True, force: bool = False) -> list[dict[str, Any]]:
    """Run selective compact.exe WOF compression strictly excluding mutable/WAL/profile/dense dirs."""
    plan: list[tuple[Path, str]] = [
        (app_root / "venv", "XPRESS16K"),
        (app_root / "venvs" / "docling", "XPRESS16K"),
        (app_root / "uv-tools", "XPRESS16K"),
        (app_root / "node-tools", "XPRESS16K"),
        (app_root / "bin", "XPRESS16K"),
        (app_root / "browsers" / "cloakbrowser", "XPRESS16K"),
        (app_root / "browsers" / "fingerprint-chromium", "XPRESS16K"),
    ]
    # Camoufox browser binary subtree ONLY (never geoip!)
    for camo_base in (app_root / "browsers" / "camoufox", _camoufox_local_dir()):
        camo_browsers = camo_base / "camoufox" / "Cache" / "browsers"
        if camo_browsers.is_dir():
            plan.append((camo_browsers, "LZX"))
            break

    results: list[dict[str, Any]] = []
    for target, algo in plan:
        if not target.exists():
            continue
        if is_wof_excluded(target):
            results.append({"path": str(target), "algo": algo, "status": "excluded_guard"})
            continue
        if dry_run or os.name != "nt":
            results.append({"path": str(target), "algo": algo, "status": "would_compact"})
            continue
        if not force:
            cur_st = measure_physical_tree([target])
            if cur_st["phys_uncomp_bytes"] > 0 and (cur_st["phys_alloc_bytes"] / cur_st["phys_uncomp_bytes"]) <= 0.62:
                results.append({"path": str(target), "algo": algo, "status": "already_compacted_skip"})
                continue
        proc = subprocess.run(
            ["compact.exe", "/C", f"/S:{target}", "/A", "/I", "/Q", f"/EXE:{algo}"],
            capture_output=True,
            text=True,
            timeout=600,
        )
        results.append({
            "path": str(target),
            "algo": algo,
            "status": "compacted" if proc.returncode == 0 else f"rc_{proc.returncode}",
            "tail": (proc.stdout or proc.stderr).strip().splitlines()[-3:],
        })
    return results


def _prune_uv_cache(app_root: Path) -> dict[str, Any]:
    uv_bin = shutil.which("uv")
    if not uv_bin:
        return {"status": "uv_not_found"}
    env = dict(os.environ)
    env["UV_CACHE_DIR"] = str(app_root / "cache" / "uv")
    proc = subprocess.run([uv_bin, "cache", "prune"], env=env, capture_output=True, text=True, timeout=180)
    return {"status": "pruned" if proc.returncode == 0 else f"rc_{proc.returncode}", "out": (proc.stdout + proc.stderr).strip()[:240]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="WebSearchCrawl V2 Physical Footprint Slimming & WOF Compaction")
    ap.add_argument("--apply", action="store_true", help="Execute pruning, uv cache prune, and WOF compaction")
    ap.add_argument("--relocate-camoufox", action="store_true", help="Move C: Camoufox to D: via NTFS junction")
    ap.add_argument("--conservative", action="store_true", help="Keep standalone Playwright chromium-1248")
    ap.add_argument("--measure-only", action="store_true", help="Only measure current NTFS physical footprint")
    ap.add_argument("--force-wof", action="store_true", help="Re-run compact.exe even on already compacted trees")
    args = ap.parse_args(argv)

    dry_run = not args.apply
    before = measure_physical_tree(_active_measurement_roots(APP_ROOT))
    if args.measure_only:
        print(json.dumps({"before": before}, indent=2, ensure_ascii=False))
        return 0

    targets = collect_prune_targets(APP_ROOT, aggressive_browser_share=not args.conservative)
    pruned: list[dict[str, Any]] = []
    for t in targets:
        sz = measure_physical_tree([t])["phys_alloc_mib"] if t.is_dir() else round(t.stat().st_size / MIB, 2)
        if dry_run:
            pruned.append({"path": str(t), "mib": sz, "status": "would_delete"})
        else:
            try:
                if t.is_dir():
                    def _handle_readonly(func, path, _exc):
                        with contextlib.suppress(OSError):
                            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
                            func(path)

                    shutil.rmtree(t, onexc=_handle_readonly)
                elif t.exists():
                    os.chmod(t, stat.S_IWRITE | stat.S_IREAD)
                    t.unlink()
                pruned.append({"path": str(t), "mib": sz, "status": "deleted"})
            except Exception as exc:
                pruned.append({"path": str(t), "mib": sz, "status": f"error: {exc}"})

    uv_res = {"status": "would_prune"} if dry_run else _prune_uv_cache(APP_ROOT)
    reloc_res = relocate_camoufox_to_d(APP_ROOT, dry_run=dry_run) if args.relocate_camoufox else {"status": "skipped"}
    wof_res = run_wof_compact(APP_ROOT, dry_run=dry_run, force=args.force_wof)
    after = before if dry_run else measure_physical_tree(_active_measurement_roots(APP_ROOT))

    saved_mib = round(before["phys_alloc_mib"] - after["phys_alloc_mib"], 2)
    pct = round((saved_mib / before["phys_alloc_mib"]) * 100.0, 2) if before["phys_alloc_mib"] > 0 else 0.0
    out = {
        "dry_run": dry_run,
        "before": before,
        "after": after,
        "saved_phys_alloc_mib": saved_mib,
        "saved_pct": pct,
        "pruned": pruned,
        "uv_cache_prune": uv_res,
        "camoufox_relocate": reloc_res,
        "wof_compact": wof_res,
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
