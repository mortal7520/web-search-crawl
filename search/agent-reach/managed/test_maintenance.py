"""Offline maintenance/deployment tests using disposable centers only."""
import base64
import csv
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest.mock import patch

from managed import deploy, maintain


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.center = root / 'center'
        self.source = root / 'source'
        self.home = root / 'home'
        for path in (self.center, self.source, self.home):
            path.mkdir()
        self.write(self.source / 'managed/platforms/platforms.py', 'print("new")\n')
        self.write(self.source / 'agent_reach/skill/SKILL.md', 'shared search\n')
        self.write(self.source / 'agent_reach/doctor.py', 'READY = "checked"\n')
        self.write(self.source / 'agent_reach/__init__.py', '__version__ = "1.5.0"\n')
        self.write(self.source / 'pyproject.toml', '[project]\nname = "agent-reach"\nversion = "1.5.0"\n')
        self.write(self.center / 'web-tools/platforms/platforms.py', 'print("old")\n')
        self.write(self.center / 'skills/agent-reach/SKILL.md', 'old shared search\n')
        self.write(self.center / 'bin/agent-reach', 'stable installed wrapper\n')
        self.write(self.center / 'bin/cap-platform', 'stable platform wrapper\n')
        self.write(self.center / 'bin/mcporter', 'stable mcporter wrapper\n')
        self.write(self.center / 'web-tools/python/bin/python', 'existing runtime placeholder\n')
        self.wheel = self.center / 'web-tools/dist/agent_reach-1.5.0-py3-none-any.whl'
        self.wheel.parent.mkdir(parents=True)
        with zipfile.ZipFile(self.wheel, 'w') as wheel:
            wheel.writestr('agent_reach/doctor.py', 'READY = "old"\n')
            wheel.writestr('agent_reach/__init__.py', '__version__ = "1.5.0"\n')
            sh_info = zipfile.ZipInfo('agent_reach/scripts/transcribe_xiaoyuzhou.sh')
            sh_info.external_attr = 0o100755 << 16
            wheel.writestr(sh_info, '#!/bin/sh\necho xiaoyuzhou\n')
            wheel.writestr('agent_reach-1.5.0.dist-info/METADATA',
                           'Metadata-Version: 2.3\nName: agent-reach\nVersion: 1.5.0\nRequires-Dist: feedparser>=6.0\n')
            wheel.writestr('agent_reach-1.5.0.dist-info/WHEEL',
                           'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
            wheel.writestr('agent_reach-1.5.0.dist-info/entry_points.txt',
                           '[console_scripts]\nagent-reach = agent_reach.cli:main\n')
            wheel.writestr('agent_reach-1.5.0.dist-info/RECORD', '')
        self.lock_text = ('# Exact unrelated pins retained\nagent-reach @ ' + self.wheel.as_uri() + ' \\\n    --hash=sha256:' + deploy.sha(self.wheel.read_bytes()) + '\n'
                          'feedparser==6.0.12 \\\n    --hash=sha256:' + 'a' * 64 + '\n'
                          'yt-dlp==2026.07.04 \\\n    --hash=sha256:' + 'b' * 64 + '\n')
        self.write(self.center / deploy.LOCK, self.lock_text)
        self.write(self.center / 'web-tools/package-lock.json', json.dumps({
            'packages': {'node_modules/mcporter': {'version': '0.14.1'}}}))
        self.write(self.center / 'config/mcp.yaml',
                   'servers:\n  exa:\n    url: https://mcp.exa.ai/mcp\n    targets: [claude, codex]\n')
        self.write(self.center / 'config/mcp-extra-targets.json', '{"mcporter":["exa"]}')
        self.install_calls = []

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.encode('utf-8'))

    @staticmethod
    def directory_link(link, target):
        if os.name == 'nt':
            # Directory junctions exercise real reparse points without Developer Mode.
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)

    def fake_install(self, center, wheel):
        self.install_calls.append(str(wheel))
        site = Path(center) / 'web-tools/python/lib/python3.12/site-packages'
        with zipfile.ZipFile(wheel) as archive:
            for name in archive.namelist():
                if name.startswith('agent_reach/'):
                    self.write(site / name, archive.read(name).decode())

    def snapshot(self):
        return {p.relative_to(self.center).as_posix(): p.read_bytes()
                for p in self.center.rglob('*') if p.is_file()}

    def test_dry_run_is_zero_write_and_does_not_reinstall(self):
        before = self.snapshot()
        desired, rows = deploy.plan(self.center, self.source, native=True)
        self.assertTrue(any(r['action'] == 'write' for r in rows))
        self.assertIn(deploy.LOCK, desired)
        self.assertEqual(before, self.snapshot())
        self.assertEqual([], self.install_calls)

    def test_concurrent_deployment_refused_and_lock_released(self):
        with deploy.deployment_lock(self.center):
            with self.assertRaisesRegex(deploy.DeployError, 'deployment is active'):
                with deploy.deployment_lock(self.center):
                    self.fail('same center acquired twice')
        with deploy.deployment_lock(self.center):
            self.assertTrue((self.center / 'state/agent-reach-deploy.lock').is_file())

    def test_crlf_lock_preserves_unrelated_bytes(self):
        original = self.lock_text.replace('\n', '\r\n')
        self.write(self.center / deploy.LOCK, original)
        wheel, text, _ = deploy.locked_wheel(self.center)
        replacement = wheel.with_name('agent_reach-1.6.0-py3-none-any.whl')
        payload = b'candidate'
        expected = original.replace(self.wheel.as_uri(), replacement.as_uri()).replace(
            deploy.sha(wheel.read_bytes()), deploy.sha(payload))
        self.assertEqual(deploy.update_lock(text, replacement, payload), expected.encode())

    def test_center_alias_in_wheel_pin_manifest_and_backup_path(self):
        alias = self.center.parent / 'deployment-alias'
        self.directory_link(alias, self.center)
        pin = (alias / self.wheel.relative_to(self.center)).as_uri()
        self.write(self.center / deploy.LOCK, self.lock_text.replace(self.wheel.as_uri(), pin))
        self.write(self.center / deploy.STATE, json.dumps({'version': 1, 'center': str(alias), 'files': {}}))
        applied = deploy.apply(self.center, self.source, installer=self.fake_install)
        backup = Path(applied['backup'])
        backup_alias = alias / backup.relative_to(self.center.resolve())
        self.assertEqual('rolled_back', deploy.rollback(self.center, backup_alias, installer=self.fake_install)['state'])
        self.assertIn(pin, (self.center / deploy.LOCK).read_text())

    def test_native_skill_is_the_only_packaged_and_distributed_source(self):
        self.write(self.source / 'agent_reach/skill/references/commands.md', 'native commands\n')
        self.write(self.source / 'managed/skill/agent-reach/SKILL.md', 'obsolete policy\n')
        files = deploy.managed_files(self.source)
        self.assertEqual(files['skills/agent-reach/SKILL.md'], b'shared search\n')
        self.assertEqual(files['skills/agent-reach/references/commands.md'], b'native commands\n')
        payload = deploy.patch_wheel(self.wheel, self.source)
        with zipfile.ZipFile(io.BytesIO(payload)) as wheel:
            self.assertEqual(wheel.read('agent_reach/skill/SKILL.md'), files['skills/agent-reach/SKILL.md'])
            self.assertFalse(any(name.startswith('managed/') for name in wheel.namelist()))

    def test_registry_migration_is_packaged_verified_and_reversible(self):
        relative = 'web-tools/platforms/registry.json'
        self.write(self.center / relative, '{"old": true}\n')
        self.write(self.center / deploy.STATE, json.dumps({
            'version': 1, 'center': str(self.center),
            'files': {relative: deploy.sha((self.center / relative).read_bytes())},
        }))
        self.write(self.source / 'agent_reach/reading/registry.json', '{"native": true}\n')
        result = deploy.apply(self.center, self.source, installer=self.fake_install)
        self.assertFalse((self.center / relative).exists())
        with zipfile.ZipFile(self.wheel) as wheel:
            self.assertEqual(wheel.read('agent_reach/reading/registry.json'), b'{"native": true}\n')
        self.assertEqual(deploy.check(self.center, self.source)['state'], 'same')
        deploy.rollback(self.center, result['backup'], installer=self.fake_install)
        self.assertEqual((self.center / relative).read_text(), '{"old": true}\n')
        with zipfile.ZipFile(self.wheel) as wheel:
            self.assertNotIn('agent_reach/reading/registry.json', wheel.namelist())

    def test_new_platform_modules_are_installed_checked_and_removed_on_rollback(self):
        names = ('browser.py', 'providers.py', 'research.py', 'podcast.py')
        for name in names:
            self.write(self.source / 'managed/platforms' / name, '# bounded local module\n')
        result = deploy.apply(self.center, self.source, installer=self.fake_install)
        for name in names:
            installed = self.center / 'web-tools/platforms' / name
            self.assertEqual(installed.read_text(), '# bounded local module\n')
        self.assertEqual(deploy.check(self.center, self.source)['state'], 'same')
        self.write(self.center / 'web-tools/platforms/browser.py', '# drift\n')
        self.assertEqual(deploy.check(self.center, self.source)['state'], 'drift')
        with self.assertRaisesRegex(deploy.DeployError, 'changed after deployment'):
            deploy.rollback(self.center, result['backup'], installer=self.fake_install)
        self.write(self.center / 'web-tools/platforms/browser.py', '# bounded local module\n')
        deploy.rollback(self.center, result['backup'], installer=self.fake_install)
        for name in names:
            self.assertFalse((self.center / 'web-tools/platforms' / name).exists())

    def test_deterministic_wheel_valid_record_and_unchanged_metadata(self):
        one = deploy.patch_wheel(self.wheel, self.source)
        self.assertEqual(one, deploy.patch_wheel(self.wheel, self.source))
        with zipfile.ZipFile(self.wheel) as seed, zipfile.ZipFile(io.BytesIO(one)) as built:
            for name in ('METADATA', 'WHEEL', 'entry_points.txt'):
                key = 'agent_reach-1.5.0.dist-info/' + name
                self.assertEqual(seed.read(key), built.read(key))
            self.assertEqual(self.source.joinpath('agent_reach/doctor.py').read_bytes(),
                             built.read('agent_reach/doctor.py'))
            record = csv.reader(io.StringIO(built.read('agent_reach-1.5.0.dist-info/RECORD').decode()))
            for name, checksum, size in record:
                if not checksum:
                    continue
                data = built.read(name)
                expected = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=')
                self.assertEqual(checksum, 'sha256=' + expected)
                self.assertEqual(int(size), len(data))

    def test_wheel_preserves_executable_package_data(self):
        script = self.source / 'agent_reach/scripts/transcribe.sh'
        self.write(script, '#!/bin/sh\nprintf example\n')
        script.chmod(0o755)
        with zipfile.ZipFile(io.BytesIO(deploy.patch_wheel(self.wheel, self.source))) as built:
            self.assertEqual(script.read_bytes(), built.read('agent_reach/scripts/transcribe.sh'))
            self.assertEqual(0o755, (built.getinfo('agent_reach/scripts/transcribe.sh').external_attr >> 16) & 0o777)
            # Seed package asset transcribe_xiaoyuzhou.sh must be preserved
            self.assertEqual(b'#!/bin/sh\necho xiaoyuzhou\n', built.read('agent_reach/scripts/transcribe_xiaoyuzhou.sh'))
            self.assertEqual(0o755, (built.getinfo('agent_reach/scripts/transcribe_xiaoyuzhou.sh').external_attr >> 16) & 0o777)
        with self.assertRaises(deploy.DeployError):
            deploy.stage_wheel(self.center, self.center / 'web-tools', self.source)
        with self.assertRaises(deploy.DeployError):
            deploy.stage_wheel(self.center, self.center / 'web-tools/python', self.source)
        with self.assertRaises(deploy.DeployError):
            deploy.stage_wheel(self.center, deploy.DEFAULT_CENTER / 'web-tools/python', self.source)

    def test_native_files_filters_temporary_dev_suffixes_and_preserves_package_assets(self):
        self.write(self.source / 'agent_reach/temp.bak', 'backup')
        self.write(self.source / 'agent_reach/temp.tmp', 'temp')
        self.write(self.source / 'agent_reach/temp.swp', 'swap')
        self.write(self.source / 'agent_reach/temp.py~', 'editor backup')
        self.write(self.source / 'agent_reach/valid.sh', '#!/bin/sh')
        self.write(self.source / 'agent_reach/guide.md', '# Guide')
        files = deploy.native_files(self.source)
        self.assertNotIn('agent_reach/temp.bak', files)
        self.assertNotIn('agent_reach/temp.tmp', files)
        self.assertNotIn('agent_reach/temp.swp', files)
        self.assertNotIn('agent_reach/temp.py~', files)
        self.assertIn('agent_reach/valid.sh', files)
        self.assertIn('agent_reach/guide.md', files)
        self.assertIn('agent_reach/doctor.py', files)

    def test_staging_changes_only_explicit_stage_and_preserves_other_pins(self):
        before = self.snapshot()
        destination = Path(self.temp.name) / 'stage'
        result = deploy.stage_wheel(self.center, destination, self.source)
        self.assertEqual(result['state'], 'staged')
        self.assertEqual(before, self.snapshot())
        staged_lock = (destination / 'requirements.lock').read_text()
        self.assertEqual(self.lock_text[self.lock_text.index('feedparser=='):],
                         staged_lock[staged_lock.index('feedparser=='):])
        self.assertEqual(result['sha256'], deploy.sha(Path(result['wheel']).read_bytes()))
        self.assertIn('--hash=sha256:' + result['sha256'], staged_lock)
        with self.assertRaises(deploy.DeployError):
            deploy.stage_wheel(self.center, self.wheel.parent, self.source)

    def test_apply_check_drift_and_exact_rollback_preserve_commands(self):
        original = self.snapshot()
        path = self.center / 'skills/agent-reach/SKILL.md'
        path.chmod(0o640)
        original_mode = path.stat().st_mode & 0o777
        result = deploy.apply(self.center, self.source, installer=self.fake_install)
        self.assertEqual(result['state'], 'applied')
        self.assertEqual('same', deploy.check(self.center, self.source)['state'])
        self.assertEqual(1, len(self.install_calls))
        for relative in ('bin/agent-reach', 'bin/cap-platform', 'config/mcp.yaml', 'web-tools/package-lock.json'):
            self.assertEqual(original[relative], (self.center / relative).read_bytes())
        self.assertEqual(path.stat().st_mode & 0o777, original_mode)
        self.write(self.source / 'agent_reach/doctor.py', 'READY = "changed_source"\n')
        self.assertEqual('drift', deploy.check(self.center, self.source)['state'])
        preview = deploy.rollback(self.center, result['backup'], execute=False, installer=self.fake_install)
        self.assertEqual('rollback_preview', preview['state'])
        self.assertEqual(1, len(self.install_calls))
        deploy.rollback(self.center, result['backup'], installer=self.fake_install)
        for relative, data in original.items():
            self.assertEqual(data, (self.center / relative).read_bytes(), relative)
        self.assertEqual(2, len(self.install_calls))
        self.assertEqual(path.stat().st_mode & 0o777, original_mode)
        self.assertFalse((self.center / deploy.STATE).exists())

    def test_native_reapply_repairs_installed_package_drift(self):
        deploy.apply(self.center, self.source, installer=self.fake_install)
        self.write(self.center / 'web-tools/python/lib/python3.12/site-packages/agent_reach/doctor.py', 'tampered\n')
        result = deploy.apply(self.center, self.source, installer=self.fake_install)
        self.assertEqual('applied', result['state'])
        self.assertEqual('same', deploy.check(self.center, self.source)['state'])
        self.assertEqual(2, len(self.install_calls))

    def test_actual_installed_package_edit_is_drift(self):
        deploy.apply(self.center, self.source, installer=self.fake_install)
        self.write(self.center / 'web-tools/python/lib/python3.12/site-packages/agent_reach/doctor.py', 'tampered\n')
        self.assertEqual('drift', deploy.check(self.center, self.source)['state'])

    def test_lock_hash_corruption_fails_before_apply(self):
        self.wheel.write_bytes(b'wrong wheel')
        before = self.snapshot()
        with self.assertRaisesRegex(deploy.DeployError, 'hash disagree'):
            deploy.apply(self.center, self.source, installer=self.fake_install)
        self.assertEqual([], self.install_calls)
        self.assertFalse((self.center / deploy.STATE).exists())
        self.assertEqual(before[self.wheel.relative_to(self.center).as_posix()], self.wheel.read_bytes())

    def test_failed_install_restores_all_prior_bytes_and_old_wheel(self):
        before = self.snapshot()
        calls = []
        def fail_once(center, wheel):
            calls.append(deploy.sha(Path(wheel).read_bytes()))
            if len(calls) == 1:
                raise deploy.DeployError('injected installation failure')
        with self.assertRaisesRegex(deploy.DeployError, 'previous files and native wheel restored'):
            deploy.apply(self.center, self.source, installer=fail_once)
        self.assertEqual(2, len(calls))
        self.assertEqual(deploy.sha(before[self.wheel.relative_to(self.center).as_posix()]), calls[-1])
        for relative, data in before.items():
            self.assertEqual(data, (self.center / relative).read_bytes())

    def test_rollback_rejects_traversal_before_any_write(self):
        result = deploy.apply(self.center, self.source, native=False)
        meta_path = Path(result['backup']) / 'metadata.json'
        meta = json.loads(meta_path.read_text())
        meta['files'][0]['path'] = 'skills/agent-reach/../../private.md'
        meta_path.write_text(json.dumps(meta))
        before = self.snapshot()
        with self.assertRaises(deploy.DeployError):
            deploy.rollback(self.center, result['backup'])
        self.assertEqual(before, self.snapshot())

    def test_rollback_rejects_modified_backup_and_post_deploy_drift(self):
        result = deploy.apply(self.center, self.source, native=False)
        backup = Path(result['backup'])
        saved = backup / 'files/web-tools/platforms/platforms.py'
        saved.write_text('tampered backup')
        before = self.snapshot()
        with self.assertRaisesRegex(deploy.DeployError, 'hash mismatch'):
            deploy.rollback(self.center, backup)
        self.assertEqual(before, self.snapshot())
        self.write(saved, 'print("old")\n')
        self.write(self.center / 'web-tools/platforms/platforms.py', 'user edit')
        before = self.snapshot()
        with self.assertRaisesRegex(deploy.DeployError, 'changed after deployment'):
            deploy.rollback(self.center, backup)
        self.assertEqual(before, self.snapshot())

    def test_retry_interrupted_rollback_accepts_restored_files(self):
        original = self.snapshot()
        backup = Path(deploy.apply(self.center, self.source, native=False)['backup'])
        restored = self.center / 'web-tools/platforms/platforms.py'
        restored.write_bytes(original['web-tools/platforms/platforms.py'])
        deploy.rollback(self.center, backup)
        deploy.rollback(self.center, backup)
        for name, data in original.items():
            self.assertEqual((self.center / name).read_bytes(), data)
        self.assertFalse((self.center / deploy.STATE).exists())

    def test_failed_native_install_preserves_intervening_user_edit(self):
        target = self.center / 'web-tools/platforms/platforms.py'

        def failed_install(center, wheel):
            target.write_bytes(b'user edit during install')
            raise RuntimeError('install interrupted')

        with self.assertRaisesRegex(deploy.DeployError, 'recovery required'):
            deploy.apply(self.center, self.source, installer=failed_install)
        self.assertEqual(target.read_bytes(), b'user edit during install')

    def test_symlink_target_and_outside_backup_are_refused(self):
        target = self.source / 'agent_reach/skill/references'
        self.write(target / 'usage.md', 'fixture')
        self.directory_link(self.center / 'skills/agent-reach/references', target)
        with self.assertRaisesRegex(deploy.DeployError, 'Symlink'):
            deploy.plan(self.center, self.source)
        with self.assertRaises(deploy.DeployError):
            deploy.rollback(self.center, Path(self.temp.name) / 'outside')

    def test_native_install_command_forbids_dependency_resolution_and_network(self):
        captured = []
        def runner(command, **kwargs):
            captured.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, '', '')
        with patch.object(deploy.shutil, 'which', return_value='/known/uv'):
            deploy.install(self.center, self.wheel, runner=runner)
        command, kwargs = captured[0]
        self.assertIn('--no-deps', command)
        self.assertIn('--no-index', command)
        self.assertIn('--reinstall', command)
        self.assertEqual('1', kwargs['env']['UV_OFFLINE'])

    def test_local_inventory_uses_pinned_versions_without_process_or_network(self):
        with patch.object(subprocess, 'run', side_effect=AssertionError('process')), \
             patch.object(maintain.urllib.request, 'urlopen', side_effect=AssertionError('network')):
            report = maintain.inventory(self.center)
        self.assertEqual('1.5.0', report['pinned_versions']['agent-reach'])
        self.assertEqual('2026.07.04', report['pinned_versions']['yt-dlp'])
        self.assertEqual('0.14.1', report['pinned_versions']['mcporter'])
        self.assertEqual('not_tested', report['commands']['agent-reach']['retrieval'])
        self.assertTrue(report['commands']['mcporter']['present'])
        self.assertEqual(Path(report['commands']['mcporter']['path']), self.center / 'bin/mcporter')
        self.assertNotIn('cap-mcporter', report['commands'])

    def test_client_inventory_flags_copies_endpoint_drift_and_disabled_without_secrets(self):
        skill = self.home / '.agents/skills/agent-reach'
        skill.parent.mkdir(parents=True)
        self.directory_link(skill, self.center / 'skills/agent-reach')
        self.write(self.home / '.claude/skills/agent-reach/SKILL.md', 'stale client copy')
        # Cursor standalone replica (mode: copy, not symlink)
        cursor_skill = self.home / '.cursor/skills/agent-reach'
        self.write(cursor_skill / 'SKILL.md', 'old shared search\n')
        self.write(self.home / '.codex/config.toml',
                   '[mcp_servers.exa]\nurl="https://mcp.exa.ai/mcp"\nenabled=false\napi_key="do-not-print"\n')
        self.write(self.home / '.claude.json', json.dumps({'mcpServers': {
            'exa': {'url': 'https://wrong.example/mcp?token=do-not-print'},
            'private-other': {'url': 'https://secret.example/do-not-print'}}}))
        self.write(self.center / 'web-tools/mcporter.json', json.dumps({'mcpServers': {
            'exa': {'baseUrl': 'https://mcp.exa.ai/mcp'}}}))
        self.write(self.home / '.gemini/config/mcp_config.json', json.dumps({'mcpServers': {
            'exa': {'serverUrl': 'https://mcp.exa.ai/mcp'}}}))
        self.write(self.center / 'config/mcp.yaml',
                   'servers:\n  exa:\n    url: https://mcp.exa.ai/mcp\n    targets: [claude, codex, antigravity]\n')
        report = maintain.clients(self.center, self.home)
        skills = {row['client']: row['state'] for row in report['skills']}
        self.assertEqual('same', skills['codex'])
        self.assertEqual('drift', skills['claude'])
        self.assertEqual('same', skills['cursor'])
        cursor_entry = next(r for r in report['skills'] if r['client'] == 'cursor')
        self.assertFalse(cursor_entry['symlink'])
        mcp = {row['client']: row for row in report['mcp']}
        self.assertEqual('disabled', mcp['codex']['entries'][0]['state'])
        self.assertEqual('drift', mcp['claude']['entries'][0]['state'])
        self.assertEqual('same', mcp['mcporter']['entries'][0]['state'])
        self.assertEqual('same', mcp['antigravity']['entries'][0]['state'])
        self.assertNotIn('do-not-print', json.dumps(report))
        self.assertNotIn('secret.example', json.dumps(report))

    def test_endpoint_compatibility_url_baseUrl_serverUrl(self):
        self.assertEqual(('http', 'https://mcp.exa.ai/mcp'),
                         maintain._endpoint({'url': 'https://mcp.exa.ai/mcp'}))
        self.assertEqual(('http', 'https://mcp.exa.ai/mcp'),
                         maintain._endpoint({'baseUrl': 'https://mcp.exa.ai/mcp/'}))
        self.assertEqual(('http', 'https://mcp.exa.ai/mcp'),
                         maintain._endpoint({'serverUrl': 'https://mcp.exa.ai/mcp'}))
        self.assertIsNone(maintain._endpoint({'serverUrl': 'http://insecure.example'}))
        self.assertIsNone(maintain._endpoint({'serverUrl': 'https://user:pass@example.com'}))
        self.assertEqual(('stdio', 'cmd', ('arg1',)),
                         maintain._endpoint({'command': 'cmd', 'args': ['arg1']}))

    def test_client_inventory_reads_dsh_js_tag_inertly_and_reports_invalid_configs(self):
        self.write(self.center / 'config/mcp-extra-targets.json', '{"dsh":["exa"],"mcporter":["exa"]}')
        self.write(self.home / '.dsh/cordis.patch.yml', '- insert:\n  - config:\n      serverName: exa\n      url: https://mcp.exa.ai/mcp\n      workspaceRoot: !!js process.cwd()\n')
        self.write(self.center / 'web-tools/mcporter.json', 'invalid private-secret configuration')
        report = maintain.clients(self.center, self.home)
        mcp = {row['client']: row for row in report['mcp']}
        self.assertEqual('same', mcp['dsh']['entries'][0]['state'])
        self.assertEqual('invalid_config', mcp['mcporter']['state'])
        self.assertNotIn('private-secret', json.dumps(report))

    def test_official_checker_compares_pins_and_retains_failures(self):
        calls = []
        def fetch(url, timeout):
            calls.append(url)
            if 'github.com' in url:
                return {'tag_name': 'v1.5.0', 'published_at': '2026-09-01T00:00:00Z'}
            if 'yt-dlp' in url:
                return {'info': {'version': '2026.08.01'}}
            if 'mcporter' in url:
                return {'name': 'mcporter', 'version': '0.13.0'}
            raise urllib.error.HTTPError(url, 429, 'rate limit private detail', {}, None)
        report = maintain.check_updates(self.center, fetch=fetch)
        rows = {row['package']: row for row in report['updates']}
        self.assertEqual('current', rows['agent-reach']['state'])
        self.assertEqual('update_available', rows['yt-dlp']['state'])
        self.assertEqual('local_ahead', rows['mcporter']['state'])
        self.assertEqual('rate_limited', rows['feedparser']['state'])
        self.assertNotIn('private detail', json.dumps(report))
        self.assertFalse(report['auto_upgrade'])
        self.assertNotIn('https://pypi.org/pypi/agent-reach/json', calls)

    def test_update_checker_budget_invalid_versions_and_unknown_packages(self):
        calls = []
        def fetch(url, timeout):
            calls.append(url)
            return {'tag_name': 'dev-build'}
        row = maintain.check_updates(self.center, packages=['agent-reach'], fetch=fetch)['updates'][0]
        self.assertEqual('unknown_version', row['state'])
        report = maintain.check_updates(self.center, fetch=fetch, budget=0)
        self.assertTrue(all(row['state'] == 'check_failed' for row in report['updates']))
        self.assertEqual(1, len(calls))
        with self.assertRaises(ValueError):
            maintain.check_updates(self.center, packages=['unapproved'])
        with self.assertRaises(ValueError):
            maintain.fetch_official('http://127.0.0.1/admin')

    def test_inert_yaml_parsing_and_client_error_resilience(self):
        # Directly test load with various JS / custom tags
        temp_yaml = self.home / 'test_inert.yaml'
        self.write(temp_yaml, 'cwd: !!js process.cwd()\nfn: !!js/function () => 1\ntag: !custom [1, 2]\n')
        doc = maintain.load(temp_yaml)
        self.assertEqual('process.cwd()', doc.get('cwd'))
        self.assertEqual('() => 1', doc.get('fn'))
        self.assertEqual([1, 2], doc.get('tag'))

        # Per-client error handling resilience: skillshare corrupt, one mcp client corrupt
        self.write(self.home / '.config/skillshare/config.yaml', ': [invalid yaml syntax')
        self.write(self.home / '.claude.json', '{invalid json}')
        self.write(self.center / 'config/mcp-extra-targets.json', '{"dsh":["exa"],"claude":["exa"]}')
        self.write(self.home / '.dsh/cordis.patch.yml', '- insert:\n  - config:\n      serverName: exa\n      url: https://mcp.exa.ai/mcp\n      workspaceRoot: !!js process.cwd()\n')
        report = maintain.clients(self.center, self.home)
        self.assertIn('skills', report)
        self.assertIn('mcp', report)
        mcp_map = {row['client']: row for row in report['mcp']}
        self.assertEqual('invalid_config', mcp_map['claude']['state'])
        self.assertEqual('same', mcp_map['dsh']['entries'][0]['state'])


if __name__ == '__main__':
    unittest.main()
