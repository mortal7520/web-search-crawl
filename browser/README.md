# Layer 3: Native Windows Anti-Detect Browser Layer (`browser/`)

Upgraded Windows-native multi-engine browser layer under `D:\workspace\web-search-crawl\browser\`.

## Active 2026 Engine Roster

| Engine | Implementation | Notes |
|---|---|---|
| `best` (default) | `adryfish/fingerprint-chromium 150` Win x64 + `patchright 1.64.4` | Real GPU string, CDP handshake patches, Windows font consistency, public-only WebRTC |
| `fingerprint-chromium` | `adryfish/fingerprint-chromium` Win x64 | Direct binary under `D:\Apps\WebSearchCrawl\browsers\fingerprint-chromium` |
| `cloakbrowser` | `CloakHQ/CloakBrowser 0.7.3` (MIT) | 87 C++ stealth patches |
| `patchright` | `Patchright 1.64.4` + Windows Chrome | Patched Playwright targeting system Chrome |
| `camoufox` | `Camoufox 0.5.9` (`v158.0.1-beta.41` + GeoIP) | Firefox C++ fingerprint injection |
| `pydoll` | `autoscrape-labs/pydoll 3.0.1` (MIT) | Zero-WebDriver async CDP Chromium |
| `zendriver` | `cdpdriver/zendriver 0.18.0` | Active successor to `nodriver` |
| `cdp` | Existing Chrome CDP (`127.0.0.1:9222`) | Reuses logged-in desktop Chrome |
| `http_tls_probe` | `curl_cffi 0.17.0` | Non-browser Chrome TLS probe with SSRF/redirect validation |

*(Deprecated/stale `hexium-browser` and old `nodriver` removed.)*
