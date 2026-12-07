"""L1 Apache-2.0/MIT GGUF model discovery (allowlist + non-commercial firewall, mtime-cached) and Vulkan device probing."""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path
from typing import Any

from wsc.kernel.config import MODELS_DIR, find_bin

BLOCKED_NONCOMMERCIAL_MODELS = frozenset({
    "jinaai/readerlm-v2",
    "jinaai/jina-reranker-v2-base-multilingual",
    "jinaai/jina-reranker-v3",
    "numind/nuextract-2.0-4b",
    "qwen/qwen2.5-vl-3b-instruct",
})
_BLOCKED_FILE_TOKENS = (
    "readerlm",
    "jina-reranker",
    "nuextract",
    "qwen2.5-vl-3b",
    "qwen2_5-vl-3b",
)

_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: tuple[str, tuple[tuple[str, int], ...], dict[str, dict[str, str]]] | None = None


def check_model_allowed(model_id: str) -> None:
    low = (model_id or "").strip().lower()
    if low in BLOCKED_NONCOMMERCIAL_MODELS or any(tok in low for tok in _BLOCKED_FILE_TOKENS):
        raise ValueError(f"Blocked non-commercial model: {model_id}")


def find_llama_server() -> Path | None:
    if env := os.environ.get("WSC_LLAMA_SERVER", "").strip():
        p = Path(env)
        return p if p.is_file() else None
    hit = find_bin("llama-server.exe", "llama-server")
    return Path(hit) if hit else None


def discover_models(models_dir: Path | None = None) -> dict[str, dict[str, str]]:
    """Auto-discover verified Apache-2.0/MIT GGUF weights (explicit allowlist; rejects blocked CC-BY-NC files)."""
    global _MODELS_CACHE
    root = models_dir or MODELS_DIR
    if not root.is_dir():
        return {}
    try:
        root_key = str(root.resolve())
        dir_mtimes: list[tuple[str, int]] = [(root_key, root.stat().st_mtime_ns)]
        for sub in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            try:
                if sub.is_dir():
                    dir_mtimes.append((sub.name, sub.stat().st_mtime_ns))
            except OSError:
                continue
        sig = tuple(dir_mtimes)
    except OSError:
        return {}
    with _MODELS_CACHE_LOCK:
        if _MODELS_CACHE is not None and _MODELS_CACHE[0] == root_key and _MODELS_CACHE[1] == sig:
            return {k: dict(v) for k, v in _MODELS_CACHE[2].items()}

    files: list[Path] = []
    for p in root.glob("**/*.gguf"):
        try:
            if p.is_file() and p.stat().st_size > 1_000_000:
                files.append(p)
        except OSError:
            continue
    files.sort(key=lambda p: p.name.lower())
    out: dict[str, dict[str, str]] = {}
    for p in files:
        low = p.name.lower()
        if "mmproj" in low or any(bad in low for bad in _BLOCKED_FILE_TOKENS):
            continue
        if ("qwen3" in low and "embedding" in low) and "embed" not in out:
            out["embed"] = {"model_path": str(p), "model_id": "Qwen/Qwen3-Embedding-0.6B-GGUF", "license": "Apache-2.0"}
        elif ("qwen3" in low and "reranker" in low) and "rerank" not in out:
            out["rerank"] = {"model_path": str(p), "model_id": "Voodisss/Qwen3-Reranker-0.6B-GGUF-llama_cpp", "license": "Apache-2.0"}
        elif "lightonocr" in low and "ocr" not in out:
            mm = next((m for m in files if "mmproj" in m.name.lower() and "lightonocr" in m.name.lower()), None)
            entry = {"model_path": str(p), "model_id": "lightonai/LightOnOCR-GGUF", "license": "Apache-2.0"}
            if mm is not None:
                entry["mmproj_path"] = str(mm)
            out["ocr"] = entry
        elif ("qwen3vl" in low or "qwen3-vl" in low) and "vision" not in out:
            mm = next((m for m in files if "mmproj" in m.name.lower() and ("qwen3vl" in m.name.lower() or "qwen3-vl" in m.name.lower() or "vl" in m.name.lower())), None)
            if mm is not None:
                out["vision"] = {
                    "model_path": str(p),
                    "mmproj_path": str(mm),
                    "model_id": "Qwen/Qwen3-VL-4B-Instruct-GGUF",
                    "license": "Apache-2.0",
                }
        elif any(tok in low for tok in ("smollm", "qwen3-0.6b", "qwen3-1.7b", "qwen3-4b")) and "clean" not in out:
            out["clean"] = {"model_path": str(p), "model_id": p.stem, "license": "Apache-2.0"}

    if "vision" in out:
        out.setdefault("ocr", dict(out["vision"]))
        out.setdefault("clean", dict(out["vision"]))

    with _MODELS_CACHE_LOCK:
        _MODELS_CACHE = (root_key, sig, {k: dict(v) for k, v in out.items()})
    return out


def free_vram_mib() -> int | None:
    try:
        p = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if p.returncode == 0 and p.stdout.strip():
            return int(p.stdout.strip().splitlines()[0].strip())
    except Exception:
        pass
    return None


def probe_vulkan() -> dict[str, Any]:
    exe = find_llama_server()
    if not exe:
        return {"ready": False, "server_exe": "", "devices": [], "models": discover_models()}
    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        p = subprocess.run([str(exe), "--list-devices"], capture_output=True, text=True, timeout=10, creationflags=flags)
        lines = [ln.strip() for ln in (p.stdout + "\n" + p.stderr).splitlines() if "Vulkan" in ln or "RTX" in ln]
        return {"ready": p.returncode == 0, "server_exe": str(exe), "devices": lines[:4], "free_vram_mib": free_vram_mib(), "models": discover_models()}
    except Exception as exc:
        return {"ready": False, "server_exe": str(exe), "devices": [], "error": str(exc), "models": discover_models()}
