# Platform routing and evidence

Use `agent-reach route URL` and `agent-reach list` for the maintained scope. The registry is an inventory, not a promise that every account, page or feature works. Unknown URLs still have direct/browser alternatives; a local fake-IP policy rejection does not prove the remote platform is down.

| Task | Suitable route | Check before relying on it |
| --- | --- | --- |
| Web, product documentation, news | Official page/direct read; Exa or native discovery; browser for dynamic text | Requested article identity, publication/update dates, continuation, source URL |
| GitHub | Public repository search/API; authorized gh for task-specific private work | Repository vs code search, pagination/incomplete results, anonymous limits |
| Scholarly papers | Crossref metadata and publisher/DOI full text | Metadata is not paper text; source publication date and actual access |
| Bilibili, YouTube | Public search or yt-dlp metadata; actual subtitles when requested | Chosen video and language, manual vs automatic captions, timestamps, missing/blocked subtitle download |
| RSS/Atom and podcasts | Public feed/episode page, public audio; existing local ASR as needed | Feed parse validity, entry pagination, enclosure origin, audio/transcription actually performed |
| WeChat, Xiaohongshu, Zhihu, Weibo, Douyin | Specific public share/article URL, suitable native search or browser | Article/note/post instead of homepage or login shell; feature-specific read success |
| X, Reddit, LinkedIn, Facebook, Instagram | Specific public page, native discovery/browser; account only if task needs it | Site/account/network block distinction; logged-in access and comments require their own verification |
| Google private resources, Anki library, campus SSO | Already authorized private client; task-specific connection if needed | Concrete account/resource/purpose; no automatic reuse of retained sessions |

For each source, preserve observed limits: a repository result is not code search, a video title is not subtitle retrieval, and a platform homepage is not a post. A backend `read_ok` or `probe_passed` covers the returned data/sample at its stated time only. Exa and Jina are external processors; their failure can be bypassed using other permitted tools without changing global network settings.

When authorization is necessary, name the platform, account, needed read scope and credential manager; keep secrets out of shared config, reports and memory. Existing authorization for one task does not expand to posting, messaging or purchases. On revocation, remove provider authorization and local credential/session before updating the ledger; deleting a skill or MCP entry alone does not revoke tokens.
