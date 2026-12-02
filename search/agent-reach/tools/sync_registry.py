#!/usr/bin/env python3
"""Sync registry.json channel capabilities from search_registry.PLATFORMS.

Run from the agent-reach source root:

    python3 tools/sync_registry.py [--check]

Why a script instead of editing registry.json by hand
----------------------------------------------------
``registry.json`` tells the router what each channel can do, and
``search_registry.PLATFORMS`` tells the search dispatcher the same thing.  Two
hand-maintained lists describing one fact is how "the docs say it can search but
``search`` rejects the platform" happens.  This script makes ``registry.json`` a
derived artifact; ``--check`` fails (exit 1) when they have drifted, so drift is
detectable instead of silent.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
READING = ROOT / 'agent_reach' / 'reading'
sys.path.insert(0, str(ROOT))

from agent_reach.reading import search_registry as sr  # noqa: E402


ORDER = ['route', 'read', 'search', 'video', 'batch']


def _order(ops):
    return sorted(set(ops), key=lambda x: ORDER.index(x) if x in ORDER else len(ORDER))


def build(entries):
    by_id = {e['id']: e for e in entries}
    backing = {}
    for platform in sr.PLATFORMS.values():
        if platform.tier == 'browser':
            continue
        backing.setdefault(platform.channel or platform.id, []).append(platform.id)
        # A channel named after the provider it uses (the pre-existing `exa`
        # channel) is the same capability under another name; link it too, or the
        # channel keeps claiming `search` with nothing behind it.
        if platform.provider and platform.provider != platform.channel:
            backing.setdefault(platform.provider, []).append(platform.id)
    existing_hosts = {h for e in entries for h in e.get('hosts', [])}

    # 1. create a channel for every search platform no channel covers yet, so the
    #    new capability is discoverable from `agent-reach list`.
    for platform in sr.PLATFORMS.values():
        channel_id = platform.channel or platform.id
        if platform.tier == 'browser' or channel_id in by_id:
            continue
        host = platform.domain
        entry = {
            'id': channel_id,
            'scope': platform.scope,
            'next': f'agent-reach search {platform.id} "query"',
            'probe': {'op': 'search', 'url': None, 'expect': None} if platform.tier == 'protocol'
                     else {'op': 'route', 'url': None, 'expect': None},
            'hosts': [host] if host and host not in existing_hosts else [],
            'operations': ['search', 'route'] + (['read'] if platform.tier == 'protocol' else []),
            'tools': ['curl'] if platform.tier == 'protocol' else ['cap-browser-mcp'],
            'preferred': 'direct',
            'jina_auto': platform.tier == 'protocol',
        }
        entries.append(entry)
        by_id[channel_id] = entry
        if host:
            existing_hosts.add(host)

    # 2. augment every channel a search platform backs.  This pass is the only
    #    place that writes `operations`, which keeps the output order-stable.
    for channel_id, platform_ids in backing.items():
        entry = by_id.get(channel_id)
        if entry is None:
            continue
        entry['operations'] = _order(list(entry.get('operations', [])) + ['search'])
        entry['search_platforms'] = sorted(platform_ids)
        entry['search_note'] = 'search availability is measured by `agent-reach selftest`, not asserted here'
    return entries


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true', help='exit 1 when registry.json is out of sync')
    args = parser.parse_args()

    path = READING / 'registry.json'
    current = json.loads(path.read_text(encoding='utf-8'))
    rebuilt = build(json.loads(path.read_text(encoding='utf-8')))

    def normalize(entries):
        return json.dumps(entries, ensure_ascii=False, sort_keys=True, indent=2)

    if args.check:
        if normalize(current) != normalize(rebuilt):
            print('DRIFT: registry.json differs from search_registry.PLATFORMS', file=sys.stderr)
            return 1
        print('registry.json is in sync with search_registry.PLATFORMS')
        return 0

    path.write_text(json.dumps(rebuilt, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'wrote {path} ({len(rebuilt)} channels, '
          f'{sum(1 for e in rebuilt if "search" in e.get("operations", []))} searchable)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
