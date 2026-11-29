"""Durable private media work, independent of Telegram and recognition packages."""
import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'shop-bot'))
from shop import assistant, db, media, store, tickets

NOW = 5_000_000
IMAGE = {'kind': 'image', 'file_id': 'telegram-photo', 'mime': 'image/jpeg', 'size': 100}
AUDIO = {'kind': 'audio', 'file_id': 'telegram-voice', 'mime': 'audio/ogg', 'size': 100, 'duration': 5}
JPEG_URL = 'data:image/jpeg;base64,' + base64.b64encode(b'\xff\xd8\xfffixture').decode()


class MediaQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / 'shop.sqlite')
        self.conn = db.connect(self.path)
        for uid in (7, 8):
            store.upsert_user(self.conn, uid, 'buyer' + str(uid), 'Buyer', NOW)
        self.ticket, _ = tickets.for_message(self.conn, 7, 'Media', NOW)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def queued(self, source='in:7:1', descriptor=IMAGE, caption=''):
        assistant.add_message(self.conn, self.ticket['id'], 'user', source, caption or 'Вложение', NOW)
        return media.queue(self.conn, source, self.ticket['id'], 7, descriptor, caption, NOW)

    def test_queue_survives_restart_and_duplicate_does_not_spend_quota(self):
        first = self.queued()
        self.assertTrue(first['created'])
        for unused in range(20):
            self.assertFalse(media.queue(self.conn, 'in:7:1', self.ticket['id'], 7, IMAGE, '', NOW)['created'])
        self.conn.close()
        self.conn = db.connect(self.path)
        job = media.claim(self.conn, NOW + 1)
        self.assertEqual(job['source_key'], 'in:7:1')
        self.assertTrue(media.has_pending(self.conn, self.ticket['id']))
        self.assertIsNone(media.claim(self.conn, NOW + 2))
        self.assertIsNotNone(media.claim(self.conn, NOW + 182))

    def test_enqueue_participates_in_callers_message_and_job_transaction(self):
        with self.assertRaises(RuntimeError):
            with db.tx(self.conn):
                self.conn.execute('INSERT INTO support_messages(ticket_id,role,source_key,text,image_id,created_at) VALUES (?,?,?,?,?,?)',
                                  (self.ticket['id'], 'user', 'in:7:atomic', 'Фото', '', NOW))
                self.conn.execute('INSERT INTO support_jobs(ticket_id,revision,due_at) VALUES (?,?,?)', (self.ticket['id'], 1, NOW))
                media.enqueue(self.conn, 'in:7:atomic', self.ticket['id'], 7, IMAGE, '', NOW)
                raise RuntimeError('caller interrupted')
        self.assertIsNone(self.conn.execute("SELECT 1 FROM support_messages WHERE source_key='in:7:atomic'").fetchone())
        self.assertIsNone(self.conn.execute('SELECT 1 FROM support_jobs WHERE ticket_id=?', (self.ticket['id'],)).fetchone())
        self.assertIsNone(tickets.kv_get(self.conn, media.job_key('in:7:atomic')))
        self.assertIsNone(tickets.kv_get(self.conn, 'support-media-budget:all'))

    def test_caught_enqueue_limit_keeps_original_message_without_half_spent_budget(self):
        spent = {'hour': NOW // 3600, 'hour_used': 10, 'day': NOW // 86400, 'day_used': 10}
        tickets.kv_set(self.conn, 'support-media-budget:7', json.dumps(spent))
        with db.tx(self.conn):
            self.conn.execute('INSERT INTO support_messages(ticket_id,role,source_key,text,image_id,created_at) VALUES (?,?,?,?,?,?)',
                              (self.ticket['id'], 'user', 'in:7:capped', 'Фото', '', NOW))
            try:
                media.enqueue(self.conn, 'in:7:capped', self.ticket['id'], 7, IMAGE, '', NOW)
            except media.MediaLimit:
                pass
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM support_messages WHERE source_key='in:7:capped'").fetchone())
        self.assertIsNone(tickets.kv_get(self.conn, 'support-media-budget:all'))
        self.assertEqual(json.loads(tickets.kv_get(self.conn, 'support-media-budget:7')), spent)
        self.assertIsNone(tickets.kv_get(self.conn, media.job_key('in:7:capped')))

    def test_manager_chat_media_has_no_customer_ticket_or_messages(self):
        mapping = {'manager_chat': True, 'owner': 1}
        job = media.queue(self.conn, 'manager:1:90', 0, 1, AUDIO, '', NOW, mapping)
        self.assertTrue(job['created'])
        self.assertEqual(media.claim(self.conn, NOW + 1)['owner_request'], mapping)
        media.save_result(self.conn, job['key'], {'kind': 'audio', 'text': 'Наш Proxy работает с YouTube.'}, NOW + 2)
        self.assertEqual(media.claim(self.conn, NOW + 2)['result']['text'], 'Наш Proxy работает с YouTube.')
        self.assertTrue(media.finish(self.conn, job['key'], NOW + 3))
        self.assertFalse(media.queue(self.conn, 'manager:1:90', 0, 1, AUDIO, '', NOW + 4, mapping)['created'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM support_messages').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM support_jobs').fetchone()[0], 0)
        self.assertEqual(media.attachments(self.conn, 0), [])
        second = media.queue(self.conn, 'manager:1:91', 0, 1, AUDIO, '', NOW + 5, mapping)
        for unused in range(3):
            media.failed(self.conn, second['key'], NOW + 6)
        self.assertFalse(media.has_pending(self.conn, 0))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM support_messages').fetchone()[0], 0)

    def test_manager_chat_request_shape_and_identity_are_strict(self):
        for ticket_id, uid, mapping in ((0, 1, None), (0, 1, {'manager_chat': 1, 'owner': 1}),
                                      (0, 1, {'manager_chat': True, 'owner': 2}), (0, 0, {'manager_chat': True, 'owner': 0}),
                                      (self.ticket['id'], 1, {'manager_chat': True, 'owner': 1}),
                                      (0, 1, {'manager_chat': True, 'owner': 1, 'ticket_id': 0})):
            with self.subTest(ticket=ticket_id, user=uid, mapping=mapping), self.assertRaises(ValueError):
                media.queue(self.conn, 'manager:invalid', ticket_id, uid, AUDIO, '', NOW, mapping)

    def test_foreign_buyer_and_invalid_descriptor_do_not_create_jobs(self):
        assistant.add_message(self.conn, self.ticket['id'], 'user', 'in:7:1', 'Фото', NOW)
        with self.assertRaises(ValueError):
            media.queue(self.conn, 'in:7:1', self.ticket['id'], 8, IMAGE, '', NOW)
        for bad in (dict(AUDIO, duration=181), dict(IMAGE, size=9 * 1024 * 1024), dict(IMAGE, file_id=''), dict(AUDIO, mime='text/html')):
            with self.assertRaises(ValueError):
                media.queue(self.conn, 'in:7:1', self.ticket['id'], 7, bad, '', NOW)
        self.assertFalse(media.has_pending(self.conn, self.ticket['id']))

    def test_audio_completion_updates_original_message_and_cancels_stale_answer(self):
        job = self.queued(descriptor=AUDIO, caption='Про запуск')
        revision = self.conn.execute('SELECT revision FROM support_jobs WHERE ticket_id=?', (self.ticket['id'],)).fetchone()[0]
        media.save_result(self.conn, job['key'], {'kind': 'audio', 'text': 'YouTube тормозит. password=PRIVATE'}, NOW + 1)
        resumed = media.claim(self.conn, NOW + 2)
        self.assertEqual(resumed['status'], 'ready')
        self.assertNotIn('PRIVATE', resumed['result']['text'])
        media.finish(self.conn, job['key'], NOW + 2)
        self.assertFalse(media.has_pending(self.conn, self.ticket['id']))
        row = self.conn.execute("SELECT text FROM support_messages WHERE source_key='in:7:1'").fetchone()
        self.assertIn('YouTube тормозит', row['text'])
        self.assertIn('Про запуск', row['text'])
        self.assertFalse(assistant.can_send(self.conn, self.ticket['id'], revision))
        self.assertFalse(media.finish(self.conn, job['key'], NOW + 3))

    def test_images_are_private_and_only_two_payloads_are_retained(self):
        for index in range(3):
            job = self.queued(source='in:7:%d' % index)
            media.save_result(self.conn, job['key'], {'kind': 'image', 'image_url': JPEG_URL, 'text': ''}, NOW + 1)
            media.finish(self.conn, job['key'], NOW + 2)
        self.assertEqual(len(media.attachments(self.conn, self.ticket['id'])), 2)
        other, _ = tickets.for_message(self.conn, 8, 'Other', NOW)
        self.assertEqual(media.attachments(self.conn, other['id']), [])
        records = [json.loads(row[0]) for row in self.conn.execute("SELECT value FROM kv WHERE key LIKE 'support-media-job:%'")]
        self.assertEqual(sum(bool(item.get('result', {}).get('image_url')) for item in records), 2)

    def test_owner_media_is_bound_to_current_request_and_never_rewrites_customer(self):
        self.queued(source='in:7:before')
        assistant.queue_consultation(self.conn, self.ticket['id'], 1, 1, 'Нужен совет.', NOW + 1)
        mapping = {'ticket_id': self.ticket['id'], 'request': 1, 'owner': 1}
        job = media.queue(self.conn, 'owner:1:90', self.ticket['id'], 1, AUDIO, '', NOW + 2, mapping)
        original = self.conn.execute("SELECT text FROM support_messages WHERE source_key='in:7:before'").fetchone()[0]
        media.save_result(self.conn, job['key'], {'kind': 'audio', 'text': 'Квоты трафика нет.'}, NOW + 3)
        media.finish(self.conn, job['key'], NOW + 3)
        self.assertEqual(self.conn.execute("SELECT text FROM support_messages WHERE source_key='in:7:before'").fetchone()[0], original)
        assistant.accept_owner_advice(self.conn, mapping, 1, 'Квоты трафика нет.', NOW + 4)
        self.assertFalse(media.queue(self.conn, 'owner:1:90', self.ticket['id'], 1, AUDIO, '', NOW + 5, mapping)['created'])
        with self.assertRaises(ValueError):
            media.queue(self.conn, 'owner:2:91', self.ticket['id'], 2, AUDIO, '', NOW + 3, mapping)

    def test_three_failures_release_customer_job_with_honest_result(self):
        job = self.queued()
        for n in range(3):
            media.failed(self.conn, job['key'], NOW + n)
        self.assertFalse(media.has_pending(self.conn, self.ticket['id']))
        text = self.conn.execute("SELECT text FROM support_messages WHERE source_key='in:7:1'").fetchone()[0]
        self.assertIn('не удалось', text)

    def test_customer_quota_is_atomic_and_other_customer_is_independent(self):
        for index in range(10):
            self.queued(source='in:7:q%d' % index)
        assistant.add_message(self.conn, self.ticket['id'], 'user', 'in:7:overflow', 'Фото', NOW)
        with self.assertRaises(media.MediaLimit):
            media.queue(self.conn, 'in:7:overflow', self.ticket['id'], 7, IMAGE, '', NOW)
        other, _ = tickets.for_message(self.conn, 8, 'Other', NOW)
        assistant.add_message(self.conn, other['id'], 'user', 'in:8:1', 'Фото', NOW)
        self.assertTrue(media.queue(self.conn, 'in:8:1', other['id'], 8, IMAGE, '', NOW)['created'])

    def test_global_limit_does_not_spend_customer_budget_on_rejected_job(self):
        tickets.kv_set(self.conn, 'support-media-budget:all', json.dumps({'hour': NOW // 3600, 'hour_used': 100, 'day': NOW // 86400, 'day_used': 100}))
        assistant.add_message(self.conn, self.ticket['id'], 'user', 'in:7:limit', 'Фото', NOW)
        with self.assertRaises(media.MediaLimit):
            media.queue(self.conn, 'in:7:limit', self.ticket['id'], 7, IMAGE, '', NOW)
        self.assertIsNone(tickets.kv_get(self.conn, 'support-media-budget:7'))
        self.assertFalse(media.has_pending(self.conn, self.ticket['id']))

    def test_shared_result_validator_is_side_effect_free_and_rejects_non_jpeg_urls(self):
        original = {'kind': 'audio', 'text': 'password=PRIVATE'}
        safe = media.validate_result(original)
        self.assertNotIn('PRIVATE', safe['text'])
        self.assertIn('PRIVATE', original['text'])
        self.assertEqual(media.validate_result({'kind': 'image', 'image_url': JPEG_URL, 'text': ''})['image_url'], JPEG_URL)
        with self.assertRaises(ValueError):
            media.validate_result({'kind': 'image', 'image_url': 'https://example.com/private', 'text': ''})

    def test_daily_limit_survives_hour_changes_and_resets_next_day(self):
        start = (NOW // 86400) * 86400
        for index in range(30):
            source = 'in:7:daily%d' % index
            assistant.add_message(self.conn, self.ticket['id'], 'user', source, 'Фото', NOW)
            media.queue(self.conn, source, self.ticket['id'], 7, IMAGE, '', start + index // 10 * 3600 + 1)
        assistant.add_message(self.conn, self.ticket['id'], 'user', 'in:7:next', 'Фото', NOW)
        with self.assertRaises(media.MediaLimit):
            media.queue(self.conn, 'in:7:next', self.ticket['id'], 7, IMAGE, '', start + 3 * 3600 + 1)
        self.assertTrue(media.queue(self.conn, 'in:7:next', self.ticket['id'], 7, IMAGE, '', start + 86400 + 1)['created'])

    def test_attachments_only_include_unanswered_user_burst_and_media_debounce_is_three_seconds(self):
        first = self.queued(source='in:7:img1')
        media.save_result(self.conn, first['key'], {'kind': 'image', 'image_url': JPEG_URL, 'text': ''}, NOW + 1)
        media.finish(self.conn, first['key'], NOW + 2)
        self.assertIsNone(assistant.claim_job(self.conn, NOW + 4))
        self.assertIsNotNone(assistant.claim_job(self.conn, NOW + 5))
        self.assertEqual([item['source_key'] for item in media.attachments(self.conn, self.ticket['id'])], ['in:7:img1'])
        # Assistant reply clears prior images from attachments so images_withheld_count never sticks.
        assistant.add_message(self.conn, self.ticket['id'], 'assistant', 'assistant:1:1', 'Ответ поддержки.', NOW + 6)
        self.assertEqual(media.attachments(self.conn, self.ticket['id']), [])
        assistant.add_message(self.conn, self.ticket['id'], 'user', 'in:7:txt1', 'А сколько стоит прокси?', NOW + 7)
        self.assertEqual(media.attachments(self.conn, self.ticket['id']), [])
        # New image after the reply is returned, and cleared again after a human reply.
        second = self.queued(source='in:7:img2')
        media.save_result(self.conn, second['key'], {'kind': 'image', 'image_url': JPEG_URL, 'text': ''}, NOW + 8)
        media.finish(self.conn, second['key'], NOW + 9)
        self.assertEqual([item['source_key'] for item in media.attachments(self.conn, self.ticket['id'])], ['in:7:img2'])
        assistant.add_message(self.conn, self.ticket['id'], 'human', 'human:1:1', 'Проверил скрин.', NOW + 10)
        self.assertEqual(media.attachments(self.conn, self.ticket['id']), [])

    def test_attachments_with_through_message_id_survives_escalated_assistant_reply(self):
        old_img = self.queued(source='in:7:old')
        media.save_result(self.conn, old_img['key'], {'kind': 'image', 'image_url': JPEG_URL, 'text': ''}, NOW + 1)
        media.finish(self.conn, old_img['key'], NOW + 2)
        assistant.add_message(self.conn, self.ticket['id'], 'assistant', 'assistant:1:1', 'Первый ответ.', NOW + 3)
        cur_img = self.queued(source='in:7:cur')
        media.save_result(self.conn, cur_img['key'], {'kind': 'image', 'image_url': JPEG_URL, 'text': ''}, NOW + 4)
        media.finish(self.conn, cur_img['key'], NOW + 5)
        assistant.add_message(self.conn, self.ticket['id'], 'user', 'in:7:note', 'Вот скрин ошибки', NOW + 6)
        through_id = self.conn.execute("SELECT id FROM support_messages WHERE source_key='in:7:note'").fetchone()[0]
        # Escalated assistant reply lands before deliver_owner_question reads attachments.
        assistant.add_message(self.conn, self.ticket['id'], 'assistant', 'assistant:1:2', 'Изображение передано сотруднику.', NOW + 7)
        later_img = self.queued(source='in:7:later')
        media.save_result(self.conn, later_img['key'], {'kind': 'image', 'image_url': JPEG_URL, 'text': ''}, NOW + 8)
        media.finish(self.conn, later_img['key'], NOW + 9)
        self.assertEqual([item['source_key'] for item in media.attachments(self.conn, self.ticket['id'], through_id)], ['in:7:cur'])
        self.assertEqual([item['source_key'] for item in media.attachments(self.conn, self.ticket['id'])], ['in:7:later'])


if __name__ == '__main__':
    unittest.main()
