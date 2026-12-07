"""L0 unified SSRF guard, uncached DNS validation, async non-blocking subresource check, Tailnet guard, and secret scrubbing."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import threading
import time
import urllib.parse

from wsc.kernel.config import register_secret_redactor

ALLOWED_SCHEMES = frozenset({"http", "https"})
SENSITIVE_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization", "x-api-key", "x-auth-token"})
_DNS_LOCK = threading.Lock()
_SUBRES_DNS_CACHE: dict[tuple[str, int], tuple[tuple[str, ...] | None, float]] = {}
_SECRETS_LOCK = threading.Lock()
_RUNTIME_SECRETS: set[str] = set()
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_NAT64_WELLKNOWN = ipaddress.ip_network("64:ff9b::/96")
_METADATA_HOSTS = frozenset({"metadata.google.internal", "metadata.goog", "169.254.169.254", "100.100.100.200"})
_FORBIDDEN_CHARS = frozenset({"\x7f", "\u0085", "\u2028", "\u2029"})


def register_runtime_secret(secret: str) -> None:
    if secret and len(secret) >= 8:
        with _SECRETS_LOCK:
            if len(_RUNTIME_SECRETS) < 128:
                _RUNTIME_SECRETS.add(secret)


register_secret_redactor(register_runtime_secret)


class NetGuardError(ValueError):
    def __init__(self, reason: str, state: str = "network_policy_rejected"):
        super().__init__(reason)
        self.reason = reason
        self.state = state


def scrub_credentials(text: object) -> str:
    s = str(text or "")
    s = re.sub(r"(https?://)([^/\s:@]+):([^/\s@]+)@", r"\1***:***@", s, flags=re.I)
    s = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1***", s, flags=re.I)
    s = re.sub(
        r"([?&](?:api_key|apikey|token|access_token|secret|key|auth|password|sig)=)[^&\s]+",
        r"\1***",
        s,
        flags=re.I,
    )
    with _SECRETS_LOCK:
        secrets_snap = tuple(_RUNTIME_SECRETS)
    for sec in secrets_snap:
        if sec in s:
            s = s.replace(sec, "***")
    return s


def strip_cross_origin_headers(
    headers: dict[str, str] | None,
    origin: tuple[str, str, int],
    seed_origin: tuple[str, str, int],
) -> dict[str, str]:
    if not headers:
        return {}
    if origin == seed_origin:
        return dict(headers)
    return {k: v for k, v in headers.items() if k.lower() not in SENSITIVE_HEADERS}


def is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            return is_forbidden_ip(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            return is_forbidden_ip(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            return is_forbidden_ip(ip_obj.teredo[0]) or is_forbidden_ip(ip_obj.teredo[1])
        if ip_obj in _NAT64_LOCAL:
            return True
        if ip_obj in _NAT64_WELLKNOWN:
            embedded_v4 = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
            return is_forbidden_ip(embedded_v4)
    elif ip_obj in _CGNAT:
        return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def _parse_obfuscated_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    h = host.strip("[]").translate(str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."}))
    if not h:
        return None
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(h))
    except OSError:
        pass
    if re.fullmatch(r"0x[0-9a-f]+|\d+", h, re.I):
        try:
            val = int(h, 0)
            if 0 <= val <= 0xFFFFFFFF:
                return ipaddress.IPv4Address(val)
        except ValueError:
            pass
    return None


def validate_public_url(
    url: str,
    *,
    allow_private: bool = False,
    resolve_dns: bool = True,
    use_dns_cache: bool = False,
) -> tuple[str, list[str]]:
    """Validate URL scheme/host/IP. Top-level calls never cache DNS (prevents DNS-rebinding SSRF)."""
    raw = str(url or "").strip()
    if not raw or any(ord(c) < 32 or c in _FORBIDDEN_CHARS for c in raw):
        raise NetGuardError("Invalid or control-character URL")
    if "\\" in raw.split("?", 1)[0].split("#", 1)[0]:
        raise NetGuardError("Backslash not permitted in URL authority/path")
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise NetGuardError(f"Malformed URL: {exc}") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise NetGuardError(f"Blocked URL scheme: {scheme or 'empty'}")
    if parsed.username or parsed.password:
        raise NetGuardError("Blocked URL containing embedded credentials")
    if not parsed.hostname:
        raise NetGuardError("Missing hostname")
    host = parsed.hostname.strip("[]").lower().rstrip(".")
    if not host:
        raise NetGuardError("Empty hostname")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise NetGuardError(f"Invalid port: {exc}") from exc

    if not allow_private:
        if host in _METADATA_HOSTS or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise NetGuardError(f"Blocked private/metadata hostname: {host}")
        lit = _parse_obfuscated_ip(host)
        if lit is not None:
            if is_forbidden_ip(lit):
                raise NetGuardError(f"Blocked non-public IP address: {lit}")
            return raw, [str(lit)]

    if not resolve_dns:
        return raw, []

    now = time.monotonic()
    ips: list[str] | None = None
    if use_dns_cache:
        with _DNS_LOCK:
            hit = _SUBRES_DNS_CACHE.get((host, port))
            if hit is not None and hit[1] > now:
                if hit[0] is None:
                    raise NetGuardError(f"DNS failed (cached) for {host}", state="network_error")
                ips = list(hit[0])

    if ips is None:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            if use_dns_cache:
                with _DNS_LOCK:
                    if len(_SUBRES_DNS_CACHE) > 2048:
                        _SUBRES_DNS_CACHE.clear()
                    _SUBRES_DNS_CACHE[(host, port)] = (None, now + 10.0)
            raise NetGuardError(f"DNS resolution failed for {host}: {exc}", state="network_error") from exc
        ips = list(dict.fromkeys(str(info[4][0]).split("%", 1)[0] for info in infos))
        if not ips:
            raise NetGuardError(f"DNS returned no addresses for {host}", state="network_error")
        if use_dns_cache:
            with _DNS_LOCK:
                if len(_SUBRES_DNS_CACHE) > 2048:
                    _SUBRES_DNS_CACHE.clear()
                _SUBRES_DNS_CACHE[(host, port)] = (tuple(ips), now + 10.0)

    if not allow_private:
        for ip_s in ips:
            if is_forbidden_ip(ipaddress.ip_address(ip_s)):
                raise NetGuardError(f"Host {host} resolved to blocked non-public IP {ip_s}")
    return raw, ips


def is_safe_subresource_url(url: str, *, allow_private: bool = False) -> bool:
    raw = str(url or "").strip()
    low = raw.lower()
    if low.startswith(("data:", "blob:", "about:")):
        return True
    if low.startswith("ws://"):
        raw = "http://" + raw[5:]
    elif low.startswith("wss://"):
        raw = "https://" + raw[6:]
    try:
        validate_public_url(raw, allow_private=allow_private, resolve_dns=not allow_private, use_dns_cache=not allow_private)
        return True
    except NetGuardError:
        return False


async def async_is_safe_subresource_url(url: str, *, allow_private: bool = False) -> bool:
    """Non-blocking subresource SSRF check for async Playwright route handlers."""
    low = str(url or "").strip().lower()
    if low.startswith(("data:", "blob:", "about:")):
        return True
    return await asyncio.to_thread(is_safe_subresource_url, url, allow_private=allow_private)


def is_tailnet_cgnat_url(url: str) -> bool:
    try:
        p = urllib.parse.urlsplit(str(url or "").strip())
        if p.scheme.lower() not in ALLOWED_SCHEMES or not p.hostname:
            return False
        host = p.hostname.strip("[]").lower()
        if host in _METADATA_HOSTS:
            return False
        return ipaddress.ip_address(host) in _CGNAT
    except ValueError:
        return False
