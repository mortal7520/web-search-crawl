"""Bounded public DOM reads through the already installed shared-browser MCP.

Starts a task-scoped isolated stdio client, not a daemon or desktop profile.
Only fixed navigation/DOM inspection/scroll operations are sent; no arbitrary
user JavaScript or browser_run_code_unsafe. Browser subresources are delegated,
and are not covered by the direct reader's DNS pinning.
"""
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time

from . import _subproc

MAX_MESSAGE = 3 * 1024 * 1024
MAX_DOM = 2 * 1024 * 1024


class BrowserError(Exception):
    def __init__(self, state, reason):
        self.state, self.reason = state, reason
        super().__init__(reason)


class Session:
    def __init__(self, command, directory, deadline):
        self.deadline, self.counter, self.buffer = deadline, 0, bytearray()
        keep = (
            "PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT",
            "WINDIR", "TEMP", "TMP", "COMSPEC", "PATHEXT", "PLAYWRIGHT_BROWSERS_PATH",
            "WSC_APP_ROOT", "WSC_SRC_ROOT", "PYTHONUTF8", "PYTHONIOENCODING",
        )
        clean_env = {k: os.environ[k] for k in keep if k in os.environ}
        self.proc = subprocess.Popen(
            [str(command)],
            cwd=directory,
            env=clean_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            **_subproc.popen_kwargs(),
        )
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self):
        try:
            while True:
                chunk = self.proc.stdout.read1(65536) if hasattr(self.proc.stdout, "read1") else self.proc.stdout.read(65536)
                if not chunk:
                    break
                self._queue.put(chunk)
        except Exception:
            pass
        finally:
            self._queue.put(None)

    def send(self, payload):
        try:
            self.proc.stdin.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
            self.proc.stdin.flush()
        except OSError:
            raise BrowserError("unavailable", "Browser MCP input transport closed") from None

    def request(self, method, params):
        self.counter += 1
        ident = self.counter
        self.send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        received = 0
        while True:
            left = self.deadline - time.monotonic()
            if left <= 0:
                raise BrowserError("timeout", "Browser shared deadline exhausted")
            while b"\n" in self.buffer:
                line, _, tail = self.buffer.partition(b"\n")
                self.buffer = bytearray(tail)
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeError):
                    raise BrowserError("content_error", "Invalid browser MCP JSON") from None
                if not isinstance(message, dict):
                    raise BrowserError("content_error", "Browser MCP returned a non-object message")
                if message.get("id") == ident and "method" not in message:
                    if "error" in message:
                        raise BrowserError("unavailable", "Browser MCP protocol request failed")
                    return message.get("result", {})
                if "method" in message and "id" in message:
                    self.send({"jsonrpc": "2.0", "id": message["id"],
                               "error": {"code": -32601, "message": "Client capability unavailable"}})
            try:
                chunk = self._queue.get(timeout=min(left, 0.2))
            except queue.Empty:
                if self.proc.poll() is not None:
                    raise BrowserError("unavailable", "Browser MCP exited before completion")
                continue
            if chunk is None:
                raise BrowserError("unavailable", "Browser MCP transport closed")
            received += len(chunk)
            self.buffer.extend(chunk)
            if received > MAX_MESSAGE or len(self.buffer) > MAX_MESSAGE:
                raise BrowserError("output_limit", "Browser MCP output exceeds limit")

    def call(self, name, arguments):
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise BrowserError("content_error", "Browser tool reported an error; no automatic replay")
        return result

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        _subproc.stop_process_tree(self.proc)
        try:
            self.proc.stdout.close()
        except OSError:
            pass


def _result(result):
    for block in result.get('content', []):
        if block.get('type') != 'text':
            continue
        text = block.get('text', '')
        marker = re.search(r'(?:^|\n)### Result\s*\n', text)
        candidate = text[marker.end():].lstrip() if marker else text.lstrip()
        try:
            value, _ = json.JSONDecoder().raw_decode(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict) and isinstance(value.get('html'), str) and isinstance(value.get('url'), str):
            return value
    raise BrowserError('content_error', 'Browser returned no bounded DOM capture')


def _playwright_read_dom(source, *, validate_url, deadline, selector=None, wait_seconds=5, scrolls=0):
    """Bounded local Playwright DOM capture fallback when cap-browser-mcp is absent on Windows."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise BrowserError('dependency_missing', f'Neither cap-browser-mcp nor playwright is available: {exc}') from None

    options = json.dumps({'selector': selector, 'wait': min(wait_seconds, max(0, deadline - time.monotonic() - 1)),
                          'scrolls': scrolls, 'max': MAX_DOM})
    function = '''async () => {
      const o = OPTIONS, start = Date.now(), end = start + o.wait * 1000;
      const target = () => o.selector ? document.querySelector(o.selector) : (document.querySelector('article,main') || document.body);
      let ready = false, previous = '', stable = 0;
      while (true) {
        const e = target(), text = e ? (e.innerText || '').trim() : '';
        if (text && text === previous) stable++; else stable = 0;
        previous = text;
        if (text && stable >= 2) { ready = true; break; }
        if (Date.now() >= end) break;
        await new Promise(r => setTimeout(r, 150));
      }
      const seen = new Map();
      const remember = () => { for (const e of document.querySelectorAll('[data-id],article[id],li[id]')) {
        if (seen.size >= 128) break;
        const id = e.getAttribute('data-id') || e.id;
        const text = (e.innerText || '').slice(0,2000);
        if (id && text) seen.set(id,text);
      }};
      remember();
      for (let n=0;n<o.scrolls;n++) { window.scrollBy(0,window.innerHeight); await new Promise(r=>setTimeout(r,150)); remember(); }
      const html = document.documentElement.outerHTML;
      return {url:location.href,html:html.slice(0,o.max),dom_truncated:html.length>o.max,
        ready,selector:o.selector,scrolls:o.scrolls,items:[...seen].map(([id,text])=>({id,text})),
        capture_time:new Date().toISOString(),wait_ms:Date.now()-start};
    }'''.replace('OPTIONS', options)

    timeout_ms = max(5000, int(max(1.0, deadline - time.monotonic()) * 1000))
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(locale="zh-CN", viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                if not hasattr(page, "route"):
                    raise BrowserError("unavailable", "Browser engine lacks request-interception guard")
                guarded = False
                try:
                    from core.net_guard import install_playwright_route_guard
                    guarded = bool(install_playwright_route_guard(page, allow_private=False))
                except ImportError:
                    guarded = False
                if not guarded:
                    def _local_route_guard(route) -> None:
                        import ipaddress as _ipaddr
                        from urllib.parse import urlsplit as _urlsplit
                        req = route.request
                        ru = str(getattr(req, "url", "") or "")
                        low = ru.strip().lower()
                        is_nav = bool(getattr(req, "is_navigation_request", lambda: False)()) or getattr(req, "resource_type", "") == "document"
                        try:
                            if is_nav:
                                validate_url(ru)
                            elif not low.startswith(("data:", "blob:", "about:")):
                                sp = _urlsplit(ru)
                                if sp.scheme.lower() not in {"http", "https"} or sp.username is not None or sp.password is not None:
                                    raise ValueError("unsafe scheme or credentials")
                                hst = (sp.hostname or "").strip("[]").lower()
                                if not hst or hst in {"localhost", "localhost.localdomain", "metadata.google.internal", "metadata.goog"} or hst.endswith((".local", ".internal", ".localhost")):
                                    raise ValueError("private host")
                                try:
                                    ip_obj = _ipaddr.ip_address(hst)
                                    if not ip_obj.is_global or ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local:
                                        raise ValueError("private ip")
                                except ValueError as ip_exc:
                                    if "private" in str(ip_exc):
                                        raise
                            route.continue_()
                        except Exception:
                            try:
                                route.abort("blockedbyclient")
                            except Exception:
                                pass
                    page.route("**/*", _local_route_guard)
                page.goto(source, timeout=timeout_ms, wait_until="domcontentloaded")
                capture = page.evaluate(function)
            finally:
                browser.close()
    except Exception as exc:
        raise BrowserError('unavailable', f'Local Playwright DOM read failed: {type(exc).__name__}') from None
    if not isinstance(capture, dict) or not isinstance(capture.get('html'), str) or not isinstance(capture.get('url'), str):
        raise BrowserError('content_error', 'Browser returned no bounded DOM capture')
    final, _ = validate_url(capture['url'])
    if len(capture['html'].encode('utf-8')) > MAX_DOM:
        raise BrowserError('output_limit', 'Browser DOM exceeds byte limit')
    capture['url'] = final
    capture['completeness'] = 'partial' if capture.get('dom_truncated') or not capture.get('ready') or scrolls else 'unknown'
    capture['stop_reason'] = 'scroll_budget' if scrolls else 'content_stable' if capture.get('ready') else 'readiness_budget'
    capture['note'] = 'DOM readiness is not proof of full-page coverage. Browser subrequests are delegated, not DNS-pinned by cap-platform.'
    return capture


def read_dom(url, *, center, validate_url, deadline, selector=None, wait_seconds=5, scrolls=0, session_factory=Session):
    if (selector is not None and (not isinstance(selector, str) or not 1 <= len(selector) <= 200)) or type(scrolls) is not int or not 0 <= scrolls <= 8:
        raise BrowserError('rejected', 'Invalid browser selector or scroll budget (0..8)')
    if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, (int, float)) or not 0 <= wait_seconds <= 20:
        raise BrowserError('rejected', 'Browser wait must be 0..20 seconds')
    source, _ = validate_url(url)
    command = Path(center) / 'bin/cap-browser-mcp'
    if not command.is_file() or not os.access(command, os.X_OK):
        resolved_cap = shutil.which('cap-browser-mcp') if center else None
        if resolved_cap and Path(resolved_cap).is_file():
            command = Path(resolved_cap)
        elif session_factory is Session and os.name == 'nt':
            return _playwright_read_dom(source, validate_url=validate_url, deadline=deadline,
                                        selector=selector, wait_seconds=wait_seconds, scrolls=scrolls)
        else:
            raise BrowserError('dependency_missing', 'Neither cap-browser-mcp nor Playwright DOM fallback is available')
    if deadline <= time.monotonic():
        raise BrowserError('timeout', 'Browser budget exhausted before startup')
    with tempfile.TemporaryDirectory(prefix='cap-browser-read-') as directory:
        session = session_factory(command, directory, deadline)
        try:
            session.request('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {},
                                          'clientInfo': {'name': 'cap-public-reader', 'version': '2'}})
            session.send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
            tools = session.request('tools/list', {}).get('tools', [])
            required = {'browser_navigate', 'browser_evaluate'}
            if not required <= {tool.get('name') for tool in tools}:
                raise BrowserError('unavailable', 'Required shared-browser operations not discovered')
            session.call('browser_navigate', {'url': source})
            # JSON substitution only supplies data; the executable function is fixed.
            options = json.dumps({'selector': selector, 'wait': min(wait_seconds, max(0, deadline - time.monotonic() - 1)),
                                  'scrolls': scrolls, 'max': MAX_DOM})
            function = '''async () => {
              const o = OPTIONS, start = Date.now(), end = start + o.wait * 1000;
              const target = () => o.selector ? document.querySelector(o.selector) : (document.querySelector('article,main') || document.body);
              let ready = false, previous = '', stable = 0;
              while (true) {
                const e = target(), text = e ? (e.innerText || '').trim() : '';
                if (text && text === previous) stable++; else stable = 0;
                previous = text;
                if (text && stable >= 2) { ready = true; break; }
                if (Date.now() >= end) break;
                await new Promise(r => setTimeout(r, 150));
              }
              const seen = new Map();
              const remember = () => { for (const e of document.querySelectorAll('[data-id],article[id],li[id]')) {
                if (seen.size >= 128) break;
                const id = e.getAttribute('data-id') || e.id;
                const text = (e.innerText || '').slice(0,2000);
                if (id && text) seen.set(id,text);
              }};
              remember();
              for (let n=0;n<o.scrolls;n++) { window.scrollBy(0,window.innerHeight); await new Promise(r=>setTimeout(r,150)); remember(); }
              const html = document.documentElement.outerHTML;
              return {url:location.href,html:html.slice(0,o.max),dom_truncated:html.length>o.max,
                ready,selector:o.selector,scrolls:o.scrolls,items:[...seen].map(([id,text])=>({id,text})),
                capture_time:new Date().toISOString(),wait_ms:Date.now()-start};
            }'''.replace('OPTIONS', options)
            capture = _result(session.call('browser_evaluate', {'function': function}))
            final, _ = validate_url(capture['url'])
            if len(capture['html'].encode()) > MAX_DOM:
                raise BrowserError('output_limit', 'Browser DOM exceeds byte limit')
            capture['url'] = final
            capture['completeness'] = 'partial' if capture.get('dom_truncated') or not capture.get('ready') or scrolls else 'unknown'
            capture['stop_reason'] = 'scroll_budget' if scrolls else 'content_stable' if capture.get('ready') else 'readiness_budget'
            capture['note'] = 'DOM readiness is not proof of full-page coverage. Browser subrequests are delegated, not DNS-pinned by cap-platform.'
            return capture
        finally:
            session.close()
