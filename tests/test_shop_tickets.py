import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, store, tickets  # noqa: E402

NOW = 5_000_000
DAY = 86400


class TicketTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        store.upsert_user(self.conn, 8, 'other', 'Other', NOW)

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def new(self, user=7, when=NOW):
        ticket, kind = tickets.for_message(self.conn, user, 'вопрос', when)
        tickets.set_topic(self.conn, ticket['id'], 100 + ticket['id'])
        return tickets.by_id(self.conn, ticket['id']), kind

    def test_one_open_ticket_per_buyer(self):
        first, kind = self.new()
        again, kind2 = tickets.for_message(self.conn, 7, 'другое', NOW + 10)
        self.assertEqual((kind, kind2, again['id']), ('new', 'existing', first['id']))
        self.assertEqual(tickets.for_message(self.conn, 8, '', NOW)[1], 'new')

    def test_a_message_soon_after_closing_reopens_the_same_ticket_and_later_one_starts_a_new_one(self):
        first, _ = self.new()
        tickets.close(self.conn, first['id'], NOW + 100)
        reopened, kind = tickets.for_message(self.conn, 7, '', NOW + 100 + 2 * DAY)
        self.assertEqual((kind, reopened['id'], reopened['status']), ('reopened', first['id'], 'open'))
        tickets.close(self.conn, first['id'], NOW + 200)
        fresh, kind = tickets.for_message(self.conn, 7, '', NOW + 200 + 4 * DAY)
        self.assertEqual(kind, 'new')
        self.assertNotEqual(fresh['id'], first['id'])

    def test_only_one_admin_is_in_charge_and_the_change_is_reported(self):
        ticket, _ = self.new()
        row, previous = tickets.assign(self.conn, ticket['id'], 1, NOW)
        self.assertEqual((row['assignee'], previous), (1, None))
        row, previous = tickets.assign(self.conn, ticket['id'], 2, NOW + 1)
        self.assertEqual((row['assignee'], previous), (2, 1))
        tickets.close(self.conn, ticket['id'], NOW + 2)
        self.assertIsNone(tickets.assign(self.conn, ticket['id'], 3, NOW + 3))

    def test_closing_twice_and_reopening_a_removed_topic_do_nothing(self):
        ticket, _ = self.new()
        self.assertIsNotNone(tickets.close(self.conn, ticket['id'], NOW))
        self.assertIsNone(tickets.close(self.conn, ticket['id'], NOW + 1))
        tickets.mark_topic_deleted(self.conn, ticket['id'])
        self.assertIsNone(tickets.reopen(self.conn, ticket['id'], NOW + 2))
        self.assertIsNone(tickets.by_topic(self.conn, ticket['topic_id']))

    def test_ticket_is_found_by_its_topic(self):
        first, _ = self.new(7)
        second, _ = self.new(8)
        self.assertEqual(tickets.by_topic(self.conn, second['topic_id'])['user_id'], 8)
        self.assertEqual(tickets.by_topic(self.conn, first['topic_id'])['user_id'], 7)
        self.assertIsNone(tickets.by_topic(self.conn, 99999))

    def test_a_waiting_buyer_is_reported_once_and_only_until_somebody_answers(self):
        ticket, _ = self.new()
        tickets.note_in(self.conn, ticket['id'], NOW)
        self.assertEqual(tickets.waiting(self.conn, NOW + 14 * 60, 15), [])
        self.assertEqual([t['id'] for t in tickets.waiting(self.conn, NOW + 15 * 60, 15)], [ticket['id']])
        tickets.mark_nudged(self.conn, ticket['id'])
        self.assertEqual(tickets.waiting(self.conn, NOW + 99 * 60, 15), [])
        tickets.note_in(self.conn, ticket['id'], NOW + 3600)  # follow-up during the same wait does not re-arm nudges
        self.assertEqual(tickets.waiting(self.conn, NOW + 3600 + 15 * 60, 15), [])
        tickets.note_out(self.conn, ticket['id'], NOW + 3600 + 60)
        tickets.note_in(self.conn, ticket['id'], NOW + 7200)  # new wait after a reply arms again
        self.assertEqual(len(tickets.waiting(self.conn, NOW + 7200 + 15 * 60, 15)), 1)

    def test_old_closed_topics_are_listed_for_removal_once(self):
        ticket, _ = self.new()
        tickets.close(self.conn, ticket['id'], NOW)
        self.assertEqual(tickets.expired_topics(self.conn, NOW + 29 * DAY, 30), [])
        self.assertEqual(len(tickets.expired_topics(self.conn, NOW + 30 * DAY, 30)), 1)
        tickets.mark_topic_deleted(self.conn, ticket['id'])
        self.assertEqual(tickets.expired_topics(self.conn, NOW + 99 * DAY, 30), [])

    def test_unassigned_tickets_come_first_in_the_list(self):
        first, _ = self.new(7, NOW)
        second, _ = self.new(8, NOW + 10)
        tickets.assign(self.conn, first['id'], 1, NOW + 20)
        self.assertEqual([t['id'] for t in tickets.open_list(self.conn)], [second['id'], first['id']])

    def test_staff_names_and_settings(self):
        tickets.touch_staff(self.conn, 1, 'Anna', 'anna', NOW)
        tickets.touch_staff(self.conn, 1, 'Anna K', 'anna', NOW + 1)
        self.assertEqual(tickets.staff_name(self.conn, 1), 'Anna K')
        self.assertEqual(tickets.staff_name(self.conn, 5), '5')
        self.assertEqual(tickets.staff_name(self.conn, None), '')
        self.assertIsNone(tickets.kv_get(self.conn, 'orders_topic'))
        tickets.kv_set(self.conn, 'orders_topic', 12)
        self.assertEqual(tickets.kv_get(self.conn, 'orders_topic'), '12')
        tickets.kv_delete(self.conn, 'orders_topic')
        self.assertIsNone(tickets.kv_get(self.conn, 'orders_topic'))

    def test_reopen_resets_stale_assistant_mode_to_auto(self):
        for mode in ('human', 'consult', 'bug'):
            with self.subTest(via='for_message', mode=mode):
                ticket, _ = self.new(7, NOW)
                self.conn.execute('UPDATE tickets SET assistant_mode=? WHERE id=?', (mode, ticket['id']))
                tickets.close(self.conn, ticket['id'], NOW + 10)
                reopened, kind = tickets.for_message(self.conn, 7, 'новый вопрос', NOW + 20)
                self.assertEqual((kind, reopened['id'], reopened['assistant_mode']), ('reopened', ticket['id'], 'auto'))
                tickets.close(self.conn, ticket['id'], NOW + 30)
                tickets.mark_topic_deleted(self.conn, ticket['id'])
            with self.subTest(via='reopen', mode=mode):
                ticket, _ = self.new(8, NOW)
                self.conn.execute('UPDATE tickets SET assistant_mode=? WHERE id=?', (mode, ticket['id']))
                tickets.close(self.conn, ticket['id'], NOW + 10)
                reopened = tickets.reopen(self.conn, ticket['id'], NOW + 20)
                self.assertEqual((reopened['id'], reopened['assistant_mode']), (ticket['id'], 'auto'))
                tickets.close(self.conn, ticket['id'], NOW + 30)
                tickets.mark_topic_deleted(self.conn, ticket['id'])


if __name__ == '__main__':
    unittest.main()
