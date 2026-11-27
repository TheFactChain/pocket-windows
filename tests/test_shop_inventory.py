import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, inventory, store

NOW = 2_000_000


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(':memory:')
        self.addCleanup(self.conn.close)
        for user in (1, 2, 3):
            store.upsert_user(self.conn, user, '', '', NOW)
        store.save_product(self.conn, 'digital-item', 'Товар', 9900, NOW)

    def configure(self, count, at=NOW):
        with db.tx(self.conn):
            inventory.configure(self.conn, 'digital-item', 'tracked', count, 1, 5000, 1, at, 'Пересчёт')

    def buy(self, user, at=NOW):
        return store.create_order(self.conn, user, 'digital-item', 'main', at)

    def test_last_item_reserved_once_and_payment_is_idempotent(self):
        self.configure(1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.buy, (1, 2)))
        order, = [row for row in results if row is not None]
        self.assertEqual(order['id'], self.buy(order['user_id'])['id'])
        self.assertEqual(inventory.info(self.conn, 'digital-item', NOW)['reserved'], 1)
        payment = store.new_payment(self.conn, order['id'], 'lava', NOW)
        self.assertEqual('paid', store.apply_result(self.conn, payment, 'success', 9900, 'RUB', NOW + 1).kind)
        self.assertEqual('already', store.apply_result(self.conn, payment, 'success', 9900, 'RUB', NOW + 2).kind)
        item = inventory.info(self.conn, 'digital-item', NOW + 2)
        self.assertEqual((0, 0, 0), (item['quantity'], item['reserved'], item['available']))
        self.assertEqual(1, self.conn.execute("SELECT count(*) FROM shop_stock_moves WHERE kind='sale'").fetchone()[0])

    def test_expiry_releases_stock_and_late_payment_waits_for_restock(self):
        self.configure(1)
        old = self.buy(1)
        payment = store.new_payment(self.conn, old['id'], 'lava', NOW)
        later = NOW + store.ORDER_TTL + 1
        store.expire_orders(self.conn, later)
        self.assertIsNotNone(self.buy(2, later))
        result = store.apply_result(self.conn, payment, 'success', 9900, 'RUB', later)
        self.assertEqual(store.PAID, result.order['status'])
        self.assertTrue(inventory.blocked(self.conn, old['id']))
        self.assertIsNone(store.deliver(self.conn, old['id'], later))
        self.configure(2, later + 1)
        self.assertEqual(store.DELIVERED, store.deliver(self.conn, old['id'], later + 2)['status'])
        self.assertEqual(1, inventory.info(self.conn, 'digital-item', later + 2)['quantity'])

    def test_enabling_stock_reserves_existing_open_orders_or_rejects_all(self):
        self.assertIsNotNone(self.buy(1))
        self.assertIsNotNone(self.buy(2))
        with self.assertRaises(ValueError):
            self.configure(1)
        self.assertEqual('unlimited', inventory.info(self.conn, 'digital-item', NOW)['mode'])
        self.configure(2)
        state = inventory.info(self.conn, 'digital-item', NOW)
        self.assertEqual((2, 0), (state['reserved'], state['available']))

    def test_already_paid_unfulfilled_orders_use_stock_when_enabled(self):
        first = self.buy(1)
        store.force_paid(self.conn, first['id'], NOW + 1)
        store.take(self.conn, first['id'], 3, NOW + 2)
        self.configure(1, NOW + 3)
        self.assertIsNone(self.buy(2, NOW + 4))
        self.assertEqual(0, inventory.info(self.conn, 'digital-item', NOW + 4)['available'])
        self.assertEqual(store.DELIVERED, store.deliver(self.conn, first['id'], NOW + 5)['status'])

    def test_cost_snapshot_is_frozen_when_invoice_is_created(self):
        self.configure(3)
        first = self.buy(1)
        with db.tx(self.conn):
            inventory.configure(self.conn, 'digital-item', 'tracked', 3, 1, 8000, 1, NOW + 1, 'Новая партия')
        store.force_paid(self.conn, first['id'], NOW + 2)
        self.assertEqual(5000, self.conn.execute("SELECT cost_kop FROM metric_events WHERE kind='paid'").fetchone()[0])

    def test_refund_does_not_automatically_restock_delivered_goods(self):
        self.configure(1)
        order = self.buy(1)
        store.force_paid(self.conn, order['id'], NOW + 1)
        store.deliver(self.conn, order['id'], NOW + 2)
        store.refund(self.conn, order['id'], NOW + 3)
        self.assertEqual(0, inventory.info(self.conn, 'digital-item', NOW + 3)['quantity'])

    def test_restock_notifies_waitlist_and_cashback_credits_on_delivery_and_cancels_on_refund(self):
        store.upsert_user(self.conn, 7, '', '', NOW)
        self.configure(0)
        self.assertTrue(store.waitlist_add(self.conn, 'digital-item', 7, NOW))
        self.assertFalse(store.waitlist_add(self.conn, 'digital-item', 7, NOW + 1))
        self.configure(1)
        self.assertFalse(store.waitlist_has(self.conn, 'digital-item', 7))
        rows = self.conn.execute("SELECT key, kind FROM outbox WHERE key LIKE 'restock:digital-item:7:%'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['kind'], 'broadcast')

        store.save_product(self.conn, 'paid-sub', 'Подписка', 200000, NOW)
        order = store.create_order(self.conn, 7, 'paid-sub', 'bot', NOW + 2)
        store.force_paid(self.conn, order['id'], NOW + 3)
        self.assertEqual(store.balance(self.conn, 7), 0, 'cashback is not credited before delivery')
        store.deliver(self.conn, order['id'], NOW + 4)
        self.assertEqual(store.balance(self.conn, 7), 10000, '5% of 2000 RUB = 100 RUB cashback')
        store.refund(self.conn, order['id'], NOW + 5)
        self.assertEqual(store.balance(self.conn, 7), 0, 'refund cancels cashback cleanly')


if __name__ == '__main__':
    unittest.main()
