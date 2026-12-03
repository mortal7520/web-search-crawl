"""Upgrade #3 — Cross-Layer TLS JA4 / HTTP2 / Sec-CH-UA GREASE Identity Coherence & Seat Router.

Eliminates the fatal `Chrome/141` vs `Chrome 158` (`0xca34` Trust Anchor IDs + PQ `ML-DSA` + `image/jxl`)
packet-#1 contradiction and prevents threads blocking on CloakBrowser's 1-seat Free license limit.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
from pathlib import Path

from core.env import find_chrome, find_fpchromium
from wsc.contracts import CapsuleManifest, ContractCase, FetchRequest
from wsc.slots import hookimpl

MANIFEST = CapsuleManifest(
    id="identity_coherence",
    slot="stealth",
    version="3.0.0",
    spdx_license="MIT",
    description="Locks User-Agent, Sec-CH-UA GREASE permutation, and Accept headers to the exact TLS/Browser major version.",
    optional_deps=("browserforge",),
    contracts=(
        ContractCase(
            name="chrome158_coherence",
            url="https://example.com/",
            expect_status=200,
            min_chars=20,
        ),
    ),
)

_HOST_MAJOR_LOCK = threading.Lock()
_CACHED_HOST_MAJOR: int | None = None
_CLOAK_SEAT = threading.Semaphore(1)

# Chromium deterministic GREASE brand table per major seed (Chromium components/embedder_support/user_agent_utils.cc)
_GREASE_CHARS = (" ", "(", ":", "-", ".", "/", ")", ";", "=", "?", "_")
_GREASE_VERSIONS = ("8", "99", "24")


def detect_host_chrome_major(default_major: int = 158) -> int:
    """Detect installed Chrome/Chromium major version once so UA never contradicts real TLS JA4."""
    global _CACHED_HOST_MAJOR
    with _HOST_MAJOR_LOCK:
        if _CACHED_HOST_MAJOR is not None:
            return _CACHED_HOST_MAJOR
        env_m = os.environ.get("WSC_CHROME_MAJOR")
        if env_m and env_m.isdigit():
            _CACHED_HOST_MAJOR = max(120, int(env_m))
            return _CACHED_HOST_MAJOR

        exe = find_chrome() or find_fpchromium()
        if exe:
            # Fast path: check parent folder version pattern (e.g., Application\158.0.8127.36\...)
            parent = Path(exe).resolve().parent
            for child in parent.iterdir() if parent.is_dir() else ():
                m = re.match(r"^(\d{3})\.\d+\.\d+\.\d+$", child.name)
                if m:
                    _CACHED_HOST_MAJOR = int(m.group(1))
                    return _CACHED_HOST_MAJOR
            m_path = re.search(r"chromium[-_](\d{3})\.", str(exe), re.I)
            if m_path:
                _CACHED_HOST_MAJOR = int(m_path.group(1))
                return _CACHED_HOST_MAJOR
            if os.name != "nt":
                try:
                    out = subprocess.check_output([exe, "--version"], text=True, timeout=2.0)
                    mv = re.search(r"\b(\d{3})\.\d+", out)
                    if mv:
                        _CACHED_HOST_MAJOR = int(mv.group(1))
                        return _CACHED_HOST_MAJOR
                except Exception:
                    _CACHED_HOST_MAJOR = default_major
        _CACHED_HOST_MAJOR = default_major
        return _CACHED_HOST_MAJOR


def build_sec_ch_ua(major: int) -> str:
    """Compute Chromium's exact per-major seeded `Sec-CH-UA` GREASE brand permutation."""
    m = max(120, int(major))
    c1 = _GREASE_CHARS[m % len(_GREASE_CHARS)]
    c2 = _GREASE_CHARS[(m + 1) % len(_GREASE_CHARS)]
    gv = _GREASE_VERSIONS[m % len(_GREASE_VERSIONS)]
    grease = f'"Not{c1}A{c2}Brand";v="{gv}"'
    chromium = f'"Chromium";v="{m}"'
    chrome = f'"Google Chrome";v="{m}"'
    order = m % 6
    perms = (
        (grease, chromium, chrome),
        (grease, chrome, chromium),
        (chromium, grease, chrome),
        (chromium, chrome, grease),
        (chrome, grease, chromium),
        (chrome, chromium, grease),
    )
    return ", ".join(perms[order])


def coherent_chrome_headers(major: int | None = None) -> dict[str, str]:
    """Generate self-consistent Chrome Windows headers locked to `major` (incl. Chrome 155+ `image/jxl`)."""
    eff_major = int(major) if major else detect_host_chrome_major()
    ua = (
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{eff_major}.0.0.0 Safari/537.36"
    )
    accept = (
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/jxl,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
        if eff_major >= 155
        else "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8"
    )
    return {
        "User-Agent": ua,
        "Sec-CH-UA": build_sec_ch_ua(eff_major),
        "Sec-CH-UA-Mobile": "?0",
        "Sec-CH-UA-Platform": '"Windows"',
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Upgrade-Insecure-Requests": "1",
    }


def choose_antibot_browser_seat(*, concurrent_load: int = 1, prefer_firefox_diversity: bool = False) -> tuple[str, bool]:
    """Route multi-session anti-bot traffic to unlimited `camoufox` / `fingerprint-chromium`, reserving 1-seat `cloakbrowser`."""
    if prefer_firefox_diversity or concurrent_load > 1:
        return ("camoufox" if prefer_firefox_diversity else "fingerprint-chromium"), False
    acquired = _CLOAK_SEAT.acquire(blocking=False)
    if acquired:
        return "cloakbrowser", True
    return "fingerprint-chromium", False


def release_cloak_seat() -> None:
    try:
        _CLOAK_SEAT.release()
    except ValueError:
        return


class IdentityCoherenceCapsule:
    MANIFEST = MANIFEST

    @hookimpl
    def wsc_manifest(self) -> CapsuleManifest:
        return MANIFEST

    @hookimpl
    def wsc_build_headers(self, request: FetchRequest, tls_major: int) -> dict[str, str]:
        _ = request
        return coherent_chrome_headers(tls_major or detect_host_chrome_major())


def create_capsule() -> IdentityCoherenceCapsule:
    return IdentityCoherenceCapsule()
