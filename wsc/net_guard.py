"""Backward-compatible L0 re-export shim (`wsc.kernel.net_guard`)."""

from wsc.kernel.net_guard import (
    ALLOWED_SCHEMES,
    SENSITIVE_HEADERS,
    NetGuardError,
    async_is_safe_subresource_url,
    is_forbidden_ip,
    is_safe_subresource_url,
    is_tailnet_cgnat_url,
    register_runtime_secret,
    scrub_credentials,
    strip_cross_origin_headers,
    validate_public_url,
)

__all__ = [
    "ALLOWED_SCHEMES",
    "SENSITIVE_HEADERS",
    "NetGuardError",
    "async_is_safe_subresource_url",
    "is_forbidden_ip",
    "is_safe_subresource_url",
    "is_tailnet_cgnat_url",
    "register_runtime_secret",
    "scrub_credentials",
    "strip_cross_origin_headers",
    "validate_public_url",
]
