"""L2 fast browser & edge offload adapters (`obscura` Rust native, Cloudflare `cf` CLI/REST without `.cmd` injection, and serialized `pinchtab`)."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from wsc.fetch.distill import html_to_md
from wsc.kernel.config import attach_kill_on_close, find_bin, find_chrome, find_node, free_port, kill_process_tree, run_cmd, safe_is_file
from wsc.kernel.models import Page
from wsc.kernel.net_guard import scrub_credentials
from wsc.kernel.registry import is_module_enabled

_PINCHTAB_LOCK = threading.Lock()


def fetch_obscura(
    url: str,
    *,
    timeout: float = 35.0,
    stealth: bool = True,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    private: bool = False,
) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="obscura")
    if not is_module_enabled("browser_obscura"):
        p.error = "detached: browser_obscura disabled"
        return p
    if headers:
        p.error = "rejected: obscura CLI does not support custom caller headers"
        return p
    exe = find_bin("obscura.exe", "obscura")
    if not exe:
        p.error = "obscura binary not installed"
        return p
    cmd = [exe, "fetch", url, "--dump", "html", "-q", "--timeout", str(int(max(5, timeout)))]
    if stealth:
        cmd.append("--stealth")
    if proxy:
        cmd.extend(["--proxy", proxy])
    if private:
        cmd.append("--allow-private-network")
    try:
        rc, out_b, err_b = run_cmd(cmd, timeout=timeout + 15.0)
        body = out_b.decode("utf-8", errors="replace")
        p.status = 200 if rc == 0 else 0
        if rc != 0:
            p.error = (err_b.decode("utf-8", errors="replace").strip().splitlines() or ["obscura failed"])[-1][:240]
        else:
            p.html = body
            p.title, p.markdown, p.links = html_to_md(body, url)
            p.text = p.markdown
            p.meta["runtime"] = "rust_native_obscura"
    except Exception as exc:
        p.error = scrub_credentials(str(exc))
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def fetch_cf(
    url: str,
    *,
    timeout: float = 35.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    private: bool = False,
) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="cf-browser-run")
    if private or headers or proxy:
        p.error = "rejected: cf-browser-run only supports public URLs without caller headers or proxy"
        return p
    if not is_module_enabled("browser_cf"):
        p.error = "detached: browser_cf disabled (enable in local/overlay.toml)"
        return p
    acct = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    tok = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if acct and tok:
        req = urllib.request.Request(
            f"https://api.cloudflare.com/client/v4/accounts/{acct}/browser-rendering/markdown",
            data=json.dumps({"url": url}).encode("utf-8"),
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                obj = json.loads(r.read().decode("utf-8", errors="replace"))
            if not obj.get("success"):
                p.error = f"cf_api_error: {(obj.get('errors') or [])[:1]}"
            else:
                txt = str(obj.get("result") or "").strip()
                p.status, p.markdown, p.text = 200, txt, txt
                p.meta.update({"offload": "cloudflare_rest", "local_ram_mb": 0})
        except Exception as exc:
            p.error = scrub_credentials(str(exc))
    elif cf_bin := find_bin("cf.exe", "cf"):
        # Never execute `.cmd` shims on Windows with untrusted URLs (CVE-2024-24576); unwrap npm `.cmd` to `[node, cf_js]`.
        cf_cmd: list[str] | None = None
        if cf_bin.lower().endswith((".cmd", ".bat")):
            cf_js = Path(cf_bin).resolve().parent / "node_modules" / "cf" / "bin" / "cf"
            node = find_node()
            if node and safe_is_file(cf_js):
                cf_cmd = [str(node), str(cf_js)]
            else:
                p.error = "rejected: cf resolved to shell shim without direct JS entry; install native cf or set CLOUDFLARE_API_TOKEN"
        else:
            cf_cmd = [cf_bin]
        if cf_cmd is not None:
            try:
                rc, out_b, err_b = run_cmd([*cf_cmd, "browser-run", "quick-action", "markdown", "--url", url, "-q"], timeout=timeout)
                out = out_b.decode("utf-8", errors="replace").strip()
                if rc != 0:
                    p.error = (err_b.decode("utf-8", errors="replace").strip() or out)[:240]
                else:
                    if out.startswith('"') and out.endswith('"'):
                        with contextlib.suppress(ValueError):
                            out = str(json.loads(out))
                    p.status, p.markdown, p.text = 200, out.strip(), out.strip()
                    p.meta.update({"offload": "cloudflare_cli", "local_ram_mb": 0})
            except Exception as exc:
                p.error = scrub_credentials(str(exc))
    else:
        p.error = "unconfigured: install native `cf` binary or set CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN"
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p


def fetch_pinchtab(
    url: str,
    *,
    timeout: float = 35.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    private: bool = False,
) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="pinchtab")
    if not is_module_enabled("browser_pinchtab"):
        p.error = "detached: browser_pinchtab disabled"
        return p
    if headers or proxy:
        p.error = "rejected: pinchtab does not support custom proxy or caller headers"
        return p
    exe = find_bin("pinchtab.exe", "pinchtab")
    if not exe:
        p.error = "pinchtab binary not found"
        return p
    try:
        with _PINCHTAB_LOCK:
            port = free_port("127.0.0.1")
            tok = secrets.token_hex(16)
            td = Path(tempfile.mkdtemp(prefix="wsc_pt_"))
            proc: subprocess.Popen | None = None
            try:
                chrome = find_chrome()
                cfg_obj: dict[str, Any] = {
                    "server": {"port": str(port), "bind": "127.0.0.1", "token": tok},
                    "instanceDefaults": {"mode": "headless"},
                }
                if chrome:
                    cfg_obj["browser"] = {"binary": str(chrome)}
                cfg_file = td / "pinchtab.json"
                cfg_file.write_text(json.dumps(cfg_obj), encoding="utf-8")
                env = os.environ.copy()
                env["PINCHTAB_CONFIG"] = str(cfg_file)
                env["PINCHTAB_TOKEN"] = tok
                env["PINCHTAB_URL"] = f"http://127.0.0.1:{port}"
                if chrome:
                    env["CHROME_BINARY"] = str(chrome)
                    env["CHROME_BIN"] = str(chrome)
                flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                popen_kw: dict[str, Any] = {}
                if os.name != "nt":
                    popen_kw["start_new_session"] = True
                proc = subprocess.Popen(
                    [exe, "bridge"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    creationflags=flags,
                    **popen_kw,
                )
                attach_kill_on_close(proc)
                ready = False
                no_proxy_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                deadline = time.monotonic() + min(max(timeout * 0.4, 8.0), 15.0)
                while time.monotonic() < deadline and proc.poll() is None:
                    try:
                        req = urllib.request.Request(
                            f"http://127.0.0.1:{port}/health",
                            headers={"Authorization": f"Bearer {tok}"},
                        )
                        with no_proxy_opener.open(req, timeout=1.0) as r:
                            if r.status == 200:
                                ready = True
                                break
                    except Exception:
                        time.sleep(0.15)
                if not ready:
                    p.error = "pinchtab ephemeral bridge failed to become ready"
                else:
                    rc, _, err_b = run_cmd([exe, "nav", url, "--block-ads", "--block-images"], timeout=timeout, env=env)
                    if rc == 0:
                        rc2, txt_b, err2_b = run_cmd([exe, "text"], timeout=15.0, env=env)
                        if rc2 == 0:
                            txt = txt_b.decode("utf-8", errors="replace").strip()
                            p.status, p.markdown, p.text = 200, txt, txt
                            p.meta["runtime"] = "pinchtab_ephemeral_bridge"
                        else:
                            p.error = (err2_b.decode("utf-8", errors="replace").strip() or f"pinchtab text rc={rc2}")[:240]
                    else:
                        p.error = (err_b.decode("utf-8", errors="replace").strip() or f"pinchtab nav rc={rc}")[:240]
            finally:
                if proc is not None and proc.poll() is None:
                    kill_process_tree(proc, own_process_group=True)
                shutil.rmtree(td, ignore_errors=True)
    except Exception as exc:
        p.error = scrub_credentials(str(exc))
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p
