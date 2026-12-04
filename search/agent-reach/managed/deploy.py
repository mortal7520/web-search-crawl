#!/usr/bin/env python3
"""Stage, preview, check, deploy, and roll back managed Agent Reach files.

Default is a read-only preview. --build-wheel DIR stages an offline native
patch wheel and candidate hash lock; --apply is an explicit deployment.
The existing command wrappers, MCP settings, and dependency pins are untouched.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from email.parser import BytesParser
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit
from urllib.request import url2pathname

SOURCE = Path(__file__).resolve().parent.parent
DEFAULT_CENTER = SOURCE.parent.parent
STATE = 'state/agent-reach-deployment.json'
BACKUPS = 'state/agent-reach-backups'
PLATFORM_FILES = {'platforms.py', 'registry.json', 'network.json', 'content.py',
                  'media.py', 'state.py', 'browser.py', 'providers.py', 'research.py',
                  'podcast.py', 'verify_controls.py', 'README.md'}
LOCK = 'web-tools/requirements.lock'
MAX_FILE = 16 * 1024 * 1024


class DeployError(RuntimeError):
    pass


def sha(data):
    return hashlib.sha256(data).hexdigest()


def same_center(recorded, center):
    if not isinstance(recorded, (str, Path)):
        return False
    recorded, center = Path(recorded), Path(center).absolute()
    if recorded == center:
        return True
    if not recorded.is_absolute() or recorded.anchor.casefold() != center.anchor.casefold() or '..' in recorded.parts:
        return False
    try:
        return recorded.samefile(center)
    except (OSError, ValueError):
        return False


def center_relative_artifact(path, center):
    # Wheel and backup names each have three managed components below the center.
    # Compare only the root by identity. safe_path checks every managed component.
    if len(path.parents) < 3 or not same_center(path.parents[2], center):
        raise DeployError('Artifact must belong to selected center')
    return PurePosixPath(*path.parts[-3:]).as_posix()


def read(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE:
        raise DeployError(f'Expected bounded regular file: {path.name}')
    return path.read_bytes()


def safe_path(center, relative):
    """Validate every backup and mutation path before resolving symlinks."""
    if not isinstance(relative, str):
        raise DeployError('Invalid metadata path')
    parts = PurePosixPath(relative)
    if parts.is_absolute() or PureWindowsPath(relative).drive or not parts.parts or any(p in ('', '.', '..') for p in relative.split('/')) or '\\' in relative:
        raise DeployError('Unsafe metadata path')
    target = Path(center).joinpath(*parts.parts)
    current = Path(center)
    for part in parts.parts:
        current = current / part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(metadata.st_mode)
                or getattr(metadata, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise DeployError('Symlink target refused')
    return target


def allowed(relative):
    if not isinstance(relative, str) or PurePosixPath(relative).as_posix() != relative:
        return False
    p = PurePosixPath(relative)
    if relative in (LOCK, STATE):
        return True
    if len(p.parts) == 3 and p.parts[:2] == ('web-tools', 'platforms'):
        return p.name in PLATFORM_FILES
    if len(p.parts) >= 3 and p.parts[:2] == ('skills', 'agent-reach'):
        return p.suffix == '.md' and all(not part.startswith('.') for part in p.parts)
    if len(p.parts) == 3 and p.parts[:2] == ('web-tools', 'dist'):
        return bool(re.fullmatch(r'agent_reach-[\w.]+-py3-none-any\.whl', p.name))
    return False


def atomic(path, data, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def managed_files(source=SOURCE):
    source = Path(source)
    files = {}
    for name in sorted(PLATFORM_FILES):
        path = source / 'managed/platforms' / name
        if path.exists():
            files['web-tools/platforms/' + name] = read(path)
    if 'web-tools/platforms/platforms.py' not in files:
        raise DeployError('Missing canonical platforms.py')
    # The original Agent Reach package is the only canonical skill source.
    skill = source / 'agent_reach/skill'
    for path in sorted(skill.rglob('*.md')):
        relative = 'skills/agent-reach/' + path.relative_to(skill).as_posix()
        if not allowed(relative):
            raise DeployError('Unexpected skill source path')
        files[relative] = read(path)
    if 'skills/agent-reach/SKILL.md' not in files:
        raise DeployError('Missing canonical shared SKILL.md')
    return files


IGNORED_NATIVE_SUFFIXES = {'.pyc', '.pyo', '.bak', '.tmp', '.swp'}


def native_files(source=SOURCE):
    source = Path(source)
    files = {}
    for path in sorted((source / 'agent_reach').rglob('*')):
        if (path.is_file() and '__pycache__' not in path.parts
                and path.suffix not in IGNORED_NATIVE_SUFFIXES
                and not path.name.endswith('~')
                and not any(part.startswith('.') for part in path.relative_to(source).parts)):
            files[path.relative_to(source).as_posix()] = read(path)
    return files


_WHEEL_PIN = re.compile(
    r'^agent-reach[^\S\r\n]*@[^\S\r\n]*(file://[^\s]+)[^\S\r\n]*\\\r?\n'
    r'[ \t]*--hash=sha256:([0-9a-f]{64})(?=\r?$)', re.M)


def locked_wheel(center):
    text = read(safe_path(center, LOCK)).decode('utf-8')
    matches = list(_WHEEL_PIN.finditer(text))
    if len(matches) != 1:
        raise DeployError('Expected one hashed local Agent Reach wheel in requirements.lock')
    match = matches[0]
    url = urlsplit(match.group(1))
    wheel = Path(url2pathname(url.path))
    if url.netloc or url.query or url.fragment:
        raise DeployError('Invalid local wheel URI')
    relative = center_relative_artifact(wheel, center)
    if not allowed(relative) or not relative.startswith('web-tools/dist/'):
        raise DeployError('Locked wheel has unexpected path')
    wheel = safe_path(center, relative)
    if sha(read(wheel)) != match.group(2):
        raise DeployError('Installed wheel and requirements lock hash disagree')
    return wheel, text, match


def update_lock(text, wheel, payload):
    def replacement(match):
        start = match.start()
        return (text[start:match.start(1)] + Path(wheel).as_uri()
                + text[match.end(1):match.start(2)] + sha(payload))

    updated, count = _WHEEL_PIN.subn(replacement, text)
    if count != 1:
        raise DeployError('Expected exactly one local wheel lock entry')
    return updated.encode('utf-8')


def patch_wheel(seed, source=SOURCE):
    """Repackage a pinned pure Python wheel, retaining dependency metadata.

    This native patch needs no build backend or download. All package sources
    and RECORD hashes are rebuilt; METADATA, entry points and dependency pins
    remain byte-identical to the installed seed. Fixed zip metadata makes the
    same seed and source bytes reproducible.
    """
    files = native_files(source)
    entries = {}
    modes = {}
    with zipfile.ZipFile(io.BytesIO(read(seed))) as wheel:
        for info in wheel.infolist():
            p = PurePosixPath(info.filename)
            if p.is_absolute() or '..' in p.parts or '\\' in info.filename:
                raise DeployError('Unsafe seed wheel member')
            if info.file_size > MAX_FILE:
                raise DeployError('Oversized seed wheel member')
            modes[info.filename] = info.external_attr
            if info.is_dir() or info.filename.endswith('/RECORD'):
                continue
            # Retain non-Python package assets from the seed wheel (e.g., shell scripts,
            # guides, data files) while rebuilding Python source members from source.
            if info.filename.startswith('agent_reach/') and info.filename.endswith(('.py', '.pyc', '.pyo')):
                continue
            entries[info.filename] = wheel.read(info)
    metadata_paths = [p for p in entries if p.endswith('.dist-info/METADATA')]
    if len(metadata_paths) != 1:
        raise DeployError('Invalid seed wheel metadata')
    metadata_path = metadata_paths[0]
    metadata = BytesParser().parsebytes(entries[metadata_path])
    if metadata['Name'] != 'agent-reach':
        raise DeployError('Seed wheel is not Agent Reach')
    version = re.search(r'^version\s*=\s*"([^"]+)"', read(Path(source) / 'pyproject.toml').decode(), re.M)
    if version is None or version.group(1) != metadata['Version']:
        raise DeployError('Native patch requires unchanged package version')
    wheel_metadata = entries.get(metadata_path.replace('/METADATA', '/WHEEL'), b'')
    if b'Root-Is-Purelib: true' not in wheel_metadata or b'Tag: py3-none-any' not in wheel_metadata:
        raise DeployError('Native patch requires a pure Python wheel')
    entries.update(files)
    for name in files:
        executable = (Path(source) / name).stat().st_mode & 0o111
        if os.name == 'nt':
            executable = (modes.get(name, 0) >> 16) & 0o111 or name.endswith('.sh') and files[name].startswith(b'#!')
        mode = 0o100755 if executable else 0o100644
        modes[name] = mode << 16
    record_path = metadata_path.replace('/METADATA', '/RECORD')
    record = io.StringIO(newline='')
    writer = csv.writer(record, lineterminator='\n')
    for name, data in sorted(entries.items()):
        h = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=')
        writer.writerow([name, 'sha256=' + h, len(data)])
    writer.writerow([record_path, '', ''])
    entries[record_path] = record.getvalue().encode()
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as wheel:
        for name, data in sorted(entries.items()):
            item = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            item.compress_type = zipfile.ZIP_DEFLATED
            item.create_system = 3
            item.external_attr = modes.get(name, 0o100644 << 16)
            wheel.writestr(item, data)
    return output.getvalue()


def stage_wheel(center, destination, source=SOURCE):
    """Write staged artifacts only; never replace installed wheel or lock."""
    center, destination = Path(center), Path(destination).resolve()
    seed, text, _ = locked_wheel(center)
    runtime = (Path(center) / 'web-tools/python').resolve()
    actual_center = DEFAULT_CENTER.resolve()
    actual_runtime = (actual_center / 'web-tools/python').resolve()
    if (destination == seed.parent.resolve()
            or destination == runtime
            or destination.is_relative_to(runtime)
            or destination == actual_runtime
            or destination.is_relative_to(actual_runtime)
            or destination / 'requirements.lock' == (Path(center) / LOCK).resolve()
            or destination / 'requirements.lock' == (actual_center / LOCK).resolve()):
        raise DeployError('Stage outside the installed wheel/runtime directory')
    payload = patch_wheel(seed, source)
    destination.mkdir(parents=True, exist_ok=True)
    output = destination / seed.name
    atomic(output, payload)
    atomic(destination / 'requirements.lock', update_lock(text, seed, payload))
    return {'state': 'staged', 'wheel': str(output), 'sha256': sha(payload),
            'lock': str(destination / 'requirements.lock'), 'dependency_changes': False}


def previous_manifest(center):
    path = safe_path(center, STATE)
    return json.loads(read(path)) if path.exists() else {}


def plan(center, source=SOURCE, native=False):
    center = Path(center).resolve()
    desired = managed_files(source)
    old = previous_manifest(center)
    if old and (old.get('version') != 1 or not same_center(old.get('center'), center)):
        raise DeployError('Invalid prior deployment manifest')
    for relative in old.get('files', {}):
        if not allowed(relative):
            raise DeployError('Prior manifest contains unexpected target')
        if relative.startswith(('web-tools/platforms/', 'skills/agent-reach/')) and relative not in desired:
            desired[relative] = None
    if native:
        seed, text, _ = locked_wheel(center)
        payload = patch_wheel(seed, source)
        desired[seed.relative_to(center).as_posix()] = payload
        desired[LOCK] = update_lock(text, seed, payload)
    rows = []
    for relative, data in sorted(desired.items()):
        target = safe_path(center, relative)
        actual = sha(read(target)) if target.exists() else None
        wanted = sha(data) if data is not None else None
        rows.append({'path': relative, 'actual_sha256': actual, 'desired_sha256': wanted,
                     'action': 'same' if actual == wanted else 'remove' if wanted is None else 'write'})
    return desired, rows


def check(center, source=SOURCE):
    center = Path(center).resolve()
    _, rows = plan(center, source)
    native_rows = []
    try:
        seed, _, _ = locked_wheel(center)
        with zipfile.ZipFile(seed) as wheel:
            installed_roots = list((center / 'web-tools/python/lib').glob('python*/site-packages'))
            installed_roots += [center / 'web-tools/python/Lib/site-packages']
            installed_roots = [p for p in installed_roots if (p / 'agent_reach').is_dir()]
            for relative, data in native_files(source).items():
                try:
                    stored = sha(wheel.read(relative))
                except KeyError:
                    stored = None
                path = installed_roots[0] / relative if len(installed_roots) == 1 else None
                actual = sha(path.read_bytes()) if path and path.is_file() else None
                native_rows.append({'path': relative, 'source_sha256': sha(data),
                                    'wheel_sha256': stored, 'installed_sha256': actual,
                                    'state': 'same' if sha(data) == stored == actual else 'drift'})
    except (OSError, ValueError, zipfile.BadZipFile, DeployError) as error:
        native_rows.append({'state': 'error', 'error_type': type(error).__name__})
    state = 'same' if all(row['action'] == 'same' for row in rows) and all(row['state'] == 'same' for row in native_rows) else 'drift'
    return {'state': state, 'scope': 'installed_files_and_native_wheel', 'files': rows,
            'native': native_rows, 'retrieval': 'not_tested'}


def install(center, wheel, runner=subprocess.run):
    """Use existing uv; no index, resolver, upstream installer, or new deps."""
    uv = shutil.which('uv')
    python = Path(center) / 'web-tools/python/bin/python'
    if not python.is_file():
        python = Path(center) / 'web-tools/python/Scripts/python.exe'
    if not uv or not python.is_file():
        raise DeployError('Existing uv and shared Python runtime are required')
    command = [uv, 'pip', 'install', '--python', str(python), '--no-deps', '--no-index',
               '--reinstall', str(wheel)]
    env = os.environ.copy()
    env['UV_NO_PROGRESS'] = '1'
    env['UV_OFFLINE'] = '1'
    result = runner(command, capture_output=True, text=True, timeout=120, env=env)
    if result.returncode:
        raise DeployError('Offline native wheel reinstall failed; private subprocess output withheld')


@contextmanager
def deployment_lock(center):
    lock_path = safe_path(center, 'state/agent-reach-deploy.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a+b') as lock:
        try:
            if os.name == 'nt':
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            raise DeployError('Another managed deployment is active') from None
        yield


def apply(center, source=SOURCE, native=True, installer=install):
    """Back up exact prior bytes/modes, then deploy with transactional recovery."""
    center = Path(center).resolve()
    with deployment_lock(center):
        desired, rows = plan(center, source, native)
        changed = [row for row in rows if row['action'] != 'same']
        native_drift = native and any(row['state'] != 'same' for row in check(center, source)['native'])
        if not changed and not native_drift:
            return {'state': 'same', 'files': rows, 'native_reinstall': False}
        manifest = {'version': 1, 'center': str(center), 'files': {
            key: sha(data) for key, data in desired.items() if data is not None},
            'native_sources': {key: sha(value) for key, value in native_files(source).items()},
            'deployed_at': datetime.now(timezone.utc).isoformat()}
        desired[STATE] = (json.dumps(manifest, indent=2) + '\n').encode()
        target = safe_path(center, STATE)
        rows.append({'path': STATE, 'actual_sha256': sha(read(target)) if target.exists() else None,
                     'desired_sha256': sha(desired[STATE]), 'action': 'write'})
        changed = [row for row in rows if row['action'] != 'same']
        # Include lock and prior wheel even when their bytes happened to be
        # identical; rollback must always have a complete native recovery set.
        backup_rows = list(changed)
        if native:
            seed, _, _ = locked_wheel(center)
            backed = {row['path'] for row in backup_rows}
            for relative in (LOCK, seed.relative_to(center).as_posix()):
                if relative not in backed:
                    backup_rows.append(next(row for row in rows if row['path'] == relative))
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
        backup = safe_path(center, BACKUPS + '/' + stamp)
        backup.mkdir(parents=True, mode=0o700)
        recovery = {'version': 1, 'center': str(center), 'native': native,
                    'wheel': seed.relative_to(center).as_posix() if native else None, 'files': []}
        for row in backup_rows:
            relative = row['path']
            path = safe_path(center, relative)
            current = read(path) if path.exists() else None
            if (sha(current) if current is not None else None) != row['actual_sha256']:
                raise DeployError('Installed file changed since preview; deployment stopped')
            entry = {'path': relative, 'existed': current is not None,
                     'sha256': sha(current) if current is not None else None,
                     'after_sha256': row['desired_sha256'],
                     'mode': stat.S_IMODE(path.stat().st_mode) if current is not None else 0o644}
            recovery['files'].append(entry)
            if current is not None:
                atomic(safe_path(backup, 'files/' + relative), current, entry['mode'])
        atomic(backup / 'metadata.json', (json.dumps(recovery, indent=2) + '\n').encode(), 0o600)
        try:
            for row in changed:
                path, data = safe_path(center, row['path']), desired[row['path']]
                if data is None:
                    if path.exists():
                        path.unlink()
                else:
                    mode = next(e['mode'] for e in recovery['files'] if e['path'] == row['path'])
                    atomic(path, data, mode)
            if native:
                installer(center, seed)
        except Exception as error:
            try:
                _rollback(center, backup, installer=installer)
            except Exception as restore_error:
                raise DeployError(f'Deployment failed; recovery required from {backup}; {type(restore_error).__name__}') from error
            raise DeployError('Deployment failed; previous files and native wheel restored') from error
        return {'state': 'applied', 'backup': str(backup), 'files': rows,
                'native_reinstall': native, 'dependency_changes': False}


def rollback(center, backup, *, execute=True, installer=install):
    center = Path(center).resolve()
    if not execute:
        return _rollback(center, backup, execute=False, installer=installer)
    with deployment_lock(center):
        return _rollback(center, backup, installer=installer)


def _rollback(center, backup, *, execute=True, installer=install):
    center, backup = Path(center).resolve(), Path(backup).absolute()
    backup_relative = center_relative_artifact(backup, center)
    if not backup_relative.startswith(BACKUPS + '/') or len(PurePosixPath(backup_relative).parts) != 3:
        raise DeployError('Unexpected backup directory')
    backup = safe_path(center, backup_relative)
    meta = json.loads(read(safe_path(backup, 'metadata.json')))
    if meta.get('version') != 1 or not same_center(meta.get('center'), center):
        raise DeployError('Invalid backup metadata center/version')
    entries = meta.get('files')
    if not isinstance(entries, list) or not entries:
        raise DeployError('Empty backup metadata')
    seen = set()
    validated = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise DeployError('Invalid backup entry')
        relative = entry.get('path')
        if not allowed(relative) or relative in seen:
            raise DeployError('Unexpected or duplicated backup target')
        seen.add(relative)
        path = safe_path(center, relative)
        if not isinstance(entry.get('existed'), bool) or not isinstance(entry.get('mode'), int) or entry['mode'] & ~0o777:
            raise DeployError('Invalid backup mode/existence metadata')
        data = read(safe_path(backup, 'files/' + relative)) if entry['existed'] else None
        if (sha(data) if data is not None else None) != entry.get('sha256'):
            raise DeployError('Backup content hash mismatch')
        current = sha(read(path)) if path.exists() else None
        # An interrupted apply or rollback can leave either recorded version at each path.
        if current not in (entry.get('after_sha256'), entry.get('sha256')):
            raise DeployError('Installed target changed after deployment; rollback stopped')
        validated.append((entry, path, data))
    native = meta.get('native')
    if not isinstance(native, bool):
        raise DeployError('Invalid backup native metadata')
    if native:
        wheel = meta.get('wheel')
        if not isinstance(wheel, str) or wheel not in seen or LOCK not in seen or not wheel.startswith('web-tools/dist/') or not allowed(wheel):
            raise DeployError('Incomplete native recovery metadata')
        if not all(entry['existed'] for entry, _, _ in validated if entry['path'] in (wheel, LOCK)):
            raise DeployError('Native recovery files must have existed')
    if execute:
        for entry, path, data in validated:
            if data is None:
                if path.exists():
                    path.unlink()
            else:
                atomic(path, data, entry['mode'])
        if native:
            installer(center, safe_path(center, meta['wheel']))
    return {'state': 'rolled_back' if execute else 'rollback_preview',
            'backup': str(backup), 'files': [entry['path'] for entry, _, _ in validated],
            'native_reinstall': native}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--center', type=Path, default=DEFAULT_CENTER)
    parser.add_argument('--source', type=Path, default=SOURCE)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--apply', action='store_true')
    modes.add_argument('--check', action='store_true')
    modes.add_argument('--rollback', type=Path)
    modes.add_argument('--build-wheel', type=Path, metavar='STAGING_DIR')
    parser.add_argument('--rollback-preview', action='store_true')
    parser.add_argument('--skip-native', action='store_true', help='Deploy managed CLI/skill files only')
    args = parser.parse_args(argv)
    try:
        if args.rollback_preview and not args.rollback:
            raise DeployError('--rollback-preview requires --rollback')
        if args.check:
            result = check(args.center, args.source)
        elif args.rollback:
            result = rollback(args.center, args.rollback, execute=not args.rollback_preview)
        elif args.build_wheel:
            result = stage_wheel(args.center, args.build_wheel, args.source)
        elif args.apply:
            result = apply(args.center, args.source, native=not args.skip_native)
        else:
            _, rows = plan(args.center, args.source, native=not args.skip_native)
            result = {'state': 'dry_run', 'files': rows, 'native_reinstall': not args.skip_native,
                      'dependency_changes': False}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result['state'] == 'drift' else 0
    except (DeployError, OSError, ValueError, zipfile.BadZipFile) as error:
        print(json.dumps({'state': 'error', 'message': str(error) if isinstance(error, DeployError) else type(error).__name__}))
        return 2


if __name__ == '__main__':
    sys.exit(main())
