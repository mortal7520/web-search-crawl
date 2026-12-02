---
name: Feature Request
about: Propose a new search backend, extraction strategy, or MCP capability
title: "[Feature]: "
labels: enhancement
---

## Problem Statement
What workflow or retrieval bottleneck does this solve?

## Proposed Design
- Target layer (`core`, `daemon`, `gpu`, `search`, `crawl`, `memory`, `browser`, `recon`):
- Upstream package (if any) & license (must be permissive MIT/Apache-2.0/BSD/MPL-2.0):
- Windows x64 prebuilt wheel availability (`--only-binary=:all:`):

## Acceptance Criteria
- [ ] Unit test coverage under `tests/`
- [ ] Passes `scripts/license_audit.py --strict`
- [ ] Passes `scripts/adversarial_verify.py`
