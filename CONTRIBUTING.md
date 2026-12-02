# Contributing to WebSearchCrawl

Thanks for your interest in contributing to WebSearchCrawl.

## Development Setup (Windows 11 / 10)

```powershell
git clone https://github.com/mortal7520/web-search-crawl.git
cd web-search-crawl
.\scripts\bootstrap.ps1 -Profile core
```

To customize where isolated virtualenvs, caches, and browser binaries live, set `WSC_APP_ROOT` or pass `-AppRoot <path>`.

## Required Verification Before Opening a PR

Run all relevant checks and attach command output to your PR description:

```powershell
# 1. Core unit tests
pytest tests -v

# 2. Adversarial SSRF, shell-injection, and daemon security checks
python scripts\adversarial_verify.py

# 3. Permissive license firewall (blocks GPL/AGPL/SSPL runtime packages)
python scripts\license_audit.py --strict

# 4. Stack health check
python scripts\doctor.py --offline
```

## Engineering Boundaries

1. **No Secrets or Personal Machine State**: Never commit `.env`, API keys, browser cookies, `.db` files, or hardcoded personal paths (`C:\Users\<name>` or hardcoded WSL usernames). Use `core.env` helpers (`APP_ROOT`, `wsl_user()`, `wsl_home_unc()`).
2. **Permissive Dependencies Only**: New runtime wheels must be Windows x64 prebuilt (`--only-binary=:all:`, no MSVC/Rust compiler requirement) and pass `scripts/license_audit.py --strict`.
3. **SSRF & Process Safety**: All outbound fetches must route through `core.net_guard.validate_public_url` unless `--private` is explicitly passed, and external binaries must execute via `core.subproc.run_bounded`.
4. **Clean Error Handling**: Do not add bare `except: pass` blocks. Use `contextlib.suppress(<SpecificError>)` for intentional best-effort cleanup or log/propagate typed errors.
5. **Security Reports**: Report vulnerabilities privately per [`SECURITY.md`](./SECURITY.md).
