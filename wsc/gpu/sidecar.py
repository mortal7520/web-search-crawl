"""L1 Vulkan `llama.cpp` sidecar manager (`embed`, `rerank`, `vision`, `ocr`, `clean`, `chat_json`) with Job Object orphan guard, batched embed, ctx>=8192, VRAM eviction, and idle unload."""

from __future__ import annotations

import atexit
import base64
import contextlib
import http.client
import ipaddress
import json
import math
import os
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

from wsc.gpu.models import check_model_allowed, discover_models, find_llama_server, free_vram_mib
from wsc.kernel.config import attach_kill_on_close, free_port
from wsc.kernel.registry import is_module_enabled

_POOL_LOCK = threading.RLock()
_MODE_LOCKS: dict[str, threading.Lock] = {}
_POOL: dict[str, "VulkanSidecar"] = {}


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
    """OpenAI-compatible `llama-server` client with HTTP Keep-Alive, Job Object lifecycle, strict loopback vision/OCR, and idle VRAM unload."""

    def __init__(self, *, base_url: str = "", timeout: float = 30.0, idle_unload_sec: float = 120.0, pool_key: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.idle_unload_sec = max(15.0, float(idle_unload_sec))
        self._pool_key = pool_key
        self._proc: subprocess.Popen | None = None
        self._err_file: Path | None = None
        self._lock = threading.RLock()
        self._http_lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None
        self._hp: tuple[str, str, int] | None = None
        self._last_used = time.monotonic()
        self._in_flight = 0
        self._evicting = False

    def is_busy(self) -> bool:
        with self._lock:
            return self._in_flight > 0

    def try_evict(self) -> bool:
        """Atomically stop this sidecar only if zero requests are in-flight."""
        with self._lock:
            if self._in_flight > 0:
                return False
            self._evicting = True
            self._terminate_locked()
        with self._http_lock:
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    self._conn.close()
                self._conn = None
        return True

    @staticmethod
    def check_model_allowed(model_id: str) -> None:
        check_model_allowed(model_id)

    def _require_loopback(self, op: str) -> None:
        host = (urllib.parse.urlsplit(self.base_url).hostname or "").strip("[]").lower()
        if host == "localhost":
            return
        try:
            if ipaddress.ip_address(host).is_loopback:
                return
        except ValueError:
            pass
        raise ValueError(f"{op} requires a loopback endpoint (127.0.0.1)")

    def start(self, *, model_path: str, mode: str, model_id: str = "", mmproj_path: str | None = None, startup_timeout: float = 45.0) -> str:
        self.check_model_allowed(model_id)
        exe = find_llama_server()
        if not exe:
            raise RuntimeError("llama-server.exe not found")
        mp = Path(model_path)
        if not mp.is_file():
            raise FileNotFoundError(f"GGUF model missing: {mp}")
        port = free_port("127.0.0.1")
        ctx = 8192
        cmd = [
            str(exe), "-m", str(mp), "--host", "127.0.0.1", "--port", str(port),
            "-c", str(ctx), "-ngl", "99", "--sleep-idle-seconds", str(int(self.idle_unload_sec)),
        ]
        if mode == "embed":
            cmd.extend(["--embedding", "--pooling", "last", "-b", "4096", "-ub", "4096"])
        elif mode == "rerank":
            cmd.extend(["--reranking", "--pooling", "rank", "-b", "4096", "-ub", "4096"])
        elif mode in {"vision", "ocr"} and mmproj_path:
            cmd.extend(["--mmproj", str(mmproj_path)])

        with self._lock:
            self._evicting = False
            self._terminate_locked()
            fd, err_name = tempfile.mkstemp(prefix=f"wsc-llama-{mode}-", suffix=".log")
            self._err_file = Path(err_name)
            err_fh = os.fdopen(fd, "wb")
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            try:
                self._proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err_fh, creationflags=flags)
                attach_kill_on_close(self._proc)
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
                if self._in_flight == 0 and (time.monotonic() - self._last_used >= self.idle_unload_sec):
                    self._terminate_locked()
                    break
        with self._http_lock:
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    self._conn.close()
                self._conn = None
        if self._pool_key:
            with _POOL_LOCK:
                if _POOL.get(self._pool_key) is self:
                    _POOL.pop(self._pool_key, None)

    def _terminate_locked(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=4)
            except Exception:
                with contextlib.suppress(OSError):
                    self._proc.kill()
                with contextlib.suppress(Exception):
                    self._proc.wait(timeout=3)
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
        if self._proc is not None and self._proc.poll() is not None:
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

    def _post(self, path: str, payload: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        if not self.base_url:
            raise RuntimeError("sidecar not configured")
        eff_timeout = float(timeout) if timeout is not None else float(self.timeout)
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        p = urllib.parse.urlsplit(self.base_url)
        scheme = (p.scheme or "http").lower()
        host = p.hostname or "127.0.0.1"
        port = p.port or (443 if scheme == "https" else 80)
        full_path = (p.path.rstrip("/") + path) if p.path else path
        with self._lock:
            if self._evicting:
                raise RuntimeError("sidecar evicted")
            self._in_flight += 1
            self._last_used = time.monotonic()
        try:
            with self._http_lock:
                for attempt in range(2):
                    if self._conn is None or self._hp != (scheme, host, port):
                        if self._conn is not None:
                            with contextlib.suppress(Exception):
                                self._conn.close()
                        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
                        self._conn = cls(host, port, timeout=eff_timeout)
                        self._hp = (scheme, host, port)
                    else:
                        self._conn.timeout = eff_timeout
                        if self._conn.sock is not None:
                            with contextlib.suppress(OSError):
                                self._conn.sock.settimeout(eff_timeout)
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
                    except urllib.error.HTTPError:
                        raise
                    except (http.client.HTTPException, OSError):
                        if self._conn is not None:
                            with contextlib.suppress(Exception):
                                self._conn.close()
                        self._conn = None
                        if attempt == 1:
                            raise
            raise RuntimeError("unreachable")
        finally:
            with self._lock:
                self._in_flight = max(0, self._in_flight - 1)
                self._last_used = time.monotonic()

    def embed(self, texts: list[str], *, batch_size: int = 12, max_chars: int = 3200) -> list[list[float]]:
        """Batch-safe embeddings (prevents HTTP 400 ubatch overflow on long PDFs)."""
        if not texts:
            return []
        step = max(1, min(int(batch_size), 32))
        all_vecs: list[list[float]] = []
        for i in range(0, len(texts), step):
            chunk = [(t or "")[:max_chars] for t in texts[i : i + step]]
            res = self._post("/v1/embeddings", {"input": chunk})
            rows = sorted(res.get("data") or [], key=lambda r: int(r.get("index", 0)))
            all_vecs.extend([[float(v) for v in (r.get("embedding") or [])] for r in rows])
        return all_vecs

    def rerank(self, query: str, documents: list[str], *, top_n: int | None = None) -> list[dict[str, Any]]:
        if not documents:
            return []
        body: dict[str, Any] = {"query": query[:1500], "documents": [d[:2000] for d in documents]}
        if top_n is not None:
            body["top_n"] = int(top_n)
        res = self._post("/v1/rerank", body)
        out = [{"index": int(r.get("index", 0)), "score": float(r.get("relevance_score", r.get("score", 0.0)))} for r in (res.get("results") or [])]
        out.sort(key=lambda x: x["score"], reverse=True)
        return out

    def chat_text(self, prompt: str, *, max_tokens: int = 1024, temperature: float = 0.0,
                  response_format: dict[str, Any] | None = None) -> str:
        res = self._post("/v1/chat/completions", {
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature,
            "max_tokens": max_tokens,
            **({"response_format": response_format} if response_format is not None else {}),
        })
        choice = (res.get("choices") or [{}])[0]
        if response_format is not None and choice.get("finish_reason") not in (None, "stop"):
            raise ValueError("incomplete_structured_output")
        return str((choice.get("message") or {}).get("content") or "").strip()

    def chat_json(self, prompt: str, *, max_tokens: int = 512) -> dict[str, Any] | None:
        return _extract_first_json_object(self.chat_text(prompt, max_tokens=max_tokens, temperature=0.0))

    def clean_html_markdown(self, dirty_html: str, *, max_tokens: int = 1536) -> str:
        """Clean noisy/malformed HTML into concise Markdown locally on RTX GPU (Apache-2.0 model, ctx=8192)."""
        snippet = (dirty_html or "").strip()[:12000]
        if not snippet:
            return ""
        prompt = (
            "Convert the following noisy HTML fragment into clean, faithful Markdown. "
            "Preserve headings, tables, code blocks, and facts; omit navigation, ads, and cookie banners. "
            "Output Markdown only.\n\n" + snippet
        )
        return self.chat_text(prompt, max_tokens=max_tokens, temperature=0.0)

    def ocr_image(self, image_path: str | Path, *, max_tokens: int = 2048) -> str:
        """Local loopback GPU OCR for complex scanned PDF pages, tables, and formulas."""
        self._require_loopback("ocr_image")
        b64 = base64.b64encode(Path(image_path).read_bytes()).decode("ascii")
        mime = "image/jpeg" if str(image_path).lower().endswith((".jpg", ".jpeg")) else "image/png"
        prompt = (
            "Transcribe this document page into clean GitHub-Flavored Markdown. "
            "Preserve tables as Markdown tables and math formulas as LaTeX ($...$ / $$...$$). Output Markdown only."
        )
        res = self._post("/v1/chat/completions", {
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ]}],
            "temperature": 0.0,
            "max_tokens": max_tokens,
        })
        return str(((res.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()

    def locate_ui_element(self, image_path: str | Path, target: str, *, width: int, height: int) -> dict[str, Any]:
        """Strictly local loopback VLM click grounding using Qwen3-VL's native 0..1000 normalized coordinate space."""
        self._require_loopback("locate_ui_element")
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
        raw_found = obj.get("found")
        found = raw_found is True
        reason = str(obj.get("reason") or "")[:160]
        try:
            if not found:
                px, py = 0, 0
            elif obj.get("x_norm") is not None and obj.get("y_norm") is not None:
                xn, yn = float(obj["x_norm"]), float(obj["y_norm"])
                if not (math.isfinite(xn) and math.isfinite(yn)):
                    raise ValueError("non-finite normalized coords")
                px = round(xn * int(width) / 1000.0)
                py = round(yn * int(height) / 1000.0)
            elif obj.get("x") is not None and obj.get("y") is not None:
                xf, yf = float(obj["x"]), float(obj["y"])
                if not (math.isfinite(xf) and math.isfinite(yf)):
                    raise ValueError("non-finite pixel coords")
                px, py = round(xf), round(yf)
            else:
                found, px, py = False, 0, 0
                reason = reason or "missing_coordinates"
        except (TypeError, ValueError):
            found, px, py = False, 0, 0
            reason = reason or "invalid_coordinates"
        try:
            cf = float(obj.get("confidence") or 0.0)
            conf = round(max(0.0, min(1.0, cf)), 3) if math.isfinite(cf) else 0.0
        except (TypeError, ValueError):
            conf = 0.0
        return {
            "found": found,
            "x": max(0, min(int(width) - 1, int(px))),
            "y": max(0, min(int(height) - 1, int(py))),
            "confidence": conf,
            "reason": reason,
        }


def _evict_if_vram_tight(needed_mode: str) -> None:
    free_mb = free_vram_mib()
    if free_mb is None or free_mb >= 2048:
        return
    with _POOL_LOCK:
        for k in ("vision", "ocr", "clean", "rerank", "embed"):
            if k != needed_mode and k in _POOL:
                cand = _POOL[k]
                if hasattr(cand, "try_evict"):
                    if not cand.try_evict():
                        continue
                else:
                    if getattr(cand, "_in_flight", 0) > 0:
                        continue
                    cand.stop()
                _POOL.pop(k, None)
                if (f := free_vram_mib()) is None or f >= 2048:
                    break


def get_sidecar(mode: str, *, timeout: float = 30.0) -> VulkanSidecar | None:
    if not is_module_enabled("gpu_vulkan"):
        return None
    m = mode.strip().lower()
    env_key = {
        "embed": "WSC_LLAMA_EMBED_URL",
        "rerank": "WSC_LLAMA_RERANK_URL",
        "vision": "WSC_LLAMA_VISION_URL",
        "ocr": "WSC_LLAMA_OCR_URL",
        "clean": "WSC_LLAMA_CLEAN_URL",
    }.get(m)
    if env_key and (url := os.environ.get(env_key, "").strip()):
        allow_remote = os.environ.get("WSC_ALLOW_REMOTE_GPU", "").strip().lower() in {"1", "true", "yes"}
        sc = VulkanSidecar(base_url=url, timeout=timeout)
        if m == "vision" or not allow_remote:
            sc._require_loopback(f"gpu:{m}")
        return sc
    auto = os.environ.get("WSC_GPU_AUTOSTART", "").strip().lower()
    if auto in {"0", "false", "no", "off"} or (os.environ.get("PYTEST_CURRENT_TEST") and auto != "1"):
        return None
    models = discover_models()
    spec = models.get(m)
    if not spec or not find_llama_server():
        return None
    vis_path = (models.get("vision") or {}).get("model_path")
    pool_key = "vision" if (m in {"ocr", "clean"} and vis_path and vis_path == spec.get("model_path")) else m
    with _POOL_LOCK:
        mlock = _MODE_LOCKS.setdefault(pool_key, threading.Lock())
    with mlock:
        with _POOL_LOCK:
            cur = _POOL.get(pool_key)
        if cur is not None:
            if cur.health() or (cur._proc is not None and cur._proc.poll() is None and cur.is_busy()):
                with cur._lock:
                    cur.timeout = float(timeout)
                    cur._last_used = time.monotonic()
                return cur
            with _POOL_LOCK:
                if _POOL.get(pool_key) is cur:
                    _POOL.pop(pool_key, None)
            with contextlib.suppress(Exception):
                cur.stop()
        _evict_if_vram_tight(pool_key)
        sc = VulkanSidecar(timeout=timeout, pool_key=pool_key)
        sc.start(model_path=spec["model_path"], mode=pool_key, model_id=spec["model_id"], mmproj_path=spec.get("mmproj_path"))
        with _POOL_LOCK:
            _POOL[pool_key] = sc
        return sc


def shutdown_all() -> None:
    with _POOL_LOCK:
        for sc in list(_POOL.values()):
            with contextlib.suppress(Exception):
                sc.stop()
        _POOL.clear()


atexit.register(shutdown_all)
