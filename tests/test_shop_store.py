import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, outbox, seed, store, tickets  # noqa: E402

NOW = 1_000_000


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        store.save_product(self.conn, 'claude-pro', 'Claude Pro', 210000, NOW, delivery='до 30 минут', icon='claude')
        self.order = store.create_order(self.conn, 7, 'claude-pro', 'main', NOW)
        self.pid = store.new_payment(self.conn, self.order['id'], 'antilopay', NOW)

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def status(self):
        return store.order(self.conn, self.order['id'])['status']

    def test_catalog_json_has_whole_rubles(self):
        data = store.catalog(self.conn, NOW)
        self.assertEqual(data['products'][0]['price_rub'], 2100)
        self.assertEqual(data['products'][0]['id'], 'claude-pro')

    def test_double_tap_returns_the_same_open_order(self):
        again = store.create_order(self.conn, 7, 'claude-pro', 'shop', NOW + 5)
        self.assertEqual(again['id'], self.order['id'])

    def test_unknown_or_hidden_product_makes_no_order(self):
        self.assertIsNone(store.create_order(self.conn, 7, 'nope', '', NOW))
        store.save_product(self.conn, 'hidden', 'Hidden', 100, NOW, active=0)
        self.assertIsNone(store.create_order(self.conn, 7, 'hidden', '', NOW))

    def test_payment_is_confirmed_once_and_repeat_changes_nothing(self):
        first = store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW + 60)
        self.assertEqual(first.kind, 'paid')
        self.assertEqual(self.status(), store.PAID)
        again = store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW + 61)
        self.assertEqual(again.kind, 'already')
        self.assertEqual(store.order(self.conn, self.order['id'])['paid_at'], NOW + 60)

    def test_wrong_amount_is_not_delivered_automatically(self):
        for amount in (209999, 210001):
            conn = self.conn
            fresh = store.create_order(conn, 7, 'claude-pro', '', NOW + 10_000)
            pid = store.new_payment(conn, fresh['id'], 'lava', NOW + 10_000)
            outcome = store.apply_result(conn, pid, 'success', amount, 'RUB', NOW + 10_001)
            self.assertEqual(outcome.kind, 'review')
            self.assertEqual(store.order(conn, fresh['id'])['status'], store.REVIEW)

    def test_wrong_currency_goes_to_review(self):
        outcome = store.apply_result(self.conn, self.pid, 'success', 210000, 'USD', NOW + 1)
        self.assertEqual(outcome.kind, 'review')

    def test_payment_after_expiry_is_paid_and_marked_late(self):
        store.expire_orders(self.conn, NOW + store.ORDER_TTL + 1)
        self.assertEqual(self.status(), store.EXPIRED)
        outcome = store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW + store.ORDER_TTL + 2)
        self.assertEqual(outcome.kind, 'paid')
        self.assertTrue(outcome.late)
        self.assertEqual(self.status(), store.PAID)

    def test_second_payment_of_the_same_order_is_reported_as_duplicate(self):
        other = store.new_payment(self.conn, self.order['id'], 'lava', NOW + 1)
        store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW + 2)
        outcome = store.apply_result(self.conn, other, 'success', 210000, 'RUB', NOW + 3)
        self.assertEqual(outcome.kind, 'duplicate')
        self.assertEqual(self.status(), store.PAID)
        self.assertIn('Нужен возврат', store.order(self.conn, self.order['id'])['note'])

    def test_failed_attempt_does_not_close_the_order_and_can_be_retried(self):
        self.assertEqual(store.apply_result(self.conn, self.pid, 'failed', 0, 'RUB', NOW + 1).kind, 'failed')
        self.assertEqual(self.status(), store.PENDING)
        self.assertIsNotNone(store.new_payment(self.conn, self.order['id'], 'lava', NOW + 2))

    def test_failure_report_does_not_undo_a_paid_payment(self):
        store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW + 1)
        store.apply_result(self.conn, self.pid, 'failed', 0, 'RUB', NOW + 2)
        self.assertEqual(self.status(), store.PAID)

    def test_chargeback_moves_a_paid_order_to_dispute(self):
        store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW + 1)
        self.assertEqual(store.apply_result(self.conn, self.pid, 'disputed', 0, 'RUB', NOW + 2).kind, 'disputed')
        self.assertEqual(self.status(), store.DISPUTED)

    def test_unknown_payment_is_ignored(self):
        self.assertEqual(store.apply_result(self.conn, 'zzz-1', 'success', 1, 'RUB', NOW).kind, 'unknown')

    def test_no_new_payment_after_expiry(self):
        self.assertIsNone(store.new_payment(self.conn, self.order['id'], 'lava', NOW + store.ORDER_TTL + 1))

    def test_delivery_steps_only_from_a_paid_order(self):
        self.assertIsNone(store.take(self.conn, self.order['id'], 1, NOW + 1))
        store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW + 2)
        self.assertEqual(store.take(self.conn, self.order['id'], 1, NOW + 3)['status'], store.TAKEN)
        self.assertEqual(store.deliver(self.conn, self.order['id'], NOW + 4)['status'], store.DELIVERED)
        self.assertIsNone(store.take(self.conn, self.order['id'], 1, NOW + 5))
        self.assertEqual(store.refund(self.conn, self.order['id'], NOW + 6)['status'], store.REFUNDED)

    def test_data_of_an_order_is_taken_only_while_it_is_open(self):
        self.assertIsNone(store.set_answer(self.conn, self.order['id'], 'a@b.c', NOW + 1))
        store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW + 2)
        self.assertEqual(store.set_answer(self.conn, self.order['id'], 'a@b.c' * 200, NOW + 3)['answer'], ('a@b.c' * 200)[:500])
        store.deliver(self.conn, self.order['id'], NOW + 4)
        self.assertIsNone(store.set_answer(self.conn, self.order['id'], 'late', NOW + 5))

    def test_renewal_reminder_comes_once_three_days_before_the_end(self):
        store.run(self.conn, "UPDATE products SET period_days=30 WHERE sku='claude-pro'")
        store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW)
        store.deliver(self.conn, self.order['id'], NOW)
        day = 86400
        self.assertEqual(store.due_renewals(self.conn, NOW + 26 * day), [])
        self.assertEqual([row['id'] for row in store.due_renewals(self.conn, NOW + 27 * day)], [self.order['id']])
        store.mark_renew_sent(self.conn, self.order['id'])
        self.assertEqual(store.due_renewals(self.conn, NOW + 28 * day), [])

    def test_no_reminder_for_a_product_without_a_period_or_an_order_long_expired(self):
        store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW)
        store.deliver(self.conn, self.order['id'], NOW)
        self.assertEqual(store.due_renewals(self.conn, NOW + 29 * 86400), [])
        store.run(self.conn, "UPDATE products SET period_days=30 WHERE sku='claude-pro'")
        self.assertEqual(store.due_renewals(self.conn, NOW + 60 * 86400), [], 'expired more than a week ago')

    def test_open_payments_cover_late_window_only(self):
        self.assertEqual(len(store.open_payments(self.conn, NOW + 100)), 1)
        self.assertEqual(len(store.open_payments(self.conn, NOW + store.LATE_WINDOW + 1)), 0)

    def test_unfinished_orders_are_listed_when_overdue(self):
        store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW + 10)
        self.assertEqual(len(store.overdue(self.conn, NOW + 10 + 29 * 60, 30)), 0)
        self.assertEqual(len(store.overdue(self.conn, NOW + 10 + 31 * 60, 30)), 1)

    def test_repeated_failure_or_dispute_notice_is_reported_once(self):
        self.assertEqual(store.apply_result(self.conn, self.pid, 'failed', 0, 'RUB', NOW + 1).kind, 'failed')
        self.assertEqual(store.apply_result(self.conn, self.pid, 'failed', 0, 'RUB', NOW + 2).kind, 'already')
        other = store.new_payment(self.conn, self.order['id'], 'lava', NOW + 3)
        store.apply_result(self.conn, other, 'success', 210000, 'RUB', NOW + 4)
        self.assertEqual(store.apply_result(self.conn, other, 'disputed', 0, 'RUB', NOW + 5).kind, 'disputed')
        self.assertEqual(store.apply_result(self.conn, other, 'disputed', 0, 'RUB', NOW + 6).kind, 'already')

    def test_pending_checks_do_not_fill_the_event_table(self):
        before = self.conn.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        for step in range(5):
            store.apply_result(self.conn, self.pid, 'pending', 0, 'RUB', NOW + step)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM events').fetchone()[0], before)

    def test_paid_order_without_a_card_is_listed_until_the_card_is_sent(self):
        store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW + 1)
        self.assertEqual([row['id'] for row in store.unannounced(self.conn)], [self.order['id']])
        store.set_card(self.conn, self.order['id'], 55)
        self.assertEqual(store.unannounced(self.conn), [])

    def test_a_transfer_reported_by_the_buyer_waits_for_the_owner_and_can_be_rejected_or_accepted(self):
        reported = store.report_paid(self.conn, self.order['id'], NOW + 60, 'перевёл')
        self.assertEqual((reported['status'], reported['note'], reported['paid_at']), (store.REVIEW, 'перевёл', NOW + 60))
        self.assertIsNone(store.report_paid(self.conn, self.order['id'], NOW + 61, 'ещё раз'), 'a second tap changes nothing')
        self.assertEqual([row['id'] for row in store.unannounced(self.conn)], [self.order['id']], 'the card is sent by the background pass if needed')
        rejected = store.reject_review(self.conn, self.order['id'], NOW + 120)
        self.assertEqual((rejected['status'], rejected['note'], rejected['paid_at']), (store.PENDING, '', None))
        self.assertEqual(rejected['expires_at'], NOW + 120 + store.ORDER_TTL)
        store.report_paid(self.conn, self.order['id'], NOW + 180, 'перевёл')
        self.assertEqual(store.accept_review(self.conn, self.order['id'], NOW + 240)['status'], store.PAID)
        self.assertIsNone(store.reject_review(self.conn, self.order['id'], NOW + 300), 'an accepted payment cannot be rejected')

    def test_a_late_tap_on_i_paid_works_for_a_day_after_the_order_expired(self):
        store.expire_orders(self.conn, NOW + store.ORDER_TTL + 1)
        self.assertEqual(self.status(), store.EXPIRED)
        self.assertEqual(store.report_paid(self.conn, self.order['id'], NOW + store.ORDER_TTL + 3600, 'поздно')['status'], store.REVIEW)

    def test_a_tap_a_long_time_after_the_order_expired_is_refused(self):
        self.assertIsNone(store.report_paid(self.conn, self.order['id'], NOW + store.ORDER_TTL + store.LATE_WINDOW + 1, 'очень поздно'))

    def test_products_are_grouped_by_section_in_catalog_order_and_unknown_ones_go_last(self):
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.save_product(self.conn, 'extra', 'Extra', 100, NOW, section='nope')
        store.run(self.conn, "UPDATE products SET active=0 WHERE sku='proxy'")
        groups = store.grouped(self.conn)
        self.assertEqual([(g['key'], [p['sku'] for p in g['items']]) for g in groups],
                         [('chatgpt', ['chatgpt-plus', 'chatgpt-go']), ('claude', ['claude-pro']),
                          ('windows', ['windows-11-pro']), ('other', ['extra'])])

    def test_unpaid_orders_are_not_kept_but_paid_ones_are(self):
        other = store.create_order(self.conn, 7, 'claude-pro', 'x', NOW + store.ORDER_TTL * 5)  # a second, later order stays pending
        store.expire_orders(self.conn, NOW + store.ORDER_TTL + 1)
        self.assertEqual(self.status(), store.EXPIRED)
        self.assertEqual(store.purge_unpaid(self.conn, NOW + store.ORDER_TTL + 3600), 0, 'the late-payment window is still open')
        self.assertEqual(store.purge_unpaid(self.conn, NOW + store.ORDER_TTL + 4 * 86400), 1)
        self.assertIsNone(store.order(self.conn, self.order['id']))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM payments WHERE order_id=?', (self.order['id'],)).fetchone()[0], 0)
        self.assertIsNotNone(store.order(self.conn, other['id']))

    def test_an_order_that_got_money_is_never_purged(self):
        store.apply_result(self.conn, self.pid, 'success', 210000, 'RUB', NOW + 1)
        store.refund(self.conn, self.order['id'], NOW + 2)
        store.run(self.conn, "UPDATE orders SET status='expired' WHERE id=?", (self.order['id'],))
        self.assertEqual(store.purge_unpaid(self.conn, NOW + 30 * 86400), 0)

    def test_a_hidden_product_is_for_links_only_not_for_the_catalog_the_launcher_or_the_site(self):
        store.save_product(self.conn, 'test-rub', 'Тест', 100, NOW, section=store.HIDDEN)
        self.assertNotIn('test-rub', [p['sku'] for g in store.grouped(self.conn) for p in g['items']])
        self.assertNotIn('test-rub', [p['id'] for p in store.catalog(self.conn, NOW)['products']])
        self.assertIsNotNone(store.create_order(self.conn, 7, 'test-rub', '', NOW), 'but a signed link can still buy it')

    def test_the_outbox_keeps_one_row_per_key_and_waits_with_growing_pauses_and_gives_up(self):
        row, created = outbox.add(self.conn, 'k1', 'text', {'a': 1}, NOW)
        again, created_again = outbox.add(self.conn, 'k1', 'text', {'a': 2}, NOW + 5)
        self.assertEqual((created, created_again, again['id'], again['payload']), (True, False, row['id'], '{"a": 1}'))
        self.assertEqual([r['id'] for r in outbox.due(self.conn, NOW)], [row['id']])
        self.assertFalse(outbox.retry(self.conn, row['id'], NOW, 'x'))
        self.assertEqual(outbox.due(self.conn, NOW + 29), [])
        self.assertEqual(len(outbox.due(self.conn, NOW + 30)), 1)
        for _ in range(outbox.MAX_TRIES - 2):
            outbox.retry(self.conn, row['id'], NOW, 'x')
        self.assertTrue(outbox.retry(self.conn, row['id'], NOW, 'x'), 'given up at the last try')
        self.assertEqual(outbox.counts(self.conn), {'failed': 1})
        outbox.purge(self.conn, NOW + 10 * 86400)
        self.assertEqual(outbox.counts(self.conn), {})

    def test_a_done_message_is_not_pending_again(self):
        row, _ = outbox.add(self.conn, 'k2', 'copy', {}, NOW)
        outbox.done(self.conn, row['id'])
        self.assertEqual(outbox.due(self.conn, NOW + 99999), [])
        self.assertEqual(outbox.add(self.conn, 'k2', 'copy', {}, NOW + 1)[0]['status'], 'done')

    def test_the_owner_can_accept_a_payment_whose_notice_never_came_but_not_twice(self):
        self.assertEqual(len(store.unpaid_recent(self.conn, NOW + 60)), 1)
        self.assertEqual(store.unpaid_recent(self.conn, NOW + 60)[0]['attempts'], 1)
        self.assertEqual(store.unpaid_recent(self.conn, NOW + 3 * 86400), [], 'older than two days is not listed')
        paid = store.force_paid(self.conn, self.order['id'], NOW + 60)
        self.assertEqual((paid['status'], paid['paid_at']), (store.PAID, NOW + 60))
        self.assertIsNone(store.force_paid(self.conn, self.order['id'], NOW + 61))
        self.assertEqual(store.unpaid_recent(self.conn, NOW + 60), [])

    def test_a_copy_of_the_database_has_the_data_and_only_the_last_copies_are_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            for step in range(4):
                target = db.backup(self.conn, folder, NOW + step * 60, keep=3)
            names = sorted(path.name for path in Path(folder).glob('shop-*.sqlite'))
            self.assertEqual(len(names), 3)
            self.assertEqual(names[-1], target.name)
            import sqlite3
            copy = sqlite3.connect(str(target))
            self.assertEqual(copy.execute("SELECT status FROM orders WHERE id=?", (self.order['id'],)).fetchone()[0], store.PENDING)
            copy.close()

    def test_too_many_topics_make_the_oldest_closed_ones_go_first_but_never_open_or_fresh_ones(self):
        for number, (status, closed_at) in enumerate((('closed', NOW), ('closed', NOW + 100), ('open', None), ('closed', NOW + 10 * 86400)), start=1):
            store.upsert_user(self.conn, 100 + number, 'u%d' % number, 'U', NOW)
            self.conn.execute("INSERT INTO tickets(user_id, status, created_at, closed_at, topic_id) VALUES (?,?,?,?,?)",
                              (100 + number, status, NOW, closed_at, 500 + number))
        later = NOW + 11 * 86400
        self.assertEqual(tickets.live_topics(self.conn), 4)
        self.assertEqual(tickets.surplus_topics(self.conn, later, limit=4), [])
        self.assertEqual([t['topic_id'] for t in tickets.surplus_topics(self.conn, later, limit=3)], [501])
        self.assertEqual([t['topic_id'] for t in tickets.surplus_topics(self.conn, later, limit=1)], [501, 502])
        self.assertEqual([t['topic_id'] for t in tickets.surplus_topics(self.conn, NOW + 3 * 86400, limit=0)], [501, 502])

    def test_failed_commit_leaves_no_open_transaction(self):
        class Broken:
            in_transaction = True

            def __init__(self, real):
                self.real, self.log = real, []

            def execute(self, sql, *args):
                self.log.append(sql)
                if sql == 'COMMIT':
                    raise RuntimeError('disk full')
                return self.real.execute(sql, *args)

        broken = Broken(self.conn)
        with self.assertRaises(RuntimeError):
            with db.tx(broken):
                pass
        self.assertIn('ROLLBACK', broken.log)
        self.assertFalse(self.conn.in_transaction)


if __name__ == '__main__':
    unittest.main()
