from pathlib import Path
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

    def test_entries_have_a_cause_and_a_step_and_no_stray_codes(self):
        known = set(app.CHECK_INFO) | set(app.CONNECTION_ERRORS) | set(app.START_MESSAGES)
        for code, entry in advice.ADVICE.items():
            with self.subTest(code=code):
                self.assertEqual(len(entry), 2)
                self.assertTrue(all(isinstance(text, str) and text.endswith('.') for text in entry))
                self.assertTrue(code in known or code in {'connection_failed', 'host_not_ready', 'low_memory',
                                'runtime_busy', 'test_pending', 'credentials_needed', 'shutdown_not_confirmed'})

    def test_tip_reads_as_one_sentence_pair_and_is_empty_for_success(self):
        self.assertIn('Что попробовать:', advice.tip('whpx'))
        self.assertEqual(advice.tip('connection_verified'), '')

    def test_failed_check_carries_the_advice_in_its_detail(self):
        host = {'windows': True, 'x64': False, 'whpx': False, 'ram_total_mib': 8192, 'ram_available_mib': 4096,
                'logical_processors': 4, 'admin': False, 'build': 26100}
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            result = app.preflight(Path(folder), host, full=False)
        self.assertIn('Что попробовать:', result['checks']['windows_x64']['detail'])
        self.assertNotIn('Что попробовать:', result['checks']['settings']['detail'])  # a passed check stays quiet


if __name__ == '__main__':
    unittest.main()
