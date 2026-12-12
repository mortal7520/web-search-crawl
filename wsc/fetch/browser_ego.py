"""L2 warm multiplexed Ego-Lite TaskSpace adapter (restores `83a5391a` security contract: explicit proxy/header rejection, fail-closed route guard, env-only auth token, Job Object lifecycle, and `page.snapshot`)."""

from __future__ import annotations

import atexit
import base64
import contextlib
import json
import os
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from wsc.fetch.distill import html_to_md
from wsc.kernel.config import STATE_DIR, attach_kill_on_close, find_bin
from wsc.kernel.models import Page
from wsc.kernel.net_guard import scrub_credentials, validate_public_url
from wsc.kernel.registry import is_module_enabled

_EGO_WORKER_JS = """import fs from 'node:fs'; import net from 'node:net';
const C = __CFG__;
let TOK = String(process.env.WSC_EGO_TOKEN || '');
if (!TOK && C.tokenFile) { try { TOK = fs.readFileSync(C.tokenFile, 'utf8').trim(); } catch {} try { fs.unlinkSync(C.tokenFile); } catch {} }
for (const s of await listTaskSpaces()) if (String(s.name||'').startsWith(C.prefix)) try { await (await taskSpace(s.name)).finish({ keep: [] }); } catch {}
const sock = net.connect(C.port, '127.0.0.1'), active = new Set(), byId = new Map();
let closed = false, idle = null, inFlight = 0, buf = '';
const BLOCKED_URLS = [
  'file://*', '*://localhost/*', '*://localhost:*/*', '*://*.localhost/*', '*://*.local/*', '*://*.internal/*',
  '*://metadata.goog/*', '*://metadata.google.internal/*',
  '*://0.*/*', '*://10.*/*', '*://127.*/*', '*://169.254.*/*', '*://192.168.*/*',
  '*://198.18.*/*', '*://198.19.*/*',
  ...Array.from({length: 16}, (_, i) => `*://172.${16 + i}.*/*`),
  ...Array.from({length: 64}, (_, i) => `*://100.${64 + i}.*/*`),
  '*://[::1]*/*', '*://[::]*/*', '*://[0:*/*', '*://[::ffff:*/*', '*://[64:ff9b:*/*',
  '*://[fc*/*', '*://[fd*/*', '*://[fe8*/*', '*://[fe9*/*', '*://[fea*/*', '*://[feb*/*',
];
const send = (o) => { if (!closed) try { sock.write(JSON.stringify(o) + '\\n'); } catch {} };
const finishSpace = async (space) => { if (!space) return; active.delete(space); try { await space.finish({ keep: [] }); } catch {} };
const stop = async () => { if (closed) return; closed = true; clearTimeout(idle); for (const sp of Array.from(active)) await finishSpace(sp); active.clear(); byId.clear(); try { sock.destroy(); } catch {} process.exit(0); };
const bump = () => { clearTimeout(idle); if (inFlight <= 0) idle = setTimeout(stop, 90000); };
const withDeadline = (p, ms, onTimeout) => new Promise((resolve, reject) => {
  const t = setTimeout(() => { try { onTimeout && onTimeout(); } catch {} reject(new Error('ego_worker_timeout')); }, ms);
  Promise.resolve(p).then((v) => { clearTimeout(t); resolve(v); }, (e) => { clearTimeout(t); reject(e); });
});
const handle = async (r) => {
  if (!TOK || r.token !== TOK) return send({ id: r.id, ok: false, error: 'auth' });
  if (r.cmd === 'quit') { send({ id: r.id, ok: true }); return stop(); }
  if (r.cmd === 'cancel') { const entry = byId.get(r.cancelId); if (entry) { entry.cancelled = true; await finishSpace(entry.space); } return; }
  inFlight++; clearTimeout(idle); const entry = { space: null, cancelled: false }; byId.set(r.id, entry);
  try {
    const work = (async () => {
      const space = await taskSpace(r.spaceName); entry.space = space; active.add(space);
      if (entry.cancelled) throw new Error('ego_cancelled');
      const page = typeof space.newPage === 'function' ? await space.newPage() : space.page('p1');
      if (!r.allowPrivate) {
        if (typeof page.cdp !== 'function') throw new Error('ego_fail_closed_no_cdp_api');
        await page.cdp('Network.enable', {});
        await page.cdp('Network.setBlockedURLs', { urls: BLOCKED_URLS });
      }
      await page.goto(r.url, { timeout: r.timeoutMs });
      if (entry.cancelled) throw new Error('ego_cancelled');
      const doc = await page.evaluate(() => { const n = performance.getEntriesByType('navigation')[0]; return { final_url: location.href, title: document.title||'', status: n && typeof n.responseStatus==='number' ? n.responseStatus : 200, html: document.documentElement ? document.documentElement.outerHTML.slice(0, 4000000) : '', text_len: document.body ? (document.body.innerText||'').trim().length : 0 }; });
      let snapshot = '';
      if (!entry.cancelled && doc.text_len < 120 && typeof page.snapshot === 'function') try { snapshot = String(await page.snapshot({ scope: 'full_page' })).slice(0, 120000); } catch {}
      return { ...doc, snapshot };
    })();
    const out = await withDeadline(work, Math.max(2000, Number(r.timeoutMs || 35000)) + 1500, () => { entry.cancelled = true; void finishSpace(entry.space); });
    send({ id: r.id, ok: true, ...out });
  } catch (e) { send({ id: r.id, ok: false, error: String(e?.message || e).slice(0, 240) }); }
  finally { byId.delete(r.id); await finishSpace(entry.space); inFlight = Math.max(0, inFlight - 1); bump(); }
};
bump(); sock.setEncoding('utf8');
sock.on('connect', () => send({ ready: true, token: TOK })); sock.on('close', stop); sock.on('error', stop);
sock.on('data', (ch) => { buf += ch; for (let nl; (nl = buf.indexOf('\\n')) !== -1;) { const raw = buf.slice(0, nl).trim(); buf = buf.slice(nl + 1); if (raw) try { void handle(JSON.parse(raw)); } catch {} } });
await new Promise(() => {});"""


class _EgoWarmPool:
    """Warm multiplexed Ego-Lite reverse-loopback worker supporting parallel isolated TaskSpaces."""

    def __init__(self) -> None:
        self._lock, self._wlock = threading.Lock(), threading.Lock()
        self._sem = threading.Semaphore(4)
        self._proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._pending: dict[int, tuple[threading.Event, list[dict[str, Any]]]] = {}
        self._token, self._exe, self._id = "", "", 0

    def _reader(self, sock: socket.socket) -> None:
        rd = None
        try:
            rd = sock.makefile("r", encoding="utf-8", errors="replace")
            while line := rd.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                with self._lock:
                    slot = self._pending.pop(int(msg.get("id") or 0), None) if self._sock is sock else None
                if slot is not None:
                    slot[1].append(msg)
                    slot[0].set()
        except OSError:
            pass
        finally:
            if rd is not None:
                with contextlib.suppress(OSError):
                    rd.close()
            with contextlib.suppress(OSError):
                sock.close()
            with self._lock:
                if self._sock is sock:
                    for ev, box in self._pending.values():
                        box.append({"ok": False, "error": "ego-lite worker closed"})
                        ev.set()
                    self._pending.clear()
                    self._sock = None

    def _start_locked(self, exe: str, timeout: float) -> None:
        self._close_locked()
        srv, tok, proc, conn, rd = socket.socket(socket.AF_INET, socket.SOCK_STREAM), secrets.token_hex(16), None, None, None
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(timeout)
        tok_file: Path | None = None
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            fd, tok_path = tempfile.mkstemp(prefix="wsc_ego_", suffix=".tok", dir=str(STATE_DIR))
            tok_file = Path(tok_path)
            with contextlib.suppress(OSError):
                os.chmod(tok_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(tok)
            cfg = json.dumps({"port": srv.getsockname()[1], "prefix": f"wsc-p{os.getpid()}-", "tokenFile": str(tok_file)})
            uri = "data:text/javascript;base64," + base64.b64encode(_EGO_WORKER_JS.replace("__CFG__", cfg).encode()).decode("ascii")
            child_env = os.environ.copy()
            child_env["WSC_EGO_TOKEN"] = tok
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            proc = subprocess.Popen(
                [exe, "nodejs", "-e", f"await import({json.dumps(uri)})"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=child_env,
                creationflags=flags,
            )
            attach_kill_on_close(proc)
            conn, _ = srv.accept()
            conn.settimeout(timeout)
            rd = conn.makefile("r", encoding="utf-8", errors="replace")
            hello = json.loads(rd.readline() or "{}")
            rd.close()
            rd = None
            if not hello.get("ready") or hello.get("token") != tok:
                raise RuntimeError("ego-lite handshake failed")
            conn.settimeout(None)
            self._proc, self._sock, self._token, self._exe = proc, conn, tok, exe
            threading.Thread(target=self._reader, args=(conn,), daemon=True).start()
        except Exception:
            for obj in (rd, conn):
                if obj is not None:
                    with contextlib.suppress(OSError):
                        obj.close()
            if proc is not None:
                with contextlib.suppress(OSError):
                    proc.kill()
                    proc.wait(timeout=1.0)
            raise
        finally:
            if tok_file is not None:
                with contextlib.suppress(OSError):
                    tok_file.unlink(missing_ok=True)
            srv.close()

    def request(self, exe: str, url: str, *, timeout: float, allow_private: bool) -> dict[str, Any]:
        with self._sem:
            ev, box = threading.Event(), []
            with self._lock:
                if not self._proc or self._proc.poll() is not None or self._exe != exe or not self._sock:
                    self._start_locked(exe, min(max(timeout, 8.0), 20.0))
                self._id += 1
                rid, sock, tok = self._id, self._sock, self._token
                assert sock is not None
                self._pending[rid] = (ev, box)
            wire = (json.dumps({
                "id": rid,
                "token": tok,
                "url": url,
                "timeoutMs": int(timeout * 1000),
                "allowPrivate": allow_private,
                "spaceName": f"wsc-p{os.getpid()}-r{rid}-{secrets.token_hex(3)}",
            }) + "\n").encode()
            try:
                with self._wlock:
                    sock.sendall(wire)
            except OSError:
                with self._lock:
                    self._pending.pop(rid, None)
                    self._close_locked()
                raise
            # Wait slightly longer than Node's worker deadline so Node completes `space.finish({ keep: [] })`.
            if not ev.wait(timeout=timeout + 3.0):
                with self._lock:
                    self._pending.pop(rid, None)
                    cancel_sock = self._sock
                if cancel_sock is not None:
                    with contextlib.suppress(OSError):
                        with self._wlock:
                            cancel_sock.sendall((json.dumps({"id": 0, "token": tok, "cmd": "cancel", "cancelId": rid}) + "\n").encode())
                raise TimeoutError(f"ego-lite timed out after {timeout:.1f}s")
            return box[0] if box else {"ok": False, "error": "empty ego-lite reply"}

    def _close_locked(self) -> None:
        sock, proc = self._sock, self._proc
        self._sock = self._proc = None
        for ev, box in self._pending.values():
            box.append({"ok": False, "error": "ego-lite pool closed"})
            ev.set()
        self._pending.clear()
        if sock:
            with contextlib.suppress(OSError):
                sock.settimeout(1.0)
                with self._wlock:
                    sock.sendall((json.dumps({"id": 0, "token": self._token, "cmd": "quit"}) + "\n").encode())
            with contextlib.suppress(OSError):
                sock.close()
        if proc and proc.poll() is None:
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                with contextlib.suppress(OSError):
                    proc.wait(timeout=1.0)

    def close(self) -> None:
        with self._lock:
            self._close_locked()


_EGO_POOL = _EgoWarmPool()
atexit.register(_EGO_POOL.close)


def fetch_ego(
    url: str,
    *,
    timeout: float = 35.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    private: bool = False,
) -> Page:
    t0 = time.perf_counter()
    p = Page(url=url, engine="ego-lite")
    if not is_module_enabled("browser_ego"):
        p.error = "detached: browser_ego disabled (enable in local/overlay.toml)"
        return p
    if proxy or headers:
        p.error = "rejected: ego-lite does not support custom proxy or caller headers (fail-closed)"
        return p
    exe = find_bin(
        "ego-browser.exe",
        "ego-browser",
        extra=(Path.home() / ".local/share/ego/active_version_dir/ego-browser.exe",),
    )
    if not exe:
        p.error = "ego-browser binary not found"
        return p
    try:
        data = _EGO_POOL.request(exe, url, timeout=timeout, allow_private=private)
        if not data.get("ok"):
            p.error = str(data.get("error") or "ego-lite failed")[:240]
        else:
            final_url, _ = validate_public_url(str(data.get("final_url") or url), allow_private=private)
            p.status, p.html, p.url = int(data.get("status") or 200), str(data.get("html") or ""), final_url
            p.title, p.markdown, p.links = html_to_md(p.html, final_url)
            snap = str(data.get("snapshot") or "").strip()
            if snap and len(p.markdown) < 120 and len(snap) > len(p.markdown):
                p.markdown = snap
            p.text = p.markdown
            p.meta.update({"isolation": "ego_warm_multiplexed_taskspace", "ego_snapshot_chars": len(snap)})
            if p.status >= 400:
                p.error = f"HTTP {p.status}"
    except Exception as exc:
        p.error = scrub_credentials(str(exc))
    p.elapsed_ms = (time.perf_counter() - t0) * 1000
    return p
