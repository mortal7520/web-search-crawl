"""Opt-in WSL obscura bridge (invoked ONLY when `--engine obscura` is explicitly selected)."""

from __future__ import annotations

import os
import shutil
import time

from core.env import wsl_distro, wsl_home_posix, wsl_user
from core.net_guard import NetGuardError, scrub_credentials, validate_public_url
from core.subproc import BoundedSubprocessError, run_bounded
from ..models import Page, extract_links, html_title, to_markdown


def available() -> bool:
    if os.name != "nt":
        return shutil.which("obscura") is not None
    wsl = shutil.which("wsl.exe")
    if not wsl:
        return False
    try:
        distro = wsl_distro()
        user = wsl_user(distro)
        obscura_bin = f"{wsl_home_posix(distro, user)}/tools/obscura/obscura"
        rc, _, _ = run_bounded(
            [wsl, "-d", distro, "-u", user, "--", "test", "-x", obscura_bin],
            timeout=5.0,
        )
        return rc == 0
    except Exception:
        return False


def run(
    url: str,
    *,
    fmt: str = "markdown",
    timeout: int = 60,
    wait: str | float | None = None,
    proxy: str | None = None,
    stealth: bool = False,
    user_agent: str | None = None,
    private: bool = False,
    **_kw,
) -> Page:
    t0 = time.time()
    p = Page(url=url, engine="obscura")
    try:
        url, _ = validate_public_url(url, allow_private=private)
    except NetGuardError as exc:
        p.error = scrub_credentials(f"{exc.state}: {exc.reason}")
        p.elapsed = time.time() - t0
        return p

    if not available():
        p.error = "obscura binary not available (WSL opt-in bridge unavailable)"
        p.elapsed = time.time() - t0
        return p

    distro = wsl_distro()
    user = wsl_user(distro)
    obscura_bin = f"{wsl_home_posix(distro, user)}/tools/obscura/obscura" if os.name == "nt" else (shutil.which("obscura") or "obscura")
    dump_mode = "html" if fmt in ("markdown", "md") else fmt
    obs_args = [
        obscura_bin,
        "fetch",
        url,
        "--dump",
        dump_mode,
        "-q",
        "--timeout",
        str(timeout),
    ]
    if wait:
        obs_args += ["--wait", str(wait)]
    if proxy:
        obs_args += ["--proxy", proxy]
    if stealth:
        obs_args += ["--stealth"]
    if user_agent:
        obs_args += ["--user-agent", user_agent]
    if private:
        obs_args += ["--allow-private-network"]

    cmd = ["wsl.exe", "-d", distro, "-u", user, "--", *obs_args] if os.name == "nt" else obs_args
    try:
        rc, out_b, err_b = run_bounded(cmd, timeout=float(timeout) + 25.0, max_stdout=8 * 1024 * 1024, max_total=9 * 1024 * 1024)
        body = out_b.decode("utf-8", "replace")
        p.status = 200 if rc == 0 else 0
        if rc != 0:
            err_lines = err_b.decode("utf-8", "replace").strip().splitlines()
            p.error = err_lines[-1][:300] if err_lines else "obscura exit!=0"
        if fmt in ("markdown", "md", "html"):
            p.html = body
            p.title = html_title(body)
            p.markdown, p.text = to_markdown(body, url)
            p.links = extract_links(body, url)
        else:
            p.text = body.strip()
            p.markdown = body.strip()
    except BoundedSubprocessError as exc:
        p.error = f"obscura {exc.kind}: {exc}"
    p.elapsed = time.time() - t0
    return p
