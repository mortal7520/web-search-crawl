# Contributing to WebSearchCrawl

Thanks for your interest in contributing to WebSearchCrawl.

## Development Setup

```powershell
git clone https://github.com/mortal7520/web-search-crawl.git
cd web-search-crawl
pip install -e ".[dev]"
pip install -e ./search/agent-reach
```

To customize where caches, models, LanceDB storage, and browser binaries live, set `WSC_APP_ROOT`.

## Required Verification Before Opening a PR

Run all checks locally and include the results in your PR:

```powershell
# 1. Official Rust tach architecture and external dependency boundaries
tach check
tach check-external

# 2. Core test suite (SSRF, hishel RFC 9111, protego, LanceDB hybrid, License Firewall, MCP)
pytest -v

# 3. Thin Go CLI check
cd daemon/cli-go && go vet ./... && go build -o wsc . && ./wsc --version

# 4. Runtime audit (tach + SPDX License Firewall + module spec check)
python -m wsc.cli audit
```

## Engineering Boundaries

1. **Reuse Before Building**: Search for maintained permissive open-source packages before adding custom implementations. Keep `wsc/` a thin orchestration shell and register every upstream dependency in `pyproject.toml`, `modules.toml`, and `provenance.json`.
2. **No Secrets or Machine-Specific State**: Never commit `.env`, API keys, browser cookies, `.db` files, or personal host paths. Local opt-ins belong in `WSC_APP_ROOT/local/overlay.toml`.
3. **Permissive Dependencies Only**: Core dependencies must use permissive SPDX licenses (MIT, Apache-2.0, BSD-2/3-Clause, ISC, PSF-2.0, MPL-2.0, Unlicense) and pass `wsc audit`.
4. **SSRF & Process Safety**: All outbound fetches must pass through `wsc.net_guard.validate_public_url` unless `--private` is explicitly passed, and external binaries must execute via `wsc.config.run_cmd`.
5. **Respect `tach.toml` Boundaries**: Update `tach.toml` intentionally when adding a module or dependency, never by disabling `tach check` or `tach check-external`.
6. **Security Reports**: Report vulnerabilities privately per [`SECURITY.md`](./SECURITY.md).
