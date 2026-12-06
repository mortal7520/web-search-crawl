"""Local RTX 5070 Ti Vulkan `llama.cpp` sidecar manager (Qwen3-Embedding, Qwen3-Reranker, Qwen3-VL).

Auto-discovers Apache-2.0 GGUF files in `D:\\Apps\\WebSearchCrawl\\models`, lazily starts
`llama-server.exe` on Vulkan0 (`127.0.0.1`) with native `--sleep-idle-seconds`, enforces
VRAM headroom, keeps HTTP Keep-Alive connections, and enforces strict loopback for vision.
"""

from __future__ import annotations

import atexit
import base64
import contextlib
import http.client
import json
import os
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

from wsc.config import MODELS_DIR, find_bin, free_port, is_module_enabled

BLOCKED_NONCOMMERCIAL_MODELS = frozenset({
    "jinaai/readerlm-v2",
    "jinaai/jina-reranker-v2-base-multilingual",
    "jinaai/jina-reranker-v3",
    "numind/nuextract-2.0-4b",
    "qwen/qwen2.5-vl-3b-instruct",
})

_POOL_LOCK = threading.RLock()
_MODE_LOCKS: dict[str, threading.Lock] = {}
_POOL: dict[str, "VulkanSidecar"] = {}


def find_llama_server() -> Path | None:
    if env := os.environ.get("WSC_LLAMA_SERVER", "").strip():
        p = Path(env)
        return p if p.is_file() else None
    hit = find_bin("llama-server.exe", "llama-server")
    return Path(hit) if hit else None


def discover_models(models_dir: Path | None = None) -> dict[str, dict[str, str]]:
    root = models_dir or MODELS_DIR
    if not root.is_dir():
        return {}
    files = sorted(
        (p for p in root.glob("**/*.gguf") if p.is_file() and p.stat().st_size > 1_000_000),
        key=lambda p: p.name.lower(),
    )
    out: dict[str, dict[str, str]] = {}
    for p in files:
        low = p.name.lower()
        if "embedding" in low and "embed" not in out:
            out["embed"] = {"model_path": str(p), "model_id": "Qwen/Qwen3-Embedding-0.6B-GGUF"}
        elif "reranker" in low and "rerank" not in out:
            out["rerank"] = {"model_path": str(p), "model_id": "Voodisss/Qwen3-Reranker-0.6B-GGUF-llama_cpp"}
        elif "mmproj" not in low and ("qwen3vl" in low or "qwen3-vl" in low or "vl-" in low) and "vision" not in out:
            mm = next((m for m in files if "mmproj" in m.name.lower() and ("vl" in m.name.lower() or "qwen3" in m.name.lower())), None)
            if mm is not None:
                out["vision"] = {"model_path": str(p), "mmproj_path": str(mm), "model_id": "Qwen/Qwen3-VL-4B-Instruct-GGUF"}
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
        p = subprocess.run([str(exe), "--list-devices"], capture_output=True, text=True, timeout=10)
        lines = [ln.strip() for ln in (p.stdout + "\n" + p.stderr).splitlines() if "Vulkan" in ln or "RTX" in ln]
        return {"ready": p.returncode == 0, "server_exe": str(exe), "devices": lines[:4], "free_vram_mib": free_vram_mib(), "models": discover_models()}
    except Exception as exc:
        return {"ready": False, "server_exe": str(exe), "devices": [], "error": str(exc), "models": discover_models()}


def _extract_first_json_object(raw: str) -> dict[str, Any] | None:
    dec = json.JSONDecoder()
    for idx, ch in enumerate(raw or ""):
        if ch == "{":
            try:
                obj, _ = dec.raw_decode(raw, idx)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue
    return None


class VulkanSidecar:
    """Managed or external OpenAI-compatible `llama-server` client with HTTP Keep-Alive & idle VRAM unload."""

    def __init__(self, *, base_url: str = "", timeout: float = 30.0, idle_unload_sec: float = 120.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.idle_unload_sec = max(15.0, float(idle_unload_sec))
        self._proc: subprocess.Popen | None = None
        self._err_file: Path | None = None
        self._lock = threading.RLock()
        self._http_lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None
        self._hp: tuple[str, int] | None = None
        self._last_used = time.monotonic()

    @staticmethod
    def check_model_allowed(model_id: str) -> None:
        if (model_id or "").strip().lower() in BLOCKED_NONCOMMERCIAL_MODELS:
            raise ValueError(f"Blocked non-commercial model: {model_id}")

    def start(self, *, model_path: str, mode: str, model_id: str = "", mmproj_path: str | None = None, startup_timeout: float = 45.0) -> str:
        self.check_model_allowed(model_id)
        exe = find_llama_server()
        if not exe:
            raise RuntimeError("llama-server.exe not found")
        mp = Path(model_path)
        if not mp.is_file():
            raise FileNotFoundError(f"GGUF model missing: {mp}")
        port = free_port("127.0.0.1")
        ctx = 8192 if mode != "vision" else 4096
        cmd = [
            str(exe), "-m", str(mp), "--host", "127.0.0.1", "--port", str(port),
            "-c", str(ctx), "-ngl", "99", "--sleep-idle-seconds", str(int(self.idle_unload_sec)),
        ]
        if mode == "embed":
            cmd.extend(["--embedding", "--pooling", "last", "-b", "4096", "-ub", "4096"])
        elif mode == "rerank":
            cmd.extend(["--reranking", "--pooling", "rank", "-b", "4096", "-ub", "4096"])
        elif mode == "vision" and mmproj_path:
            cmd.extend(["--mmproj", str(mmproj_path)])

        with self._lock:
            self._terminate_locked()
            fd, err_name = tempfile.mkstemp(prefix=f"wsc-llama-{mode}-", suffix=".log")
            self._err_file = Path(err_name)
            err_fh = os.fdopen(fd, "wb")
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            try:
                self._proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err_fh, creationflags=flags)
            finally:
                err_fh.close()
            self.base_url = f"http://127.0.0.1:{port}"
            self._last_used = time.monotonic()

        deadline = time.monotonic() + startup_timeout
        while time.monotonic() < deadline:
            if self.health():
                threading.Thread(target=self._reap_loop, daemon=True).start()
                return self.base_url
            if self._proc and self._proc.poll() is not None:
                tail = self._stderr_tail()
                rc = self._proc.returncode
                self.stop()
                raise RuntimeError(f"llama-server ({mode}) exited rc={rc}: {tail}")
            time.sleep(0.2)
        tail = self._stderr_tail()
        self.stop()
        raise RuntimeError(f"llama-server ({mode}) startup timeout: {tail}")

    def _stderr_tail(self) -> str:
        if self._err_file and self._err_file.is_file():
            with contextlib.suppress(OSError):
                return self._err_file.read_text(encoding="utf-8", errors="replace")[-320:].strip()
        return ""

    def _reap_loop(self) -> None:
        while True:
            time.sleep(3.0)
            with self._lock:
                if self._proc is None:
                    return
                if time.monotonic() - self._last_used >= self.idle_unload_sec:
                    self._terminate_locked()
                    return

    def _terminate_locked(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=4)
            except Exception:
                with contextlib.suppress(OSError):
                    self._proc.kill()
            self._proc = None
        if self._err_file is not None:
            with contextlib.suppress(OSError):
                self._err_file.unlink(missing_ok=True)
            self._err_file = None

    def stop(self) -> None:
        with self._lock:
            self._terminate_locked()
        with self._http_lock:
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    self._conn.close()
                self._conn = None

    def health(self) -> bool:
        if not self.base_url:
            return False
        try:
            p = urllib.parse.urlsplit(self.base_url)
            conn = http.client.HTTPConnection(p.hostname or "127.0.0.1", p.port or 80, timeout=1.5)
            try:
                conn.request("GET", (p.path.rstrip("/") + "/health") if p.path else "/health")
                resp = conn.getresponse()
                resp.read()
                return resp.status == 200
            finally:
                conn.close()
        except Exception:
            return False

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.base_url:
            raise RuntimeError("sidecar not configured")
        self._last_used = time.monotonic()
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        p = urllib.parse.urlsplit(self.base_url)
        host, port = p.hostname or "127.0.0.1", p.port or 80
        full_path = (p.path.rstrip("/") + path) if p.path else path
        with self._http_lock:
            for attempt in range(2):
                if self._conn is None or self._hp != (host, port):
                    if self._conn is not None:
                        with contextlib.suppress(Exception):
                            self._conn.close()
                    self._conn = http.client.HTTPConnection(host, port, timeout=self.timeout)
                    self._hp = (host, port)
                try:
                    self._conn.request("POST", full_path, body=raw, headers={"Content-Type": "application/json", "Connection": "keep-alive"})
                    resp = self._conn.getresponse()
                    data = resp.read()
                    if resp.status >= 400:
                        raise urllib.error.HTTPError(f"{self.base_url}{path}", resp.status, resp.reason, resp.headers, None)
                    if resp.will_close:
                        self._conn.close()
                        self._conn = None
                    return json.loads(data.decode("utf-8"))
                except (http.client.HTTPException, OSError):
                    if self._conn is not None:
                        with contextlib.suppress(Exception):
                            self._conn.close()
                    self._conn = None
                    if attempt == 1:
                        raise
        raise RuntimeError("unreachable")

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        res = self._post("/v1/embeddings", {"input": texts})
        rows = sorted(res.get("data") or [], key=lambda r: int(r.get("index", 0)))
        return [[float(v) for v in (r.get("embedding") or [])] for r in rows]

    def rerank(self, query: str, documents: list[str], *, top_n: int | None = None) -> list[dict[str, Any]]:
        if not documents:
            return []
        body: dict[str, Any] = {"query": query, "documents": documents}
        if top_n is not None:
            body["top_n"] = int(top_n)
        res = self._post("/v1/rerank", body)
        out = [{"index": int(r.get("index", 0)), "score": float(r.get("relevance_score", r.get("score", 0.0)))} for r in (res.get("results") or [])]
        out.sort(key=lambda x: x["score"], reverse=True)
        return out

    def locate_ui_element(self, image_path: str | Path, target: str, *, width: int, height: int) -> dict[str, Any]:
        """Strictly local loopback VLM click grounding using Qwen3-VL's native 0..1000 normalized coordinate space."""
        host = (urllib.parse.urlsplit(self.base_url).hostname or "").lower()
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("locate_ui_element requires a loopback endpoint (127.0.0.1)")
        b64 = base64.b64encode(Path(image_path).read_bytes()).decode("ascii")
        mime = "image/jpeg" if str(image_path).lower().endswith((".jpg", ".jpeg")) else "image/png"
        prompt = (
            f"Locate UI target: {target!r} in this image. "
            "Use normalized 0..1000 coordinates (x_norm=0 left, x_norm=1000 right; y_norm=0 top, y_norm=1000 bottom). "
            'Return ONLY JSON: {"found": true|false, "x_norm": <0..1000>, "y_norm": <0..1000>, "confidence": <0..1>, "reason": "<short>"}'
        )
        res = self._post("/v1/chat/completions", {
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ]}],
            "temperature": 0.0,
            "max_tokens": 160,
        })
        raw = str(((res.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        obj = _extract_first_json_object(raw)
        if not obj:
            return {"found": False, "x": 0, "y": 0, "confidence": 0.0, "reason": "unparseable_vlm_output"}
        if "x_norm" in obj and "y_norm" in obj:
            px = round(float(obj["x_norm"]) * int(width) / 1000.0)
            py = round(float(obj["y_norm"]) * int(height) / 1000.0)
        else:
            px = round(float(obj.get("x") or 0))
            py = round(float(obj.get("y") or 0))
        return {
            "found": bool(obj.get("found")),
            "x": max(0, min(int(width) - 1, int(px))),
            "y": max(0, min(int(height) - 1, int(py))),
            "confidence": round(max(0.0, min(1.0, float(obj.get("confidence") or 0.0))), 3),
            "reason": str(obj.get("reason") or "")[:160],
        }


def _evict_if_vram_tight(needed_mode: str) -> None:
    """Keep RTX 5070 Ti comfortably below VRAM ceiling by evicting heavy vision server when headroom < 2 GiB."""
    free_mb = free_vram_mib()
    if free_mb is not None and free_mb >= 2048:
        return
    with _POOL_LOCK:
        for k in ("vision", "rerank", "embed"):
            if k != needed_mode and k in _POOL:
                with contextlib.suppress(Exception):
                    _POOL.pop(k).stop()
                if (f := free_vram_mib()) is None or f >= 2048:
                    break


def get_sidecar(mode: str, *, timeout: float = 30.0) -> VulkanSidecar | None:
    m = mode.strip().lower()
    env_key = {"embed": "WSC_LLAMA_EMBED_URL", "rerank": "WSC_LLAMA_RERANK_URL", "vision": "WSC_LLAMA_VISION_URL"}.get(m)
    if env_key and (url := os.environ.get(env_key, "").strip()):
        return VulkanSidecar(base_url=url, timeout=timeout)
    if not is_module_enabled("gpu_vulkan"):
        return None
    auto = os.environ.get("WSC_GPU_AUTOSTART", "").strip().lower()
    if auto in {"0", "false", "no", "off"} or (os.environ.get("PYTEST_CURRENT_TEST") and auto != "1"):
        return None
    spec = discover_models().get(m)
    if not spec or not find_llama_server():
        return None
    with _POOL_LOCK:
        mlock = _MODE_LOCKS.setdefault(m, threading.Lock())
    with mlock:
        with _POOL_LOCK:
            cur = _POOL.get(m)
        if cur is not None and cur.health():
            cur._last_used = time.monotonic()
            return cur
        _evict_if_vram_tight(m)
        sc = VulkanSidecar(timeout=timeout)
        sc.start(model_path=spec["model_path"], mode=m, model_id=spec["model_id"], mmproj_path=spec.get("mmproj_path"))
        with _POOL_LOCK:
            _POOL[m] = sc
        return sc


def shutdown_all() -> None:
    with _POOL_LOCK:
        for sc in list(_POOL.values()):
            with contextlib.suppress(Exception):
                sc.stop()
        _POOL.clear()


atexit.register(shutdown_all)
