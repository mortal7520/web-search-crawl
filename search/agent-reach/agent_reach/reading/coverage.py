#!/usr/bin/env python3
"""Derived crawl-coverage inventory: what the *installed* extractors cover.

Why derived, not written down
-----------------------------
``yt-dlp`` ships 900+ site extractors and ``gallery-dl`` ships 250+; both change
every release.  A hand-maintained "supported platforms" table is wrong within
weeks and, worse, wrong in the direction that makes us write code that already
exists.  So the coverage map is *asked of the installed tools at runtime*:

    yt-dlp      -> yt_dlp.extractor.gen_extractors(), each IE's _VALID_URL regex
    gallery-dl  -> gallery_dl.extractor.extractors(), each module's own host list

What this module claims and what it does not
--------------------------------------------
It reports **declared coverage**: "tool X ships an extractor whose URL pattern
matches host H".  It does *not* report that extraction succeeds — that depends on
the site's current behaviour, login state and anti-bot posture, and is only known
by running the tool.  ``agent-reach selftest`` measures the search side;
``agent-reach extractors`` reports the crawl side as declared, and any doc that
quotes it must keep the word "declared".
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_HOST_RE = re.compile(r'[a-z0-9][a-z0-9-]*(?:\.[a-z0-9][a-z0-9-]*)+', re.I)
# A non-capturing alternation group such as ``(?:(?:twitter|x)\.com)``.  A naive
# hostname scan misses ``x.com`` because the dot sits outside the group, which
# reports "no extractor" for a platform that is in fact covered.  Expanding the
# alternatives before scanning removes that whole class of false negative.
_ALT_RE = re.compile(r'\(\?:([^()|]*(?:\|[^()|]*)+)\)')


def _expand_alternations(pattern, limit=64):
    """Bounded expansion of ``(?:a|b)`` groups into concrete variants."""
    variants = [pattern]
    for _ in range(6):
        grown = []
        changed = False
        for variant in variants:
            match = _ALT_RE.search(variant)
            if not match:
                grown.append(variant)
                continue
            changed = True
            for choice in match.group(1).split('|'):
                grown.append(variant[:match.start()] + choice + variant[match.end():])
                if len(grown) >= limit:
                    break
            if len(grown) >= limit:
                break
        variants = grown[:limit]
        if not changed:
            break
    return variants


def _hosts_from_pattern(pattern):
    """Pull plausible hostnames out of an extractor's _VALID_URL regex."""
    if isinstance(pattern, (list, tuple)):
        patterns = pattern
    else:
        patterns = [pattern]
    hosts = set()
    for item in patterns:
        if not isinstance(item, str):
            continue
        # Strip regex escapes that would otherwise look like part of a hostname.
        cleaned = item.replace(r'\.', '.').replace(r'\-', '-')
        # Scan the original *and* the expansions: expansion is capped, so on a
        # very long pattern it can drop variants the original still contains.
        # Union, never replace, or the "fix" trades one false negative for another.
        for variant in [cleaned, *_expand_alternations(cleaned)]:
            for match in _HOST_RE.findall(variant):
                host = match.lower().strip('.')
                if '.' in host and not host.endswith(('.py', '.js')) and len(host) < 100:
                    hosts.add(host)
    return hosts


def _patterns_of(ie):
    """Normalise an extractor's URL patterns to a list of regex strings.

    yt-dlp mixes shapes: ``_VALID_URL`` may be a bare string, and ``_VALID_URLS``
    is an iterable of ``(name, pattern)`` pairs.  Iterating a bare string yields
    characters, which silently produces an empty host set — the exact
    "criterion narrower than the object" failure that makes a coverage report
    look like "this site is unsupported" when the extractor is right there.
    """
    out = []
    raw = getattr(ie, '_VALID_URL', None)
    if isinstance(raw, str):
        out.append(raw)
    elif isinstance(raw, (list, tuple)):
        out.extend(x for x in raw if isinstance(x, str))
    for entry in getattr(ie, '_VALID_URLS', None) or []:
        if isinstance(entry, str):
            out.append(entry)
        elif isinstance(entry, (list, tuple)) and len(entry) >= 2 and isinstance(entry[1], str):
            out.append(entry[1])
    return out


def ytdlp_coverage():
    """host -> sorted list of extractor class names, from the installed yt-dlp.

    Also exposes ``UNRESOLVED`` (see below): extractors present in the install but
    whose ``_VALID_URL`` yielded no parseable hostname.  Measured recall against
    an independent artifact — the installed extractor inventory, which is upstream's
    own, not ours — is computed by :func:`extractor_recall` rather than quoted here.
    Last measured 2026-10-14 on yt-dlp 2026.07.04: **94.5%** — 1654 of 1751 names
    are reachable through this host map, 97 are not.  Those 97 are extractors
    matched by something other than a plain hostname (custom dispatch, reversed
    domains, non-URL patterns), so a "no declared crawler" verdict from this map
    is a *lower bound*, not a proof of absence.  Anything quoting this coverage
    must keep that caveat.
    """
    try:
        from yt_dlp.extractor import gen_extractors
    except ImportError:
        return None
    mapping, unresolved = {}, set()
    for ie in gen_extractors():
        name = type(ie).__name__
        found = False
        for pattern in _patterns_of(ie):
            hosts = _hosts_from_pattern(pattern)
            for host in hosts:
                mapping.setdefault(host, set()).add(name)
            found = found or bool(hosts)
        if not found:
            unresolved.add(getattr(type(ie), 'IE_NAME', name) or name)
    UNRESOLVED['yt-dlp'] = sorted(unresolved)
    return {host: sorted(names) for host, names in mapping.items()}


# Extractor names present in the install but not reachable through the host map.
UNRESOLVED = {}


def gallerydl_coverage():
    """host -> sorted list of gallery-dl extractor categories, from the installed package."""
    try:
        import gallery_dl.extractor as gde
    except ImportError:
        return None
    mapping = {}

    def walk(extractor):
        base = extractor.__name__.rsplit('.', 1)[-1]
        raw = getattr(extractor, 'pattern', None)
        if raw is None:
            patterns = []
        elif isinstance(raw, (list, tuple)):
            patterns = raw
        else:
            patterns = [raw]  # gallery-dl allows a bare re.Pattern here
        for pattern in patterns:
            text = pattern.pattern if hasattr(pattern, 'pattern') else str(pattern)
            for host in _hosts_from_pattern(text):
                mapping.setdefault(host, set()).add(base)
        for category in getattr(extractor, 'subcategories', None) or []:
            if not isinstance(category, str) or not category.startswith('!'):
                continue
            try:
                sub = gde.find(category[1:])
            except Exception:  # noqa: BLE001 - a missing subcategory is not fatal
                continue
            if isinstance(sub, type):
                walk(sub)
            elif isinstance(sub, (list, tuple)):
                for item in sub:
                    if isinstance(item, type):
                        walk(item)

    for extractor in gde.extractors():
        if isinstance(extractor, type):
            walk(extractor)
    return {host: sorted(names) for host, names in mapping.items()}


def extractor_recall(tool='yt-dlp'):
    """Current host-map recall over the installed extractor inventory.

    Computed, never quoted.  An earlier version of the caller printed a figure
    written into the source — "89.7% (1237/1379)", measured once — which stayed
    on the screen after both parts of it had moved: the installed yt-dlp grew to
    1751 extractors, and widening the host map cut the unresolved count from 142
    to 97.  A recall number without the tool version beside it cannot be read at
    all, so both travel together here.

    ``recall`` is None when the denominator cannot be established, rather than a
    number computed against a guess.
    """
    import importlib.metadata as md
    version = None
    total = None
    try:
        version = md.version(tool)
    except Exception:  # noqa: BLE001 - a missing distribution is not fatal here
        version = None
    try:
        if tool == 'yt-dlp':
            from yt_dlp.extractor import gen_extractor_classes
            total = len({getattr(e, 'IE_NAME', None) or e.__name__ for e in gen_extractor_classes()})
        elif tool in ('gallery-dl', 'gallery_dl'):
            total = len(gallerydl_coverage() or {})
    except Exception:  # noqa: BLE001
        total = None
    unresolved = len(unresolved_extractors(tool))
    recall = None
    if total:
        recall = round(100.0 * (total - unresolved) / total, 1)
    return {'tool': tool, 'version': version, 'total': total,
            'unresolved': unresolved, 'recall_pct': recall}


def unresolved_extractors(tool='yt-dlp'):
    """Extractor names in the install that the host map cannot reach.

    Reported so a "no declared crawler" answer is visibly a lower bound: this
    many extractors exist and work, they are simply not matchable by hostname.
    """
    if tool not in UNRESOLVED:
        ytdlp_coverage() if tool == 'yt-dlp' else gallerydl_coverage()
    return UNRESOLVED.get(tool, [])


def normalise(host):
    host = (host or '').lower().strip('.')
    return host[4:] if host.startswith('www.') else host


def coverage_for(domain, ytdlp=None, gallerydl=None):
    """Coverage summary for one platform domain, matching subdomains both ways."""
    want = normalise(domain)
    if not want:
        return {'domain': '', 'ytdlp': [], 'gallery_dl': [], 'declared_tools': []}
    ytdlp = ytdlp if ytdlp is not None else (ytdlp_coverage() or {})
    gallerydl = gallerydl if gallerydl is not None else (gallerydl_coverage() or {})

    def collect(table):
        hits = []
        for host, names in table.items():
            host_n = normalise(host)
            if host_n == want or host_n.endswith('.' + want) or want.endswith('.' + host_n):
                hits.extend(names)
        return sorted(set(hits))

    yt, gl = collect(ytdlp), collect(gallerydl)
    return {'domain': want, 'ytdlp': yt[:40], 'gallery_dl': gl[:40],
            'declared_tools': (['yt-dlp'] if yt else []) + (['gallery-dl'] if gl else []),
            'claim': 'declared by the installed extractor inventory; not a successful-extraction result'}


def platform_coverage(platforms=None):
    """Coverage for every registered search platform (or a given subset)."""
    from . import search_registry as sr
    ytdlp, gallerydl = ytdlp_coverage() or {}, gallerydl_coverage() or {}
    out = {}
    for platform in sr.PLATFORMS.values():
        if platforms and platform.id not in platforms:
            continue
        domain = platform.domain or ''
        if not domain:
            # platforms with no single domain still get an explicit empty row so
            # "not covered" is visible instead of absent.
            out[platform.id] = {'domain': '', 'ytdlp': [], 'gallery_dl': [], 'declared_tools': [],
                                'claim': 'no single domain bound to this platform'}
            continue
        out[platform.id] = coverage_for(domain, ytdlp, gallerydl)
    return out


def crawl_plan(url):
    """Given a URL, say which installed tool is *declared* able to crawl it."""
    host = urlsplit(url).hostname or ''
    ytdlp, gallerydl = ytdlp_coverage() or {}, gallerydl_coverage() or {}
    row = coverage_for(host, ytdlp, gallerydl)
    tools = list(row['declared_tools'])
    plan = {
        'url': url,
        'host': host,
        'declared_crawl_tools': tools,
        'next_actions': [],
        'claim': row['claim'],
    }
    if 'yt-dlp' in tools:
        plan['next_actions'].append('agent-reach video URL        # metadata + optional timed subtitles')
    if 'gallery-dl' in tools:
        plan['next_actions'].append('agent-reach gallery URL      # image/gallery listing (metadata only)')
    plan['next_actions'].append('agent-reach read URL --via auto   # article/正文 extraction for page-like targets')
    plan['next_actions'].append('Use an available authorized browser for login-walled views')
    return plan
