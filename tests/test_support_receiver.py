import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'support'))
import receiver

REPORT_ID = 'c' * 32
SUPPORT_URL = 'https://t.me/FactChainStore_bot?start=report_' + 'a' * 32


def bridge_ack(payload):
    return {'report_id': payload['report_id'], 'support_url': SUPPORT_URL, 'ignored': 'not persisted'}


def package(report_id=REPORT_ID, what='Зависло выключение', extra=()):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.writestr('report.json', json.dumps({'report_id': report_id, 'what': what, 'contact': '@fixture'}))
        if not any(name == 'manifest.json' for name, _ in extra):
            archive.writestr('manifest.json', json.dumps({'sources': [{'source': 'windows', 'status': 'unavailable'}]}))
        for name, data in extra:
            archive.writestr(name, data)
    return stream.getvalue()


class FakeGitHub:
    def __init__(self, fail_issue=0):
        self.calls, self.fail_issue = [], fail_issue

    def find_release(self, report_id):
        return None

    def find_issue(self, report_id):
        return None

    def create_release(self, report_id):
        self.calls.append('release')
        return {'id': 7, 'html_url': 'https://github.com/o/r/releases/tag/report-' + report_id}

    def upload_asset(self, release_id, report_id, body):
        self.calls.append('asset')
        return {'id': 9}

    def create_issue(self, title, body):
        self.calls.append('issue')
        if self.fail_issue:
            self.fail_issue -= 1
            raise urllib.error.URLError('down')
        self.title, self.body = title, body
        return {'number': 42, 'html_url': 'https://github.com/o/r/issues/42'}


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='support-')
        self.addCleanup(self.temporary.cleanup)

    def test_retry_after_failure_continues_without_a_second_card(self):
        github = FakeGitHub(fail_issue=1)
        service = receiver.Receiver(self.temporary.name, github)
        with self.assertRaises(urllib.error.URLError):
            service.handle(REPORT_ID, package())
        self.assertEqual(service.handle(REPORT_ID, package())['issue_number'], 42)
        self.assertEqual(service.handle(REPORT_ID, package())['issue_number'], 42)
        self.assertEqual(github.calls, ['release', 'asset', 'issue', 'issue'])
        self.assertIn('@fixture', github.body)
        self.assertIn('windows (unavailable)', github.body)

    def test_bridge_link_is_stable_on_retries_and_after_restart(self):
        github, bridge = FakeGitHub(), mock.Mock(side_effect=bridge_ack)
        service = receiver.Receiver(self.temporary.name, github, bridge)
        first = service.handle(REPORT_ID, package(extra=[('logs/error.log', 'failed')]))
        self.assertEqual(first, {'report_id': REPORT_ID, 'issue_number': 42, 'stage': 'done', 'support_url': SUPPORT_URL})
        service = receiver.Receiver(self.temporary.name, github, bridge)
        self.assertEqual(service.handle(REPORT_ID, package()), first)
        self.assertEqual([call.args[0]['issue_number'] for call in bridge.call_args_list], [None, 42])
        self.assertEqual(bridge.call_args.args[0]['logs'], [{'source': 'digest.txt', 'text': 'logs/error.log:1: failed'},
                                                            {'source': 'logs/error.log', 'text': 'failed'}])
        self.assertEqual(github.calls, ['release', 'asset', 'issue'])
        self.assertNotIn('ignored', service.state(REPORT_ID))

    def test_github_outage_returns_support_then_retry_resumes(self):
        github, bridge = FakeGitHub(fail_issue=1), mock.Mock(side_effect=bridge_ack)
        service = receiver.Receiver(self.temporary.name, github, bridge)
        first = service.handle(REPORT_ID, package())
        self.assertEqual(first, {'report_id': REPORT_ID, 'issue_number': None,
                                 'stage': 'support_ready', 'support_url': SUPPORT_URL})
        self.assertTrue((Path(self.temporary.name) / (REPORT_ID + '.zip')).is_file())
        self.assertEqual(service.handle(REPORT_ID, package())['stage'], 'done')
        self.assertEqual(github.calls, ['release', 'asset', 'issue', 'issue'])
        self.assertEqual(bridge.call_count, 2)

    def test_bridge_outage_does_not_lose_issue_and_done_retry_recovers(self):
        github = FakeGitHub()
        bridge = mock.Mock(side_effect=TimeoutError('unavailable'))
        service = receiver.Receiver(self.temporary.name, github, bridge)
        first = service.handle(REPORT_ID, package())
        self.assertEqual(first, {'report_id': REPORT_ID, 'issue_number': 42, 'stage': 'done', 'support_link_pending': True})
        bridge.side_effect = bridge_ack
        self.assertEqual(service.handle(REPORT_ID, package())['support_url'], SUPPORT_URL)
        self.assertEqual(bridge.call_args.args[0]['issue_number'], 42)
        self.assertEqual(github.calls, ['release', 'asset', 'issue'])

    def test_lost_bridge_ack_reposts_same_id_and_uses_shop_mapping(self):
        mapping, calls = {}, []
        def bridge(payload):
            calls.append(payload['report_id'])
            result = mapping.setdefault(payload['report_id'], bridge_ack(payload))
            if len(calls) <= 2:
                raise TimeoutError('response lost')
            return result
        service = receiver.Receiver(self.temporary.name, FakeGitHub(), bridge)
        self.assertTrue(service.handle(REPORT_ID, package())['support_link_pending'])
        self.assertEqual(service.handle(REPORT_ID, package())['support_url'], SUPPORT_URL)
        self.assertEqual(len(mapping), 1)
        self.assertEqual(calls, [REPORT_ID] * 3)

    def test_invalid_bridge_ack_is_never_exposed_or_saved(self):
        bridge = mock.Mock(return_value={'report_id': REPORT_ID, 'support_url': 'https://evil.example/'})
        service = receiver.Receiver(self.temporary.name, FakeGitHub(), bridge)
        self.assertTrue(service.handle(REPORT_ID, package())['support_link_pending'])
        self.assertNotIn('support_url', service.state(REPORT_ID))

    def test_logs_are_bounded_scrubbed_and_not_description_or_binary(self):
        extra = [('logs/binary.txt', b'\x00secret'), ('images/screen.png', b'png'),
                 ('logs/credentials.json', json.dumps({'credentials': {'value': 'nested-sensitive'},
                                                     'api_key': 'json-sensitive', 'reason': 'failure'})),
                 ('versions.json', json.dumps({'release_id': 'r1', 'gateway_version': 'g1'})),
                 ('diagnostics.json', '{"checks": ["failed"]}'),
                 ('logs/auth.log', 'Authorization: Bearer auth-sensitive\npassword="pass-sensitive"\n'
                                   'api_key=query-sensitive\nERROR tail'),
                 ('logs/events.jsonl', '{"token": "event-sensitive"}\n{"ok":false}\n')]
        extra += [('logs/%02d.log' % index, 'я' * 20000 + '\nERROR tail') for index in range(16)]
        body = package(what='description only', extra=extra)
        report, manifest, versions = receiver.inspect(REPORT_ID, body)
        payload = receiver.support_payload(REPORT_ID, body, report, manifest, versions, None)
        self.assertEqual((payload['release_id'], payload['gateway_version']), ('r1', 'g1'))
        self.assertEqual(payload['missing_sources'], ['windows'])
        self.assertLessEqual(len(payload['logs']), receiver.MAX_LOG_FILES)
        self.assertLessEqual(sum(len(log['text'].encode('utf-8')) for log in payload['logs']), receiver.MAX_LOG_TEXT + 1024)
        for log in payload['logs']:
            self.assertLessEqual(len(log['text'].encode('utf-8')), receiver.MAX_DIGEST + 1024)
            self.assertNotIn(log['source'], ('report.json', 'images/screen.png', 'logs/binary.txt'))
            if log['source'].endswith('.log'):
                self.assertTrue(log['text'].endswith('ERROR tail'))
        self.assertEqual([log['source'] for log in payload['logs'][:2]], ['digest.txt', 'diagnostics.json'])
        self.assertIn('ERROR tail  (×17)', payload['logs'][0]['text'])  # repeats are folded with a count
        # Check scrubbing separately so aggregate truncation cannot hide a failed redactor.
        small = package(extra=extra[:7])
        report, manifest, versions = receiver.inspect(REPORT_ID, small)
        text = json.dumps(receiver.support_payload(REPORT_ID, small, report, manifest, versions, None)['logs'])
        for secret in ('nested-sensitive', 'json-sensitive', 'auth-sensitive', 'pass-sensitive',
                       'query-sensitive', 'event-sensitive', 'description only'):
            self.assertNotIn(secret, text)

    def test_latest_run_comes_before_older_runs_and_digest_covers_every_file(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive:
            archive.writestr('report.json', json.dumps({'report_id': REPORT_ID, 'what': 'кнопки нет'}))
            def put(name, text, day):
                archive.writestr(zipfile.ZipInfo(name, (2026, 11, day, 12, 0, 0)), text)
            for index in range(30):  # many old runs, sorted by name before the new one
                put('logs/guest-gateway-boot-0%02d/runtime-serial.log' % index, 'old boot line\n' * 100, 3)
            put('logs/runtime-launch-ffff/work-controller.stdout.log', 'start\nWindows state unknown: qmp refused\nstop', 9)
            put('logs/runtime-launch-ffff/supervisor.stderr.log', '', 9)
            put('logs/diagnostics-latest.json', '{"gateway": "unknown"}', 9)
        body = stream.getvalue()
        report, manifest, versions = receiver.inspect(REPORT_ID, body)
        payload = receiver.support_payload(REPORT_ID, body, report, manifest, versions, None)
        sources = [log['source'] for log in payload['logs']]
        self.assertEqual(sources[:3], ['digest.txt', 'logs/diagnostics-latest.json', 'logs/runtime-launch-ffff/work-controller.stdout.log'])
        self.assertNotIn('logs/runtime-launch-ffff/supervisor.stderr.log', sources)  # empty files carry nothing
        self.assertIn('work-controller.stdout.log:2: Windows state unknown: qmp refused', payload['logs'][0]['text'])

    def test_long_log_keeps_its_start_and_its_end(self):
        text = 'launch arguments\n' + 'x' * 100000 + '\nlast error before stop'
        cut = receiver._excerpt(text, 8000)
        self.assertTrue(cut.startswith('launch arguments'))
        self.assertTrue(cut.endswith('last error before stop'))
        self.assertIn('пропущено', cut)
        self.assertLessEqual(len(cut.encode('utf-8')), 8000)

    def test_proxy_url_credentials_are_hidden_in_report_and_logs(self):
        address = 'http://alice:PASS_X@proxy.example:8080'
        body = package(what='Прокси ' + address, extra=[('logs/proxy.log', 'ERROR ' + address +
                       '\nВот конфиг: {"auth":{"kind":"basic","value":"EMBEDDED_X"}}')])
        report, manifest, versions = receiver.inspect(REPORT_ID, body)
        payload = receiver.support_payload(REPORT_ID, body, report, manifest, versions, None)
        text = json.dumps(payload)
        self.assertNotIn('alice', text)
        self.assertNotIn('PASS_X', text)
        self.assertNotIn('EMBEDDED_X', text)
        self.assertIn('proxy.example:8080', text)

    def test_archive_safety_still_applies_with_bridge(self):
        bridge = mock.Mock(side_effect=bridge_ack)
        service = receiver.Receiver(self.temporary.name, FakeGitHub(), bridge)
        for name in ('../escape.log', '/escape.log', 'c:escape.log', 'a\\escape.log'):
            # Windows' ZIP writer normalizes backslashes; patch both ZIP headers for this adversarial fixture.
            body = package(extra=[(name.replace('\\', '/'), 'text')])
            if '\\' in name:
                body = body.replace(name.replace('\\', '/').encode(), name.encode())
            with self.subTest(name=name), self.assertRaises(receiver.Rejected):
                service.handle(REPORT_ID, body)
        bridge.assert_not_called()

    def test_shop_transport_is_loopback_and_bounded_without_real_network(self):
        with self.assertRaises(ValueError):
            receiver.ShopBridge('https://example.org/reports', 'fixture-key')
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(bridge_ack({'report_id': REPORT_ID})).encode()
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch.object(receiver.urllib.request, 'build_opener', return_value=opener):
            result = receiver.ShopBridge(receiver.SHOP_URL, 'fixture-key')({'report_id': REPORT_ID})
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, receiver.SHOP_URL)
        self.assertEqual(request.headers['Authorization'], 'Bearer fixture-key')
        self.assertEqual(json.loads(request.data), {'report_id': REPORT_ID})
        self.assertEqual(result['support_url'], SUPPORT_URL)
        response.__enter__.return_value.read.assert_called_once_with(4096)

    def test_lost_issue_response_finds_the_issue_instead_of_a_second(self):
        github = FakeGitHub()
        github.create_issue = mock.Mock(side_effect=TimeoutError('response lost'))
        service = receiver.Receiver(self.temporary.name, github)
        with self.assertRaises(TimeoutError):
            service.handle(REPORT_ID, package())
        github.create_issue = mock.Mock()
        github.find_issue = mock.Mock(return_value={'number': 77})
        self.assertEqual(service.handle(REPORT_ID, package())['issue_number'], 77)
        github.create_issue.assert_not_called()

    def test_odd_manifest_types_never_create_anything(self):
        github = FakeGitHub()
        service = receiver.Receiver(self.temporary.name, github)
        result = service.handle(REPORT_ID, package(extra=[('versions.json', '[]')]))
        self.assertEqual(result['issue_number'], 42)
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive:
            archive.writestr('report.json', '[' * 5000 + ']' * 5000)
        with self.assertRaises(receiver.Rejected):
            service.handle('e' * 32, stream.getvalue())

    def test_garbage_foreign_or_unsafe_archives_are_refused(self):
        service = receiver.Receiver(self.temporary.name, FakeGitHub())
        for report_id, body in (('nothex', package()), (REPORT_ID, b'not a zip'), (REPORT_ID, package(report_id='d' * 32)),
                                (REPORT_ID, package(what='  ')), (REPORT_ID, package(extra=[('../escape.txt', 'x')]))):
            with self.subTest(report_id=report_id), self.assertRaises(receiver.Rejected):
                service.handle(report_id, body)
        self.assertEqual(list(Path(self.temporary.name).glob('*.zip')), [])

    def test_zip_bomb_and_rate_are_bounded(self):
        service = receiver.Receiver(self.temporary.name, FakeGitHub())
        with mock.patch.object(receiver, 'MAX_UNPACKED', 10), self.assertRaises(receiver.Rejected) as caught:
            service.handle(REPORT_ID, package())
        self.assertEqual(caught.exception.status, 413)
        self.assertEqual([service.allow('1.2.3.4') for _ in range(receiver.RATE_LIMIT + 1)][-2:], [True, False])
        self.assertTrue(service.allow('5.6.7.8'))


class ReceiverHttpTests(unittest.TestCase):
    def test_retry_of_finished_report_is_allowed_after_rate_limit(self):
        import threading
        import urllib.request
        with tempfile.TemporaryDirectory(prefix='support-http-') as directory:
            service = receiver.Receiver(directory, FakeGitHub())
            service.handle(REPORT_ID, package())
            for _ in range(receiver.RATE_LIMIT):
                self.assertTrue(service.allow('127.0.0.1'))
            server = receiver.ThreadingHTTPServer(('127.0.0.1', 0), receiver.handler_for(service))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            url = 'http://127.0.0.1:%d/v1/reports' % server.server_address[1]
            request = urllib.request.Request(url, data=package(), method='POST', headers={'X-Report-Id': REPORT_ID})
            with urllib.request.urlopen(request, timeout=10) as response:
                self.assertEqual(json.loads(response.read())['issue_number'], 42)
            other = urllib.request.Request(url, data=package('d' * 32), method='POST', headers={'X-Report-Id': 'd' * 32})
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(other, timeout=10)
            self.assertEqual(caught.exception.code, 429)

    def test_post_returns_the_issue_and_errors_are_json(self):
        import threading
        import urllib.request
        with tempfile.TemporaryDirectory(prefix='support-http-') as directory:
            server = receiver.ThreadingHTTPServer(('127.0.0.1', 0), receiver.handler_for(receiver.Receiver(directory, FakeGitHub())))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            base = 'http://127.0.0.1:' + str(server.server_address[1])
            body = package()
            request = urllib.request.Request(base + '/v1/reports', data=body, method='POST',
                                             headers={'X-Report-Id': REPORT_ID, 'Content-Type': 'application/zip'})
            with urllib.request.urlopen(request, timeout=10) as response:
                self.assertEqual(json.loads(response.read())['issue_number'], 42)
            wrong = urllib.request.Request(base + '/other', data=body, method='POST', headers={'X-Report-Id': REPORT_ID})
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(wrong, timeout=10)
            self.assertEqual(caught.exception.code, 404)
            self.assertIn('error', json.loads(caught.exception.read()))


if __name__ == '__main__':
    unittest.main()
