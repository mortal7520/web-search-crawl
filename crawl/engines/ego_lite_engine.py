"""Opt-in detachable Ego-Lite Chromium Space engine (warm reverse-loopback worker).
Trust boundary: validates initial & post-redirect URLs via `validate_public_url`;
`crawl.py` enforces `CapsuleRegistry.is_active("ego_lite")`, `allow_memory=False`,
and rejects `proxy`/`headers`/`cookies`. Enable only via `local/overlay.toml`.
"""
from __future__ import annotations

import atexit, base64, contextlib, json, os, re, secrets, shutil, socket, subprocess, threading, time
from pathlib import Path
from core.net_guard import NetGuardError, scrub_credentials, validate_public_url
from core.subproc import BoundedSubprocessError, run_bounded
from ..models import Page, extract_links, html_title, to_markdown

_MAX_HTML, _MAX_SNAP, _THIN_TEXT, _IDLE_MS = 4_000_000, 120_000, 120, 90_000
_CDP_DENY = (
    ("Network.clearBrowserCookies", re.compile(r"Network\.clearBrowserCookies\b")),
    ("Network.clearBrowserCache", re.compile(r"Network\.clearBrowserCache\b")),
    ("Storage.clearCookies", re.compile(r"Storage\.clearCookies\b(?![^)\n;]{0,160}browserContextId)")),
)
_WORKER_TEMPLATE = """import net from 'node:net';
const C = __CFG__;
for (const s of await listTaskSpaces()) if (String(s.name || '').startsWith('wsc-')) try { await (await taskSpace(s.name)).finish({ keep: [] }); } catch {}
const space = await taskSpace(C.spaceName), page = space.page('p1'), sock = net.connect(C.port, '127.0.0.1');
let closed = false, idle = null, q = Promise.resolve(), buf = '';
const stop = async () => { if (closed) return; closed = true; clearTimeout(idle); try { await space.finish({ keep: [] }); } catch {} try { sock.destroy(); } catch {} process.exit(0); };
const bump = () => { clearTimeout(idle); idle = setTimeout(stop, C.idleMs); };
bump(); sock.setEncoding('utf8');
sock.on('connect', () => sock.write(JSON.stringify({ ready: true, token: C.token }) + '\\n'));
sock.on('close', stop); sock.on('error', stop);
sock.on('data', (ch) => { buf += ch; for (let nl; (nl = buf.indexOf('\\n')) !== -1;) {
  const raw = buf.slice(0, nl).trim(); buf = buf.slice(nl + 1); if (!raw) continue;
  q = q.then(async () => {
    bump(); const r = JSON.parse(raw);
    if (r.token !== C.token) return sock.write(JSON.stringify({ id: r.id, ok: false, error: 'auth' }) + '\\n');
    if (r.cmd === 'quit') { sock.write(JSON.stringify({ id: r.id, ok: true, quit: true }) + '\\n'); return stop(); }
    try {
      await page.goto(r.url, { timeout: r.gotoTimeoutMs }); if (r.waitMs > 0) await page.waitForTimeout(r.waitMs);
      const doc = await page.evaluate((m) => { const n = performance.getEntriesByType('navigation')[0]; return { final_url: location.href, title: document.title || '', status: n && typeof n.responseStatus === 'number' ? n.responseStatus : 0, html: String(document.documentElement ? document.documentElement.outerHTML : '').slice(0, m), text_len: document.body ? (document.body.innerText || '').trim().length : 0 }; }, C.maxHtml);
      let snapshot = '', snapshot_error = '';
      if (r.includeSnapshot && doc.text_len < C.thinText) try { snapshot = String(await page.snapshot({ scope: 'full_page' })).slice(0, C.maxSnap); } catch (e) { snapshot_error = String(e?.message || e).slice(0, 160); }
      sock.write(JSON.stringify({ id: r.id, ok: true, ...doc, snapshot, snapshot_error }) + '\\n');
    } catch (e) { sock.write(JSON.stringify({ id: r.id, ok: false, error: String(e?.message || e).slice(0, 240) }) + '\\n'); }
  });
}});
await new Promise(() => {});"""

def lint_ego_script(src: str, *, allow_profile_wipe: bool = False) -> list[str]:
    return [] if (allow_profile_wipe or not src) else [f"forbidden profile-wide CDP call: {n}" for n, pat in _CDP_DENY if pat.search(src)]

def _is_detached_by_env() -> bool:
    if os.environ.get("EGO_LITE_DISABLED", "").strip().lower() in {"1", "true"}: return True
    return bool({"ego_lite", "ego-lite"} & {x.strip().lower() for x in os.environ.get("WSC_DISABLE_CAPSULES", "").split(",") if x.strip()})

def find_ego_browser() -> str | None:
    if _is_detached_by_env(): return None
    if env_bin := os.environ.get("EGO_BROWSER_BIN", "").strip():
        p = Path(env_bin); return str(p) if p.is_file() and p.suffix.lower() not in {".cmd", ".bat"} else None
    if exe := shutil.which("ego-browser.exe"): return exe
    for c in (Path.home() / ".local/share/ego/active_version_dir/ego-browser.exe", Path("/Applications/ego lite.app/Contents/MacOS/ego-browser")):
        if c.is_file(): return str(c)
    f = shutil.which("ego-browser")
    return f if f and Path(f).suffix.lower() not in {".cmd", ".bat"} else None

def available() -> bool:
    if not (exe := find_ego_browser()): return False
    vf = Path.home() / ".local/share/ego/lite_running_version"
    with contextlib.suppress(OSError):
        if vf.is_file() and vf.read_text(encoding="utf-8", errors="ignore").strip(): return True
    try:
        rc, ob, eb = run_bounded([exe, "--version"], timeout=4.0)
        return rc == 0 and "ego-browser" in f"{ob.decode('utf-8','replace')}\n{eb.decode('utf-8','replace')}".lower()
    except (BoundedSubprocessError, OSError): return False

def doctor_probe() -> tuple[bool, str]:
    from wsc.registry import get_registry
    if _is_detached_by_env(): return False, "DETACHED (env)"
    if not get_registry().is_active("ego_lite"): return False, "DETACHED (overlay/modules.toml)"
    return (available(), exe) if (exe := find_ego_browser()) else (False, "binary missing")

class _WarmWorker:
    def __init__(self) -> None:
        self._lock, self._proc, self._sock, self._reader, self._token, self._exe, self._id = threading.Lock(), None, None, None, "", "", 0

    def _start(self, exe: str, boot_timeout: float) -> None:
        self.close()
        srv, token, proc = socket.socket(socket.AF_INET, socket.SOCK_STREAM), secrets.token_hex(16), None
        srv.bind(("127.0.0.1", 0)); srv.listen(1); srv.settimeout(boot_timeout)
        cfg = json.dumps({"port": srv.getsockname()[1], "token": token, "spaceName": f"wsc-pool-{secrets.token_hex(4)}",
                          "idleMs": _IDLE_MS, "maxHtml": _MAX_HTML, "maxSnap": _MAX_SNAP, "thinText": _THIN_TEXT})
        uri = "data:text/javascript;base64," + base64.b64encode(_WORKER_TEMPLATE.replace("__CFG__", cfg).encode()).decode("ascii")
        try:
            proc = subprocess.Popen([exe, "nodejs", "-e", f"await import({json.dumps(uri)})"], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            conn, _ = srv.accept(); conn.settimeout(boot_timeout)
            reader = conn.makefile("r", encoding="utf-8", errors="replace")
            hello = json.loads(reader.readline() or "{}")
            if not hello.get("ready") or hello.get("token") != token: raise RuntimeError("ego-lite worker handshake failed")
            self._proc, self._sock, self._reader, self._token, self._exe = proc, conn, reader, token, exe
        except (OSError, ValueError, RuntimeError):
            if proc is not None: proc.kill()
            raise
        finally: srv.close()

    def request(self, exe: str, payload: dict, timeout: float) -> dict:
        with self._lock:
            if not self._proc or self._proc.poll() is not None or self._exe != exe or not self._sock:
                self._start(exe, min(max(timeout, 8.0), 20.0))
            self._id += 1
            try:
                assert self._sock is not None and self._reader is not None
                self._sock.settimeout(timeout)
                self._sock.sendall((json.dumps({**payload, "id": self._id, "token": self._token}) + "\n").encode())
                line = self._reader.readline()
                if not line: raise RuntimeError("ego-lite worker closed unexpectedly")
                return json.loads(line)
            except (OSError, ValueError, RuntimeError):
                self.close(); raise

    def close(self) -> None:
        sock, proc = self._sock, self._proc; self._sock = self._reader = self._proc = None
        if sock:
            with contextlib.suppress(OSError):
                sock.settimeout(1.5); sock.sendall((json.dumps({"id": 0, "token": self._token, "cmd": "quit"}) + "\n").encode()); sock.recv(256)
            with contextlib.suppress(OSError): sock.close()
        if proc and proc.poll() is None:
            try: proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired: proc.kill()

_WORKER = _WarmWorker(); atexit.register(_WORKER.close); close_worker = _WORKER.close

def _fetch_raw(exe: str, url: str, *, goto_ms: int, wait_ms: int, include_snapshot: bool, timeout: float) -> dict:
    return _WORKER.request(exe, {"url": url, "gotoTimeoutMs": goto_ms, "waitMs": wait_ms, "includeSnapshot": include_snapshot}, timeout)

def run(url: str, *, timeout: int | float | None = 45, wait: float | None = None, private: bool = False,
        query: str | None = None, include_snapshot: bool = True, **_kw) -> Page:
    t0, p = time.time(), Page(url=scrub_credentials(url), engine="ego-lite")
    def fail(msg: str) -> Page:
        p.error, p.elapsed = scrub_credentials(msg), time.time() - t0; return p
    try: url, _ = validate_public_url(url, allow_private=private); p.url = url
    except NetGuardError as exc: return fail(f"{exc.state}: {exc.reason}")
    if _is_detached_by_env(): return fail("detached: ego_lite capsule is disabled via EGO_LITE_DISABLED or WSC_DISABLE_CAPSULES")
    if not (exe := find_ego_browser()): return fail("unavailable: ego-browser binary not found (install Ego-Lite or set EGO_BROWSER_BIN)")
    eff = max(5.0, float(45 if timeout is None else timeout))
    wait_ms = min(max(0, int((wait or 0.0) * 1000)), max(0, int((eff - 3.0) * 1000)))
    try:
        data = _fetch_raw(exe, url, goto_ms=max(2000, int(eff * 1000) - wait_ms - 2500), wait_ms=wait_ms, include_snapshot=include_snapshot, timeout=eff)
        if not isinstance(data, dict) or not data.get("ok"): return fail(str((data or {}).get("error") or "ego-browser fetch failed")[:240])
        final_url = str(data.get("final_url") or url)
        if final_url.startswith("chrome-error://"): return fail(f"navigation error: browser failed to load {url}")
        try: final_url, _ = validate_public_url(final_url, allow_private=private)
        except NetGuardError as exc: return fail(f"redirect {exc.state}: {exc.reason}")
        html, snapshot, st = str(data.get("html") or ""), str(data.get("snapshot") or ""), int(data.get("status") or 0)
        p.status, p.html, p.title = (st if st > 0 else 200), html, str(data.get("title") or "") or html_title(html)
        if html.strip(): p.markdown, p.text = to_markdown(html, final_url, query=query); p.links = extract_links(html, final_url)
        if snapshot.strip() and len((p.text or "").strip()) < _THIN_TEXT and len(snapshot.strip()) > len((p.text or "").strip()): p.markdown = p.text = snapshot
        p.meta.update({"final_url": final_url, "isolation": "ego_ephemeral_taskspace", "ego_snapshot_chars": len(snapshot)})
        if data.get("snapshot_error"): p.meta["ego_snapshot_error"] = str(data["snapshot_error"])
    except (OSError, ValueError, RuntimeError) as exc: return fail(f"{type(exc).__name__}: {exc}")
    p.elapsed = time.time() - t0; return p
