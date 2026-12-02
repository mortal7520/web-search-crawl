"""Strictly opt-in WSL2 Lightpanda wrapper (Linux/macOS-only binary, single-context `#882` isolated)."""

from __future__ import annotations

import shutil
import time

from core.net_guard import NetGuardError, scrub_credentials, validate_public_url
from core.subproc import BoundedSubprocessError, run_bounded
from ..models import Page, extract_links, html_title, to_markdown

_DISTRO = "Ubuntu-24.04"
_WSL_CHECK_SH = "command -v lightpanda || [ -x ~/.local/bin/lightpanda ] && echo READY || echo MISSING"


def available() -> bool:
    if not shutil.which("wsl.exe"):
        return False
    try:
        rc, out_b, _ = run_bounded(["wsl.exe", "-d", _DISTRO, "--", "sh", "-lc", _WSL_CHECK_SH], timeout=5.0)
        return rc == 0 and "READY" in out_b.decode("utf-8", "replace")
    except Exception:
        return False


def run(
    url: str,
    *,
    timeout: int = 30,
    private: bool = False,
    query: str | None = None,
    **_kw,
) -> Page:
    """Fetch via opt-in WSL2 Lightpanda binary (single-task ephemeral invocation, never Windows-native)."""
    t0 = time.time()
    p = Page(url=url, engine="lightpanda-wsl")
    try:
        url, _ = validate_public_url(url, allow_private=private)
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
        p.elapsed = time.time() - t0
        return p

    if not available():
        p.error = "unavailable: lightpanda binary is Linux/macOS-only and is not installed inside WSL Ubuntu-24.04"
        p.elapsed = time.time() - t0
        return p

    try:
        cmd = [
            "wsl.exe",
            "-d",
            _DISTRO,
            "--",
            "lightpanda",
            "fetch",
            "--dump",
            url,
        ]
        rc, out_b, err_b = run_bounded(cmd, timeout=float(timeout), max_stdout=4 * 1024 * 1024)
        html = out_b.decode("utf-8", "replace")
        if rc != 0 or not html.strip():
            p.error = scrub_credentials(err_b.decode("utf-8", "replace").strip()[:240] or f"lightpanda exit {rc}")
            p.elapsed = time.time() - t0
            return p
        p.status = 200
        p.html = html
        p.title = html_title(html)
        p.markdown, p.text = to_markdown(html, url, query=query)
        p.links = extract_links(html, url)
        p.meta["final_url"] = url
        p.meta["isolation"] = "wsl2_ephemeral_single_context"
    except (BoundedSubprocessError, Exception) as exc:
        p.error = scrub_credentials(f"{type(exc).__name__}: {exc}")
    p.elapsed = time.time() - t0
    return p
