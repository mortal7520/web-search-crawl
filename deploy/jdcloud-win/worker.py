"""Lightweight Tailnet-only worker for `jdcloud-win` (100.112.161.6): binds strictly to Tailscale CGNAT/loopback IP + constant-time Bearer token auth + SSRF guard."""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wsc.fetch.router import fetch  # noqa: E402
from wsc.kernel.net_guard import is_tailnet_cgnat_url  # noqa: E402


def _load_local_env() -> None:
    env_file = Path(__file__).resolve().parent / "worker.env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


_load_local_env()
os.environ.pop("WSC_TAILNET_WORKER_URL", None)  # Prevent self-recursion if worker env points back at itself
TOKEN = os.environ.get("WSC_TAILNET_TOKEN", "").strip()
BIND_HOST = os.environ.get("WSC_TAILNET_BIND", "100.112.161.6").strip()
BIND_PORT = int(os.environ.get("WSC_TAILNET_PORT", "8795"))


def _assert_cgnat_bind(host: str) -> None:
    if host in {"127.0.0.1", "::1"}:
        return
    fmt_host = f"[{host}]" if ":" in host else host
    if not is_tailnet_cgnat_url(f"http://{fmt_host}:{BIND_PORT}"):
        raise SystemExit(f"Refusing to bind non-Tailnet IP: {host}")
    if ipaddress.ip_address(host) not in ipaddress.ip_network("100.64.0.0/10"):
        raise SystemExit(f"Refusing to bind non-Tailnet IP: {host}")


class _Handler(BaseHTTPRequestHandler):
    timeout = 30

    def log_message(self, fmt: str, *args) -> None:  # noqa: D102
        return

    def _send(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self) -> bool:
        if not TOKEN:
            return False
        auth = self.headers.get("Authorization", "").strip()
        return hmac.compare_digest(auth, f"Bearer {TOKEN}")

    def do_GET(self) -> None:  # noqa: N802
        sp = urllib.parse.urlsplit(self.path)
        if sp.path == "/health":
            self._send(200, {"ok": True, "service": "wsc-tailnet-worker", "bind": BIND_HOST})
            return
        if not self._authorized():
            self._send(401, {"ok": False, "error": "unauthorized"})
            return
        if sp.path == "/fetch":
            qs = urllib.parse.parse_qs(sp.query)
            target = (qs.get("url") or [""])[0].strip()
            if not target:
                self._send(400, {"ok": False, "error": "url parameter required"})
                return
            pg = fetch(target, engine="auto", timeout=25.0, private=False, archive=False)
            self._send(200 if pg.ok() else 502, {"ok": pg.ok(), **pg.to_dict()})
            return
        self._send(404, {"ok": False, "error": "not_found"})


def main() -> int:
    if not TOKEN or len(TOKEN) < 16:
        sys.stderr.write("ERROR: set WSC_TAILNET_TOKEN (>=16 chars) in env or worker.env before starting worker.\n")
        return 2
    _assert_cgnat_bind(BIND_HOST)
    srv = ThreadingHTTPServer((BIND_HOST, BIND_PORT), _Handler)
    sys.stderr.write(f"[wsc-tailnet-worker] listening on http://{BIND_HOST}:{BIND_PORT}\n")
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
