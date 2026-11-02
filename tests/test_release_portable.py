"""Release consistency and application-only update/rollback on disposable fixtures."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('release_portable', ROOT / 'scripts/release_portable.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def record(name, data):
    return {'path': name, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='release fixture ')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.bundle = self.base / 'release'
        self.app = self.bundle / 'app'
        self.target = self.base / 'Личная копия'
        (self.target / 'state').mkdir(parents=True)
        self.info = {'schema': 1, 'release_id': '2026.10.23.1', 'source_commit': 'a' * 40}
        for name in release.pack.APP_FILES:
            self.write(self.app, name, b'new code: ' + name.encode())
            self.write(self.target, name, b'old code: ' + name.encode())
        pe = bytearray(134)
        pe[:2] = b'MZ'
        pe[60:64] = (128).to_bytes(4, 'little')
        pe[128:] = b'PE\0\0\x64\x86'
        self.write(self.app, 'Launcher.exe', pe)
        self.old_launcher = b'old launcher'
        self.write(self.target, 'Launcher.exe', self.old_launcher)
        self.write(self.app, 'release-info.json', json.dumps(self.info).encode())
        records = []
        for name in release.REQUIRED_RUNTIME:
            data = name.encode()
            self.write(self.app, name, data)
            records.append(record(name, data))
        self.write(self.app, release.pack.COMPONENT_FILES[0], json.dumps({'schema': 1, 'files': records}).encode())
        with zipfile.ZipFile(self.app / release.pack.COMPONENT_FILES[1], 'w') as archive:
            for row in records:
                archive.writestr(row['path'], (self.app / row['path']).read_bytes())
        self.write(self.bundle, 'Setup.exe', pe)
        self.manifest = {'schema': 1, 'release_id': self.info['release_id'], 'source_commit': self.info['source_commit'],
                         'created_utc': '2026-10-23T00:00:00+00:00', 'common_files': release.common_records(self.app),
                         'artifacts': {'Setup.exe': record('Setup.exe', bytes(pe))},
                         'master': {'work_sha256': 'b' * 64, 'vars_sha256': 'c' * 64}, 'manual_acceptance': None}
        self.save_manifest()
        self.protected = ('images/workvm-empty.qcow2', 'state/workvm-vars.fd', 'profiles/profiles.json',
                          'config/runtime.json', 'config/windows.json', 'config/viewer.json', 'config/files.json',
                          'gateway/packages/current.json')
        for name in self.protected:
            self.write(self.target, name, b'KEEP PRIVATE: ' + name.encode())
        self.before = {name: (self.target / name).read_bytes() for name in self.protected}
        guard = mock.patch.object(release, 'project_processes', return_value={})
        guard.start()
        self.addCleanup(guard.stop)

    @staticmethod
    def write(root, name, data):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def save_manifest(self):
        self.write(self.bundle, 'RELEASE.json', json.dumps(self.manifest).encode())

    def recovery_fixture(self, schema, phase):
        transaction = self.target / 'state' / ('app-update-' + 'a' * 32)
        rows = []
        for index, name in enumerate(('Launcher.exe', 'scripts/portable_app.py')):
            old = (self.target / name).read_bytes()
            new = b'replacement ' + name.encode()
            self.write(transaction / 'old', name, old)
            self.write(transaction / 'new', name, new)
            staged = transaction / 'new' / name
            owned = release.identity(staged)
            installed = phase == 'installed' or (phase == 'rollback' and index == 1)
            if installed:
                os.replace(staged, self.target / name)
            restored = phase == 'rollback' and index == 0
            if restored:
                staged.unlink()
            rows.append(dict(path=name, old=record(name, old), new=record(name, new),
                             new_id=owned, phase='installed' if installed else 'restored' if restored else 'pending'))
        journal = dict(schema=schema, target=str(self.target), target_id=release.identity(self.target),
                       transaction=transaction.name, files=rows, phase='prepared')
        if schema == 1:
            journal.pop('target_id')
        release.atomic_json(self.target / release.JOURNAL, journal)
        return journal

    def test_recovery_after_portable_directory_move(self):
        original = self.target
        for schema in (1, 2):
            for phase in ('pending', 'installed', 'rollback'):
                with self.subTest(schema=schema, phase=phase):
                    self.target = original
                    self.recovery_fixture(schema, phase)
                    moved = self.base / 'renamed portable'
                    self.target.rename(moved)
                    self.target = moved
                    try:
                        release.rollback_update(moved)
                        self.assertEqual((moved / 'Launcher.exe').read_bytes(), self.old_launcher)
                        self.assertEqual((moved / 'scripts/portable_app.py').read_bytes(), b'old code: scripts/portable_app.py')
                        self.assertFalse((moved / release.JOURNAL).exists())
                    finally:
                        moved.rename(original)
        self.target = original

    def test_new_journal_records_directory_identity(self):
        result = release.apply_update(self.bundle, self.target)
        journal = release.read_json(Path(result['backup']) / 'journal.json')
        self.assertEqual(journal['schema'], 2)
        self.assertEqual(journal['target_id'], release.identity(self.target))

    def test_cleanup_download_accepts_short_and_legacy_work_names(self):
        for name in ('u-' + 'a' * 16, 'app-updater-' + 'b' * 32):
            archive = self.target/'state'/name/'app.zip'
            data = b'verified download'
            self.write(archive.parent, archive.name, data)
            sha = hashlib.sha256(data).hexdigest()
            self.write(archive.parent, 'download.json', json.dumps(
                {'schema': 1, 'release_id': self.info['release_id'], 'sha256': sha}).encode())
            release.cleanup_download(self.target, archive, sha, self.info['release_id'])
            self.assertFalse(archive.parent.exists())

    def test_cleanup_download_preserves_invalid_work_name(self):
        name = 'u-' + 'a' * 17
        archive = self.target/'state'/name/'app.zip'
        self.write(archive.parent, archive.name, b'foreign')
        release.cleanup_download(self.target, archive, 'b' * 64, self.info['release_id'])
        self.assertEqual(archive.read_bytes(), b'foreign')

    def test_path_preflight_accounts_for_python_atomic_gateway_manifest(self):
        target = Path(self.base.anchor)/('r' * (103 - len(self.base.anchor)))
        self.assertEqual(len(str(target)), 103)
        with mock.patch.object(release, 'long_paths_enabled', return_value=False):
            release.check_update_paths(target, ['Launcher.exe'])
            with self.assertRaisesRegex(ValueError, 'ближе к корню'):
                release.check_update_paths(target, ['scripts/' + 'f' * 140 + '.py'])
            with self.assertRaisesRegex(ValueError, 'ближе к корню'):
                release.check_update_paths(target, ['Launcher.exe'], 'v' * 64)
        self.assertFalse(target.exists())

    def test_path_refusal_does_not_create_transaction_or_change_target(self):
        before = {str(path.relative_to(self.target)): path.read_bytes() for path in self.target.rglob('*') if path.is_file()}
        state_before = set((self.target/'state').iterdir())
        with mock.patch.object(release, 'check_update_paths', side_effect=ValueError('Папку ближе к корню')):
            with self.assertRaisesRegex(ValueError, 'ближе к корню'):
                release.apply_update(self.bundle, self.target)
        self.assertEqual(before, {str(path.relative_to(self.target)): path.read_bytes() for path in self.target.rglob('*') if path.is_file()})
        self.assertEqual(set((self.target/'state').iterdir()), state_before)

    def test_external_complete_runner_recovers_moved_legacy_without_using_installed_scripts(self):
        journal = self.recovery_fixture(1, 'installed')
        saved = self.target / 'state' / ('app-updater-' + 'b' * 32)
        self.write(saved, 'scripts/release_portable.py', b'raise RuntimeError("saved old tools must remain unused")')
        self.write(self.target, 'scripts/release_portable.py', b'raise RuntimeError("partially updated installation must remain unused")')
        self.write(self.target, 'state/update-recovery.json', json.dumps({'work': str(saved)}).encode())
        original_marker = (self.target / 'state/update-recovery.json').read_bytes()
        moved = self.base / 'moved portable'
        self.target.rename(moved)
        self.target = moved
        tools = self.base / 'complete new tools'
        shutil.copytree(ROOT / 'runtime/python-3.12.14', tools / 'py')
        for name in release.pack.APP_FILES:
            self.write(tools, name, (ROOT / name).read_bytes())
        result = subprocess.run([str(tools / 'py/python.exe'), '-X', 'utf8', '-I', '-B',
            str(tools / 'scripts/release_portable.py'), 'rollback', '--target', str(moved)],
            cwd=tools, capture_output=True, timeout=45)
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode('utf-8', errors='replace'))
        self.assertTrue(json.loads(result.stdout)['rolled_back'])
        self.assertEqual((moved / 'Launcher.exe').read_bytes(), self.old_launcher)
        self.assertEqual((moved / 'scripts/portable_app.py').read_bytes(), b'old code: scripts/portable_app.py')
        self.assertFalse((moved / release.JOURNAL).exists())
        self.assertEqual((moved / 'state/update-recovery.json').read_bytes(), original_marker)
        self.assertIn(b'saved old tools must remain unused', (moved / 'state' / saved.name / 'scripts/release_portable.py').read_bytes())
        self.unchanged_private()

    def test_recovery_rejects_different_directory_identity(self):
        journal = self.recovery_fixture(2, 'installed')
        journal['target_id']['file_id'] += 1
        release.atomic_json(self.target / release.JOURNAL, journal)
        with self.assertRaises(ValueError):
            release.rollback_update(self.target)
        self.assertNotEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)

    def test_moved_legacy_requires_identity_anchor_before_replacing_files(self):
        journal = self.recovery_fixture(1, 'installed')
        journal['target'] = str(self.base / 'former location')
        for row in journal['files']:
            row['new_id']['file_id'] += 123
        release.atomic_json(self.target / release.JOURNAL, journal)
        with self.assertRaises(ValueError):
            release.rollback_update(self.target)

    def test_moved_legacy_validates_all_backups_before_replacing_files(self):
        journal = self.recovery_fixture(1, 'installed')
        journal['target'] = str(self.base / 'former location')
        backup = self.target / 'state' / journal['transaction'] / 'old/Launcher.exe'
        backup.write_bytes(b'corrupt backup')
        release.atomic_json(self.target / release.JOURNAL, journal)
        before = (self.target / 'scripts/portable_app.py').read_bytes()
        with self.assertRaises(ValueError):
            release.rollback_update(self.target)
        self.assertEqual((self.target / 'scripts/portable_app.py').read_bytes(), before)

    def test_moved_legacy_already_restored_finishes_without_rewriting_files(self):
        journal = self.recovery_fixture(1, 'pending')
        journal['target'] = str(self.base / 'former location')
        for row in journal['files']:
            row['phase'] = 'installed'
            row['new_id']['file_id'] += 123
        release.atomic_json(self.target / release.JOURNAL, journal)
        before = release.identity(self.target / 'Launcher.exe')
        with mock.patch.object(release, 'copy_record', side_effect=AssertionError('Already restored file rewritten')):
            release.rollback_update(self.target)
        self.assertEqual(release.identity(self.target / 'Launcher.exe'), before)

    def test_recovery_rejects_unsafe_transaction_and_file_paths(self):
        journal = self.recovery_fixture(2, 'installed')
        for changed in (dict(journal, transaction='../outside'),
                        dict(journal, files=[dict(journal['files'][0], path='../Launcher.exe')])):
            release.atomic_json(self.target / release.JOURNAL, changed)
            with self.assertRaises(ValueError):
                release.rollback_update(self.target)

    def gateway_fixture(self):
        from test_gateway_package import GatewayPackageTests
        fixture = GatewayPackageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (self.target / 'gateway/packages/current.json').unlink()
        archive, digest = fixture.archive('v1')
        release.pack.gateway_package.install_package(self.target, archive, digest)
        self.write(self.app, release.pack.GATEWAY_RECOVERY[0], json.dumps(dict(schema=1, file='gateway-recovery.zip', sha256=digest)).encode())
        self.write(self.app, release.pack.GATEWAY_RECOVERY[1], archive.read_bytes())
        return fixture

    def test_same_gateway_does_not_generate_disk_or_require_staging_space(self):
        self.gateway_fixture()
        generated = self.base / 'generated'
        generated.mkdir()
        with mock.patch.object(release.shutil, 'disk_usage', return_value=mock.Mock(free=0)):
            self.assertEqual(release.stage_gateway(self.app, self.target, generated), [])
        self.assertEqual(list(generated.iterdir()), [])

    def test_switch_to_existing_gateway_without_extracting_a_disk(self):
        fixture = self.gateway_fixture()
        archive, digest = fixture.archive('v2')
        release.pack.gateway_package.install_package(self.target, archive, digest)
        self.write(self.app, release.pack.GATEWAY_RECOVERY[0], json.dumps(
            dict(schema=1, file='gateway-recovery.zip', sha256=digest)).encode())
        self.write(self.app, release.pack.GATEWAY_RECOVERY[1], archive.read_bytes())
        pointer = self.target / 'gateway/packages/current.json'
        for previous in ('v1', None):
            with self.subTest(previous=previous):
                if previous:
                    release.atomic_json(pointer, dict(schema=1, current=previous, previous=None))
                else:
                    pointer.unlink()
                generated = self.base / ('generated-' + str(previous))
                generated.mkdir()
                with mock.patch.object(release.shutil, 'disk_usage', return_value=mock.Mock(free=0)):
                    rows = release.stage_gateway(self.app, self.target, generated)
                self.assertEqual({row['path'] for row in rows},
                                 {'gateway/packages/current.json', 'gateway/packages/update.json'})
                self.assertEqual(release.read_json(generated / 'gateway/packages/current.json'),
                                 dict(schema=1, current='v2', previous=previous))
                self.assertEqual(list(generated.rglob('*.qcow2')), [])

    def test_existing_gateway_and_archive_still_receive_full_validation(self):
        fixture = self.gateway_fixture()
        generated = self.base / 'generated'
        generated.mkdir()
        disk = self.target / 'gateway/packages/releases/v1/gateway.qcow2'
        good = disk.read_bytes()
        disk.write_bytes(good[:-1] + b'x')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            release.stage_gateway(self.app, self.target, generated)
        disk.write_bytes(good)
        archive, digest = fixture.archive('v1', changes={'sha256': '0' * 64})
        self.write(self.app, release.pack.GATEWAY_RECOVERY[0], json.dumps(dict(schema=1, file='gateway-recovery.zip', sha256=digest)).encode())
        self.write(self.app, release.pack.GATEWAY_RECOVERY[1], archive.read_bytes())
        with self.assertRaises(ValueError):
            release.stage_gateway(self.app, self.target, generated)
        self.assertEqual(list(generated.iterdir()), [])

    def test_same_gateway_rejects_bad_archive_structure_checksum_and_disk(self):
        fixture = self.gateway_fixture()
        generated = self.base / 'generated'
        generated.mkdir()
        good = (self.target / 'gateway/packages/releases/v1/gateway.qcow2').read_bytes()
        for damage in ('structure', 'checksum', 'disk'):
            with self.subTest(damage=damage):
                archive, digest = fixture.archive('v1', extra='unexpected' if damage == 'structure' else None,
                    disk=good[:-1] + b'x' if damage == 'disk' else good,
                    changes={'sha256': hashlib.sha256(good).hexdigest()})
                self.write(self.app, release.pack.GATEWAY_RECOVERY[0], json.dumps(dict(schema=1,
                    file='gateway-recovery.zip', sha256='0' * 64 if damage == 'checksum' else digest)).encode())
                self.write(self.app, release.pack.GATEWAY_RECOVERY[1], archive.read_bytes())
                with self.assertRaises(ValueError):
                    release.stage_gateway(self.app, self.target, generated)
                self.assertEqual(list(generated.iterdir()), [])

    def unchanged_private(self):
        self.assertEqual({name: (self.target / name).read_bytes() for name in self.protected}, self.before)

    def test_update_preserves_initial_check_for_fresh_and_legacy_extractions(self):
        from test_pack_existing_runtime import PackagingTests
        import package_integrity
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                fixture = PackagingTests()
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                archive, manifest = fixture.archive(mode='public')
                extracted = fixture.root / 'unpacked'
                with zipfile.ZipFile(archive) as payload:
                    payload.extractall(extracted)
                target = extracted / 'Pocket-Windows'
                if legacy:
                    new = {'scripts/package_integrity.py', 'scripts/pack_existing_runtime.py'}
                    manifest['files'] = [row for row in manifest['files'] if row['path'] not in new]
                    for name in new:
                        (target / name).unlink()
                    raw = json.dumps(manifest).encode()
                    (target / 'MANIFEST.json').write_bytes(raw)
                    sums = ''.join(row['sha256'] + '  ' + row['path'] + '\n' for row in manifest['files'])
                    (target / 'MANIFEST.sha256').write_bytes((sums + hashlib.sha256(raw).hexdigest() + '  MANIFEST.json\n').encode())
                    (target / 'images/workvm-empty.qcow2').write_bytes(b'Windows changed during ordinary use')
                release.apply_update(self.bundle, target)
                result = package_integrity.verify_initial(target)
                self.assertTrue(result['ok'])
                self.assertEqual(result['code'], 'legacy' if legacy else 'cached')

    def test_update_keeps_explicit_legacy_policy_when_old_copy_has_no_manifest(self):
        import package_integrity
        self.info['release_id'] = '2026.10.23.2'
        self.write(self.app, 'release-info.json', json.dumps(self.info).encode())
        self.manifest['release_id'] = self.info['release_id']
        self.manifest['common_files'] = release.common_records(self.app)
        self.save_manifest()
        release.apply_update(self.bundle, self.target)
        marker = self.target / 'state/package-legacy-format.json'
        self.assertTrue(marker.is_file())
        self.assertEqual(json.loads(marker.read_bytes()), {'schema': 1, 'legacy_format': True})
        self.assertEqual(package_integrity.verify_initial(self.target)['code'], 'legacy')
        self.unchanged_private()

    def test_prepare_compiles_only_launcher_and_creates_no_setup(self):
        for name in release.pack.FILE_COMPONENT_FILES:
            self.write(self.app, name, b'file component fixture')
        for name in release.pack.GATEWAY_RECOVERY:
            self.write(self.app, name, b'recovery fixture')
        engine_hash = hashlib.sha256((self.app / release.REQUIRED_RUNTIME[1]).read_bytes()).hexdigest()
        for name in ('portable_app.py', 'control_guest_install.py', 'reference_vm.py', 'patch_qemu_engine.py'):
            self.write(self.app, 'scripts/' + name, ('ENGINE_SHA256 = ' + repr(engine_hash)).encode())
        rows = json.loads((self.app / release.pack.COMPONENT_FILES[0]).read_bytes())['files']
        output = self.base / 'prepared'
        commands = []
        def build(args, source, log):
            commands.append([str(value) for value in args])
            self.write(output, 'app/Launcher.exe', (self.app / 'Launcher.exe').read_bytes())
        with mock.patch.object(release, 'source_commit', return_value=self.info['source_commit']), \
                mock.patch.object(release, 'validate_build_inputs'), \
                mock.patch('update_toolkit.validate_host_build'), \
                mock.patch.object(release, 'master_files'), \
                mock.patch.object(release.bundle, 'inventory', return_value={'files': rows}), \
                mock.patch.object(release, 'run_logged', side_effect=build):
            manifest = release.prepare_release(self.app, output, self.base / 'master', self.info['release_id'])
        self.assertEqual(len(commands), 1)
        self.assertIn('Build-Launcher.ps1', ' '.join(commands[0]))
        self.assertNotIn('Build-Setup.ps1', ' '.join(commands[0]))
        self.assertFalse((output / 'Setup.exe').exists())
        self.assertEqual(manifest['artifacts'], {})

    def test_launcher_only_release_does_not_require_setup(self):
        (self.bundle / 'Setup.exe').unlink()
        self.manifest['artifacts'] = {}
        self.save_manifest()
        self.assertEqual(release.verify_release(self.bundle)['release_id'], self.info['release_id'])
        release.apply_update(self.bundle, self.target)
        self.unchanged_private()

    def test_versioned_zip_is_verified_and_tampering_is_rejected(self):
        name = 'Pocket-Windows-' + self.info['release_id'] + '.zip'
        data = b'archive fixture'
        self.write(self.bundle, name, data)
        self.manifest['artifacts'] = {name: record(name, data)}
        self.save_manifest()
        release.verify_release(self.bundle)
        self.write(self.bundle, name, b'tampered')
        with self.assertRaises(ValueError):
            release.verify_release(self.bundle)

    def test_update_installs_exact_release_and_preserves_private_data(self):
        result = release.apply_update(self.bundle, self.target)
        self.assertEqual(result['release_id'], self.info['release_id'])
        for row in self.manifest['common_files']:
            self.assertEqual((self.target / row['path']).read_bytes(), (self.app / row['path']).read_bytes())
        self.assertFalse((self.target / release.JOURNAL).exists())
        self.assertEqual((Path(result['backup']) / 'old/Launcher.exe').read_bytes(), self.old_launcher)
        self.unchanged_private()

    def next_release(self):
        """A second release in which only one application file and the version differ."""
        old_manifest = self.base / 'old-RELEASE.json'
        old_manifest.write_bytes((self.bundle / 'RELEASE.json').read_bytes())
        release.apply_update(self.bundle, self.target)
        self.info = dict(self.info, release_id='2026.10.23.2')
        self.write(self.app, 'release-info.json', json.dumps(self.info).encode())
        self.write(self.app, release.pack.APP_FILES[0], b'newer code')
        self.manifest.update(release_id=self.info['release_id'], common_files=release.common_records(self.app))
        self.save_manifest()
        return old_manifest

    def test_new_public_config_defers_resources_to_the_recipient_host(self):
        master = self.base / 'master'
        master.mkdir()
        rows = []
        for name in ('candidate.qcow2', 'vars.fd'):
            self.write(master, name, b'fixture master')
            rows.append(release.file_record(master / name, name))
        def observe(*args):
            settings = json.loads((self.bundle / 'public/config/runtime.json').read_text())
            self.assertTrue({'work_memory_mib', 'gateway_memory_mib', 'vcpus'}.isdisjoint(settings))
            self.assertEqual(settings['lan_port'], 31861)
            raise RuntimeError('public config observed before archiving')
        with mock.patch.object(release, 'source_commit', return_value=self.info['source_commit']), \
                mock.patch.object(release, 'master_files', return_value=rows), \
                mock.patch.object(release.shutil, 'disk_usage', return_value=mock.Mock(free=20 * 1024**3)), \
                mock.patch('portable_app.repair_gateway', return_value={'ok': True}), \
                mock.patch.object(release, 'run_logged', side_effect=observe), \
                self.assertRaisesRegex(RuntimeError, 'public config observed'):
            release.package_release(self.bundle, ROOT, master)
        self.assertEqual((self.target / 'config/runtime.json').read_bytes(), self.before['config/runtime.json'])

    def test_light_package_ships_only_changed_files_and_installs(self):
        result = release.package_app(self.bundle, self.next_release())
        self.assertGreater(result['omitted'], 0)
        with zipfile.ZipFile(result['package']) as archive:
            names = set(archive.namelist())
        self.assertIn('app/' + release.pack.APP_FILES[0], names)
        self.assertIn('app/release-info.json', names)
        self.assertNotIn('app/' + release.pack.APP_FILES[1], names)
        installed = release.install_app(result['package'], result['sha256'], self.target)
        self.assertEqual(installed['release_id'], '2026.10.23.2')
        self.assertEqual((self.target / release.pack.APP_FILES[0]).read_bytes(), b'newer code')
        self.assertEqual((self.target / release.pack.APP_FILES[1]).read_bytes(), (self.app / release.pack.APP_FILES[1]).read_bytes())
        self.unchanged_private()

    def test_light_package_with_wrong_checksum_is_rejected_before_changes(self):
        result = release.package_app(self.bundle, self.next_release())
        before = (self.target / release.pack.APP_FILES[0]).read_bytes()
        with self.assertRaises(ValueError):
            release.install_app(result['package'], '0' * 64, self.target)
        self.assertEqual((self.target / release.pack.APP_FILES[0]).read_bytes(), before)

    def test_light_package_refuses_a_copy_that_lacks_an_omitted_file(self):
        result = release.package_app(self.bundle, self.next_release())
        (self.target / release.pack.APP_FILES[1]).write_bytes(b'something else')
        with self.assertRaises(RuntimeError):
            release.install_app(result['package'], result['sha256'], self.target)
        self.assertEqual((self.target / release.pack.APP_FILES[1]).read_bytes(), b'something else')

    def test_light_package_rejects_a_missing_omitted_file_before_changes(self):
        result = release.package_app(self.bundle, self.next_release())
        (self.target / release.pack.APP_FILES[1]).unlink()
        before = (self.target / release.pack.APP_FILES[0]).read_bytes()
        with self.assertRaises(RuntimeError):
            release.install_app(result['package'], result['sha256'], self.target)
        self.assertFalse((self.target / release.pack.APP_FILES[1]).exists())
        self.assertEqual((self.target / release.pack.APP_FILES[0]).read_bytes(), before)

    def test_full_app_package_repairs_missing_files_without_user_data(self):
        self.next_release()
        (self.target / release.pack.APP_FILES[1]).unlink()
        result = release.package_app(self.bundle)
        self.assertEqual(result['omitted'], 0)
        release.install_app(result['package'], result['sha256'], self.target)
        self.assertEqual((self.target / release.pack.APP_FILES[1]).read_bytes(), (self.app / release.pack.APP_FILES[1]).read_bytes())
        self.unchanged_private()

    def test_empty_omitted_list_cannot_hide_an_incomplete_full_payload(self):
        self.manifest['omitted'] = []
        self.manifest['common_files'] = [row for row in self.manifest['common_files'] if row['path'] != 'Launcher.exe']
        self.save_manifest()
        with self.assertRaises(ValueError):
            release.apply_update(self.bundle, self.target)
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)

    def add_optional_app_file(self, name, data=b'old managed file'):
        self.write(self.app, name, data)
        self.manifest['common_files'].append(record(name, data))
        self.manifest['common_files'].sort(key=lambda row: row['path'])
        self.save_manifest()

    def test_update_removes_only_recorded_obsolete_files_and_rolls_them_back(self):
        name = 'scripts/retired_module.py'
        self.add_optional_app_file(name)
        release.apply_update(self.bundle, self.target)
        self.write(self.target, 'scripts/private_notes.py', b'keep unknown file')
        (self.app / name).unlink()
        self.manifest['common_files'] = [row for row in self.manifest['common_files'] if row['path'] != name]
        self.save_manifest()
        before = (self.target / release.INVENTORY).read_bytes()
        original = os.replace
        def fail_inventory(source, destination):
            if Path(destination) == self.target / release.INVENTORY and 'new' in Path(source).parts:
                raise PermissionError('Synthetic final metadata failure')
            return original(source, destination)
        with mock.patch.object(release.os, 'replace', side_effect=fail_inventory), self.assertRaises(OSError):
            release.apply_update(self.bundle, self.target)
        self.assertEqual((self.target / name).read_bytes(), b'old managed file')
        self.assertEqual((self.target / release.INVENTORY).read_bytes(), before)
        release.apply_update(self.bundle, self.target)
        self.assertFalse((self.target / name).exists())
        self.assertEqual((self.target / 'scripts/private_notes.py').read_bytes(), b'keep unknown file')
        self.unchanged_private()

    def test_obsolete_file_changed_by_owner_is_preserved(self):
        name = 'scripts/retired_module.py'
        self.add_optional_app_file(name)
        release.apply_update(self.bundle, self.target)
        self.write(self.target, name, b'owner changes')
        (self.app / name).unlink()
        self.manifest['common_files'] = [row for row in self.manifest['common_files'] if row['path'] != name]
        self.save_manifest()
        with self.assertRaisesRegex(RuntimeError, 'changed'):
            release.apply_update(self.bundle, self.target)
        self.assertEqual((self.target / name).read_bytes(), b'owner changes')

    def test_gateway_is_switched_with_app_and_both_are_restored_on_failure(self):
        from test_gateway_package import GatewayPackageTests
        fixture = GatewayPackageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.protected = tuple(name for name in self.protected if name != 'gateway/packages/current.json')
        self.before.pop('gateway/packages/current.json')
        (self.target / 'gateway/packages/current.json').unlink()
        gateway = release.pack.gateway_package
        gateway.install_package(self.target, *fixture.archive('v1'))
        old_pointer = (self.target / 'gateway/packages/current.json').read_bytes()
        old_journal = (self.target / 'gateway/packages/update.json').read_bytes()
        archive, digest = fixture.archive('v2')
        self.write(self.app, release.pack.GATEWAY_RECOVERY[0], json.dumps({'schema': 1, 'file': 'gateway-recovery.zip', 'sha256': digest}).encode())
        self.write(self.app, release.pack.GATEWAY_RECOVERY[1], archive.read_bytes())
        self.manifest['common_files'] = release.common_records(self.app)
        self.save_manifest()
        original = os.replace
        def fail_inventory(source, destination):
            if Path(destination) == self.target / release.INVENTORY and 'new' in Path(source).parts:
                raise PermissionError('Synthetic failure after gateway switch')
            return original(source, destination)
        with mock.patch.object(release.os, 'replace', side_effect=fail_inventory), self.assertRaises(OSError):
            release.apply_update(self.bundle, self.target)
        self.assertEqual((self.target / 'gateway/packages/current.json').read_bytes(), old_pointer)
        self.assertEqual((self.target / 'gateway/packages/update.json').read_bytes(), old_journal)
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)
        self.assertFalse((self.target / 'gateway/packages/releases/v2/gateway.qcow2').exists())
        release.apply_update(self.bundle, self.target)
        with gateway.open_current(self.target) as current:
            self.assertEqual(current['version'], 'v2')
        self.assertTrue((self.target / 'gateway/packages/releases/v1/gateway.qcow2').exists())
        self.unchanged_private()

    def test_duplicate_and_extra_archive_members_are_rejected(self):
        result = release.package_app(self.bundle)
        path = Path(result['package'])
        with zipfile.ZipFile(path, 'a') as archive:
            archive.writestr('app/LAUNCHER.exe', b'extra')
        with self.assertRaises(ValueError):
            release.install_app(path, release._sha256_file(path), self.target)
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)

    def test_check_app_rejects_wrong_release_and_delta_before_install(self):
        result = release.package_app(self.bundle, self.next_release())
        with self.assertRaises(ValueError):
            release.check_app(result['package'], result['sha256'], '2026.10.23.1')
        with self.assertRaisesRegex(ValueError, 'complete'):
            release.check_app(result['package'], result['sha256'], '2026.10.23.2')

    def test_full_app_index_describes_the_published_archive(self):
        result = release.package_app(self.bundle)
        index_path = Path(result['index'])
        index = release.read_json(index_path)
        self.assertEqual(index_path.name, 'Pocket-Windows-' + self.info['release_id'] + '-update.json')
        self.assertEqual(index['schema'], 1)
        self.assertEqual(index['release']['common_files'], self.manifest['common_files'])
        self.assertEqual(index['release']['omitted'], [])
        self.assertEqual(index['archive'], {
            'url': 'https://github.com/TheFactChain/pocket-windows/releases/download/v'
                   + self.info['release_id'] + '/' + Path(result['package']).name,
            'bytes': result['bytes'], 'sha256': result['sha256']})
        self.assertEqual({row['path'] for row in index['files']},
                         {row['path'] for row in self.manifest['common_files']})
        self.assertNotIn('RELEASE.json', {row['path'] for row in index['files']})
        self.assertEqual(result['index_sha256'], release._sha256_file(index_path))
        self.assertEqual(result['index_bytes'], index_path.stat().st_size)
        self.assertEqual(index_path.with_suffix('.json.sha256').read_text(encoding='ascii'),
                         result['index_sha256'] + '  ' + index_path.name + '\n')
        self.assertEqual(release.read_json(self.bundle / 'RELEASE.json'), self.manifest)

    def test_app_index_offsets_roundtrip_stored_deflate_and_zip64_local_headers(self):
        path = self.base / 'offset-fixture.zip'
        files = {'scripts/stored.py': b'stored data', 'scripts/deflated.py': b'compress me ' * 50}
        light = dict(self.manifest, common_files=[record(name, data) for name, data in files.items()],
                     artifacts={}, omitted=[])
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('RELEASE.json', release.json_bytes(light))
            archive.writestr('app/scripts/stored.py', files['scripts/stored.py'])
            entry = zipfile.ZipInfo('app/scripts/deflated.py')
            entry.compress_type = zipfile.ZIP_DEFLATED
            with archive.open(entry, 'w', force_zip64=True) as stream:
                stream.write(files['scripts/deflated.py'])
        index = release.app_update_index(path, light, release._sha256_file(path))
        self.assertEqual({row['method'] for row in index['files']}, {0, 8})
        data = path.read_bytes()
        for row in index['files']:
            payload = data[row['offset']:row['offset'] + row['compressed_bytes']]
            if row['method'] == 8:
                payload = zlib.decompress(payload, -15)
            self.assertEqual(payload, files[row['path']])

    def test_app_index_refuses_unknown_or_missing_archive_files(self):
        light = dict(self.manifest, common_files=[record('scripts/example.py', b'expected')],
                     artifacts={}, omitted=[])
        for name in ('scripts/unknown.py', None):
            with self.subTest(name=name):
                path = self.base / ('unknown.zip' if name else 'missing.zip')
                with zipfile.ZipFile(path, 'w') as archive:
                    archive.writestr('RELEASE.json', release.json_bytes(light))
                    if name:
                        archive.writestr('app/' + name, b'unknown')
                with self.assertRaises(ValueError):
                    release.app_update_index(path, light, release._sha256_file(path))

    def test_delta_check_requires_a_matching_target_for_every_omitted_file(self):
        result = release.package_app(self.bundle, self.next_release())
        self.assertNotIn('index', result)
        self.assertFalse(list(self.bundle.glob('*-update.json*')))
        self.assertTrue(release.check_app(result['package'], result['sha256'], self.info['release_id'],
                                          target=self.target)['checked'])
        omitted = release.pack.APP_FILES[1]
        path = self.target / omitted
        before = path.read_bytes()
        for data in (b'corrupted', None):
            with self.subTest(data=data):
                if data is None:
                    path.unlink()
                else:
                    path.write_bytes(data)
                with self.assertRaises(RuntimeError):
                    release.check_app(result['package'], result['sha256'], self.info['release_id'], target=self.target)
                path.write_bytes(before)
        self.unchanged_private()

    def test_runner_checks_delta_against_its_target(self):
        result = release.package_app(self.bundle, self.next_release())
        with mock.patch.object(release, 'wait_for_launcher'), mock.patch.object(release.subprocess, 'Popen'):
            outcome = release.run_app_update(self.target, 123, 456, result['package'], result['sha256'], self.info['release_id'])
        self.assertEqual(outcome['status'], 'committed')
        self.assertEqual((self.target / release.pack.APP_FILES[0]).read_bytes(), b'newer code')
        self.unchanged_private()

    def test_runner_records_confirmed_success_and_waits_before_apply(self):
        result = release.package_app(self.bundle)
        events = []
        with mock.patch.object(release, 'wait_for_launcher', side_effect=lambda *args: events.append('wait')), \
                mock.patch.object(release.subprocess, 'Popen', side_effect=lambda *args, **kwargs: events.append('restart')):
            outcome = release.run_app_update(self.target, 123, 456, result['package'], result['sha256'], self.info['release_id'])
        self.assertEqual(outcome['status'], 'committed')
        self.assertEqual(events, ['wait', 'restart'])
        self.assertEqual(release.read_json(self.target / 'logs/update-result.json')['release_id'], self.info['release_id'])
        self.unchanged_private()

    def test_pid_reuse_never_updates_an_unrelated_process(self):
        with mock.patch.object(release.runtime, 'process_identity', return_value={
                'pid': 123, 'created_filetime': 999, 'image': str(self.target / 'Launcher.exe')}):
            with self.assertRaisesRegex(RuntimeError, 'identity changed'):
                release.wait_for_launcher(self.target, 123, 456)

    def test_launcher_left_open_during_staging_blocks_all_replacements(self):
        busy = iter([{}, {}])
        with mock.patch.object(release, 'SETTLE_SECONDS', 0), \
                mock.patch.object(release, 'project_processes', side_effect=lambda target: next(busy, {123: {'pid': 123}})):
            with self.assertRaisesRegex(RuntimeError, 'while the update'):
                release.apply_update(self.bundle, self.target)
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)
        self.assertFalse((self.target / release.JOURNAL).exists())
        self.unchanged_private()

    def test_panel_opened_briefly_during_staging_does_not_cancel_the_update(self):
        # The third check sees a panel that closes itself on seeing the updater; the update waits and goes on.
        states = iter([{}, {}, {123: {'pid': 123}}, {123: {'pid': 123}}])
        with mock.patch.object(release.time, 'sleep'), \
                mock.patch.object(release, 'project_processes', side_effect=lambda target: next(states, {})):
            release.apply_update(self.bundle, self.target)
        self.assertNotEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)
        self.unchanged_private()

    def test_failed_preparation_removes_only_its_unpublished_transaction(self):
        sentinel = self.target / 'state/app-update-keep'
        sentinel.mkdir()
        (sentinel / 'owner.txt').write_bytes(b'keep')
        with mock.patch.object(release, 'stage_gateway', side_effect=ValueError('Bad recovery hash')):
            with self.assertRaisesRegex(ValueError, 'Bad recovery'):
                release.apply_update(self.bundle, self.target)
        self.assertEqual(list((self.target / 'state').glob('app-update-*')), [sentinel])
        self.assertEqual((sentinel / 'owner.txt').read_bytes(), b'keep')
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)
        self.unchanged_private()

    def test_runtime_version_directories_can_be_replaced_without_touching_data(self):
        release.apply_update(self.bundle, self.target)
        replacements = {'python-3.12.14': 'python-3.13.0', 'qemu-11.1.0': 'qemu-12.0.0'}
        for old, new in replacements.items():
            (self.app / 'runtime' / old).rename(self.app / 'runtime' / new)
        records = release.read_json(self.app / release.pack.COMPONENT_FILES[0])['files']
        for row in records:
            for old, new in replacements.items():
                row['path'] = row['path'].replace(old, new)
        self.write(self.app, release.pack.COMPONENT_FILES[0], json.dumps({'schema': 1, 'files': records}).encode())
        with zipfile.ZipFile(self.app / release.pack.COMPONENT_FILES[1], 'w') as archive:
            for row in records:
                archive.writestr(row['path'], (self.app / row['path']).read_bytes())
        self.manifest['common_files'] = release.common_records(self.app)
        self.save_manifest()
        result = release.package_app(self.bundle)
        release.install_app(result['package'], result['sha256'], self.target)
        self.assertTrue((self.target / 'runtime/python-3.13.0/python.exe').exists())
        self.assertFalse((self.target / 'runtime/python-3.12.14/python.exe').exists())
        self.unchanged_private()

    def test_tampered_input_is_rejected_before_target_changes(self):
        (self.app / 'scripts/portable_app.py').write_bytes(b'tampered')
        with self.assertRaises(ValueError):
            release.apply_update(self.bundle, self.target)
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)
        self.assertFalse((self.target / release.JOURNAL).exists())
        self.unchanged_private()

    def test_setup_tampering_is_rejected(self):
        (self.bundle / 'Setup.exe').write_bytes(b'changed installer')
        with self.assertRaises(ValueError):
            release.apply_update(self.bundle, self.target)
        self.assertFalse((self.target / release.JOURNAL).exists())

    def test_mismatched_application_commit_is_rejected(self):
        self.write(self.app, 'release-info.json', json.dumps(dict(self.info, source_commit='b'*40)).encode())
        self.manifest['common_files'] = release.common_records(self.app)
        self.save_manifest()
        with self.assertRaises(ValueError):
            release.verify_release(self.bundle)

    def test_busy_target_is_rejected_without_side_by_side_executables(self):
        with mock.patch.object(release, 'SETTLE_SECONDS', 0), \
                mock.patch.object(release, 'project_processes', return_value={123: {'pid': 123}}):
            with self.assertRaises(RuntimeError):
                release.apply_update(self.bundle, self.target)
        self.assertEqual(list(self.target.glob('Launcher*')), [self.target / 'Launcher.exe'])
        self.assertFalse((self.target / release.JOURNAL).exists())

    def test_locked_target_aborts_before_partial_install(self):
        with release.locked_read(self.target / 'Launcher.exe'):
            with self.assertRaises((OSError, ValueError, RuntimeError)):
                release.apply_update(self.bundle, self.target)
        self.assertEqual((self.target / 'scripts/portable_app.py').read_bytes(), b'old code: scripts/portable_app.py')
        self.assertFalse((self.target / release.JOURNAL).exists())
        self.unchanged_private()

    def test_mid_update_failure_rolls_back_installed_files(self):
        original = os.replace
        failed = []
        def replace(source, target):
            if Path(target) == self.target / 'scripts/portable_app.py' and not failed:
                failed.append(True)
                raise PermissionError('Synthetic late sharing violation')
            return original(source, target)
        with mock.patch.object(release.os, 'replace', side_effect=replace):
            with self.assertRaises(OSError):
                release.apply_update(self.bundle, self.target)
        self.assertTrue(failed)
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)
        self.assertEqual((self.target / 'scripts/portable_app.py').read_bytes(), b'old code: scripts/portable_app.py')
        self.assertFalse((self.target / 'release-info.json').exists())
        self.assertFalse((self.target / release.JOURNAL).exists())
        self.unchanged_private()

    def test_failed_rollback_keeps_marker_and_can_be_resumed(self):
        original = os.replace
        failed = []
        def replace(source, target):
            target = Path(target)
            if target == self.target / 'scripts/portable_app.py' and not failed:
                failed.append('install')
                raise PermissionError('Synthetic install failure')
            if target == self.target / 'Launcher.exe' and failed == ['install']:
                failed.append('rollback')
                raise PermissionError('Synthetic rollback failure')
            return original(source, target)
        with mock.patch.object(release.os, 'replace', side_effect=replace):
            with self.assertRaises(RuntimeError):
                release.apply_update(self.bundle, self.target)
        self.assertTrue((self.target / release.JOURNAL).exists())
        release.rollback_update(self.target)
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)
        self.assertFalse((self.target / release.JOURNAL).exists())
        self.unchanged_private()

    def test_interrupted_rollback_copy_can_be_retried(self):
        original_replace, original_copy = os.replace, release.copy_record
        failures = []
        def replace(source, target):
            if Path(target) == self.target / 'scripts/portable_app.py' and not failures:
                failures.append('install')
                raise PermissionError('Synthetic install failure')
            return original_replace(source, target)
        def copy(source, destination, expected):
            if 'restore' in Path(destination).parts and Path(source).name == 'Launcher.exe' and failures == ['install']:
                failures.append('copy')
                release.directory(Path(destination).parent)
                Path(destination).write_bytes(b'interrupted rollback copy')
                raise OSError('Synthetic interrupted copy')
            return original_copy(source, destination, expected)
        with mock.patch.object(release.os, 'replace', side_effect=replace), mock.patch.object(release, 'copy_record', side_effect=copy):
            with self.assertRaises(RuntimeError):
                release.apply_update(self.bundle, self.target)
        self.assertEqual(failures, ['install', 'copy'])
        release.rollback_update(self.target)
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)
        self.assertFalse((self.target / release.JOURNAL).exists())
        self.unchanged_private()

    def test_release_records_cannot_target_data_or_escape(self):
        for name in ('images/workvm-empty.qcow2', 'profiles/profiles.json', 'config/runtime.json',
                     'state/workvm-vars.fd', '../Launcher.exe', 'runtime/../profiles/private.json'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                release.validate_common_records([record(name, b'unsafe')])

    def test_release_info_requires_exact_valid_provenance(self):
        self.assertEqual(release.validate_release_info(self.info), self.info)
        for key, value in (('schema', True), ('source_commit', 'HEAD'), ('release_id', '../release')):
            with self.subTest(key=key), self.assertRaises(ValueError):
                release.validate_release_info(dict(self.info, **{key: value}))

    def test_existing_marker_requires_explicit_recovery(self):
        self.write(self.target, release.JOURNAL, b'{}')
        with self.assertRaises(RuntimeError):
            release.apply_update(self.bundle, self.target)
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)

    def test_dirty_sources_cannot_be_identified_as_a_release_commit(self):
        with mock.patch.object(release, '_git', side_effect=['a' * 40, ' M ui/Launcher.cs']):
            with self.assertRaises(RuntimeError):
                release.source_commit(ROOT)
        with mock.patch.object(release, '_git', side_effect=['a' * 40, '']):
            self.assertEqual(release.source_commit(ROOT), 'a' * 40)

    def test_ignored_compiler_input_cannot_enter_a_release(self):
        self.write(self.app, 'ui/.envlocal.cs', b'class Extra {}')
        def git(source, *args):
            if args[0] == 'rev-parse':
                raise release.subprocess.CalledProcessError(128, args)
            return 'b' * 40
        with mock.patch.object(release, '_git', side_effect=git), self.assertRaises(RuntimeError):
            release.validate_build_inputs(self.app, self.info['source_commit'])

    def test_uncommitted_wpf_launcher_input_cannot_enter_a_release(self):
        self.write(self.app, 'launcher-wpf/Extra.xaml', b'<Grid />')
        checked = []
        def git(source, *args):
            if args[0] == 'rev-parse':
                checked.append(args[1])
                if args[1].endswith(':launcher-wpf/Extra.xaml'):
                    raise release.subprocess.CalledProcessError(128, args)
            return 'b' * 40
        with mock.patch.object(release, '_git', side_effect=git), self.assertRaises(RuntimeError):
            release.validate_build_inputs(self.app, self.info['source_commit'])
        self.assertTrue(any(name.endswith(':launcher-wpf/Extra.xaml') for name in checked))

    def test_oversized_journal_refuses_update_before_file_replacement(self):
        with mock.patch.object(release, 'JSON_LIMIT', 1024, create=True), self.assertRaises(ValueError):
            release.apply_update(self.bundle, self.target)
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)
        self.assertFalse((self.target / release.JOURNAL).exists())
        self.unchanged_private()

    def test_insufficient_space_refuses_update_before_journaling(self):
        with mock.patch.object(release.shutil, 'disk_usage', return_value=mock.Mock(free=0)):
            with self.assertRaises(RuntimeError):
                release.apply_update(self.bundle, self.target)
        self.assertFalse((self.target / release.JOURNAL).exists())
        self.unchanged_private()

    def test_hardlinked_target_is_rejected(self):
        path = self.target / 'scripts/portable_app.py'
        os.link(path, self.base / 'extra-link')
        with self.assertRaises(ValueError):
            release.apply_update(self.bundle, self.target)
        self.assertEqual((self.target / 'Launcher.exe').read_bytes(), self.old_launcher)

    def test_publication_requires_owner_acceptance(self):
        with self.assertRaises(RuntimeError):
            release.publish_release(self.bundle, self.base / 'Installer')
        self.assertFalse((self.base / 'Installer').exists())

    def test_publication_exposes_only_the_versioned_zip_and_checksum(self):
        name = 'Pocket-Windows-' + self.info['release_id'] + '.zip'
        self.manifest['artifacts'] = {}
        for artifact in (name, name + '.sha256', name + '.manifest.json', 'НАЧАТЬ.txt', 'third-party.md'):
            content = artifact.encode('utf-8')
            self.write(self.bundle, artifact, content)
            self.manifest['artifacts'][artifact] = record(artifact, content)
        self.manifest['manual_acceptance'] = dict(self.info, launcher=True, vm=True)
        self.save_manifest()
        destination = self.base / 'Выпуск'
        release.publish_release(self.bundle, destination)
        self.assertEqual({item.name for item in destination.iterdir()}, {name, name + '.sha256'})
        self.assertTrue((self.bundle / 'RELEASE.json').is_file())


if __name__ == '__main__':
    unittest.main()
