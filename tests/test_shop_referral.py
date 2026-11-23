"""The referral program and the bonus balance: money, so every path that pays, refunds or expires an order is checked."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, seed, store  # noqa: E402

NOW = 3_000_000
REF = 100  # the one who invites


class LateBonus(unittest.TestCase):
    def test_a_late_payment_after_the_bonus_was_spent_elsewhere_leaves_a_debt_and_a_note(self):
        with tempfile.TemporaryDirectory() as folder:
            conn = db.connect(str(Path(folder) / 'shop.sqlite'))
            store.seed_products(conn, seed.PRODUCTS, NOW)
            store.run(conn, "UPDATE products SET active=1")
            store.upsert_user(conn, 7, 'buyer', 'Buyer', NOW)
            store.run(conn, "INSERT INTO ledger(user_id, delta_kop, kind, order_id, ts) VALUES (7, 5000, 'bonus', 'x', ?)", (NOW,))
            first = store.create_order(conn, 7, 'proxy', '', NOW)
            self.assertEqual(first['bonus_kop'], 5000)
            store.expire_orders(conn, first['expires_at'] + 1)
            second = store.create_order(conn, 7, 'claude-pro', '', first['expires_at'] + 2)
            self.assertEqual(second['bonus_kop'], 5000)
            store.force_paid(conn, second['id'], first['expires_at'] + 3)
            store.force_paid(conn, first['id'], first['expires_at'] + 4)
            self.assertIn('не покрыто 50.00', store.order(conn, first['id'])['note'])
            self.assertNotIn('не покрыто', store.order(conn, second['id'])['note'] or '')
            self.assertEqual(conn.execute('SELECT SUM(delta_kop) FROM ledger WHERE user_id=7').fetchone()[0], -5000)
            self.assertEqual(store.balance(conn, 7), 0)
            conn.close()


class ReferralTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku='proxy'")
        store.upsert_user(self.conn, REF, 'ref', 'Ref', NOW - 86400)

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def invite(self, uid):
        store.upsert_user(self.conn, uid, 'u%d' % uid, 'U', NOW)
        self.assertTrue(store.set_referrer(self.conn, uid, REF, NOW))

    def pay(self, uid, sku='chatgpt-go'):
        """An order paid through the payment page, the main path."""
        row = store.create_order(self.conn, uid, sku, '', NOW)
        pid = store.new_payment(self.conn, row['id'], 'fake', NOW)
        outcome = store.apply_result(self.conn, pid, 'success', row['amount_kop'], 'RUB', NOW)
        self.assertEqual(outcome.kind, 'paid')
        return outcome.order, pid

    def test_only_a_new_person_by_someone_elses_link_gets_a_referrer_once(self):
        store.upsert_user(self.conn, 1, 'a', 'A', NOW)
        self.assertFalse(store.set_referrer(self.conn, 1, 1, NOW), 'not oneself')
        self.assertFalse(store.set_referrer(self.conn, 1, 999, NOW), 'not an unknown referrer')
        self.assertTrue(store.set_referrer(self.conn, 1, REF, NOW))
        store.upsert_user(self.conn, 2, 'b', 'B', NOW)
        self.assertFalse(store.set_referrer(self.conn, 1, 2, NOW), 'not twice')
        store.upsert_user(self.conn, 3, 'c', 'C', NOW - 86400)
        self.assertFalse(store.set_referrer(self.conn, 3, REF, NOW), 'not an old buyer who clicks a link later')
        store.create_order(self.conn, 2, 'proxy', '', NOW)
        self.assertFalse(store.set_referrer(self.conn, 2, REF, NOW), 'not someone who already ordered')

    def test_the_referrer_earns_three_then_five_then_seven_percent_once_per_order(self):
        self.invite(1)
        order, pid = self.pay(1)
        self.assertEqual(store.balance(self.conn, REF), 1800, '3% of 600 rubles')
        store.apply_result(self.conn, pid, 'success', order['amount_kop'], 'RUB', NOW + 5)
        store.force_paid(self.conn, order['id'], NOW + 6)
        self.assertEqual(store.balance(self.conn, REF), 1800, 'a repeated notice pays nothing more')
        for uid in range(2, 8):
            self.invite(uid)
            self.pay(uid)
        stats = store.ref_stats(self.conn, REF)
        self.assertEqual((stats['invited'], stats['bought'], stats['percent'], stats['left']), (7, 7, 5, 8))
        self.pay(1)
        self.assertEqual(store.balance(self.conn, REF), 1800 * 7 + 3000, 'the eighth payment, by a buyer with six others, is 5%')
        for uid in range(8, 16):
            self.invite(uid)
            self.pay(uid)
        self.assertEqual(store.ref_stats(self.conn, REF)['percent'], 7)
        self.assertEqual(store.ref_stats(self.conn, REF)['left'], 0)

    def test_refund_and_chargeback_take_the_bonus_back(self):
        self.invite(1)
        order, pid = self.pay(1)
        store.refund(self.conn, order['id'], NOW)
        self.assertEqual(store.balance(self.conn, REF), 0)
        second, pid = self.pay(1, 'proxy')
        store.apply_result(self.conn, pid, 'disputed', 0, 'RUB', NOW)
        self.assertEqual(store.balance(self.conn, REF), 0)
        self.assertEqual(store.ref_stats(self.conn, REF)['bought'], 0, 'refunded and disputed purchases do not count')

    def give(self, uid, kop):
        with db.tx(self.conn):
            store._book(self.conn, uid, kop, 'bonus', 'gift-%d' % kop, NOW)

    def test_bonuses_pay_part_of_an_order_and_the_payment_page_gets_the_rest(self):
        store.upsert_user(self.conn, 1, 'a', 'A', NOW)
        self.give(1, 20000)
        row = store.create_order(self.conn, 1, 'chatgpt-go', '', NOW)
        self.assertEqual((row['bonus_kop'], row['amount_kop']), (20000, 40000))
        self.assertEqual(store.balance(self.conn, 1), 0, 'held while the order is open')
        self.assertEqual(store.create_order(self.conn, 1, 'chatgpt-go', '', NOW)['id'], row['id'], 'a double tap holds nothing more')
        pid = store.new_payment(self.conn, row['id'], 'fake', NOW)
        store.apply_result(self.conn, pid, 'success', 40000, 'RUB', NOW)
        self.assertEqual(store.balance(self.conn, 1), 0)
        self.assertEqual({k: v for k, v in store.profile(self.conn, 1).items() if k in ('count', 'sum', 'balance', 'promo')}, {'count': 1, 'sum': 60000, 'balance': 0, 'promo': None})
        store.refund(self.conn, row['id'], NOW)
        self.assertEqual(store.balance(self.conn, 1), 20000, 'a refund returns the spent bonuses')

    def test_an_expired_order_frees_the_bonuses_and_a_late_payment_spends_them(self):
        store.upsert_user(self.conn, 1, 'a', 'A', NOW)
        self.give(1, 20000)
        row = store.create_order(self.conn, 1, 'chatgpt-go', '', NOW)
        pid = store.new_payment(self.conn, row['id'], 'fake', NOW)
        store.expire_orders(self.conn, NOW + store.ORDER_TTL)
        self.assertEqual(store.balance(self.conn, 1), 20000)
        store.apply_result(self.conn, pid, 'success', 40000, 'RUB', NOW + store.ORDER_TTL + 5)
        self.assertEqual(store.balance(self.conn, 1), 0)

    def test_the_payment_page_always_gets_at_least_ten_rubles_and_the_bot_may_pay_all_by_bonus(self):
        store.upsert_user(self.conn, 1, 'a', 'A', NOW)
        store.upsert_user(self.conn, 9, 'r', 'R', NOW - 86400)
        with db.tx(self.conn):
            self.conn.execute('UPDATE users SET referrer_id=9 WHERE id=1')
        self.give(1, 59500)
        self.assertEqual(store.bonus_plan(self.conn, 1, 60000), (59000, 1000))
        self.give(1, 500)
        self.assertEqual(store.bonus_plan(self.conn, 1, 60000), (59000, 1000))
        row = store.create_order(self.conn, 1, 'chatgpt-go', '', NOW, allow_free=True)
        self.assertEqual((row['status'], row['amount_kop'], row['bonus_kop']), (store.PAID, 0, 60000))
        self.assertEqual(store.balance(self.conn, 1), 0)
        self.assertEqual(store.balance(self.conn, 9), 0, 'an order paid by bonuses earns the referrer nothing')
        self.assertEqual(store.ref_stats(self.conn, 9)['bought'], 0, 'and is not a purchase for the level')


if __name__ == '__main__':
    unittest.main()
