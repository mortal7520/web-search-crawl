"""Opt-in detachable Ego-Lite Chromium Space engine (concurrent multiplexed reverse-loopback worker).
Trust boundary: validates initial, pre-navigation/subresource (route guard), & post-redirect URLs via `validate_public_url`;
`crawl.py` enforces `CapsuleRegistry.is_active("ego_lite")`, `allow_memory=False`,
and rejects `proxy`/`headers`/`cookies`. Enable only via `local/overlay.toml`.
"""
from __future__ import annotations

import atexit, base64, contextlib, json, os, re, secrets, shutil, socket, subprocess, threading, time
from pathlib import Path
from core.net_guard import NetGuardError, scrub_credentials, validate_public_url
from core.subproc import BoundedSubprocessError, run_bounded
from ..models import Page, html_title, to_markdown_with_links

_MAX_HTML, _MAX_SNAP, _THIN_TEXT, _IDLE_MS = 4_000_000, 120_000, 120, 90_000
_CDP_DENY = (
    ("Network.clearBrowserCookies", re.compile(r"Network\.clearBrowserCookies\b")),
    ("Network.clearBrowserCache", re.compile(r"Network\.clearBrowserCache\b")),
    ("Storage.clearCookies", re.compile(r"Storage\.clearCookies\b(?![^)\n;]{0,160}browserContextId)")),
)
_WORKER_TEMPLATE = """import net from 'node:net';
const C = __CFG__;
for (const s of await listTaskSpaces()) if (String(s.name || '').startsWith('wsc-')) try { await (await taskSpace(s.name)).finish({ keep: [] }); } catch {}
const sock = net.connect(C.port, '127.0.0.1'), activeSpaces = new Set();
let closed = false, idle = null, inFlight = 0, buf = '';
const isBlockedUrl = (raw) => { try { const u = new URL(String(raw || '')); if (u.protocol !== 'http:' && u.protocol !== 'https:') return true; const h = u.hostname.toLowerCase().replace(/^\\[|\\]$/g, ''); if (!h || h === 'localhost' || h.endsWith('.localhost') || h.endsWith('.local') || h.endsWith('.internal')) return true; return /^(127\\.|10\\.|0\\.|169\\.254\\.|192\\.168\\.|172\\.(1[6-9]|2\\d|3[01])\\.|100\\.(6[4-9]|[7-9]\\d|1[01]\\d|12[0-7])\\.)/.test(h) || h === '::1' || h === '::' || h.startsWith('fc') || h.startsWith('fd') || h.startsWith('fe80:') || h.includes('127.0.0.1') || h.includes('169.254.'); } catch { return true; } };
const writeMsg = (o) => { if (!closed) try { sock.write(JSON.stringify(o) + '\\n'); } catch {} };
const stop = async () => { if (closed) return; closed = true; clearTimeout(idle); for (const sp of Array.from(activeSpaces)) { try { await sp.finish({ keep: [] }); } catch {} } activeSpaces.clear(); try { sock.destroy(); } catch {} process.exit(0); };
const bump = () => { clearTimeout(idle); if (inFlight <= 0) idle = setTimeout(stop, C.idleMs); };
const handleReq = async (r) => {
  if (r.token !== C.token) return writeMsg({ id: r.id, ok: false, error: 'auth' });
  if (r.cmd === 'quit') { writeMsg({ id: r.id, ok: true, quit: true }); return stop(); }
  inFlight++; clearTimeout(idle); let space = null;
  try {
    space = await taskSpace(String(r.spaceName || ('wsc-req-' + r.id))); activeSpaces.add(space);
    const page = space.page('p1');
    if (!r.allowPrivate && typeof page.route === 'function') await page.route('**/*', (rt) => isBlockedUrl(typeof rt.request === 'function' ? rt.request().url() : '') ? rt.abort('blockedbyclient') : rt.continue());
    await page.goto(r.url, { timeout: r.gotoTimeoutMs }); if (r.waitMs > 0) await page.waitForTimeout(r.waitMs);
    const doc = await page.evaluate((m) => { const n = performance.getEntriesByType('navigation')[0]; return { final_url: location.href, title: document.title || '', status: n && typeof n.responseStatus === 'number' ? n.responseStatus : 0, html: String(document.documentElement ? document.documentElement.outerHTML : '').slice(0, m), text_len: document.body ? (document.body.innerText || '').trim().length : 0 }; }, C.maxHtml);
    let snapshot = '', snapshot_error = '';
    if (r.includeSnapshot && doc.text_len < C.thinText) try { snapshot = String(await page.snapshot({ scope: 'full_page' })).slice(0, C.maxSnap); } catch (e) { snapshot_error = String(e?.message || e).slice(0, 160); }
    writeMsg({ id: r.id, ok: true, ...doc, snapshot, snapshot_error });
  } catch (e) { writeMsg({ id: r.id, ok: false, error: String(e?.message || e).slice(0, 240) }); }
  finally { if (space) { activeSpaces.delete(space); try { await space.finish({ keep: [] }); } catch {} } inFlight = Math.max(0, inFlight - 1); bump(); }
};
bump(); sock.setEncoding('utf8');
sock.on('connect', () => writeMsg({ ready: true, token: C.token })); sock.on('close', stop); sock.on('error', stop);
sock.on('data', (ch) => { buf += ch; for (let nl; (nl = buf.indexOf('\\n')) !== -1;) { const raw = buf.slice(0, nl).trim(); buf = buf.slice(nl + 1); if (raw) try { void handleReq(JSON.parse(raw)); } catch {} }});
await new Promise(() => {});"""


def _ego_concurrency() -> int:
    try: return max(1, min(int(os.environ.get("WSC_EGO_CONCURRENCY", "4")), 8))
    except (TypeError, ValueError): return 4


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
    """Multiplexed warm reverse-loopback worker: supports parallel isolated Ego-Lite TaskSpaces without holding a global lock across network I/O."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._sem = threading.Semaphore(_ego_concurrency())
        self._proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._reader_thread: threading.Thread | None = None
        self._pending: dict[int, tuple[threading.Event, list[dict]]] = {}
        self._token, self._exe, self._id = "", "", 0

    def _reader_loop(self, sock: socket.socket) -> None:
        try:
            reader = sock.makefile("r", encoding="utf-8", errors="replace")
            while True:
                line = reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                rid = int(msg.get("id") or 0)
                with self._lock:
                    slot = self._pending.pop(rid, None)
                if slot is not None:
                    ev, box = slot
                    box.append(msg)
                    ev.set()
        except OSError:
            pass
        finally:
            with self._lock:
                for ev, box in self._pending.values():
                    box.append({"ok": False, "error": "ego-lite worker closed unexpectedly"})
                    ev.set()
                self._pending.clear()
                if self._sock is sock:
                    self._sock = None

    def _start_locked(self, exe: str, boot_timeout: float) -> None:
        self._close_locked()
        srv, token, proc = socket.socket(socket.AF_INET, socket.SOCK_STREAM), secrets.token_hex(16), None
        srv.bind(("127.0.0.1", 0)); srv.listen(1); srv.settimeout(boot_timeout)
        cfg = json.dumps({"port": srv.getsockname()[1], "token": token,
                          "idleMs": _IDLE_MS, "maxHtml": _MAX_HTML, "maxSnap": _MAX_SNAP, "thinText": _THIN_TEXT})
        uri = "data:text/javascript;base64," + base64.b64encode(_WORKER_TEMPLATE.replace("__CFG__", cfg).encode()).decode("ascii")
        try:
            proc = subprocess.Popen([exe, "nodejs", "-e", f"await import({json.dumps(uri)})"], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            conn, _ = srv.accept(); conn.settimeout(boot_timeout)
            reader = conn.makefile("r", encoding="utf-8", errors="replace")
            hello = json.loads(reader.readline() or "{}")
            reader.close()
            if not hello.get("ready") or hello.get("token") != token:
                raise RuntimeError("ego-lite worker handshake failed")
            conn.settimeout(None)
            self._proc, self._sock, self._token, self._exe = proc, conn, token, exe
            t = threading.Thread(target=self._reader_loop, args=(conn,), daemon=True, name="wsc-ego-reader")
            t.start()
            self._reader_thread = t
        except (OSError, ValueError, RuntimeError):
            if proc is not None: proc.kill()
            raise
        finally: srv.close()

    def request(self, exe: str, payload: dict, timeout: float) -> dict:
        with self._sem:
            ev = threading.Event()
            box: list[dict] = []
            with self._lock:
                if not self._proc or self._proc.poll() is not None or self._exe != exe or not self._sock:
                    self._start_locked(exe, min(max(timeout, 8.0), 20.0))
                self._id += 1
                rid = self._id
                sock = self._sock
                token = self._token
                assert sock is not None
                self._pending[rid] = (ev, box)
            wire = (json.dumps({**payload, "id": rid, "token": token, "spaceName": f"wsc-req-{rid}-{secrets.token_hex(3)}"}) + "\n").encode()
            try:
                with self._write_lock:
                    sock.sendall(wire)
            except OSError:
                with self._lock:
                    self._pending.pop(rid, None)
                    self._close_locked()
                raise
            if not ev.wait(timeout=timeout):
                with self._lock:
                    self._pending.pop(rid, None)
                raise TimeoutError(f"ego-lite request timed out after {timeout:.1f}s")
            if not box:
                raise RuntimeError("ego-lite worker returned empty response")
            return box[0]

    def _close_locked(self) -> None:
        sock, proc = self._sock, self._proc
        self._sock = self._proc = None
        if sock:
            with contextlib.suppress(OSError):
                sock.settimeout(1.0)
                sock.sendall((json.dumps({"id": 0, "token": self._token, "cmd": "quit"}) + "\n").encode())
            with contextlib.suppress(OSError): sock.close()
        if proc and proc.poll() is None:
            try: proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired: proc.kill()

    def close(self) -> None:
        with self._lock:
            self._close_locked()

_WORKER = _WarmWorker(); atexit.register(_WORKER.close); close_worker = _WORKER.close

def _fetch_raw(exe: str, url: str, *, goto_ms: int, wait_ms: int, include_snapshot: bool, timeout: float, allow_private: bool = False) -> dict:
    return _WORKER.request(
        exe,
        {"url": url, "gotoTimeoutMs": goto_ms, "waitMs": wait_ms, "includeSnapshot": include_snapshot, "allowPrivate": bool(allow_private)},
        timeout,
    )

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
        data = _fetch_raw(exe, url, goto_ms=max(2000, int(eff * 1000) - wait_ms - 2500), wait_ms=wait_ms, include_snapshot=include_snapshot, timeout=eff, allow_private=private)
        if not isinstance(data, dict) or not data.get("ok"): return fail(str((data or {}).get("error") or "ego-browser fetch failed")[:240])
        final_url = str(data.get("final_url") or url)
        if final_url.startswith("chrome-error://"): return fail(f"navigation error: browser failed to load {url}")
        try: final_url, _ = validate_public_url(final_url, allow_private=private)
        except NetGuardError as exc: return fail(f"redirect {exc.state}: {exc.reason}")
        html, snapshot, st = str(data.get("html") or ""), str(data.get("snapshot") or ""), int(data.get("status") or 0)
        p.status, p.html, p.title = (st if st > 0 else 200), html, str(data.get("title") or "") or html_title(html)
        if html.strip(): p.markdown, p.text, p.links = to_markdown_with_links(html, final_url, query=query)
        if snapshot.strip() and len((p.text or "").strip()) < _THIN_TEXT and len(snapshot.strip()) > len((p.text or "").strip()): p.markdown = p.text = snapshot
        p.meta.update({"final_url": final_url, "isolation": "ego_ephemeral_taskspace", "ego_snapshot_chars": len(snapshot), "ego_concurrency": _ego_concurrency()})
        if data.get("snapshot_error"): p.meta["ego_snapshot_error"] = str(data["snapshot_error"])
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc: return fail(f"{type(exc).__name__}: {exc}")
    p.elapsed = time.time() - t0; return p
