"""Layer 3: Native Windows anti-detect browser & TLS probe layer."""

from __future__ import annotations

from .browser_layer import (
    ENGINES,
    Browser,
    attach,
    best,
    cdp_url,
    connect,
    consistency_report,
    http_tls_probe,
    launch,
    smart,
)

__all__ = [
    "ENGINES",
    "Browser",
    "attach",
    "best",
    "cdp_url",
    "connect",
    "consistency_report",
    "http_tls_probe",
    "launch",
    "smart",
]
