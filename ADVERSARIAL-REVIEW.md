# Adversarial Review & Remediation Record

## 1. Cross-Family Review Receipt

- **Reviewer**: DeepSeek Harness (`workbuddy/deepseek-v4.1-flash`, `reasoning_effort=max`) via `dsh-baton` (`D:\workspace\web-search-crawl` / `/mnt/d/workspace/web-search-crawl`)
- **Run ID**: `hrun-mx34w6nr-0194a0`
- **Session ID**: `session-910974b5-b4bc-4218-8b7b-83681b0e7587`
- **Window**: `2026-11-30T10:37:25.815Z` -> `2026-11-30T10:52:23.441Z` (strictly read-only: `evidence.changes` empty except one Python import `.pyc` subsequently removed)
- **Summary from Reviewer**: `2 × P0, 18 × P1, 24 × P2, 21 × P3` across Layers 0–5.

---

## 2. Finding Triage & Disposition Matrix

### P0 — Critical

| ID | Summary & Location | Verdict | Disposition |
| --- | --- | --- | --- |
| **P0-1** | MCP `crawl_doc` accepted arbitrary local paths (`D:\Apps\WebSearchCrawl\config\.env`, SSH keys, etc.) (`crawl/mcp_server.py`, `crawl/crawl.py`) | **Confirmed** | **Fixed**: `crawl/mcp_server.py` `crawl_doc` now restricts local files to `WSC_DOC_ROOT` (`D:\Apps\WebSearchCrawl\work`) and allowlisted extensions (`.pdf`, `.docx`, `.xlsx`, `.pptx`, `.html`, `.htm`, `.md`, `.txt`, `.csv`, `.rtf`, `.epub`); tested in `tests/test_crawl_and_browser.py` & `adversarial_verify.py`. |
| **P0-2** | MCP `crawl_browser_audit` navigated unvalidated `url` (`file://`, `127.0.0.1`) with no subresource guard and allowed `engine="cdp"` (`crawl/mcp_server.py`, `browser/browser_layer.py`) | **Confirmed** | **Fixed**: `crawl_browser_audit` excludes `"cdp"` from allowed MCP engines, calls `validate_public_url` before launching and after `goto`, and installs `install_playwright_route_guard` on `page.route("**/*")`; tested in `tests/` & `adversarial_verify.py`. |

### P1 — High

| ID | Summary & Location | Verdict | Disposition |
| --- | --- | --- | --- |
| **P1-1** | Bare `taskkill` / `curl.exe` / `yt-dlp` CWD search-path risk on Windows (`core/subproc.py`, `reading/_subproc.py`, `reading/platforms.py`, `core/env.py`) | **Confirmed** | **Fixed**: Resolved `SystemRoot\System32\taskkill.exe` & `curl.exe` explicitly, prioritized `D:\Apps\WebSearchCrawl\venv\Scripts\yt-dlp.exe`, removed bare Windows fallbacks, and defaulted child `cwd` to `tempfile.gettempdir()`. |
| **P1-2** | DNS-rebinding TOCTOU in HTTP crawl / `http_tls_probe` (`crawl/engines/http_engine.py`, `browser/browser_layer.py`) | **Confirmed** | **Fixed**: `http_engine.run` and `http_tls_probe` now pin resolved public IPs via `curl_cffi` `CurlOpt.RESOLVE` (`cr.Session(curl_options=...)`) for unproxied requests. |
| **P1-3** | Browser engines validated URL only after `goto`, leaving redirects & subresources unguarded (`pw_engine.py`, `browser_engine.py`, `reading/browser.py`) | **Confirmed (partial for external `scrapling`/`c4ai`)** | **Fixed** on native Playwright/Browser/MCP audit paths via shared `core.net_guard.install_playwright_route_guard(page)`; external `Scrapling`/`Crawl4AI` still revalidate `final_url` post-fetch and run via `auto` only after `http_engine` passes initial guard. |
| **P1-4** | `Frontier.Robots` used `urllib.request.urlopen` (blind redirects, unbounded read, fail-open on `NetGuardError`) (`crawl/frontier.py`) | **Confirmed** | **Fixed**: Routed `Robots.allowed` through `http_engine.run` (512 KiB limit, per-hop validated, honors `proxy`), failing closed (`False`) when rejected by network policy. |
| **P1-5** | Stale `"running"` rows in `Frontier` never reclaimed on crash (`crawl/frontier.py`, `crawl/crawl.py`) | **Confirmed** | **Fixed**: Added `started_at`, `attempts`, atomic `claim_pending()`, and `reclaim_stale(lease_sec=300)` in `Frontier.__init__`; verified in unit tests. |
| **P1-6** | `asyncio.gather` lacked `return_exceptions=True`, stranding batch rows (`crawl/crawl.py`) | **Confirmed** | **Fixed**: Added `return_exceptions=True` and per-task `try/except` in `one()` requeueing failed writes back to `pending`. |
| **P1-7** | Missing cross-process `Frontier` lock & non-atomic SQLite setup (`crawl/frontier.py`, `crawl/crawl.py`) | **Confirmed** | **Fixed**: Wrapped `cmd_crawl`/`cmd_batch` in `core.locking.file_lock` and hardened `Frontier` with `threading.RLock()`, `timeout=30`, `isolation_level=None`, `busy_timeout=30000`, and `BEGIN IMMEDIATE` transactions. |
| **P1-8** | `yt-dlp` subprocess handles HLS manifests/redirects outside Python (`crawl/crawl.py`) | **Confirmed (architectural boundary)** | **Documented & Improved**: Preserved `validate_public_url(..., allow_private=bool(getattr(a, "private", False)))` + `--` separator before URL; documented external downloader manifest boundary in `skill/SKILL.md`. |
| **P1-9** | Inline proxy credentials on CLI argv in `pydoll`/`zendriver` (`browser/browser_layer.py`) | **Confirmed** | **Fixed**: Refused `username`/`password` proxy URLs on `pydoll` & `zendriver`, directing credentialed proxies to `best`/`patchright`/`camoufox` Playwright auth objects. |
| **P1-10** | `_connect_cdp` attached to `127.0.0.1:9222` without checking Chromium `/json/version` and exposed `cdp` via MCP | **Confirmed** | **Fixed**: Disabled `cdp` on MCP (`crawl_browser_audit`) and required `/json/version` `Browser` + `webSocketDebuggerUrl` verification in `_connect_cdp`. |
| **P1-11** | `cap-browser-mcp` Windows `Session` inherited full env (`NODE_OPTIONS`, `*_API_KEY`) (`reading/browser.py`) | **Confirmed** | **Fixed**: `Session` passes an explicit minimal env allowlist and probes `shutil.which('cap-browser-mcp')` cleanly with clearer error wording. |
| **P1-12** | XHS/Weibo `urllib` calls could re-send `Cookie`/`x-s`/`x-xsrf-token` on redirects or allow `FileHandler` (`reading/search_registry.py`) | **Confirmed** | **Fixed**: Replaced default opener with `_safe_https_opener` (`HTTPSHandler` + `_SameHostHTTPSRedirect` stripping sensitive headers and blocking cross-host/non-HTTPS redirects). |
| **P1-13** | MCP `out_dir` uncontained + `crawl_site` wiped frontier by default (`crawl/mcp_server.py`) | **Confirmed** | **Fixed**: Clamped `out_dir` under `WSC_OUT_ROOT` (`D:\Apps\WebSearchCrawl\work`) and switched `crawl_site` default to `resume=True, fresh=False`. |
| **P1-14** | `agent-reach` MCP server never set `is_error=True` on `CallToolResult` (`integrations/mcp_server.py`) | **Confirmed** | **Fixed**: `_on_call_tool` now inspects returned error JSON/`Error: ` and sets `CallToolResult(..., is_error=True)`. |
| **P1-15** | ReDoS possible in `include`/`exclude` regex on asyncio event loop (`crawl/crawl.py`) | **Confirmed** | **Fixed**: Added `_compile_safe_regex` capping length (<=200 chars) and rejecting nested quantifiers. |
| **P1-16** | Missing HTTP response size cap (`http_engine.py`, `_download_binary_once`, `http_tls_probe`) | **Confirmed** | **Fixed**: Enforced streaming reads capped at 8 MiB (`http_engine`), 32 MiB (binary doc downloads), and 4 MiB (`http_tls_probe`). |
| **P1-17** | `gh_recon` README/tree artifact names did not neutralize Windows `\` path traversal (`recon/gh_recon.py`) | **Confirmed** | **Fixed**: Added `_safe_repo_artifact` sanitizing non-alphanumeric chars + asserting `is_relative_to`. |
| **P1-18** | `sync_mcp_and_skills.py` overwrote user `env` keys, used fragile TOML line matching, and ran `rmtree` before `copytree` (`scripts/sync_mcp_and_skills.py`) | **Confirmed** | **Fixed**: Preserved user keys via `_merge_server_entry`, tracked multiline TOML strings cleanly, and swapped `skills/` via staging + `os.replace`. |

### Key P2 / P3 Items Resolved & Remaining Backlog

- **Resolved P2/P3**:
  - `core/net_guard.py` (`P2-1`, `P3-1`): Expanded `scrub_credentials` (`socks5://`, `Authorization: Basic`, `Cookie:`, `github_pat_`) + NAT64/6to4 embedded IPv4 checks.
  - `crawl/models.py` (`P2-2`, `P2-3`): `normalize_url` rejects credentialed URLs (`""`), and `Page.ok()` requires `200 <= status < 400`.
  - `crawl/crawl.py` (`P2-6`, `P2-7`, `P3-17`, `P3-18`): Atomic `atomic_write_text` + `_JSONL_LOCK`, offloaded `robots.allowed` to worker thread, `--fresh` removes old `pages.jsonl`, and `network_error:` fails fast in `auto` mode.
  - `core/envelope.py` (`P2-10`): Bounded `dumps_json` shrinks values cleanly so callers always parse valid JSON.
  - `browser/browser_layer.py` & `audit_one.py` (`P2-15`, `P2-17`, `P2-18`, `P2-19`, `P3-21`): Guarded `extra_args`, added `--dns-prefetch-disable`, guaranteed `try/finally` close paths, moved `audit_one.py` execution under `main()`.
  - `reading/state.py` & `media.py` & `platforms.py` (`P2-20`, `P2-23`, `P2-24`, `P3-7`): Added `fsync`, tolerated `.part` rename races + `ignore_cleanup_errors=True`, and enforced UTF-8 `replace` decoding on curl output.
  - `skill/SKILL.md` (`P3-25`): Updated `gh-recon.cmd`, `WSC_DOC_ROOT`/`WSC_OUT_ROOT`, removed `cdp` from MCP tool docs, reconciled 58/59 platform scope text.
- **Accepted / Remaining P2–P3 Backlog**:
  - `P2-8` / `P2-14`: Asyncio `to_thread` lacks cooperative thread cancellation on extreme hung reads; bounded by inner HTTP/Playwright/subprocess timeouts.
  - `P2-12`: `_platform_ids()` fallback to 4 items occurs only if `search_registry` import fails at startup.
  - `P2-15` / `P3-24`: CDP `--remote-allow-origins` permits explicit localhost/127.0.0.1 origins when `enable_cdp=True` is opted in via CLI (`Origin: https://evil.example` remains HTTP 403).
  - `P3-19`: Optional WSL `obscura` bridge (only used when `--engine obscura` is explicitly requested) retains Windows/WSL two-resolver boundary.

---

## 3. Local Automated Adversarial Verification

Executed via `D:\Apps\WebSearchCrawl\venv\Scripts\python.exe D:\workspace\web-search-crawl\scripts\adversarial_verify.py` (report saved to `D:\Apps\WebSearchCrawl\logs\adversarial-report.json`), covering:
1. SSRF + obfuscated IPv4/IPv6 + live `302 -> 127.0.0.1/secret` redirect rejection on `crawl-kit` & `agent-reach`.
2. Windows `cmd.exe` quote injection & `yt-dlp` `--exec` flag injection checks.
3. Windows Job-Object / `taskkill /F /T` descendant termination & pipe output cap DoS tests.
4. 8-process `State` lock contention (`120 == 120`).
5. Fake-200 Cloudflare Turnstile shell detection across model + MCP.
6. Live stdio JSON-RPC fuzzing across both `crawl-kit` (`10` tools) and `agent-reach` (`7` tools) + live P0 containment verification (`crawl_doc` `.env` block, `crawl_browser_audit` `cdp` & `file://` block, `crawl_site` `out_dir` escape block).
7. CDP default-off verification and WebSocket `Origin: https://evil.example` HTTP 403 enforcement.

---

## 4. Round 2 Cross-Family Review Receipt & Phase 2 Remediation

- **Lead Reviewer**: DeepSeek Harness (`workbuddy/deepseek-v4.1-flash`, `reasoning_effort=max`) via `dsh-baton` (`D:\workspace\web-search-crawl` / `/mnt/d/workspace/web-search-crawl`)
- **Cross-Family Verifier**: Kimi K3 (independent confirmation of R2 P0-1, R2 P0-2, R2 P1-1, R2 P1-2)
- **Run ID**: `hrun-mx371vg2-4fd6c6`
- **Session ID**: `session-7ffd7ef1-caa0-418d-bc8f-5ede06505abd`
- **Window**: `2026-11-30T11:37:50.450Z` -> `2026-11-30T12:03:21.940Z` (strictly read-only; dynamic proofs executed in `/tmp` copies with `PYTHONDONTWRITEBYTECODE=1`; zero repo edits)
- **Counts**: `2 × P0, 11 × P1, 20 × P2, 17 × P3`

### Round 2 Finding Triage & Disposition Matrix

| ID | Summary & Location | Verdict | Disposition |
| --- | --- | --- | --- |
| **R2-P0-1** | MCP `crawl_browser_audit` allowed `pydoll`/`zendriver` where `install_playwright_route_guard` returned `None` silently (`crawl/mcp_server.py`, `core/net_guard.py`) | **Confirmed** | **Fixed**: Excluded `pydoll`/`zendriver` from `_ALLOWED_AUDIT_ENGINES`; updated `install_playwright_route_guard` to return `bool` (`False` when `.route` absent) and made `crawl_browser_audit`, `pw_engine`, and `browser_engine` fail closed. |
| **R2-P0-2** | `http_engine` reused original `Cookie` / `Authorization` headers across cross-origin 30x redirects (`crawl/engines/http_engine.py`) | **Confirmed** | **Fixed**: Built per-hop `hop_hdrs` stripping `Cookie`, `Authorization`, and `Proxy-Authorization` whenever `(scheme, host, port)` differs from the seed origin; regression-tested. |
| **R2-P1-1** | `browser.py` used `shutil.which` without importing `shutil` (`agent_reach/reading/browser.py:217`) | **Confirmed** | **Fixed**: Imported `shutil` and added regression test verifying `BrowserError('dependency_missing')` rather than `NameError`. |
| **R2-P1-2** | Custom `_safe_https_opener` omitted `HTTPErrorProcessor` / `HTTPDefaultErrorHandler`, bypassing XHS 461 & Weibo 429/403 handlers (`search_registry.py`) | **Confirmed** | **Fixed**: Added `HTTPDefaultErrorHandler()` and `HTTPErrorProcessor()` to `_safe_https_opener`; regression-tested. |
| **R2-P1-3** | `_is_reparse_redirect` checked tag allow-list only, missing `FILE_ATTRIBUTE_REPARSE_POINT` (`0x400`) such as WSL `LX_SYMLINK` / `APPEXECLINK` (`utils/paths.py`) | **Confirmed** | **Fixed**: Checked `(st_file_attributes & 0x400)` first (fail-closed on all reparse points). |
| **R2-P1-4** | Win32 `_restrict_windows_acl` return values were discarded and `is_windows_owner_only` lacked production verification (`utils/paths.py`) | **Confirmed** | **Fixed**: Raised `PrivatePathError` whenever `_restrict_windows_acl` fails and verified `is_windows_owner_only(target)` after final `os.replace`. |
| **R2-P1-5** | `browser.py` Playwright fallback silently skipped SSRF route guard when monorepo `core` was unimportable (`reading/browser.py`) | **Confirmed** | **Fixed**: Replaced `pass` with an inline Playwright `page.route` SSRF/scheme/metadata guard and fail-closed `BrowserError` if `.route` is unavailable. |
| **R2-P1-6** | Lazy `_SENTINEL_RE` could span across fenced doc examples or unbalanced markers (`scripts/sync_mcp_and_skills.py`) | **Confirmed** | **Fixed**: Replaced regex with a Markdown-fence-aware column-0 scanner failing closed (`ok=False`) on unbalanced/duplicate markers while preserving surrounding lines. |
| **R2-P1-7** | `_atomic_write` UNC fallback truncated `path.write_text` directly without `fsync` (`scripts/sync_mcp_and_skills.py`) | **Confirmed** | **Fixed**: Added `flush()` + `fsync()`, 3 rename retries, removed direct truncation fallback, and propagated errors cleanly. |
| **R2-P1-8** | `sync_mcp_and_skills.py` `main()` returned `0` unconditionally (`scripts/sync_mcp_and_skills.py`) | **Confirmed** | **Fixed**: Aggregated surface `ok` flags and returned `1` on any failure. |
| **R2-P1-9** | `_copy_skill_tree` fell back to `copytree(..., dirs_exist_ok=True)` through links/junctions (`scripts/sync_mcp_and_skills.py`) | **Confirmed** | **Fixed**: Rejected symlink/reparse `dst`, removed link-following `copytree` fallback, and cleanly unlinked symlink backups. |
| **R2-P1-10** | Policy text only named `config\.env`, omitting `config\mcporter.json` and `~/.agent-reach/` cookie jars | **Confirmed** | **Fixed**: Updated Windows & WSL rule blocks via `sync_mcp_and_skills.py` to cover all real credential stores (`config/` incl. `mcporter.json` & `.env`, `~/.agent-reach/`, `~/.claude/.credentials.json`, WSL cookie JSONs). |
| **R2-P1-11** | Policy text implied sandbox gating despite Windows AGY Turbo / unsandboxed settings | **Confirmed (boundary documented)** | **Fixed in rule text without mutating user settings**: Left user's AGY `config.json` `userSettings` intact per preference and updated our rule blocks to explicitly require strict self-limiting on unsandboxed/eager host profiles; corrected WSL CLI subcommand (`search all`) & venv scope wording. |
| **R2-P2 (Selected)** | Obfuscated shorthand/octal/Unicode-dot IPv4 bypass (`core/net_guard.py`), case-insensitive `_SameHostHTTPSRedirect` + port `443` pin (`search_registry.py`), IPv6 `CurlOpt.RESOLVE` brackets (`http_engine.py`, `crawl.py`, `browser_layer.py`), nested `State.locked()` POSIX deadlock + `realpath` (`state.py`), `search_all` snapshot & credential scrub (`platforms.py`), `c4ai` numeric `delay_before_return_html` + safe screenshot decode (`c4ai_engine.py`), deterministic fingerprint seed + Chromium flag allowlist/leak guard (`browser_layer.py`), alternation ReDoS guard (`crawl.py`), `Robots` fail-closed + `Protego` try/except (`frontier.py`), 8 MiB `gh_recon.http_get` cap + safe `gh` lookup (`gh_recon.py`), case-insensitive `_scrub_home` + `allow_nan=False` (`mcp_server.py`) | **Confirmed** | **Fixed & Regression-Tested**: Applied cleanly across Layers 0–5 with targeted assertions in `tests/test_crawl_and_browser.py`. |
