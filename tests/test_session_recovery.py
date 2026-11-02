from datetime import datetime, timezone
import json
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import launch_runtime as runtime


class SessionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory(prefix='portable recovery ')
        self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name)
        (self.root/'state').mkdir()
        self.identities={}
        self.inventory={}

    def identity(self,pid,engine=False):
        return {'pid':pid,'created_filetime':134000000000000000+pid,
                'image':str(self.root/('runtime/qemu-11.1.0/qemu-system-x86_64.exe' if engine else 'runtime/python-3.12.14/python.exe'))}

    def work(self):
        process=self.identity(101,True)
        controller=self.identity(201)
        folder=self.root/'logs/guest-work-boot-fixture'
        folder.mkdir(parents=True)
        state={'schema':1,'guest':'work-boot','network':'isolated-lan','normal_runtime':True,'status':'running',
               'pid':101,'process':process,'controller':controller,'session_nonce':'a'*32,'generation':1,'previous_generations':[],
               'started_utc':datetime.fromtimestamp(process['created_filetime']/10000000-runtime.FILETIME_EPOCH+.2,timezone.utc).isoformat(),
               'arguments':['-drive','if=ide,format=qcow2,file=images/workvm-empty.qcow2']}
        path=folder/'state.json'
        path.write_text(json.dumps(state))
        return path,state

    def patches(self):
        return mock.patch.multiple(runtime,engine_processes=mock.Mock(side_effect=lambda root:dict(self.inventory)),
                                   process_identity=mock.Mock(side_effect=lambda pid:self.identities.get(pid)))

    def gateway(self):
        process=self.identity(102,True)
        controller=self.identity(202)
        folder=self.root/('logs/guest-gateway-boot-'+'b'*32)
        folder.mkdir(parents=True)
        disk=folder/'gateway.qcow2'
        disk.write_bytes(b'disposable gateway fixture')
        state={'schema':2,'guest':'gateway-boot','network':'gateway','status':'shutdown-unconfirmed',
               'pid':102,'process':process,'controller':controller,'nonce':'b'*32,
               'profile_id':'c'*32,'profile_revision_id':'d'*32,'gateway_version':'test.1','test_only':False,
               'disk':disk.relative_to(self.root).as_posix(),
               'disk_identity':{'device':disk.stat().st_dev,'file_id':disk.stat().st_ino},
               'started_utc':datetime.fromtimestamp(process['created_filetime']/10000000-runtime.FILETIME_EPOCH+.2,timezone.utc).isoformat(),
               'arguments':['-drive','if=virtio,format=qcow2,file='+disk.relative_to(self.root).as_posix()]}
        path=folder/'state.json'
        path.write_text(json.dumps(state))
        self.inventory[102]=self.identities[102]=process
        return {'state':str(path),'process':process,'controller':controller,'nonce':'b'*32},state

    def test_recovery_stops_only_owned_gateway_after_windows_is_gone(self):
        self.work()
        gateway,state=self.gateway()
        state['status']='running'
        Path(gateway['state']).write_text(json.dumps(state))
        self.identities[202]=state['controller']
        def stopped(root,records,timeout=None):
            self.inventory.clear()
            self.identities.clear()
            return []
        with self.patches(),mock.patch.object(runtime,'wait_records',side_effect=stopped):
            result=runtime.recover_session(self.root)
        self.assertTrue(result['ok'])
        self.assertFalse(result['gateway_reset'])
        controls=list(Path(gateway['state']).parent.glob('control-runtime-*.json'))
        self.assertEqual(len(controls),1)
        self.assertEqual(json.loads(controls[0].read_text()),{'action':'powerdown'})

    def test_gateway_reset_refuses_a_windows_record_before_native_termination(self):
        path,state=self.work()
        record=runtime.state_record(path,state,state['process'])
        with self.patches(),mock.patch.object(runtime,'kernel_api',side_effect=AssertionError('must not open a termination handle')):
            with self.assertRaises(RuntimeError):runtime.reset_gateway(self.root,record)

    def test_recovery_archives_dead_session_and_unblocks_discovery(self):
        path,state=self.work()
        sentinel=self.root/'images/workvm-empty.qcow2'
        sentinel.parent.mkdir()
        sentinel.write_bytes(b'private Windows sentinel')
        before=path.read_bytes()
        with self.patches():
            with self.assertRaises(RuntimeError):runtime.discover_guests(self.root)
            self.assertTrue(runtime.recovery_snapshot(self.root)['available'])
            result=runtime.recover_session(self.root)
            self.assertTrue(result['ok'])
            self.assertEqual(runtime.discover_guests(self.root),{})
            self.assertFalse(runtime.recovery_snapshot(self.root)['available'])
        self.assertEqual(runtime.read_json(path)['status'],'interrupted')
        backups=list(path.parent.glob('state-before-recovery-*.json'))
        self.assertEqual(len(backups),1)
        self.assertEqual(backups[0].read_bytes(),before)
        self.assertEqual(sentinel.read_bytes(),b'private Windows sentinel')
        self.assertFalse(result['windows_terminated'])

    def test_live_windows_or_reboot_controller_prevents_recovery(self):
        path,state=self.work()
        before=path.read_bytes()
        for identity in (state['process'],state['controller']):
            self.identities={identity['pid']:identity}
            self.inventory={101:state['process']} if identity['pid']==101 else {}
            with self.subTest(pid=identity['pid']),self.patches(),mock.patch.object(runtime,'reset_gateway',create=True) as reset:
                with self.assertRaises(RuntimeError):runtime.recover_session(self.root)
                reset.assert_not_called()
            self.assertEqual(path.read_bytes(),before)

    def test_untracked_qemu_and_native_access_failure_do_not_allow_recovery(self):
        path,_=self.work()
        before=path.read_bytes()
        self.inventory={900:self.identity(900,True)}
        with self.patches():
            with self.assertRaises(RuntimeError):runtime.recover_session(self.root)
        with mock.patch.object(runtime,'engine_processes',side_effect=PermissionError('fixture native denial')):
            with self.assertRaises(OSError):runtime.recover_session(self.root)
        self.assertEqual(path.read_bytes(),before)

    def test_active_operation_lock_prevents_recovery(self):
        path,_=self.work()
        before=path.read_bytes()
        with runtime.ProjectLock(self.root),self.patches():
            with self.assertRaises(RuntimeError):runtime.recover_session(self.root)
        self.assertEqual(path.read_bytes(),before)

    def test_stop_after_failed_windows_exit_finishes_retained_gateway(self):
        path, state = self.work()
        state.update(status='exited', exit_code=1, error='fixture abnormal Windows exit')
        path.write_text(json.dumps(state))
        gateway, gateway_state = self.gateway()
        gateway_state['status'] = 'running'
        Path(gateway['state']).write_text(json.dumps(gateway_state))
        self.identities[202] = gateway_state['controller']
        receipt = self.root / 'logs/runtime-launch-fixture/receipt.json'
        receipt.parent.mkdir()
        report = {'schema':1, 'project':str(self.root), 'phase':'error',
                  'guests':{'work':runtime.state_record(path, state, state['process']), 'gateway':gateway}}
        receipt.write_text(json.dumps(report))
        def stopped(root, records, timeout=None):
            if any(record['process']['pid'] == 102 for record in records):
                self.inventory.clear()
                self.identities.clear()
            return []
        with self.patches(), mock.patch.object(runtime, 'require_runtime'), \
                mock.patch.object(runtime, 'active_receipt', return_value=(receipt, report)), \
                mock.patch.object(runtime, 'wait_records', side_effect=stopped), \
                contextlib.redirect_stdout(io.StringIO()):
            result = runtime.run_stop(self.root)
        self.assertEqual(result, 0)
        self.assertFalse(self.inventory)
        self.assertEqual(len(list(Path(gateway['state']).parent.glob('control-runtime-*.json'))), 1)
        self.assertEqual(runtime.read_json(path)['error'], 'fixture abnormal Windows exit')

    def test_error_receipt_with_live_windows_still_allows_graceful_stop(self):
        path, state = self.work()
        self.identities.update({101:state['process'], 201:state['controller']})
        self.inventory[101] = state['process']
        gateway, gateway_state = self.gateway()
        gateway_state['status'] = 'running'
        Path(gateway['state']).write_text(json.dumps(gateway_state))
        self.identities[202] = gateway_state['controller']
        def stopped(root, records, timeout=None):
            for record in records:
                pid = record['process']['pid']
                self.inventory.pop(pid, None)
                self.identities.pop(pid, None)
                self.identities.pop(record['controller']['pid'], None)
                if pid == 101:
                    state.update(status='exited', exit_code=0)
                    path.write_text(json.dumps(state))
                    path.with_name('qmp-events.json').write_text(json.dumps([
                        {'event':'SHUTDOWN', 'generation':1, 'data':{'guest':True,'reason':'guest-shutdown'}}]))
            return []
        with self.patches(), mock.patch.object(runtime, 'require_runtime'), \
                mock.patch.object(runtime, 'active_receipt', return_value=(None, {'phase':'error'})), \
                mock.patch.object(runtime, 'wait_records', side_effect=stopped), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runtime.run_stop(self.root), 0)
        self.assertFalse(self.inventory)

    def test_pid_reuse_does_not_turn_a_dead_windows_into_a_live_owned_process(self):
        path,state=self.work()
        self.identities={101:dict(state['process'],created_filetime=state['process']['created_filetime']+1,
                                  image='C:/Windows/System32/unrelated.exe')}
        with self.patches():
            self.assertTrue(runtime.recover_session(self.root)['ok'])
        self.assertEqual(runtime.read_json(path)['status'],'interrupted')

    def test_confirmed_recovery_is_terminal_for_normal_log_budget(self):
        path,_=self.work()
        with self.patches():
            runtime.recover_session(self.root)
            descriptors=runtime.normal_log_descriptors(self.root)
        self.assertTrue(next(item for item in descriptors if item['directory']==path.parent.name)['exited'])

    def historical_work(self, state, status='exited'):
        old = json.loads(json.dumps(state))
        old_root = self.root.parent / (self.root.name + '-before-move')
        for key, pid in (('process', 301), ('controller', 401)):
            old[key]['pid'] = pid
            old[key]['image'] = str(old_root / Path(old[key]['image']).relative_to(self.root))
        old.update(status=status, pid=old['process']['pid'])
        directory = self.root/'logs/guest-work-boot-old-root'
        directory.mkdir(exist_ok=True)
        path = directory/'state.json'
        path.write_text(json.dumps(old))
        return path, old

    def test_terminal_history_from_old_root_does_not_block_current_recovery(self):
        path, state = self.work()
        for status in ('exited', 'interrupted'):
            historical, _ = self.historical_work(state, status)
            before = historical.read_bytes()
            with self.subTest(status=status), self.patches():
                snapshot = runtime.recovery_snapshot(self.root)
                self.assertEqual([row['state'] for row in snapshot['work']], [str(path)])
            self.assertEqual(historical.read_bytes(), before)

    def test_old_root_history_does_not_hide_live_processes_or_native_denial(self):
        _, state = self.work()
        _, old = self.historical_work(state)
        for key in ('process', 'controller'):
            identity = old[key]
            self.identities = {identity['pid']: identity}
            with self.subTest(key=key), self.patches():
                with self.assertRaises(RuntimeError): runtime.recovery_snapshot(self.root)
        self.identities.clear()
        with self.patches(), mock.patch.object(runtime, 'process_identity', side_effect=PermissionError('native denial')):
            with self.assertRaises(OSError): runtime.recovery_snapshot(self.root)
        self.inventory = {900: self.identity(900, True)}
        with self.patches():
            with self.assertRaises(RuntimeError): runtime.recovery_snapshot(self.root)

    def test_unfinished_session_from_another_path_is_ignored_once_its_processes_are_gone(self):
        # The flash drive was pulled or moved to another PC while Windows ran: nothing of that session can be alive here.
        path, state = self.work()
        historical, old = self.historical_work(state, 'running')
        with self.patches():
            self.assertEqual([row['state'] for row in runtime.recovery_snapshot(self.root)['work']], [str(path)])
        self.identities = {old['process']['pid']: old['process']}
        with self.patches():
            with self.assertRaises(RuntimeError): runtime.recovery_snapshot(self.root)  # a live process is never ignored

    def test_logs_of_a_session_left_by_another_path_become_cleanable(self):
        _, state = self.work()
        historical, old = self.historical_work(state, 'running')
        with self.patches():
            descriptors = {item['directory']: item for item in runtime.normal_log_descriptors(self.root)}
        item = descriptors[historical.parent.name]
        self.assertTrue(item['exited'])
        self.assertEqual([process['pid'] for process in item['processes']], [301, 401])  # prune_logs still proves both gone

    def test_malformed_old_root_state_is_not_ignored(self):
        _, state = self.work()
        historical, old = self.historical_work(state, 'running')
        old.update(status='exited', session_nonce='invalid')
        historical.write_text(json.dumps(old))
        with self.patches():
            with self.assertRaises(RuntimeError): runtime.recovery_snapshot(self.root)

    def historical_launch(self):
        old_root = self.root.parent / (self.root.name + '-before-move')
        writers = [self.identity(301), self.identity(401, True)]
        for writer in writers:
            writer['image'] = str(old_root / Path(writer['image']).relative_to(self.root))
        folder = self.root / 'logs/runtime-launch-old-root'
        folder.mkdir(parents=True, exist_ok=True)
        receipt = folder / 'receipt.json'
        receipt.write_text(json.dumps({'schema': 1, 'normal_runtime': True, 'project': str(old_root),
                                       'writers': writers, 'writers_complete': True, 'phase': 'starting'}))
        stream = folder / 'supervisor.stdout.log'
        stream.write_bytes(b'old controller log' * 32)
        return receipt, stream, writers

    def old_launch_budget(self, receipt):
        import runtime_logs
        return mock.patch.multiple(runtime_logs, MAX_LOG_BYTES=receipt.stat().st_size + 1,
                                   NORMAL_PAIR_RESERVE=0, EVENTS_RESERVE=0)

    def test_moved_launch_logs_are_counted_and_pruned_only_after_all_writers_exit(self):
        receipt, stream, writers = self.historical_launch()
        before = receipt.read_bytes()
        with self.patches(), self.old_launch_budget(receipt):
            report = runtime.prepare_log_budget(self.root)
        self.assertIn('logs/runtime-launch-old-root/supervisor.stdout.log', report['removed_files'])
        self.assertEqual(receipt.read_bytes(), before)
        self.assertFalse(stream.exists())

    def test_moved_launch_live_unknown_and_same_lifetime_writers_keep_logs(self):
        for case in ('live', 'denied', 'same-lifetime-other-image'):
            with self.subTest(case=case):
                receipt, stream, writers = self.historical_launch()
                self.identities = {writers[0]['pid']: dict(writers[0])} if case != 'denied' else {}
                if case == 'same-lifetime-other-image':
                    self.identities[writers[0]['pid']]['image'] = str(self.root / 'other-python.exe')
                with self.patches(), self.old_launch_budget(receipt):
                    if case == 'denied':
                        with mock.patch.object(runtime, 'process_identity', side_effect=PermissionError('native denial')), \
                                self.assertRaises(RuntimeError):
                            runtime.prepare_log_budget(self.root)
                    else:
                        with self.assertRaises(RuntimeError):
                            runtime.prepare_log_budget(self.root)
                self.assertTrue(stream.is_file())
                self.assertTrue(receipt.is_file())

    def test_moved_launch_pid_reuse_does_not_keep_dead_writer_logs(self):
        receipt, stream, writers = self.historical_launch()
        self.identities = {writer['pid']: dict(writer, created_filetime=writer['created_filetime'] + 1) for writer in writers}
        with self.patches(), self.old_launch_budget(receipt):
            runtime.prepare_log_budget(self.root)
        self.assertFalse(stream.exists())
        self.assertTrue(receipt.is_file())

    def test_moved_launch_incomplete_writer_list_keeps_logs_and_counts_them(self):
        receipt, stream, _ = self.historical_launch()
        report = json.loads(receipt.read_text())
        report['writers_complete'] = False
        receipt.write_text(json.dumps(report))
        with self.patches(), self.old_launch_budget(receipt), self.assertRaises(RuntimeError):
            runtime.prepare_log_budget(self.root)
        self.assertTrue(stream.is_file())
        self.assertTrue(receipt.is_file())


if __name__=='__main__':unittest.main()
