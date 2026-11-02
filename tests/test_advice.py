from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import advice
import portable_app as app


class AdviceCatalogTests(unittest.TestCase):
    def test_every_problem_code_the_program_can_show_has_advice(self):
        codes = set(app.CHECK_INFO) | set(app.CONNECTION_ERRORS) | set(app.START_MESSAGES) - {'ready', 'stopped'}
        codes |= {'connection_failed', 'host_not_ready', 'low_memory', 'runtime_busy', 'test_pending',
                  'credentials_needed', 'shutdown_not_confirmed'}
        self.assertEqual(sorted(code for code in codes if code not in advice.ADVICE), [])

    def test_entries_are_complete_short_actions_and_have_no_stray_codes(self):
        known = set(app.CHECK_INFO) | set(app.CONNECTION_ERRORS) | set(app.START_MESSAGES)
        for code, entry in advice.ADVICE.items():
            with self.subTest(code=code):
                self.assertIsInstance(entry, str)
                self.assertTrue(entry.endswith('.'))
                self.assertLessEqual(len(entry), 120)
                self.assertNotRegex(entry, r'Возможная причина|Что попробовать|[\r\n]')
                self.assertTrue(code in known or code in {'connection_failed', 'host_not_ready', 'low_memory',
                                'runtime_busy', 'test_pending', 'credentials_needed', 'shutdown_not_confirmed'})

    def test_tip_is_one_specific_step_and_is_empty_for_success(self):
        self.assertEqual(advice.tip('connection'), 'Добавь или импортируй подключение.')
        self.assertEqual(advice.tip('connection_verified'), '')

    def test_python_and_launcher_use_the_same_visible_advice_limit(self):
        bridge = (Path(__file__).resolve().parents[1] / 'launcher-wpf/Bridge.cs').read_text(encoding='utf-8-sig')
        limit = int(re.search(r'const int AdviceMaxLength = (\d+);', bridge)[1])
        self.assertEqual((advice.MAX_ADVICE_CHARS, limit), (120, 120))

    def test_failed_check_keeps_known_reason_and_advice_separate(self):
        host = {'windows': True, 'x64': False, 'whpx': False, 'ram_total_mib': 8192, 'ram_available_mib': 4096,
                'logical_processors': 4, 'admin': False, 'build': 26100}
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            result = app.preflight(Path(folder), host, full=False)
        check = result['checks']['windows_x64']
        self.assertEqual(check['advice'], advice.tip('windows_x64'))
        self.assertNotIn(check['advice'], check['detail'])
        self.assertNotIn('Возможная причина', check['detail'])
        blocker = next(item for item in result['blockers'] if item['code'] == 'windows_x64')
        self.assertEqual(blocker['advice'], check['advice'])
        self.assertNotIn('advice', result['checks']['settings'])


if __name__ == '__main__':
    unittest.main()
