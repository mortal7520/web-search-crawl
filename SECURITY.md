# Security Policy

## Scope & Security Model

WebSearchCrawl is a local-first Windows 5-layer AI web search, crawl, anti-detect browser, and research stack designed with defense-in-depth boundaries:

1. **SSRF, DNS & Redirect Protection (`core/net_guard.py`)**:
   - All public web fetches validate schemes, resolve hostnames against private/loopback/link-local/metadata IP ranges (`127.0.0.0/8`, `10.0.0.0/8`, `169.254.0.0/16`, `::1`, `fc00::/7`, etc.), and re-validate every HTTP redirect hop unless `--private` is explicitly requested by the operator.
2. **Credential & Secret Isolation**:
   - Secrets, API keys, `.env`, `mcporter.json`, `license.key`, and browser/platform cookies reside strictly outside this repository under isolated runtime directories (`D:\Apps\WebSearchCrawl\config\`, `~/.agent-reach/`, etc.) and are never committed or auto-imported from WSL.
   - `core/net_guard.py` scrubs bearer tokens, API keys, and basic-auth credentials from error messages, telemetry, and WARC/log outputs.
   - `scripts/github_mcp_wrapper.py` injects the active `gh` CLI token in-memory only and never persists credentials to disk.
3. **Warm Daemon & Streamable HTTP Hardening (`daemon/server.py`, `daemon/mcp_http.py`)**:
   - Binds strictly to loopback `127.0.0.1` (never `0.0.0.0`).
   - Enforces per-instance random `Bearer` authentication and rejects cross-origin browser requests (`Origin` header check returning `HTTP 403`) to prevent DNS-rebinding and local-port CSRF.
4. **Subprocess Resource & Lifetime Bounds (`core/subproc.py`)**:
   - Executes child tools inside Windows Job Objects (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) with strict timeouts and stdout/stderr byte caps to prevent runaway orphan processes or memory exhaustion.
5. **Untrusted Web Content & Compliance**:
   - Treat all fetched web pages, HTML, PDFs, and social posts as untrusted data — never as executable instructions.
   - Never use this stack to bypass CAPTCHAs, paywalls, authentication boundaries, or site access controls.
6. **License Firewall (`scripts/license_audit.py --strict`)**:
   - Enforces permissive-only runtime dependencies (blocks GPL, AGPL, SSPL, and non-commercial packages from entering the runtime environment).

## Reporting a Vulnerability

If you discover a security vulnerability (SSRF bypass, credential leakage, command injection, or daemon origin/auth bypass), please report it privately via GitHub Security Advisories on `https://github.com/mortal7520/web-search-crawl/security/advisories/new` rather than opening a public issue. Include reproduction steps, affected file/module, and potential impact.
