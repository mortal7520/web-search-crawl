"""Standalone + lazy-warm HTTP singleton worker inside isolated `D:\\Apps\\WebSearchCrawl\\venvs\\docling`."""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _configure_cache_dirs() -> None:
    app_root = Path(os.environ.get("WSC_APP_ROOT", r"D:\Apps\WebSearchCrawl"))
    cache_root = app_root / "cache" / "docling"
    cache_root.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(cache_root / "hf"))
    os.environ.setdefault("HUGGINGFACE_HUB_CACHE", str(cache_root / "hf" / "hub"))
    os.environ.setdefault("TORCH_HOME", str(cache_root / "torch"))
    os.environ.setdefault("XDG_CACHE_HOME", str(cache_root / "xdg"))
    with contextlib.suppress(AttributeError, ValueError, OSError):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]


def _build_converter():
    from docling.document_converter import DocumentConverter

    # Keep force_ocr=False default to avoid Docling #2152/#2635 native-PDF stalls
    return DocumentConverter()


def _serve_warm(idle_sec: float = 300.0) -> int:
    app_root = Path(os.environ.get("WSC_APP_ROOT", r"D:\Apps\WebSearchCrawl"))
    state_file = app_root / "state" / "docling_worker.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(24)
    converter = _build_converter()
    last_used = [time.monotonic()]
    stop_ev = threading.Event()
    conv_lock = threading.Lock()

    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            return

        def do_POST(self):
            last_used[0] = time.monotonic()
            auth = self.headers.get("Authorization") or ""
            if not hmac.compare_digest(auth, f"Bearer {token}"):
                self.send_response(401)
                self.end_headers()
                return
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            src = Path(str(req.get("path") or "")).resolve()
            if not src.is_file():
                body = json.dumps({"ok": False, "error": f"File not found: {src}"}).encode("utf-8")
            else:
                try:
                    with conv_lock:
                        res = converter.convert(str(src))
                        md = res.document.export_to_markdown() or ""
                    body = json.dumps({"ok": bool(md.strip()), "markdown": md, "backend": "docling"}, ensure_ascii=False).encode("utf-8")
                except Exception as exc:
                    body = json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    srv = ThreadingHTTPServer(("127.0.0.1", port), _H)
    state_file.write_text(json.dumps({"port": port, "token": token, "pid": os.getpid()}), encoding="utf-8")

    def _reap():
        while not stop_ev.wait(2.0):
            if time.monotonic() - last_used[0] >= idle_sec:
                srv.shutdown()
                stop_ev.set()

    threading.Thread(target=_reap, daemon=True).start()
    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        srv.server_close()
        with contextlib.suppress(OSError):
            state_file.unlink()
    return 0


def main(argv: list[str]) -> int:
    _configure_cache_dirs()
    if len(argv) >= 2 and argv[1] == "--serve":
        idle = float(argv[2]) if len(argv) >= 3 else 300.0
        return _serve_warm(idle_sec=idle)
    if len(argv) < 2:
        print(json.dumps({"ok": False, "error": "usage: docling_worker.py <file_path> | --serve [idle_sec]"}))
        return 2
    src = Path(argv[1]).resolve()
    if not src.is_file():
        print(json.dumps({"ok": False, "error": f"File not found: {src}"}))
        return 2
    try:
        converter = _build_converter()
        result = converter.convert(str(src))
        md = result.document.export_to_markdown() or ""
        print(json.dumps({"ok": bool(md.strip()), "markdown": md, "backend": "docling"}, ensure_ascii=False))
        return 0 if md.strip() else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
