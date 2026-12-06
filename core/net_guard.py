"""Unified SSRF guard, DNS resolution validation, redirect checks, and credential scrubbing."""

from __future__ import annotations

import contextlib
import ipaddress
import re
import socket
import threading
import time
import urllib.parse

ALLOWED_SCHEMES = frozenset({"http", "https"})
_DNS_CACHE_LOCK = threading.Lock()
_DNS_SAFETY_CACHE: dict[tuple[str, int], tuple[bool, float]] = {}

# CGNAT 100.64.0.0/10 is not classified as private by Python's is_private on older defs,
# and benchmark/test/reserved ranges should also be blocked for public fetches.
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_RFC8215_NAT64_NET = ipaddress.ip_network("64:ff9b:1::/48")
_FORBIDDEN_URL_CHARS = frozenset({"\x7f", "\u0085", "\u2028", "\u2029"})
_CLOUD_METADATA_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "169.254.169.254",
    "100.100.100.200",
})


class NetGuardError(ValueError):
    """Raised when a URL fails scheme, credential, hostname, or IP policy validation."""

    def __init__(self, reason: str, state: str = "network_policy_rejected"):
        self.reason = reason
        self.state = state
        super().__init__(reason)


def scrub_credentials(text: str) -> str:
    """Scrub embedded URL credentials and bearer/basic/cookie/API-key/cloud tokens from text."""
    s = str(text or "")
    s = re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@", r"\1***:***@", s)
    s = re.sub(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)[^\s;,'\"]+", r"\1***", s)
    s = re.sub(r"(?i)(cookie\s*[:=]\s*)[^\r\n]+", r"\1***", s)
    s = re.sub(r"(?i)\b(x-api-key|api[_-]?key|access[_-]?token|auth[_-]?token|secret|password)\s*([:=])\s*[^\s;,'\"&]+", r"\1\2***", s)
    s = re.sub(r"(?i)\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|ya29\.[A-Za-z0-9._-]{12,}|xox[baprs]-[A-Za-z0-9-]{10,})", "***", s)
    return s


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            return _is_forbidden_ip(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None and _is_forbidden_ip(ip_obj.sixtofour):
            return True
        if ip_obj.teredo is not None:
            server_ip, client_ip = ip_obj.teredo
            if _is_forbidden_ip(server_ip) or _is_forbidden_ip(client_ip):
                return True
        if int(ip_obj) >> 32 == (0x0064FF9B << 64):
            embedded = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
            if _is_forbidden_ip(embedded):
                return True
        if ip_obj in _RFC8215_NAT64_NET:
            val = int(ip_obj)
            # RFC 6052 /48 embeds IPv4 at bits 48..63 + 72..87; also check low-32 shorthand encodings.
            rfc6052_v4 = ipaddress.IPv4Address((((val >> 64) & 0xFFFF) << 16) | ((val >> 40) & 0xFFFF))
            low32_v4 = ipaddress.IPv4Address(val & 0xFFFFFFFF)
            if _is_forbidden_ip(rfc6052_v4) or (int(low32_v4) != 0 and _is_forbidden_ip(low32_v4)):
                return True
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return True
    return False


def is_safe_subresource_url(url: str, *, allow_private: bool = False) -> bool:
    """Scheme + host + literal-IP + 60s TTL-cached DNS check blocking DNS-rebinding subresources."""
    low = str(url or "").strip().lower()
    if low.startswith(("data:", "blob:", "about:")):
        return True
    try:
        validate_public_url(url, allow_private=allow_private, resolve_dns=False)
    except NetGuardError:
        return False
    if allow_private:
        return True
    parts = urllib.parse.urlsplit(str(url).strip())
    host = (parts.hostname or "").strip().rstrip(".").lower()
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    now = time.monotonic()
    with _DNS_CACHE_LOCK:
        cached = _DNS_SAFETY_CACHE.get((host, port))
        if cached is not None and cached[1] > now:
            return cached[0]
    try:
        validate_public_url(url, allow_private=False, resolve_dns=True)
        ok = True
    except NetGuardError:
        ok = False
    with _DNS_CACHE_LOCK:
        if len(_DNS_SAFETY_CACHE) > 2048:
            _DNS_SAFETY_CACHE.clear()
        _DNS_SAFETY_CACHE[(host, port)] = (ok, now + 60.0)
    return ok


def install_playwright_route_guard(page, *, allow_private: bool = False) -> bool:
    """Block SSRF navigations, redirects, and private-IP subresources before Playwright connects."""
    if not hasattr(page, "route"):
        return False

    def _handle(route) -> None:
        req = route.request
        u = str(req.url or "")
        is_nav = bool(getattr(req, "is_navigation_request", lambda: False)()) or getattr(req, "resource_type", "") == "document"
        try:
            if is_nav:
                validate_public_url(u, allow_private=allow_private, resolve_dns=True)
            else:
                if not is_safe_subresource_url(u, allow_private=allow_private):
                    raise NetGuardError("Blocked unsafe subresource URL")
            route.continue_()
        except NetGuardError:
            with contextlib.suppress(Exception):
                route.abort("blockedbyclient")

    page.route("**/*", _handle)
    return True


def _parse_obfuscated_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Catch integer, hex, octal, Unicode-dot, and inet_aton shorthand IPv4 literals."""
    h = host.strip("[]")
    h_norm = h.translate(str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."}))
    with contextlib.suppress(ValueError):
        return ipaddress.ip_address(h_norm)
    parts = [p for p in h_norm.split(".") if p != ""] if h_norm.endswith(".") and h_norm.count(".") <= 4 else h_norm.split(".")
    if not (1 <= len(parts) <= 4):
        return None
    nums: list[int] = []
    for part in parts:
        if not part:
            return None
        low = part.lower()
        try:
            if low.startswith("0x"):
                val = int(low, 16)
            elif len(part) > 1 and part.startswith("0") and all(ch in "01234567" for ch in part):
                val = int(part, 8)
            elif part.isdigit():
                val = int(part, 10)
            else:
                return None
        except ValueError:
            return None
        if val < 0:
            return None
        nums.append(val)
    if len(nums) == 1:
        val = nums[0]
        return ipaddress.IPv4Address(val) if 0 <= val <= 0xFFFFFFFF else None
    if any(n > 0xFF for n in nums[:-1]):
        return None
    tail_bits = (5 - len(nums)) * 8
    tail_limit = (1 << tail_bits) - 1
    if nums[-1] > tail_limit:
        return None
    combined = 0
    for idx, n in enumerate(nums[:-1]):
        combined |= n << ((3 - idx) * 8)
    combined |= nums[-1]
    return ipaddress.IPv4Address(combined)


def validate_public_url(
    url: str,
    *,
    allow_private: bool = False,
    resolve_dns: bool = True,
) -> tuple[str, list[str]]:
    """Validate URL scheme, reject embedded credentials, and block non-public IPs.

    Returns `(normalized_url, resolved_ips)`. Raises `NetGuardError` on violation.
    """
    raw_input = str(url or "")
    if any(ord(ch) < 32 or ch in _FORBIDDEN_URL_CHARS for ch in raw_input):
        raise NetGuardError("Empty or control-character URL rejected", state="rejected")
    raw = raw_input.strip()
    if not raw:
        raise NetGuardError("Empty or control-character URL rejected", state="rejected")

    parts = urllib.parse.urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise NetGuardError(f"Blocked URL scheme '{parts.scheme}': only http/https allowed", state="rejected")

    if parts.username is not None or parts.password is not None:
        raise NetGuardError("URL with embedded credentials is rejected", state="rejected")

    host = (parts.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise NetGuardError("URL missing host", state="rejected")

    # Verify port is valid if explicitly provided
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise NetGuardError(f"Invalid URL port: {exc}", state="rejected") from exc

    if not allow_private:
        if host == "localhost" or host.endswith(".localhost") or host.endswith(".local") or host.endswith(".internal"):
            raise NetGuardError(f"Blocked local/internal hostname: {host}")
        if host in _CLOUD_METADATA_HOSTS:
            raise NetGuardError(f"Blocked cloud metadata hostname: {host}")

        literal_ip = _parse_obfuscated_ip(host)
        if literal_ip is not None:
            if _is_forbidden_ip(literal_ip):
                raise NetGuardError(f"Blocked non-public IP address: {literal_ip}")
            return raw, [str(literal_ip)]

    if not resolve_dns:
        return raw, []

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise NetGuardError(f"DNS resolution failed for {host}: {exc}", state="network_error") from exc

    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        if ip_str not in ips:
            ips.append(ip_str)
        if not allow_private:
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError as exc:
                raise NetGuardError(f"Unparseable resolved address {ip_str!r}") from exc
            if _is_forbidden_ip(ip_obj):
                raise NetGuardError(f"Host {host} resolved to blocked non-public IP {ip_str}")

    if not ips:
        raise NetGuardError(f"DNS returned no addresses for {host}", state="network_error")
    return raw, ips
