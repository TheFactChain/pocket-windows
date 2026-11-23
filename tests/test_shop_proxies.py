import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, seed, store  # noqa: E402
from shop_schema_fixture import remove_office_schema

NOW = 10_000_000
DAY = 86400


class ProxyStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku IN ('proxy','proxy-mobile')")

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def pay(self, sku='proxy', source='', now=NOW):
        order = store.create_order(self.conn, 7, sku, source, now)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', now)
        store.apply_result(self.conn, pid, 'success', order['amount_kop'], 'RUB', now)
        return store.order(self.conn, order['id'])

    def buy_and_deliver(self, count, sku='proxy'):
        for n in range(count):
            order = self.pay(sku, now=NOW + n)
            store.deliver_proxy(self.conn, order['id'], NOW + n)
            self.conn.execute("UPDATE proxies SET status='closed' WHERE user_id=7")  # a new customer each time: the discount is what is tested

    def test_discount_levels_by_paid_proxy_orders(self):
        self.assertEqual(store.loyalty(self.conn, 7)['percent'], 0)
        self.buy_and_deliver(3)
        self.assertEqual(store.loyalty(self.conn, 7), {'percent': 0, 'count': 3, 'left': 1, 'next': 5})
        self.buy_and_deliver(1)
        self.assertEqual(store.loyalty(self.conn, 7)['percent'], 5)
        self.buy_and_deliver(2)
        info = store.loyalty(self.conn, 7)
        self.assertEqual((info['percent'], info['left']), (7, 0))

    def test_only_proxy_orders_count_and_only_proxy_gets_the_discount(self):
        for n in range(4):
            order = self.pay('chatgpt-go', now=NOW + n)
        self.assertEqual(store.loyalty(self.conn, 7)['percent'], 0)
        self.buy_and_deliver(4)
        self.assertEqual(store.price_plan(self.conn, 7, 60000, NOW, False, 'chatgpt-go')[1], 0)
        code, discount, bonus, to_pay = store.price_plan(self.conn, 7, 90000, NOW, False, 'proxy')
        self.assertEqual((code, discount, to_pay), (None, 4500, 85500))
        self.assertEqual(store.create_order(self.conn, 7, 'proxy', '', NOW + 99)['amount_kop'], 85500)

    def test_refund_lowers_the_count(self):
        self.buy_and_deliver(4)
        order = store.create_order(self.conn, 7, 'proxy', '', NOW + 50)
        store.refund(self.conn, order['id'], NOW + 51)  # not paid: nothing changes
        paid = self.conn.execute("SELECT id FROM orders WHERE status='delivered' LIMIT 1").fetchone()[0]
        store.refund(self.conn, paid, NOW + 60)
        self.assertEqual(store.loyalty(self.conn, 7)['percent'], 0)

    def test_bigger_of_promo_and_personal_discount(self):
        self.buy_and_deliver(4)  # 5% personal
        store.apply_promo(self.conn, 7, 'PocketAndroid', NOW + 10)  # 30%
        code, discount, _, to_pay = store.price_plan(self.conn, 7, 90000, NOW + 10, False, 'proxy')
        self.assertEqual((code, discount), ('PocketAndroid', 27000))
        store.save_promo(self.conn, 'Small', 3, 5)
        store.apply_promo(self.conn, 7, 'Small', NOW + 10)  # 3% loses to 5%: the promo is not spent
        code, discount, _, _ = store.price_plan(self.conn, 7, 90000, NOW + 10, False, 'proxy')
        self.assertEqual((code, discount), (None, 4500))
        order = self.pay(now=NOW + 20)
        self.assertIsNone(order['promo'])
        self.assertEqual(store.user_promo(self.conn, 7)['code'], 'Small')

    def test_purchase_adds_the_proxy_with_file_and_renewal_moves_the_end(self):
        order = self.pay()
        got, rows = store.deliver_proxy(self.conn, order['id'], NOW + 5, [('FILE1', 'p.json')])
        row = rows[0]
        self.assertEqual((got['status'], len(rows), row['ends_at'], row['file_id'], row['status']), ('delivered', 1, NOW + 5 + 30 * DAY, 'FILE1', 'active'))
        self.assertIsNone(store.deliver_proxy(self.conn, order['id'], NOW + 6))  # once only
        later = NOW + 20 * DAY
        renew = self.pay(source='renew:%d' % row['id'], now=later)
        self.assertEqual(store.proxy(self.conn, row['id'])['status'], 'renewing')
        self.assertEqual(store.proxy(self.conn, row['id'])['ends_at'], row['ends_at'])  # paid, not extended yet
        self.assertEqual(store.proxy_state(store.proxy(self.conn, row['id']), later), 'renewing')
        got, rows2 = store.deliver_proxy(self.conn, renew['id'], later + 100)
        row2 = rows2[0]
        self.assertEqual((row2['id'], row2['status'], row2['ends_at']), (row['id'], 'active', row['ends_at'] + 30 * DAY))

    def test_expired_renewal_counts_from_now(self):
        row = store.add_proxy(self.conn, 7, 'proxy', NOW - 3 * DAY, NOW - 40 * DAY)
        renew = self.pay(source='renew:%d' % row['id'])
        _, rows2 = store.deliver_proxy(self.conn, renew['id'], NOW)
        self.assertEqual(rows2[0]['ends_at'], NOW + 30 * DAY)

    def test_renewal_of_someone_elses_or_a_closed_proxy_makes_no_order(self):
        store.upsert_user(self.conn, 8, 'other', 'Other', NOW)
        theirs = store.add_proxy(self.conn, 8, 'proxy', NOW + DAY, NOW)
        self.assertIsNone(store.create_order(self.conn, 7, 'proxy', 'renew:%d' % theirs['id'], NOW))
        mine = store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        store.close_proxy(self.conn, mine['id'], NOW)
        self.assertIsNone(store.create_order(self.conn, 7, 'proxy', 'renew:%d' % mine['id'], NOW))
        self.assertIsNone(store.create_order(self.conn, 7, 'proxy', 'renew:999', NOW))

    def test_a_renewal_paid_before_the_proxy_was_closed_does_not_reopen_it(self):
        mine = store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        order = self.pay(source='renew:%d' % mine['id'])
        store.close_proxy(self.conn, mine['id'], NOW + 5)
        self.assertIsNone(store.deliver_proxy(self.conn, order['id'], NOW + 10))  # nothing to renew: not marked as delivered
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.PAID)
        self.assertEqual(store.proxy(self.conn, mine['id'])['status'], 'closed')
        self.assertEqual(store.user_proxies(self.conn, 7), [])

    def test_renewal_order_is_not_shared_with_a_purchase_or_another_proxy(self):
        a = store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        b = store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        first = store.create_order(self.conn, 7, 'proxy', 'renew:%d' % a['id'], NOW)
        again = store.create_order(self.conn, 7, 'proxy', 'renew:%d' % a['id'], NOW + 1)
        other = store.create_order(self.conn, 7, 'proxy', 'renew:%d' % b['id'], NOW + 1)
        buy = store.create_order(self.conn, 7, 'proxy', 'cat', NOW + 1)
        self.assertEqual(first['id'], again['id'])
        self.assertEqual(len({first['id'], other['id'], buy['id']}), 3)

    def test_refund_of_paid_renewal_returns_proxy_to_active(self):
        row = store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        renew = self.pay(source='renew:%d' % row['id'])
        self.assertEqual(store.proxy(self.conn, row['id'])['status'], 'renewing')
        store.refund(self.conn, renew['id'], NOW + 10)
        self.assertEqual(store.proxy(self.conn, row['id'])['status'], 'active')

    def test_reminder_stages(self):
        end = NOW + 10 * DAY
        row = store.add_proxy(self.conn, 7, 'proxy', end, NOW)
        self.assertEqual(store.due_proxy_reminders(self.conn, NOW), [])
        due = store.due_proxy_reminders(self.conn, end - 7 * DAY)
        self.assertEqual([stage for _, stage in due], [7 * DAY])
        store.mark_proxy_reminded(self.conn, row['id'], end, 7 * DAY)
        self.assertEqual(store.due_proxy_reminders(self.conn, end - 6 * DAY), [])
        # the bot was off for two days: one message for the latest stage, not three
        due = store.due_proxy_reminders(self.conn, end - DAY + 60)
        self.assertEqual([stage for _, stage in due], [DAY])
        store.mark_proxy_reminded(self.conn, row['id'], end, DAY)
        self.assertEqual([stage for _, stage in store.due_proxy_reminders(self.conn, end - 3000)], [3600])
        store.mark_proxy_reminded(self.conn, row['id'], end, 3600)
        self.assertEqual([stage for _, stage in store.due_proxy_reminders(self.conn, end + 10)], [0])
        store.mark_proxy_reminded(self.conn, row['id'], end, 0)
        self.assertEqual(store.due_proxy_reminders(self.conn, end + 3 * 3600), [])

    def test_new_end_date_starts_the_stages_again_and_old_records_stay_quiet(self):
        end = NOW + 2 * DAY
        row = store.add_proxy(self.conn, 7, 'proxy', end, NOW)
        store.mark_proxy_reminded(self.conn, row['id'], end, 0)
        store.set_proxy_end(self.conn, row['id'], end + 30 * DAY, NOW)
        self.assertEqual(store.due_proxy_reminders(self.conn, end + 40), [])
        self.assertEqual([stage for _, stage in store.due_proxy_reminders(self.conn, end + 28 * DAY)], [2 * DAY])
        old = store.add_proxy(self.conn, 7, 'proxy', NOW - 5 * DAY, NOW)
        self.assertNotIn(old['id'], [r['id'] for r, _ in store.due_proxy_reminders(self.conn, NOW)])

    def test_no_reminders_while_renewing_or_closed(self):
        end = NOW + DAY
        row = store.add_proxy(self.conn, 7, 'proxy', end, NOW)
        self.pay(source='renew:%d' % row['id'])
        self.assertEqual(store.due_proxy_reminders(self.conn, end - 100), [])
        self.assertEqual([r['id'] for r in store.stalled_renewals(self.conn, end - 100)], [row['id']])
        other = store.add_proxy(self.conn, 7, 'proxy', end, NOW)
        store.close_proxy(self.conn, other['id'], NOW)
        self.assertEqual(store.due_proxy_reminders(self.conn, end - 100), [])

    def test_old_renewal_reminder_skips_proxies(self):
        order = self.pay()
        store.deliver_proxy(self.conn, order['id'], NOW)
        self.assertEqual(store.due_renewals(self.conn, NOW + 28 * DAY), [])

    def test_migration_12_on_a_database_of_version_11(self):
        path = str(Path(self.dir.name) / 'v11.sqlite')
        old = db.connect(path)
        store.seed_products(old, seed.PRODUCTS, NOW)
        store.run(old, "UPDATE products SET active=1 WHERE sku='proxy'")
        old.execute('DROP TABLE order_proxies')
        old.execute('ALTER TABLE proxies DROP COLUMN extra')
        old.execute('ALTER TABLE orders DROP COLUMN qty')
        old.execute('ALTER TABLE products DROP COLUMN extra_price_kop')
        old.execute('ALTER TABLE products DROP COLUMN bulk_prices')
        old.execute('DROP TABLE isp_stock')
        old.execute('DROP TABLE shop_news')
        old.execute('DROP TABLE isp_bonus_checkout')
        old.execute('DROP TABLE isp_purchases')
        old.execute("UPDATE products SET active=0 WHERE sku IN ('proxy-isp','proxy-mobile')")
        remove_office_schema(old)
        old.execute('PRAGMA user_version=11')
        old.close()
        again = db.connect(path)
        try:
            self.assertEqual(again.execute('PRAGMA user_version').fetchone()[0], db.VERSION)
            self.assertEqual(again.execute("SELECT sku FROM products WHERE sku IN ('proxy-isp','proxy-mobile') AND active=1").fetchone()[0],
                             'proxy-isp')
            again.execute('SELECT qty FROM orders')
            again.execute('SELECT extra_price_kop FROM products')
            again.execute('SELECT extra FROM proxies')
            again.execute('SELECT * FROM order_proxies')
        finally:
            again.close()

    def test_a_renewing_proxy_cannot_be_paid_for_twice(self):
        mine = store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        self.pay(source='renew:%d' % mine['id'])
        self.assertIsNone(store.create_order(self.conn, 7, 'proxy', 'renew:%d' % mine['id'], NOW + 5))
        self.assertIsNone(store.create_order(self.conn, 7, 'proxy', 'renewall', NOW + 5))

    def test_migration_12_keeps_what_an_open_renewal_renews(self):
        path = str(Path(self.dir.name) / 'open.sqlite')
        old = db.connect(path)
        store.seed_products(old, seed.PRODUCTS, NOW)
        store.run(old, "UPDATE products SET active=1 WHERE sku='proxy'")
        store.upsert_user(old, 7, 'buyer', 'Buyer', NOW)
        mine = store.add_proxy(old, 7, 'proxy', NOW + DAY, NOW)
        order = store.create_order(old, 7, 'proxy', 'renew:%d' % mine['id'], NOW)
        old.execute('DROP TABLE order_proxies')
        old.execute('ALTER TABLE proxies DROP COLUMN extra')
        old.execute('ALTER TABLE orders DROP COLUMN qty')
        old.execute('ALTER TABLE products DROP COLUMN extra_price_kop')
        old.execute('ALTER TABLE products DROP COLUMN bulk_prices')
        old.execute('DROP TABLE isp_stock')
        old.execute('DROP TABLE shop_news')
        old.execute('DROP TABLE isp_bonus_checkout')
        old.execute('DROP TABLE isp_purchases')
        remove_office_schema(old)
        old.execute('PRAGMA user_version=11')
        old.close()
        again = db.connect(path)
        try:
            self.assertEqual([r[0] for r in again.execute('SELECT proxy_id FROM order_proxies WHERE order_id=?', (order['id'],))], [mine['id']])
        finally:
            again.close()

    def test_quantity_price_is_first_at_base_and_the_rest_at_extra_price(self):
        self.assertEqual([store.quote(self.conn, 7, 'proxy', n, NOW)['total'] for n in (1, 2, 5, 50)], [90000, 120000, 210000, 90000 + 49 * 30000])
        self.assertEqual(store.quote(self.conn, 7, 'proxy-mobile', 3, NOW)['total'], 339000 + 2 * 259000)

    def test_a_buyer_who_has_a_proxy_pays_the_extra_price_for_all_new_ones(self):
        store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        self.assertEqual(store.quote(self.conn, 7, 'proxy', 1, NOW)['total'], 30000)
        self.assertEqual(store.quote(self.conn, 7, 'proxy', 3, NOW)['total'], 90000)
        self.assertEqual(store.quote(self.conn, 7, 'proxy-isp', 1, NOW)['total'], 99000)
        self.assertEqual(store.create_order(self.conn, 7, 'proxy', '', NOW)['amount_kop'], 30000)

    def test_quantity_limits_and_open_order_per_quantity(self):
        for bad in (0, -1, 51):
            self.assertIsNone(store.create_order(self.conn, 7, 'proxy', '', NOW, qty=bad))
        three = store.create_order(self.conn, 7, 'proxy', '', NOW, qty=3)
        self.assertEqual((three['qty'], three['amount_kop']), (3, 150000))
        self.assertEqual(store.create_order(self.conn, 7, 'proxy', '', NOW + 1, qty=3)['id'], three['id'])
        self.assertNotEqual(store.create_order(self.conn, 7, 'proxy', '', NOW + 1, qty=2)['id'], three['id'])
        self.assertEqual(store.create_order(self.conn, 7, 'chatgpt-go', '', NOW, qty=9)['qty'], 1)  # quantity is for proxies only

    def test_discount_is_taken_from_the_order_total(self):
        self.buy_and_deliver(4)  # 5%
        quote = store.quote(self.conn, 7, 'proxy', 5, NOW + 100)
        self.assertEqual((quote['total'], quote['discount'], quote['to_pay']), (210000, 10500, 199500))

    def test_delivery_adds_one_proxy_per_unit_with_files_in_order(self):
        order = self.pay(source='', now=NOW)
        self.conn.execute('UPDATE orders SET qty=3 WHERE id=?', (order['id'],))
        got, rows = store.deliver_proxy(self.conn, order['id'], NOW + 5, [('A', 'a.json'), ('B', 'b.json')])
        self.assertEqual([(r['file_id'], r['extra']) for r in rows], [('A', 0), ('B', 1), ('', 1)])
        self.assertTrue(all(r['ends_at'] == NOW + 5 + 30 * DAY and r['order_id'] == order['id'] for r in rows))

    def test_renew_all_is_one_payment_priced_per_proxy(self):
        first = store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        second = store.add_proxy(self.conn, 7, 'proxy', NOW + 2 * DAY, NOW)
        third = store.add_proxy(self.conn, 7, 'proxy', NOW + 3 * DAY, NOW)
        self.assertEqual([first['extra'], second['extra'], third['extra']], [0, 1, 1])
        order = self.pay(source='renewall')
        self.assertEqual((order['amount_kop'], order['qty']), (90000 + 2 * 30000, 3))
        self.assertEqual({store.proxy(self.conn, r['id'])['status'] for r in (first, second, third)}, {'renewing'})
        got, rows = store.deliver_proxy(self.conn, order['id'], NOW + 100)
        self.assertEqual([r['ends_at'] for r in rows], [first['ends_at'] + 30 * DAY, second['ends_at'] + 30 * DAY, third['ends_at'] + 30 * DAY])
        self.assertEqual({r['status'] for r in rows}, {'active'})

    def test_renew_all_takes_only_active_ones_and_refund_returns_them(self):
        a = store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        b = store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        store.close_proxy(self.conn, b['id'], NOW)
        order = self.pay(source='renewall')
        self.assertEqual(order['qty'], 1)
        store.refund(self.conn, order['id'], NOW + 10)
        self.assertEqual(store.proxy(self.conn, a['id'])['status'], 'active')

    def test_renew_all_of_a_kind_without_proxies_makes_no_order(self):
        self.assertIsNone(store.create_order(self.conn, 7, 'proxy', 'renewall', NOW))
        store.add_proxy(self.conn, 7, 'proxy-isp', NOW + DAY, NOW)
        self.assertIsNone(store.create_order(self.conn, 7, 'proxy', 'renewall', NOW))


if __name__ == '__main__':
    unittest.main()
