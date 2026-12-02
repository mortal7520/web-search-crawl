#!/usr/bin/env python3
"""Read-only inventory, client drift, and explicit official update checks."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


SOURCE = Path(__file__).resolve().parent.parent
DEFAULT_CENTER = SOURCE.parent.parent
# Agent Reach's PyPI name belongs to a different project. Its authoritative
# update source is the repository pinned by this checkout's pyproject.toml.
OFFICIAL = {
    'agent-reach': ('github', 'https://api.github.com/repos/Panniantong/agent-reach/releases/latest'),
    'yt-dlp': ('pypi', 'https://pypi.org/pypi/yt-dlp/json'),
    'feedparser': ('pypi', 'https://pypi.org/pypi/feedparser/json'),
    'requests': ('pypi', 'https://pypi.org/pypi/requests/json'),
    'pyyaml': ('pypi', 'https://pypi.org/pypi/PyYAML/json'),
    'rich': ('pypi', 'https://pypi.org/pypi/rich/json'),
    'mcporter': ('npm', 'https://registry.npmjs.org/mcporter/latest'),
}
MAX_CONFIG = 2 * 1024 * 1024
MAX_RESPONSE = 4 * 1024 * 1024


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load(path):
    """Load config without rendering its private contents or parser errors."""
    path = Path(path)
    with path.open('rb') as stream:
        raw = stream.read(MAX_CONFIG + 1)
    if len(raw) > MAX_CONFIG:
        raise ValueError('config exceeds size limit')
    if path.suffix == '.toml':
        import tomllib
        return tomllib.loads(raw.decode('utf-8'))
    if path.suffix in ('.yaml', '.yml'):
        try:
            import yaml
        except ImportError:
            raise ValueError('yaml parser unavailable') from None

        class InertLoader(yaml.SafeLoader):
            pass

        def _inert_node(loader, node):
            if isinstance(node, yaml.ScalarNode):
                return loader.construct_scalar(node)
            if isinstance(node, yaml.SequenceNode):
                return loader.construct_sequence(node)
            if isinstance(node, yaml.MappingNode):
                return loader.construct_mapping(node)
            return None

        # DSH patches contain !!js expressions. Inventory treats them as
        # inert text and never evaluates JavaScript or loads unsafe objects.
        InertLoader.add_constructor('tag:yaml.org,2002:js', _inert_node)
        InertLoader.add_constructor('!js', _inert_node)
        InertLoader.add_multi_constructor('tag:yaml.org,2002:js/', lambda loader, suffix, node: _inert_node(loader, node))
        InertLoader.add_multi_constructor('!js/', lambda loader, suffix, node: _inert_node(loader, node))
        InertLoader.add_constructor(None, _inert_node)
        InertLoader.add_multi_constructor('', lambda loader, suffix, node: _inert_node(loader, node))
        try:
            return yaml.load(raw, Loader=InertLoader) or {}
        except yaml.YAMLError:
            raise ValueError('invalid YAML config') from None
    return json.loads(raw)


def tree_hash(path):
    path = Path(path)
    if not path.is_dir():
        return None
    items = []
    for item in sorted(path.rglob('*')):
        if not item.is_file() or '__pycache__' in item.parts or item.name.startswith('.'):
            continue
        items.append((item.relative_to(path).as_posix(), digest(item.read_bytes())))
    return digest(json.dumps(items, separators=(',', ':')).encode())


def pinned_versions(center):
    """Read actual deployment pins, never resolve or upgrade dependencies."""
    tools = Path(center) / 'web-tools'
    versions = {}
    lock = tools / 'requirements.lock'
    if lock.exists():
        text = lock.read_text(encoding='utf-8')
        for name, version in re.findall(r'^([\w.-]+)(?:\[[^\]]+\])?==([^\s\\]+)', text, re.M):
            versions[name.lower().replace('_', '-')] = version
        match = re.search(r'^agent-reach\s*@\s*\S*/agent_reach-([^-\s/]+)-', text, re.M)
        if match:
            versions['agent-reach'] = match.group(1)
    package_lock = tools / 'package-lock.json'
    if package_lock.exists():
        doc = load(package_lock)
        for path, package in doc.get('packages', {}).items():
            if path == 'node_modules/mcporter':
                versions['mcporter'] = package.get('version')
    return versions


def inventory(center=DEFAULT_CENTER):
    center = Path(center)
    pins = pinned_versions(center)
    commands = {}
    for name in ('agent-reach', 'cap-platform', 'mcporter'):
        entry = center / 'bin' / name
        commands[name] = {'path': str(entry), 'present': entry.is_file(),
                          'sha256': digest(entry.read_bytes()) if entry.is_file() else None,
                          'retrieval': 'not_tested'}
    files = {}
    for relative in ('web-tools/requirements.lock', 'web-tools/package-lock.json',
                     'web-tools/platforms/platforms.py', 'skills/agent-reach/SKILL.md'):
        path = center / relative
        files[relative] = digest(path.read_bytes()) if path.is_file() else None
    return {'checked_at': now(), 'scope': 'local_only', 'center': str(center),
            'pinned_versions': pins, 'commands': commands, 'files': files,
            'shared_skill_sha256': tree_hash(center / 'skills/agent-reach')}


def _endpoint(entry):
    """Private values are compared in memory; output contains status only."""
    if not isinstance(entry, dict):
        return None
    url = entry.get('url') or entry.get('baseUrl') or entry.get('serverUrl')
    if url:
        if not isinstance(url, str):
            return None
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            return None
        return ('http', url.rstrip('/'))
    if isinstance(entry.get('command'), str):
        args = entry.get('args', [])
        if isinstance(args, list) and all(isinstance(a, str) for a in args):
            return ('stdio', entry['command'], tuple(args))
    return None


def _servers(document):
    if not isinstance(document, dict):
        return {}
    return document.get('mcpServers', document.get('mcp_servers', {}))


def clients(center=DEFAULT_CENTER, home=None):
    """Inspect files only: no CLI, MCP connection, login, or sync operation."""
    center, home = Path(center), Path(home) if home else Path.home()
    try:
        desired_path = center / 'config/mcp.yaml'
        desired = load(desired_path).get('servers', {}) if desired_path.exists() else {}
    except (OSError, ValueError):
        desired = {}
    try:
        extra_path = center / 'config/mcp-extra-targets.json'
        extra = load(extra_path) if extra_path.exists() else {}
    except (OSError, ValueError):
        extra = {}
    default_skills = {
        'claude': home / '.claude/skills',
        'codex': home / '.agents/skills',
        'codebuddy': home / '.codebuddy/skills',
        'antigravity-cli': home / '.gemini/antigravity-cli/skills',
        'cursor': home / '.cursor/skills',
    }
    try:
        config_path = home / '.config/skillshare/config.yaml'
        configured = load(config_path).get('targets', {}) if config_path.exists() else {}
    except (OSError, ValueError):
        configured = {}
    for name, settings in configured.items():
        path = (settings.get('skills') or {}).get('path') if isinstance(settings, dict) else None
        if path:
            default_skills[name] = Path(path).expanduser()
    expected_hash = tree_hash(center / 'skills/agent-reach')
    skills = []
    for name, target in sorted(default_skills.items()):
        try:
            installed = target / 'agent-reach'
            actual = tree_hash(installed)
            state = 'missing' if actual is None else ('same' if expected_hash and actual == expected_hash else 'drift')
            skills.append({'client': name, 'path': str(installed), 'state': state,
                           'sha256': actual, 'expected_sha256': expected_hash,
                           'symlink': installed.is_symlink()})
        except OSError as error:
            skills.append({'client': name, 'path': str(target / 'agent-reach'),
                           'state': 'error', 'error_type': type(error).__name__})
    paths = {
        'claude': home / '.claude.json', 'codex': home / '.codex/config.toml',
        'cursor': home / '.cursor/mcp.json', 'grok': home / '.grok/config.toml',
        'antigravity': home / '.gemini/config/mcp_config.json',
        'codebuddy': home / '.codebuddy/.mcp.json',
        'dsh': home / '.dsh/cordis.patch.yml',
        'mcporter': center / 'web-tools/mcporter.json',
    }
    mcp = []
    for name, path in paths.items():
        wanted = {key: entry for key, entry in desired.items()
                  if name in entry.get('targets', []) or key in extra.get(name, [])}
        # Inventory only relevant shared services; private unrelated services
        # are never emitted, hashed, or probed.
        wanted = {key: value for key, value in wanted.items() if key == 'exa'}
        if not wanted:
            continue
        try:
            doc = load(path)
            if name == 'dsh':
                current = {}
                patches = doc if isinstance(doc, list) else [doc] if isinstance(doc, dict) else []
                for patch in patches:
                    if isinstance(patch, dict):
                        for item in patch.get('insert', []):
                            if isinstance(item, dict):
                                settings = item.get('config', {})
                                if isinstance(settings, dict) and settings.get('serverName'):
                                    current[settings['serverName']] = settings
            else:
                current = _servers(doc)
            entries = []
            for key, value in wanted.items():
                actual = current.get(key)
                disabled = isinstance(actual, dict) and (actual.get('enabled') is False or actual.get('disabled') is True)
                if isinstance(doc, dict):
                    disabled = disabled or key in doc.get('disabledMcpServers', [])
                state = 'disabled' if disabled else ('missing' if actual is None else
                        'same' if _endpoint(actual) is not None and _endpoint(actual) == _endpoint(value) else 'drift')
                entries.append({'server': key, 'state': state, 'retrieval': 'not_tested'})
            mcp.append({'client': name, 'path': str(path), 'entries': entries})
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            mcp.append({'client': name, 'path': str(path),
                        'state': 'missing' if isinstance(error, FileNotFoundError) else 'invalid_config',
                        'error_type': type(error).__name__})
    return {'checked_at': now(), 'scope': 'local_config_only', 'skills': skills, 'mcp': mcp,
            'source_skill_state': 'same' if expected_hash and expected_hash == tree_hash(SOURCE / 'agent_reach/skill') else 'drift'}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('official endpoint redirected; review source explicitly')


def fetch_official(url, timeout=10):
    if url not in {value[1] for value in OFFICIAL.values()}:
        raise ValueError('not an approved official endpoint')
    request = urllib.request.Request(url, headers={
        'Accept': 'application/json', 'User-Agent': 'Agent-Reach-maintenance/1.0',
    })
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(request, timeout=timeout) as response:
        raw = response.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE:
        raise ValueError('official response exceeds size limit')
    return json.loads(raw)


def stable_version(value):
    """Compare stable numeric versions; prerelease/dev labels stay unknown."""
    if not isinstance(value, str) or not re.fullmatch(r'v?\d+(?:\.\d+){1,3}', value):
        return None
    parts = tuple(map(int, value.lstrip('v').split('.')))
    return parts + (0,) * (4 - len(parts))


def check_updates(center=DEFAULT_CENTER, packages=None, fetch=fetch_official, budget=35):
    pins = pinned_versions(center)
    packages = list(packages) if packages else ['agent-reach', 'yt-dlp', 'feedparser', 'mcporter']
    if set(packages) - set(OFFICIAL):
        raise ValueError('unknown package; official source is not configured')
    deadline = time.monotonic() + budget
    rows = []
    for name in packages:
        kind, url = OFFICIAL[name]
        row = {'package': name, 'pinned': pins.get(name), 'source': url,
               'checked_at': now(), 'latest': None, 'state': 'unknown', 'auto_upgrade': False}
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('overall update check budget exhausted')
            data = fetch(url, timeout=min(10, remaining))
            if kind == 'github':
                if data.get('draft') or data.get('prerelease'):
                    raise ValueError('not a stable published release')
                latest = data['tag_name']
                row['published_at'] = data.get('published_at')
            elif kind == 'pypi':
                if data.get('info', {}).get('yanked'):
                    raise ValueError('latest release is yanked')
                latest = data['info']['version']
            else:
                if data.get('name') != name:
                    raise ValueError('package identity mismatch')
                latest = data['version']
            local, remote = stable_version(row['pinned']), stable_version(latest)
            row['latest'] = latest
            row['state'] = 'unpinned' if local is None else 'unknown_version' if remote is None else (
                'update_available' if remote > local else 'current' if remote == local else 'local_ahead')
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            row['state'] = 'rate_limited' if isinstance(error, urllib.error.HTTPError) and error.code == 429 else 'check_failed'
            row['error_type'] = type(error).__name__
        rows.append(row)
    return {'scope': 'official_public_metadata', 'updates': rows, 'auto_upgrade': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--center', type=Path, default=DEFAULT_CENTER)
    parser.add_argument('--home', type=Path)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('inventory')
    sub.add_parser('clients')
    check = sub.add_parser('check-updates')
    check.add_argument('--packages', nargs='+', choices=sorted(OFFICIAL))
    args = parser.parse_args(argv)
    try:
        result = inventory(args.center) if args.command == 'inventory' else (
            clients(args.center, args.home) if args.command == 'clients' else
            check_updates(args.center, args.packages))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(json.dumps({'state': 'error', 'error_type': type(error).__name__}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
