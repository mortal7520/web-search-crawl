"""Upgrade #1 — Persistent HTTP/2 & HTTP/3 Connection Pool + `CurlOpt.CONNECT_TO` Pinning + `H2Tracker`."""

from __future__ import annotations

import atexit
import contextlib
import ipaddress
import queue
import threading
import time
import urllib.parse
from typing import Any

from core.net_guard import NetGuardError, scrub_credentials, validate_public_url
from wsc.contracts import CapsuleManifest, ContentSignals, ContractCase, FetchOutcome, FetchRequest, parse_content_signals_headers
from wsc.slots import hookimpl

MANIFEST = CapsuleManifest(
    id="transport_pool",
    slot="transport",
    version="3.0.0",
    spdx_license="MIT",
    description="Persistent HTTP/2 & HTTP/3 TLS-impersonated connection pool with per-hop SSRF IP pinning and H2 stream tracking.",
    optional_deps=("curl_cffi", "primp", "wreq"),
    contracts=(ContractCase(name="pooled_http_fetch", url="https://example.com/", expect_status=200, min_chars=40),),
)
MAX_BODY_BYTES = 8 * 1024 * 1024


class H2OriginTracker:
    """Enforces bounded HTTP/2 & HTTP/3 stream concurrency (`100` streams/origin via semaphore)."""

    def __init__(self, max_streams_per_origin: int = 100) -> None:
        self.max_streams = max(1, int(max_streams_per_origin))
        self._lock = threading.Lock()
        self._h2_origins: set[str] = set()
        self._sems: dict[str, threading.BoundedSemaphore] = {}
        self._active: dict[str, int] = {}

    def record_protocol(self, origin: str, http_version: str | int) -> None:
        if str(http_version or "").upper() in ("2", "2.0", "HTTP/2", "HTTP/2.0", "3"):
            with self._lock:
                self._h2_origins.add(origin)
                self._sems.setdefault(origin, threading.BoundedSemaphore(self.max_streams))

    @contextlib.contextmanager
    def acquire_stream(self, origin: str):
        sem = None
        with self._lock:
            if origin in self._h2_origins:
                sem = self._sems.setdefault(origin, threading.BoundedSemaphore(self.max_streams))
        if sem is not None:
            sem.acquire()
            with self._lock:
                self._active[origin] = self._active.get(origin, 0) + 1
        try:
            yield sem is not None
        finally:
            if sem is not None:
                with self._lock:
                    nxt = self._active.get(origin, 1) - 1
                    if nxt <= 0:
                        self._active.pop(origin, None)
                    else:
                        self._active[origin] = nxt
                sem.release()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {"h2_origins": len(self._h2_origins), "active_streams": sum(self._active.values())}


class PinnedCurlSessionPool:
    """Reusable `curl_cffi.requests.Session` pool preserving H2/TLS1.3 connections across requests."""

    def __init__(self, max_size: int = 24) -> None:
        self.max_size = max(2, int(max_size))
        self._pool: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=self.max_size)
        self._created = 0
        self._reused = 0
        self._lock = threading.Lock()

    @contextlib.contextmanager
    def borrow(self):
        from curl_cffi import requests as cr

        try:
            sess = self._pool.get_nowait()
            with self._lock:
                self._reused += 1
        except queue.Empty:
            sess = cr.Session(impersonate="chrome")
            with self._lock:
                self._created += 1
        try:
            yield sess
        except Exception:
            with contextlib.suppress(Exception):
                sess.close()
            raise
        else:
            self._clear_pin(sess)
            try:
                self._pool.put_nowait(sess)
            except queue.Full:
                with contextlib.suppress(Exception):
                    sess.close()

    @staticmethod
    def _clear_pin(sess: Any) -> None:
        with contextlib.suppress(Exception):
            if hasattr(getattr(sess, "cookies", None), "clear"):
                sess.cookies.clear()
        pinned: list[str] = getattr(sess, "_wsc_pinned", None) or []
        if pinned:
            with contextlib.suppress(Exception):
                from curl_cffi import CurlOpt

                if getattr(sess, "curl", None) is not None:
                    sess.curl.setopt(CurlOpt.RESOLVE, [f"-{hp}" for hp in pinned])
            sess._wsc_pinned = []

    @staticmethod
    def apply_ip_pin(sess: Any, host: str, port: int, ip: str) -> dict[Any, list[str]]:
        clean_host = (host or "").strip("[]").lower()
        if not clean_host:
            return {}
        with contextlib.suppress(ValueError):
            ipaddress.ip_address(clean_host)
            return {}
        from curl_cffi import CurlOpt

        pin = f"[{ip}]" if ":" in ip else ip
        resolve_entry = f"{clean_host}:{port}:{pin}"
        if getattr(sess, "curl", None) is not None:
            sess.curl.setopt(CurlOpt.RESOLVE, [resolve_entry])
            pinned = getattr(sess, "_wsc_pinned", None)
            if pinned is None:
                sess._wsc_pinned = pinned = []
            hp = f"{clean_host}:{port}"
            if hp not in pinned:
                pinned.append(hp)
        return {CurlOpt.RESOLVE: [resolve_entry]}

    def close_all(self) -> None:
        while True:
            try:
                s = self._pool.get_nowait()
            except queue.Empty:
                break
            with contextlib.suppress(Exception):
                s.close()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"created": self._created, "reused": self._reused, "idle": self._pool.qsize()}


H2_TRACKER = H2OriginTracker()
CURL_POOL = PinnedCurlSessionPool()
atexit.register(CURL_POOL.close_all)


def pooled_get_bytes(
    url: str, *, headers: dict[str, str] | None = None, timeout: float = 30.0,
    proxy: str | None = None, private: bool = False, max_bytes: int = MAX_BODY_BYTES,
) -> tuple[int, bytes, dict[str, str], str, list[str]]:
    """Fetch `url` over pooled HTTP/2 with per-hop SSRF validation, IP-pinning, Zstd, and cross-origin credential scrub."""
    cur, seed_origin = url, None
    base_hdrs = {"Accept-Encoding": "gzip, deflate, br, zstd", **(headers or {})}
    proxies = {"http": proxy, "https": proxy} if proxy else None
    last_ips: list[str] = []

    with CURL_POOL.borrow() as sess:
        for hop in range(7):
            cur, ips = validate_public_url(cur, allow_private=private)
            last_ips = ips
            parsed = urllib.parse.urlsplit(cur)
            sch, host = parsed.scheme.lower(), (parsed.hostname or "").strip("[]").lower()
            port = parsed.port or (443 if sch == "https" else 80)
            origin = (sch, host, port)
            if hop == 0 or seed_origin is None:
                seed_origin = origin
            hop_hdrs = {k: v for k, v in base_hdrs.items() if origin == seed_origin or k.lower() not in {"cookie", "authorization", "proxy-authorization"}}
            pin_opts = CURL_POOL.apply_ip_pin(sess, host, port, ips[0]) if (not proxies and ips) else {}
            origin_key = f"{sch}://{host}:{port}"
            with H2_TRACKER.acquire_stream(origin_key):
                get_kw: dict[str, Any] = {"headers": hop_hdrs, "timeout": timeout, "proxies": proxies, "allow_redirects": False, "stream": True}
                if pin_opts:
                    get_kw["curl_options"] = pin_opts
                r = sess.get(cur, **get_kw)
                H2_TRACKER.record_protocol(origin_key, getattr(r, "http_version", 2))
                status = int(r.status_code)
                resp_hdrs = {str(k).lower(): str(v) for k, v in (r.headers or {}).items()}
                if 300 <= status < 400 and resp_hdrs.get("location"):
                    with contextlib.suppress(Exception):
                        r.close()
                    cur = urllib.parse.urljoin(cur, resp_hdrs["location"].strip())
                    continue
                chunks, total = [], 0
                try:
                    for ch in r.iter_content():
                        if ch:
                            total += len(ch)
                            if total > max_bytes:
                                raise NetGuardError(f"Response body exceeded {max_bytes // (1024 * 1024)} MiB budget", state="body_limit")
                            chunks.append(ch)
                finally:
                    with contextlib.suppress(Exception):
                        r.close()
                return status, b"".join(chunks), resp_hdrs, str(getattr(r, "url", cur) or cur), last_ips
    raise NetGuardError("Redirect limit exceeded", state="redirect_limit")


class TransportPoolCapsule:
    MANIFEST = MANIFEST

    @hookimpl
    def wsc_manifest(self) -> CapsuleManifest:
        return MANIFEST

    @hookimpl
    def wsc_fetch_transport(self, request: FetchRequest, headers: dict[str, str]) -> FetchOutcome:
        t0 = time.time()
        try:
            status, raw, resp_hdrs, final_url, ips = pooled_get_bytes(request.url, headers=headers, timeout=request.timeout, proxy=request.proxy, private=request.private)
            ctype = resp_hdrs.get("content-type", "")
            body = raw.decode("utf-8", errors="replace")
            signals = parse_content_signals_headers(resp_hdrs)
            meta: dict[str, Any] = {"resolved_ips": ips, "content_type": ctype}
            if request.proxy:
                meta["proxy_dns_unpinned"] = True
            out = FetchOutcome(url=request.url, final_url=final_url, status=status, engine="http:pooled_h2", raw_bytes=raw, headers=resp_hdrs, meta=meta, signals=signals, elapsed_ms=round((time.time() - t0) * 1000.0, 2))
            if "text/markdown" in ctype.lower():
                out.markdown = out.text = body
                out.meta["edge_markdown"] = True
            else:
                out.html = body
            if status >= 400:
                out.error = f"HTTP {status}"
            return out
        except NetGuardError as exc:
            return FetchOutcome(url=request.url, status=0, engine="http:pooled_h2", error=scrub_credentials(f"{exc.state}: {exc.reason}"), elapsed_ms=round((time.time() - t0) * 1000.0, 2))
        except Exception as exc:
            return FetchOutcome(url=request.url, status=0, engine="http:pooled_h2", error=scrub_credentials(f"{type(exc).__name__}: {exc}"), elapsed_ms=round((time.time() - t0) * 1000.0, 2))


def create_capsule() -> TransportPoolCapsule:
    return TransportPoolCapsule()
