"""One user action stays traceable without putting its request in the journal."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import portable_app as app
import runtime_logs

ENV = 'POCKET_WINDOWS_ACTION_ID'


class ActionJournalTests(unittest.TestCase):
    def test_parent_id_reaches_result_child_event_and_safe_lifecycle(self):
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(os.environ, {ENV: 'd' * 32}):
            root = Path(temporary)
            secret = 'fixture-secret-never-in-events'
            def action(folder, request):
                self.assertEqual(request['password'], secret)
                runtime_logs.append_event(folder, 'fixture', 'child_event')
                return {'ok': False, 'code': 'credentials_needed', 'message': 'Нужно ввести пароль.'}
            output = io.StringIO()
            with io.TextIOWrapper(io.BytesIO(json.dumps({'password': secret}).encode('utf-8')), encoding='utf-8') as request, \
                    mock.patch.object(sys, 'argv', ['app', '--root', temporary, '--action', 'test-profile']), \
                    mock.patch.object(sys, 'stdin', request), \
                    mock.patch.object(app, 'test_connection', side_effect=action), contextlib.redirect_stdout(output):
                self.assertEqual(app.main(), 1)
            result = json.loads(output.getvalue())
            self.assertEqual(result.get('action_id'), 'd' * 32)
            self.assertEqual(result.get('advice'), 'Введи пароль заново в разделе «Подключения».')
            text = (root / 'logs/events.jsonl').read_text(encoding='utf-8')
            events = [json.loads(line) for line in text.splitlines()]
            self.assertEqual([event['code'] for event in events], ['action_started', 'child_event', 'action_finished'])
            self.assertTrue(all(event.get('action_id') == 'd' * 32 for event in events))
            self.assertNotIn(secret, text)
            self.assertNotIn('password', text)

    def test_direct_calls_get_distinct_ids_and_restore_the_environment_without_poll_noise(self):
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(os.environ):
            os.environ.pop(ENV, None)
            ids = []
            for _ in range(2):
                output = io.StringIO()
                with mock.patch.object(sys, 'argv', ['app', '--root', temporary, '--action', 'status']), \
                        mock.patch.object(app, 'runtime_status', return_value={'ok': True}), \
                        contextlib.redirect_stdout(output):
                    self.assertEqual(app.main(), 0)
                value = json.loads(output.getvalue()).get('action_id', '')
                self.assertRegex(value, r'\A[a-f0-9]{32}\Z')
                ids.append(value)
                self.assertNotIn(ENV, os.environ)
            self.assertNotEqual(ids[0], ids[1])
            self.assertFalse((Path(temporary) / 'logs/events.jsonl').exists())

    def test_event_id_survives_truncation_and_invalid_environment_is_not_logged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with mock.patch.dict(os.environ, {ENV: 'e' * 32}):
                self.assertTrue(runtime_logs.append_event(root, 'fixture', 'large', rows=['x' * 1000] * 20))
            with mock.patch.dict(os.environ, {ENV: 'not-an-id-or-a-public-field'}):
                self.assertTrue(runtime_logs.append_event(root, 'fixture', 'plain'))
            records = [json.loads(line) for line in (root / 'logs/events.jsonl').read_text().splitlines()]
            self.assertTrue(records[0]['truncated'])
            self.assertEqual(records[0].get('action_id'), 'e' * 32)
            self.assertNotIn('action_id', records[1])

    def test_unhandled_error_records_only_its_type_and_restores_parent_id(self):
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(os.environ, {ENV: 'f' * 32}):
            secret = 'fixture-secret-error-details'
            with mock.patch.object(sys, 'argv', ['app', '--root', temporary, '--action', 'diagnose']), \
                    mock.patch.object(app, '_execute_action', side_effect=RuntimeError(secret)), \
                    self.assertRaisesRegex(RuntimeError, secret):
                app.main()
            self.assertEqual(os.environ[ENV], 'f' * 32)
            text = (Path(temporary) / 'logs/events.jsonl').read_text(encoding='utf-8')
            events = [json.loads(line) for line in text.splitlines()]
            self.assertEqual([event['code'] for event in events], ['action_started', 'action_error'])
            self.assertTrue(all(event['action_id'] == 'f' * 32 for event in events))
            self.assertEqual(events[-1]['result_code'], 'RuntimeError')
            self.assertNotIn(secret, text)


if __name__ == '__main__':
    unittest.main()
