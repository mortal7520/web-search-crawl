# Agent Reach Herdr implementation contract

The user selected C twice: initial nine improvements and six modules from deep repository research. Use only the user's existing Herdr panes: wM:p1 coordinator, wM:p4 Codex, wM:p2 AGY, wM:p3 AGY. Do not create panes, tabs, workspaces or native agents. Earlier extra panes/members were closed at the user's request. Use explicit pane IDs; inherited HERDR_PANE_ID can be stale.

Work on feat/managed-search-quality. Coordinator commits after validation; workers do not commit, push, open PRs, deploy, install dependencies or change account configuration. No new paid services, login, cookie import or daemon. Pass the shared Agent Reach policy to workers doing online research. Preserve peer edits and save concise credential-free handoffs.

## Phase 2 ownership

| Existing pane | Exclusive files / work |
| --- | --- |
| wM:p4 Codex | content.py, quality_eval.py, fixtures/quality, test_structure_quality.py; M1 structure and M2 evaluation |
| wM:p2 AGY | research.py, providers.py and their new tests; M3 orchestration and M6 provider contracts |
| wM:p3 AGY | media.py, podcast.py and their new tests, native channels/xueqiu.py and native tests; M6 media/public identity |
| wM:p1 coordinator | platforms.py, state.py, browser.py, cache/browser/integration tests, deployment/maintenance tests, skill/docs and acceptance |

Handoffs: reports/phase2-content.md, phase2-research.md, phase2-media.md. Phase 1 handoffs remain historical; their assignments are superseded by this table.

## Interfaces

content.decode_text(raw, content_type='') returns Unicode. extract_html(html, url='') retains legacy keys and adds bounded blocks/Markdown/sections, metadata provenance and versioned diagnostics. Code whitespace is retained. Canonical text offsets are Unicode code points; Markdown is a separate representation. ContentLimitError maps to typed content_error.

media.video accepts validate_url, center, subtitles, language, max_chars, offset and a monotonic deadline. Metadata and actual timed captions remain separate. track_kind is manual/asr/translated/unknown from track signals. Delegated extractor requests are not direct curl's network sandbox.

providers.describe/validate_args/execute allow only declared local provider-operation pairs; registration is not readiness. research.validate_plan/run consume question/query/URL/claim plans with time/request/page/character budgets and injected bounded callbacks. Quote matching verifies literal presence, not semantic truth. Requested/resolved URLs identify documents; canonical metadata cannot authorize identity.

podcast normalizes XML/feedparser entries without default network calls. Summaries, shownotes and transcript references stay distinct. RSS/podcast commands use validated fetch/read; optional shownotes have a five-page ceiling. No audio download/transcription is implicit.

browser.read_dom uses existing cap-browser-mcp in a task-scoped isolated stdio session. Fixed DOM inspection is bounded; readiness/scroll collection do not imply completeness. Only its own process group is cleaned up.

Conditional cache retains structured representations, fetched_at and validated_at. Direct validators permit bounded stale retention for revalidation; no-store and unkeyed Vary prevent caching. Same-process cached requests coalesce; batch host limits apply to actual curl hops. Metrics contain aggregates only.

## Verification / deployment

Use ../python/bin/python, managed unittest suites, verify_controls.py and isolated uv pytest with existing requirements.lock. Compare trusted local d316efa against authored 20-page quality corpus; this is not a web-wide benchmark or independent blind evaluation.

Canonical deployable files live in managed/platforms and managed/skill/agent-reach. deploy.py copies them to the capability center, backs up exact files/wheel/hash lock, and supports verified rollback. Native wheel patching is offline with unchanged third-party dependencies. Evaluation tools/fixtures remain repository-only. Synchronize existing Skillshare targets after shared-source deployment. No push or PR.

## Native merge ownership

User explicitly required merging the enhancements into the original Agent Reach.
The coordinator owns `agent_reach/reading`, original CLI, deployment/maintenance
and acceptance; wM:p2 owns the native `agent_reach/skill` merge; wM:p3 owns native
Python API/MCP and API tests; wM:p4 owns native CLI integration tests/review.
The runtime and skill canonical sources are now inside the original package.
Legacy managed imports and `cap-platform` call that package; they are no longer
separate runtime or policy implementations.
