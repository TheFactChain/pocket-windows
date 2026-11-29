"""Unit and security tests for the redesigned support bot, tools, ZIP ingestion, and quiet tickets."""
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'shop-bot'))
sys.path.insert(0, str(ROOT / 'support'))

from shop import assistant, db, store, texts, tickets
import broker_client
import inference_broker
import tools as support_tools

NOW = 6_000_000


class SupportRedesignTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.temp.name) / 'shop.sqlite'))
        store.upsert_user(self.conn, 10, 'buyer10', 'Buyer', NOW)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def test_broker_allows_only_strict_readonly_tool_allowlist(self):
        good = inference_broker.prepare_request({
            'model': 'gpt-6.1-terra', 'stream': True, 'input': [],
            'tools': support_tools.TOOL_SCHEMAS,
        })
        self.assertEqual(len(good['tools']), 6)
        self.assertEqual(good['tool_choice'], 'auto')
        for bad_tool in (
            [{'type': 'function', 'name': 'bash'}],
            [{'type': 'web_search_preview'}],
            [{'type': 'function', 'name': 'check_my_proxies'}] * 8,
        ):
            with self.assertRaises(ValueError):
                inference_broker.prepare_request({'model': 'gpt-6.1-terra', 'stream': True, 'tools': bad_tool})

    def test_web_search_query_scrubs_pii_and_secrets(self):
        q = support_tools.scrub_query('user@mail.ru @nick 192.168.1.5 +7 904 970-33-37 order 01ef3a26 sk-ant-sid01-abc error 0x80370102')
        self.assertNotIn('user@mail.ru', q)
        self.assertNotIn('@nick', q)
        self.assertNotIn('192.168.1.5', q)
        self.assertNotIn('01ef3a26', q)
        self.assertNotIn('sk-ant', q)
        self.assertIn('0x80370102', q)

    def test_extract_json_object_handles_fences_and_prose(self):
        self.assertEqual(broker_client.extract_json_object('```json\n{"reply":"ok","scope":"support"}\n```')['reply'], 'ok')
        self.assertEqual(broker_client.extract_json_object('Ответ:\n{"reply":"да","scope":"support"}\nГотово.')['reply'], 'да')
        broken = 'Абзац 1.\n\nАбзац 2?","scope":"support","bug":null,"attention":null,"resolved":false,"memory":"ok","escalate":false,"escalate_reason":""}'
        parsed = broker_client.extract_json_object(broken)
        self.assertEqual(parsed['reply'], 'Абзац 1.\n\nАбзац 2?')
        self.assertEqual(parsed['scope'], 'support')
        with self.assertRaises(ValueError):
            assistant.validate_answer({'scope': 'support', 'bug': None, 'reply': broken}, {'reports': []})

    def test_zip_report_ingestion_extracts_logs_and_blocks_traversal(self):
        ticket, _ = tickets.for_message(self.conn, 10, 'ZIP test', NOW)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('../evil.txt', 'ignored')
            zf.writestr('diagnostics.json', json.dumps({'release_id': '2026.11.11.1', 'token': 'SECRET123'}))
            zf.writestr('digest.txt', 'CRITICAL_SERVICE_FAILED 0x5A password=supersecret')
        info = assistant.ingest_zip_report(self.conn, ticket['id'], 10, buf.getvalue(), NOW + 1)
        self.assertEqual(info['files'], 2)
        self.assertEqual(info['release_id'], '2026.11.11.1')
        ctx = assistant.context(self.conn, ticket['id'])
        self.assertEqual(len(ctx['reports']), 1)
        dumped = json.dumps(ctx['reports'], ensure_ascii=False)
        self.assertIn('CRITICAL_SERVICE_FAILED', dumped)
        self.assertNotIn('supersecret', dumped)
        self.assertNotIn('SECRET123', dumped)
        self.assertNotIn('evil.txt', dumped)

    def test_can_send_blocks_after_human_and_draft_lifecycle(self):
        ticket, _ = tickets.for_message(self.conn, 10, 'Hello', NOW)
        tid = ticket['id']
        assistant.add_message(self.conn, tid, 'user', 'u:1', 'Помогите', NOW + 1)
        self.assertTrue(assistant.can_send(self.conn, tid, 1))
        assistant.add_message(self.conn, tid, 'human', 'h:1', 'Я уже отвечаю', NOW + 2)
        self.assertFalse(assistant.can_send(self.conn, tid, 1))
        assistant.save_draft(self.conn, tid, 1, 'Черновик ответа', 'Спор', 'Факт 1', NOW + 3)
        taken = assistant.take_draft(self.conn, tid, 1)
        self.assertEqual(taken['reply'], 'Черновик ответа')
        self.assertIsNone(assistant.take_draft(self.conn, tid, 1))

    def test_isp_naming_and_abuse_handoff_and_tools_dispatch(self):
        self.assertEqual(texts.PX_KIND['proxy-isp'], 'ISP-прокси')
        self.assertTrue(assistant.requires_human('контора пидорасов где мой прокси'))
        state = {'tools_called': [], 'escalated': False, 'escalate_reason': '', 'draft_reply': ''}
        res = support_tools.execute_tool('search_kb', {'module': 'v2'}, {}, ROOT / 'support' / 'kb', state)
        self.assertIn('PocketSetup.exe', res['text'])
        res2 = support_tools.execute_tool('escalate_with_draft', {'reason': 'Спор по прокси', 'draft_reply': 'Ответ'}, {}, ROOT / 'support' / 'kb', state)
        self.assertTrue(res2['ok'])
        self.assertTrue(state['escalated'])
        with self.assertRaises(ValueError):
            support_tools.execute_tool('shell', {}, {}, ROOT / 'support' / 'kb', state)

    def test_stale_bot_turns_reset_and_paragraphs_and_quiet_pxr_preserved(self):
        import ast
        ticket, _ = tickets.for_message(self.conn, 10, 'Старый вопрос', NOW)
        tid = ticket['id']
        for i in range(5):
            assistant.add_message(self.conn, tid, 'user', f'u:old:{i}', 'Вопрос', NOW + i * 60)
            assistant.add_message(self.conn, tid, 'assistant', f'a:old:{i}', 'Ответ', NOW + i * 60 + 10)
        self.assertEqual(assistant.consecutive_bot_turns(self.conn, tid), 5)
        # New question after >6h gap resets active session turn counter.
        assistant.add_message(self.conn, tid, 'user', 'u:new:1', 'Где общая папка?', NOW + 2 * 86400)
        self.assertEqual(assistant.consecutive_bot_turns(self.conn, tid), 0)
        self.assertEqual(assistant.MAX_BOT_TURNS_WITHOUT_HUMAN, 6)
        ans = assistant.validate_answer({'scope': 'support', 'bug': None, 'reply': 'Абзац 1.\n\n\nАбзац 2.'}, {'reports': []})
        self.assertEqual(ans['reply'], 'Абзац 1.\n\nАбзац 2.')
        src = (ROOT / 'shop-bot' / 'shop' / 'support.py').read_text(encoding='utf-8')
        tree = ast.parse(src)
        prefixes = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == 'QUIET_UNDELIVERED_PREFIXES' for t in n.targets))
        self.assertTrue('pxr:6:1795910399:0'.startswith(prefixes))


if __name__ == '__main__':
    unittest.main()
