"""Zero-PyTorch llama.cpp Vulkan sidecar for RTX 5070 Ti (Driver 572.84 safe).

Manages lazy startup, idle VRAM unload, strict License Firewall checks, and
OpenAI-compatible /v1/embeddings, /v1/rerank, and /v1/chat/completions (GBNF / Vision).
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from core.env import APP_ROOT, BIN_DIR, free_port
from scripts.license_audit import audit_candidates

LLAMA_BIN_DIR = BIN_DIR / "llama"
MODELS_DIR = APP_ROOT / "models"

DEFAULT_EMBED_MODEL = "Qwen/Qwen3-Embedding-0.6B-GGUF"
DEFAULT_RERANK_MODEL = "Voodisss/Qwen3-Reranker-0.6B-GGUF-llama_cpp"
DEFAULT_VL_MODEL = "Qwen/Qwen3-VL-4B-Instruct"
DEFAULT_EXTRACT_MODEL = "numind/NuExtract-2.0-2B"


def find_llama_server() -> Path | None:
    candidates = [
        Path(os.environ["WSC_LLAMA_SERVER"]) if os.environ.get("WSC_LLAMA_SERVER") else None,
        LLAMA_BIN_DIR / "llama-server.exe",
        LLAMA_BIN_DIR / "llama-server",
    ]
    found_path = shutil.which("llama-server")
    if found_path:
        candidates.append(Path(found_path))
    for c in candidates:
        if c and c.is_file():
            return c
    return None


def probe_vulkan_devices(server_exe: Path | None = None) -> dict[str, Any]:
    exe = server_exe or find_llama_server()
    if not exe or not exe.is_file():
        return {"available": False, "server_exe": "", "devices": [], "error": "llama-server binary not found"}
    try:
        proc = subprocess.run(
            [str(exe), "--list-devices"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        out = (proc.stdout + "\n" + proc.stderr).strip()
        devs = [ln.strip() for ln in out.splitlines() if "Vulkan" in ln or "RTX" in ln or "Device" in ln]
        return {"available": proc.returncode == 0, "server_exe": str(exe), "devices": devs[:8], "raw_tail": out[-300:]}
    except Exception as exc:
        return {"available": False, "server_exe": str(exe), "devices": [], "error": f"{type(exc).__name__}: {exc}"}


def build_llama_server_cmd(
    *,
    server_exe: Path,
    model_path: Path,
    mode: str = "embed",
    port: int = 18901,
    host: str = "127.0.0.1",
    ctx_size: int = 8192,
    n_gpu_layers: int = 99,
    mmproj_path: Path | None = None,
) -> list[str]:
    """Build llama-server CLI command with mandatory rerank cls.output.weight flags."""
    cmd = [
        str(server_exe),
        "-m",
        str(model_path),
        "--host",
        host,
        "--port",
        str(int(port)),
        "-c",
        str(int(ctx_size)),
        "-ngl",
        str(int(n_gpu_layers)),
    ]
    m = mode.strip().lower()
    if m == "embed":
        cmd.extend(["--embedding"])
    elif m == "rerank":
        # CRITICAL: Qwen3-Reranker-0.6B requires --reranking --pooling rank --embedding
        # to preserve cls.output.weight and prevent ~4.5e-23 near-zero score degradation.
        cmd.extend(["--reranking", "--pooling", "rank", "--embedding"])
    elif m == "vision":
        if mmproj_path is not None:
            cmd.extend(["--mmproj", str(mmproj_path)])
    return cmd


class LlamaSidecarClient:
    """OpenAI-compatible client + optional managed lazy-start / idle-unload llama-server."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout: float = 30.0,
        idle_unload_sec: float = 120.0,
    ) -> None:
        self.base_url = (base_url or os.environ.get("WSC_LLAMA_URL") or "").rstrip("/")
        self.timeout = float(timeout)
        self.idle_unload_sec = max(10.0, float(idle_unload_sec))
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._last_used = time.monotonic()
        self._reaper: threading.Thread | None = None

    @staticmethod
    def validate_model_license(model_id: str) -> None:
        audit = audit_candidates(models=[model_id])
        if not audit["ok"]:
            b = audit["blocked"][0]
            raise ValueError(f"Model '{model_id}' blocked by License Firewall ({b['license']}): {b['reason']}")

    def start_managed(
        self,
        *,
        model_path: str | Path,
        model_id: str = DEFAULT_EMBED_MODEL,
        mode: str = "embed",
        ctx_size: int = 8192,
        mmproj_path: str | Path | None = None,
        startup_timeout: float = 30.0,
    ) -> str:
        self.validate_model_license(model_id)
        exe = find_llama_server()
        if exe is None:
            raise RuntimeError("llama-server.exe not installed under D:\\Apps\\WebSearchCrawl\\bin\\llama")
        mp = Path(model_path)
        if not mp.is_file():
            raise FileNotFoundError(f"GGUF model not found: {mp}")

        with self._lock:
            self.stop_managed()
            port = free_port(None, host="127.0.0.1")
            cmd = build_llama_server_cmd(
                server_exe=exe,
                model_path=mp,
                mode=mode,
                port=port,
                ctx_size=ctx_size,
                mmproj_path=Path(mmproj_path) if mmproj_path else None,
            )
            creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            self.base_url = f"http://127.0.0.1:{port}"
            self._last_used = time.monotonic()

        deadline = time.monotonic() + startup_timeout
        while time.monotonic() < deadline:
            if self.health():
                self._start_idle_reaper()
                return self.base_url
            if self._proc and self._proc.poll() is not None:
                raise RuntimeError(f"llama-server exited early with rc={self._proc.returncode}")
            time.sleep(0.2)
        self.stop_managed()
        raise RuntimeError("llama-server did not become healthy before timeout")

    def _start_idle_reaper(self) -> None:
        def _watch() -> None:
            while True:
                time.sleep(2.0)
                with self._lock:
                    if self._proc is None:
                        return
                    if time.monotonic() - self._last_used >= self.idle_unload_sec:
                        self._terminate_locked()
                        return

        self._reaper = threading.Thread(target=_watch, daemon=True)
        self._reaper.start()

    def _terminate_locked(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                with contextlib.suppress(OSError, ProcessLookupError):
                    self._proc.kill()
            self._proc = None

    def stop_managed(self) -> None:
        with self._lock:
            self._terminate_locked()

    def health(self) -> bool:
        if not self.base_url:
            return False
        try:
            with urllib.request.urlopen(f"{self.base_url}/health", timeout=2.0) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.base_url:
            raise RuntimeError("llama_sidecar_not_configured")
        self._last_used = time.monotonic()
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=raw,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def embed(self, texts: list[str], *, model: str = DEFAULT_EMBED_MODEL) -> list[list[float]]:
        if not texts:
            return []
        res = self._post_json("/v1/embeddings", {"model": model, "input": texts})
        rows = sorted(res.get("data") or [], key=lambda x: int(x.get("index", 0)))
        return [[float(v) for v in (r.get("embedding") or [])] for r in rows]

    def rerank(
        self,
        query: str,
        documents: list[str],
        *,
        model: str = DEFAULT_RERANK_MODEL,
        top_n: int | None = None,
    ) -> list[dict[str, Any]]:
        if not documents:
            return []
        payload: dict[str, Any] = {"model": model, "query": query, "documents": documents}
        if top_n is not None:
            payload["top_n"] = int(top_n)
        res = self._post_json("/v1/rerank", payload)
        out: list[dict[str, Any]] = []
        for row in res.get("results") or []:
            out.append({
                "index": int(row.get("index", 0)),
                "score": float(row.get("relevance_score", row.get("score", 0.0))),
            })
        out.sort(key=lambda x: x["score"], reverse=True)
        return out

    def chat_gbnf(
        self,
        prompt: str,
        *,
        grammar: str,
        model: str = DEFAULT_EXTRACT_MODEL,
        temperature: float = 0.0,
        max_tokens: int = 1024,
    ) -> str:
        self.validate_model_license(model)
        res = self._post_json(
            "/v1/chat/completions",
            {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": temperature,
                "max_tokens": max_tokens,
                "grammar": grammar,
            },
        )
        choices = res.get("choices") or []
        if not choices:
            return ""
        return str((choices[0].get("message") or {}).get("content") or "")
