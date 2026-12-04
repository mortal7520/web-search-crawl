"""Shared argument registration and dispatch for native and legacy CLI entry points."""
import argparse
import json

COMMANDS = frozenset({'list', 'route', 'read', 'search', 'video', 'batch',
                      'providers', 'adapter', 'research', 'podcast', 'stats', 'cache',
                      'search-platforms', 'selftest', 'extractors', 'crawl-plan'})

def add_doctor_options(parser):
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--only', help='Comma-separated selected registry IDs; required with --live')

def add_read_options(parser):
    parser.add_argument('--via', choices=('auto', 'direct', 'jina', 'browser'), default='direct')
    parser.add_argument('--kind', choices=('auto', 'rss', 'json'), default='auto')
    parser.add_argument('--max-chars', type=int, default=24000)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--format', choices=('text', 'markdown', 'blocks'), default='text')
    parser.add_argument('--section', help='Stable section ID from document sections')
    parser.add_argument('--selector', help='Optional browser body selector')
    parser.add_argument('--wait-seconds', type=float, default=5)
    parser.add_argument('--scrolls', type=int, default=0)
    parser.add_argument('--cache-ttl', type=int, default=0, help='Opt-in local body cache TTL in seconds (0..86400)')


def search_platform_choices():
    """Registry-derived choice list.  A second literal tuple here would drift."""
    from .platform_catalog import PROTOCOL_PLATFORMS, SITE_PLATFORMS
    return ('all',) + PROTOCOL_PLATFORMS + SITE_PLATFORMS


def add_commands(sub, *, include_doctor=True):
    sub.add_parser('list', help='List public platform capabilities and scope')
    sub.add_parser('search-platforms', help='List every searchable platform by tier')
    st = sub.add_parser('selftest', help='Probe selected platforms live and report per-platform availability')
    st.add_argument('--platforms', help='Comma-separated platform ids (default: every searchable platform)')
    st.add_argument('--save', action='store_true',
                    help='Write a timestamped reading to ~/.agent-reach/selftest/ (keeps availability a trend, not a snapshot)')
    st.add_argument('--history', action='store_true', help='List saved readings instead of probing')
    st.add_argument('--trend', action='store_true', help='Compare the two newest saved readings')
    if include_doctor:
        add_doctor_options(sub.add_parser('doctor', help='Inspect public reader readiness or selected live samples'))
    r = sub.add_parser('route', help='Classify a public URL without fetching it')
    r.add_argument('url')
    r = sub.add_parser('read', help='Read public text, structured HTML, JSON or feeds')
    r.add_argument('url')
    add_read_options(r)
    s = sub.add_parser('search', help='Search one platform, or "all" for federated multi-platform search')
    s.add_argument('platform', choices=search_platform_choices(),
                   help='"all" fuses several platforms with reciprocal-rank fusion')
    s.add_argument('query')
    for option in ('site', 'after', 'before', 'language'):
        s.add_argument('--' + option)
    s.add_argument('--limit', type=int, default=5)
    s.add_argument('--page', type=int, default=1)
    s.add_argument('--official', action='store_true')
    s.add_argument('--cache-ttl', type=int, default=0, help='Opt-in local search cache TTL in seconds (0..86400)')
    s.add_argument('--platforms', help='For platform=all: comma-separated subset (default: reliable tier)')
    s.add_argument('--workers', type=int, default=4, help='For platform=all: bounded concurrency (1..8)')
    s.add_argument('--rerank', action='store_true',
                   help='For platform=all: second-stage token rerank (reuses ddgs SimpleFilterRanker)')
    x = sub.add_parser('extractors', help='Crawl coverage declared by the installed yt-dlp / gallery-dl')
    x.add_argument('--domain', help='Only report this domain')
    x.add_argument('--all', action='store_true', help='Include every registered platform, not just bound domains')
    x.add_argument('--summary', action='store_true', help='Counts only')
    cp = sub.add_parser('crawl-plan', help='Say which installed tool can crawl a given URL (declared, not measured)')
    cp.add_argument('url')
    v = sub.add_parser('video', help='Read public video metadata and actual timed captions')
    v.add_argument('url')
    v.add_argument('--subtitles', action='store_true')
    v.add_argument('--language', default='en')
    v.add_argument('--max-chars', type=int, default=24000)
    v.add_argument('--offset', type=int, default=0)
    b = sub.add_parser('batch', help='Read relevant public URLs with bounded concurrency')
    b.add_argument('urls', nargs='+')
    b.add_argument('--workers', type=int, default=4)
    b.add_argument('--per-host', type=int, default=2)
    add_read_options(b)
    providers_parser = sub.add_parser('providers', help='Describe provider contracts and argument schemas')
    providers_parser.add_argument('--provider')
    adapter_parser = sub.add_parser('adapter', help='Run a declared provider operation with JSON arguments')
    adapter_parser.add_argument('provider')
    adapter_parser.add_argument('operation')
    adapter_parser.add_argument('arguments', help='JSON argument file')
    research_parser = sub.add_parser('research', help='Run a research plan with budgets and evidence provenance')
    research_parser.add_argument('plan', help='Bounded JSON research plan')
    podcast_parser = sub.add_parser('podcast', help='Read public feed episodes, shownotes and transcript references')
    podcast_parser.add_argument('url')
    podcast_parser.add_argument('--previous', help='JSON list of IDs or ID/content-hash mapping')
    podcast_parser.add_argument('--shownotes', action='store_true', help='Read at most five missing episode pages')
    podcast_parser.add_argument('--limit', type=int, default=20)
    sub.add_parser('stats', help='Show local aggregate reader metrics')
    c = sub.add_parser('cache', help='Manage the opt-in public content cache')
    c.add_argument('action', choices=('clear',))


def run(args):
    from . import platforms as engine
    code = 0
    try:
        if args.command == 'list':
            result = {'channels': engine.entries()}
        elif args.command == 'doctor':
            result = engine.doctor(args.live, args.only)
            code = int(any(x['state'] not in {'probe_passed', 'not_tested'} for x in result['channels']))
        elif args.command == 'route':
            result = engine.route(args.url)
        elif args.command == 'read':
            result = engine.read(args.url, args.via, args.kind, max_chars=args.max_chars, offset=args.offset, cache_ttl=args.cache_ttl, format=args.format, section=args.section,
                          browser_options={'selector': args.selector, 'wait_seconds': args.wait_seconds, 'scrolls': args.scrolls})
        elif args.command == 'search':
            if args.platform == 'all':
                subset = [x.strip() for x in (args.platforms or '').split(',') if x.strip()] or None
                result = engine.search_all(args.query, platforms=subset, after=args.after, before=args.before,
                                           language=args.language, limit=args.limit, official=args.official,
                                           workers=max(1, min(int(args.workers), 8)), rerank=args.rerank)
                code = int(result['state'] != 'read_ok')
            else:
                result = engine.search(args.platform, args.query, site=args.site, after=args.after, before=args.before,
                                language=args.language, limit=args.limit, page=args.page, official=args.official,
                                cache_ttl=args.cache_ttl)
        elif args.command == 'extractors':
            from . import coverage
            if args.domain:
                result = coverage.coverage_for(args.domain)
            else:
                from . import platform_catalog as sr
                domains = {p.id: p.domain for p in sr.PLATFORMS.values() if p.domain} if args.all else \
                          {p.id: p.domain for p in sr.PLATFORMS.values()
                           if p.domain and p.tier in {'protocol', 'site'}}
                table = {name: coverage.coverage_for(domain) for name, domain in sorted(domains.items())}
                if args.summary:
                    covered = sorted(n for n, r in table.items() if r['declared_tools'])
                    recall = coverage.extractor_recall('yt-dlp')
                    result = {'state': 'read_ok', 'platforms_total': len(table),
                              'platforms_with_declared_crawler': len(covered), 'covered': covered,
                              'unresolved_extractors': recall['unresolved'],
                              'recall': recall,
                              'recall_caveat': (
                                  f"{recall['unresolved']} installed {recall['tool']} "
                                  f"{recall['version']} extractors are NOT reachable through the host map "
                                  f"(host-map recall {recall['recall_pct']}% of {recall['total']}), so "
                                  f'"no declared crawler" is a lower bound, not proof of absence. '
                                  f'The figure is computed from the installed inventory and moves with the '
                                  f'tool version, so quote both together.'),
                              'claim': 'declared by the installed extractor inventory; not a successful-extraction result'}
                else:
                    result = {'state': 'read_ok', 'platforms': table,
                              'unresolved_extractors': coverage.unresolved_extractors('yt-dlp'),
                              'claim': 'declared by the installed extractor inventory; not a successful-extraction result',
                              'note': 'Run the suggested command to find out whether extraction actually succeeds.'}
        elif args.command == 'crawl-plan':
            from . import coverage
            result = coverage.crawl_plan(args.url)
        elif args.command == 'search-platforms':
            from . import platform_catalog as sr
            def row(p):
                return {'id': p.id, 'label': p.label, 'tier': p.tier, 'provider': p.provider,
                        'channel': p.channel, 'domain': p.domain, 'scope': p.scope,
                        # Machine-readable limits.  A caller deciding whether a
                        # platform can hand it content must branch on this, not
                        # parse `scope` — a semantics change recorded only in
                        # prose is a semantics change consumers cannot see.
                        'capability': list(p.capability)}
            result = {'schema_version': 1, 'total': len(sr.PLATFORMS),
                      'counts': {'protocol': len(sr.PROTOCOL_PLATFORMS), 'site': len(sr.SITE_PLATFORMS),
                                 'browser': len(sr.BROWSER_PLATFORMS)},
                      'protocol': [row(sr.PLATFORMS[i]) for i in sr.PROTOCOL_PLATFORMS],
                      'site': [row(sr.PLATFORMS[i]) for i in sr.SITE_PLATFORMS],
                      'browser': [row(sr.PLATFORMS[i]) for i in sr.BROWSER_PLATFORMS],
                      'note': 'Tier is a capability claim. Run `agent-reach selftest` for measured availability.'}
        elif args.command == 'selftest':
            from . import selftest
            if args.history:
                result = {'state': 'read_ok', 'readings': selftest.history()}
            elif args.trend:
                result = selftest.trend()
            else:
                result = selftest.run(args.platforms, save=args.save)
                code = int(result['failed'] > 0)
        elif args.command == 'video':
            result = engine.video(args.url, subtitles=args.subtitles, language=args.language, max_chars=args.max_chars, offset=args.offset)
        elif args.command == 'batch':
            result = engine.batch(args.urls, workers=args.workers, via=args.via, kind=args.kind,
                           max_chars=args.max_chars, offset=args.offset, cache_ttl=args.cache_ttl, format=args.format,
                           section=args.section, per_host=args.per_host,
                           browser_options={'selector': args.selector, 'wait_seconds': args.wait_seconds, 'scrolls': args.scrolls})
            code = int(result['failed'] > 0)
        elif args.command == 'providers':
            from . import providers
            try:
                result = providers.describe(args.provider)
            except providers.ProviderError as exc:
                raise engine.Failure(exc.state, exc.reason) from None
        elif args.command == 'adapter':
            result = engine.adapter(args.provider, args.operation, engine.input_json(args.arguments))
        elif args.command == 'research':
            result = engine.run_research(engine.input_json(args.plan))
        elif args.command == 'podcast':
            result = engine.read_podcast(args.url, previous=engine.input_json(args.previous) if args.previous else None,
                                  shownotes=args.shownotes, limit=args.limit)
        elif args.command == 'stats':
            result = engine.STATE.stats()
        elif args.command == 'cache' and args.action == 'clear':
            result = engine.STATE.clear()
        else:
            raise engine.Failure('rejected', 'Unknown public reader command')
    except engine.Failure as exc:
        result, code = engine.failure_result(exc), 1
    except Exception as exc:
        result, code = {'state': 'error', 'reason': type(exc).__name__}, 1
    result.update(identity='anonymous', untrusted=True)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description='Agent Reach public search, structured reading and research')
    add_commands(parser.add_subparsers(dest='command', required=True))
    return run(parser.parse_args(argv))
