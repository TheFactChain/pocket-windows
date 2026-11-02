import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('host_app', Path(__file__).resolve().parents[1] / 'scripts/portable_app.py')
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


class HostReadinessTests(unittest.TestCase):
    def test_pending_operation_keeps_identity_when_result_has_not_arrived(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result_path = self.record(root, 'outcome_unknown')
            result_path.unlink()
            result = app.host_preparation_status(root, self.facts())
            self.assertEqual(result['code'], 'outcome_unknown')
            self.assertEqual(result.get('operation_id'), 'b' * 32)

    def test_whp_library_is_loaded_from_system32_only(self):
        with mock.patch.object(app.ctypes, 'WinDLL') as load, mock.patch.object(app.ctypes, 'windll'):
            app.host_facts()
        self.assertIn(mock.call('WinHvPlatform.dll', winmode=0x800), load.call_args_list)

    def facts(self, whpx=False, boot='a' * 32):
        return dict(windows=True, x64=True, windows_supported=True, build=19045, whpx=whpx, boot_id=boot,
                    firmware_enabled=True, ram_total_mib=16384, ram_available_mib=8192, admin=False)

    def test_native_version_and_architecture_reject_old_windows_servers_and_emulation(self):
        cases = [(10, 18363, 1, 0x8664, False), (10, 19040, 1, 0x8664, False),
                 (10, 19041, 1, 0x8664, True), (10, 19045, 1, 0x8664, True),
                 (10, 22000, 1, 0x8664, True), (10, 26100, 1, 0x8664, True),
                 (10, 20348, 3, 0x8664, False), (10, 19045, 2, 0x8664, False),
                 (10, 26100, 1, 0xAA64, False), (10, 19045, 1, 0x014c, False),
                 (6, 9600, 1, 0x8664, False)]
        for major, build, product, native, expected in cases:
            with self.subTest(major=major, build=build, product=product, native=native):
                kernel = mock.Mock()
                def architecture(process, machine, native_machine):
                    app.ctypes.cast(native_machine, app.ctypes.POINTER(app.wintypes.WORD)).contents.value = native
                    return True
                kernel.IsWow64Process2.side_effect = architecture
                version = mock.Mock(major=major, build=build, product_type=product)
                with mock.patch.object(app, 'host_resources', return_value={}), \
                        mock.patch.object(app.sys, 'getwindowsversion', return_value=version), \
                        mock.patch.object(app.ctypes, 'WinDLL', return_value=kernel), \
                        mock.patch.object(app.ctypes, 'windll'):
                    host = app.host_facts()
                self.assertEqual(host['build'], build)
                with tempfile.TemporaryDirectory() as directory:
                    result = app.host_preparation_status(Path(directory), host)
                self.assertEqual(result['code'], 'check_required' if expected else 'unsupported_host')

    def test_old_windows_is_rejected_before_loading_newer_native_apis(self):
        version = mock.Mock(major=10, build=10240, product_type=1)
        with mock.patch.object(app, 'host_resources', return_value={}), \
                mock.patch.object(app.sys, 'getwindowsversion', return_value=version), \
                mock.patch.object(app.ctypes, 'WinDLL', side_effect=AssertionError('new API must not be loaded')):
            host = app.host_facts()
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(app.host_preparation_status(Path(directory), host)['code'], 'unsupported_host')

    def record(self, root, code='restart_required', boot='a' * 32, **diagnostics):
        state = root / 'state'
        operation = 'b' * 32
        directory = state / ('host-prepare-' + operation)
        directory.mkdir(parents=True)
        (state / 'host-prepare-active.json').write_text(json.dumps(dict(schema=1, kind='host-preparation', operation_id=operation, boot_id=boot)))
        result = dict(schema=2, ok=False, code=code, message='untrusted text', restart_required=code == 'restart_required',
                      diagnostics=dict(feature_state='Enabled', hypervisor_launch='Auto', firmware_enabled=True,
                                       whpx=False, boot_id=boot, error_code=None, stage='complete'))
        result['diagnostics'].update(diagnostics)
        (directory / 'result.json').write_text(json.dumps(dict(operation_id=operation, result=result)))
        return directory / 'result.json'

    def test_readiness_is_read_only_and_whpx_overrides_firmware(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(app.host_preparation_status(root, self.facts())['code'], 'check_required')
            self.assertEqual(list(root.iterdir()), [])
            host = self.facts(True)
            host['firmware_enabled'] = False
            self.assertTrue(app.host_preparation_status(root, host)['ok'])

    def test_restart_survives_reopen_but_not_new_boot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.record(root)
            self.assertEqual(app.host_preparation_status(root, self.facts())['code'], 'restart_required')
            self.assertEqual(app.host_preparation_status(root, self.facts(boot='c' * 32))['code'], 'check_required')
            self.assertEqual(app.host_preparation_status(root, self.facts(True))['code'], 'ready')

    def test_invalid_foreign_and_oversized_result_cannot_claim_ready(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = self.record(root, 'ready')
            value = json.loads(path.read_text())
            value['operation_id'] = 'c' * 32
            path.write_text(json.dumps(value))
            self.assertEqual(app.host_preparation_status(root, self.facts())['code'], 'invalid_result')
            path.write_text(' ' * 16385)
            self.assertEqual(app.host_preparation_status(root, self.facts())['code'], 'invalid_result')

    def test_bcd_off_is_specific_and_never_suggests_dism(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.record(root, 'hypervisor_disabled', hypervisor_launch='Off')
            result = app.host_preparation_status(root, self.facts())
            self.assertIn('BCD', result['detail'])
            self.assertEqual(result['action'], 'host_guidance')
            report = app.preflight(root, host=self.facts(), full=False)
            self.assertEqual(report['checks']['whpx']['detail'], result['detail'])
            self.assertEqual(next(x for x in report['blockers'] if x['code'] == 'whpx')['title'], result['title'])

    def engine(self, root):
        path = root / app.QEMU / 'qemu-system-x86_64.exe'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'fixture')
        return mock.patch.object(app, 'ENGINE_SHA256', hashlib.sha256(b'fixture').hexdigest())

    def probe(self, root, host, process):
        with self.engine(root), mock.patch('package_integrity.verify_initial', return_value=dict(ok=True)), \
                mock.patch.object(app, '_qemu_init_probe', return_value=process) as probe:
            result = app.verify_host(root, host)
        return result, probe

    def test_probe_only_runs_with_fresh_whpx_and_matching_engine(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result, probe = self.probe(root, self.facts(), dict(ok=True, code='ready'))
            probe.assert_not_called()
            self.assertFalse(result['ok'])

    def test_probe_failure_persists_only_for_boot_and_engine(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result, probe = self.probe(root, self.facts(True), dict(ok=False, code='engine_probe_failed', detail='fixture error'))
            probe.assert_called_once()
            self.assertEqual(result['code'], 'engine_probe_failed')
            self.assertEqual(app.host_preparation_status(root, self.facts(True))['code'], 'engine_probe_failed')
            self.assertEqual(app.host_preparation_status(root, self.facts(True, 'c' * 32))['code'], 'ready')
            (root / app.QEMU / 'qemu-system-x86_64.exe').write_bytes(b'changed')
            self.assertEqual(app.host_preparation_status(root, self.facts(True))['code'], 'ready')

    def test_start_cannot_spawn_guests_after_probe_failure(self):
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch('package_integrity.verify_initial', return_value=dict(ok=True)), \
                mock.patch.object(app, 'preflight', return_value=dict(ok=True)), \
                mock.patch.object(app, 'verify_host', return_value=dict(ok=False, code='engine_probe_failed')) as verify, \
                mock.patch.object(app.subprocess, 'Popen') as spawn:
            self.assertEqual(app.start(Path(temporary))['code'], 'engine_probe_failed')
            verify.assert_called_once()
            spawn.assert_not_called()

    def test_qmp_probe_is_diskless_and_requires_matching_replies_and_exit(self):
        output = '\n'.join(json.dumps(x) for x in [dict(QMP={}), dict(id='capabilities', **{'return': {}}),
                          dict(id='status', **{'return': dict(status='prelaunch', running=False)}),
                          dict(id='quit', **{'return': {}})])
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(app.subprocess, 'Popen') as spawn:
            import io
            process = spawn.return_value
            process.stdout, process.stderr, process.stdin = io.BytesIO(output.encode()), io.BytesIO(), io.BytesIO()
            process.wait.return_value = 0
            result = app._qemu_init_probe(Path(temporary))
            self.assertTrue(result['ok'])
            command = spawn.call_args.args[0]
            self.assertEqual(command[command.index('-accel') + 1], 'whpx')
            for forbidden in ('-drive', '-pflash', '-cdrom', '-hda', '-kernel'):
                self.assertNotIn(forbidden, command)
            self.assertIn('-S', command)
            self.assertNotIn('tcg', ' '.join(command))

    def test_qmp_failure_timeout_and_nonzero_exit_never_pass(self):
        import io
        responses = json.dumps(dict(QMP={})) + '\n' + '\n'.join(json.dumps(dict(id=identifier, **{'return': value})) for identifier, value in
                             [('capabilities', {}), ('status', dict(status='prelaunch', running=False)), ('quit', {})])
        for mode in ('missing_reply', 'error_reply', 'wrong_id', 'exit_failed', 'timeout'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary, \
                    mock.patch.object(app.subprocess, 'Popen') as spawn:
                output = responses
                if mode == 'missing_reply':
                    output = '{}'
                elif mode == 'error_reply':
                    output = output.replace('"return": {}', '"error": {}')
                elif mode == 'wrong_id':
                    output = output.replace('"status"', '"foreign"', 1)
                process = spawn.return_value
                process.stdout, process.stderr, process.stdin = io.BytesIO(output.encode()), io.BytesIO(b'fixture error'), io.BytesIO()
                process.wait.return_value = 1 if mode == 'exit_failed' else 0
                if mode == 'timeout':
                    process.wait.side_effect = [app.subprocess.TimeoutExpired('fixture', 12), 0]
                result = app._qemu_init_probe(Path(temporary))
                self.assertFalse(result['ok'])
                self.assertEqual(result['code'], 'engine_probe_timeout' if mode == 'timeout' else 'engine_probe_failed')
                if mode == 'timeout':
                    process.kill.assert_called_once_with()
                else:
                    process.kill.assert_not_called()

    def test_qmp_probe_requires_the_engine_greeting_before_commands(self):
        import io
        output = '\n'.join(json.dumps(dict(id=identifier, **{'return': value})) for identifier, value in
                           [('capabilities', {}), ('status', dict(status='prelaunch', running=False)), ('quit', {})])
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(app.subprocess, 'Popen') as spawn:
            process = spawn.return_value
            process.stdout, process.stderr, process.stdin = io.BytesIO(output.encode()), io.BytesIO(), io.BytesIO()
            process.wait.return_value = 0
            self.assertFalse(app._qemu_init_probe(Path(temporary))['ok'])

    def test_package_failure_prevents_probe(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.engine(root), mock.patch('package_integrity.verify_initial', return_value=dict(ok=False, code='package_damaged')), \
                    mock.patch.object(app, '_qemu_init_probe') as probe:
                result = app.verify_host(root, self.facts(True))
            self.assertFalse(result['ok'])
            probe.assert_not_called()

    def test_pending_uac_cancel_and_windows_failures_keep_their_actions(self):
        cases = [('feature_pending', 'retry'), ('outcome_unknown', 'retry'), ('uac_cancelled', 'windows_features'),
                 ('source_missing', 'host_guidance'), ('servicing_busy', 'windows_features'), ('download_failed', 'windows_features')]
        for code, action in cases:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.record(root, code)
                result = app.host_preparation_status(root, self.facts())
                self.assertEqual((result['code'], result['action']), (code, action))

    def test_busy_active_pointer_means_preparation_still_pending(self):
        for winerror in (32, 33):
            error = OSError('Fixture active pointer is exclusively held')
            error.winerror = winerror
            with self.subTest(winerror=winerror), tempfile.TemporaryDirectory() as temporary, \
                    mock.patch.object(app, '_host_json', side_effect=error):
                result = app.host_preparation_status(Path(temporary), self.facts())
                self.assertEqual(result['code'], 'outcome_unknown')
                self.assertEqual(result['action'], 'retry')

    def test_start_skips_probe_for_other_blockers(self):
        for blocker in ('memory', 'connection', 'whpx'):
            report = dict(ok=False, already_running=False, checks={'whpx': dict(code='engine_probe_failed')},
                          blockers=[dict(code='whpx'), dict(code=blocker)])
            with self.subTest(blocker=blocker), tempfile.TemporaryDirectory() as temporary, \
                    mock.patch('package_integrity.verify_initial', return_value=dict(ok=True)), \
                    mock.patch.object(app, 'preflight', return_value=report), \
                    mock.patch.object(app, 'verify_host') as probe, mock.patch.object(app.subprocess, 'Popen') as spawn:
                if blocker == 'whpx':
                    report['checks']['whpx']['code'] = 'check_required'
                self.assertIs(app.start(Path(temporary)), report)
                probe.assert_not_called()
                spawn.assert_not_called()

    def test_start_retries_only_cached_probe_failure_then_rechecks_preflight(self):
        blocked = dict(ok=False, checks={'whpx': dict(code='engine_probe_failed')}, blockers=[dict(code='whpx')])
        after = dict(ok=False, checks={'memory': dict(passed=False)}, blockers=[dict(code='memory')])
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch('package_integrity.verify_initial', return_value=dict(ok=True)), \
                mock.patch.object(app, 'preflight', side_effect=[blocked, after]) as preflight, \
                mock.patch.object(app, 'verify_host', return_value=dict(ok=True)) as probe, \
                mock.patch.object(app.subprocess, 'Popen') as spawn:
            self.assertIs(app.start(Path(temporary)), after)
            self.assertEqual(preflight.call_count, 2)
            probe.assert_called_once()
            spawn.assert_not_called()

    def test_start_already_running_does_not_probe_another_vm(self):
        report = dict(ok=True, already_running=True)
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch('package_integrity.verify_initial', return_value=dict(ok=True)), \
                mock.patch.object(app, 'preflight', return_value=report), \
                mock.patch.object(app, 'verify_host') as probe, \
                mock.patch.object(app, '_pinned_directory', side_effect=RuntimeError('fixture reached supervisor')):
            with self.assertRaisesRegex(RuntimeError, 'fixture reached supervisor'):
                app.start(Path(temporary))
            probe.assert_not_called()

    def test_hardlinked_and_traversal_records_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = self.record(root)
            plain = app._plain
            def reject_link(candidate):
                if candidate == path:
                    raise app.StoreError('Fixture: file has multiple hard links')
                return plain(candidate)
            with mock.patch.object(app, '_plain', side_effect=reject_link):
                self.assertEqual(app.host_preparation_status(root, self.facts())['code'], 'invalid_result')
            active = root / 'state/host-prepare-active.json'
            value = json.loads(active.read_text())
            value['operation_id'] = '../outside'
            active.write_text(json.dumps(value))
            self.assertEqual(app.host_preparation_status(root, self.facts())['code'], 'invalid_result')


if __name__ == '__main__':
    unittest.main()
