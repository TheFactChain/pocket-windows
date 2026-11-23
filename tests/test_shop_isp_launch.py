import io
import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, news, preflight, seed, service, store, texts, youproxy
from shop.providers import ProviderError

NOW = 3_000_000
DAY = 86400


def address(index, country='USA', days=60):
    return ('vendor-%d' % index, country, NOW + days * DAY, '203.0.113.%d' % index, 8000, 8001, 'login', 'password')


class IspLaunchTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(':memory:')
        self.addCleanup(self.conn.close)
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        for user in (1, 2, 3):
            store.upsert_user(self.conn, user, None, '', NOW)

    def buy(self, user, code='USA', qty=1, now=NOW):
        return store.create_order(self.conn, user, 'proxy-isp', 'isp:' + code, now, qty=qty)

    def test_only_isp_available_with_price_and_country(self):
        products = store.catalog(self.conn, NOW)['products']
        self.assertEqual([(x['id'], x['price_rub']) for x in products if x['section'] == 'proxy'], [('proxy-isp', 990)])
        self.assertEqual(products[0]['id'], 'proxy-isp')
        self.assertIsNone(store.create_order(self.conn, 1, 'proxy', '', NOW))
        self.assertIsNone(self.buy(1, 'KAZ'))
        self.assertIsNone(self.buy(1))

    def test_preflight_migrates_and_imports_only_on_the_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'shop.sqlite'
            with patch.object(db, 'VERSION', 12), closing(db.connect(path)) as old:
                store.seed_products(old, seed.PRODUCTS, NOW)
                store.upsert_user(old, 1, None, '', NOW)
                store.run(old, "UPDATE products SET active=1 WHERE sku='proxy'")
                old.execute('INSERT INTO orders(id,user_id,sku,title,amount_kop,status,created_at,expires_at,updated_at) '
                            'VALUES (?,?,?,?,?,?,?,?,?)',
                            ('legacy01', 1, 'proxy', 'Прокси', 90000, store.PENDING, NOW, NOW + store.ORDER_TTL, NOW))
            before = path.read_bytes()
            batches = {'usa': [address(1)], 'deu': [address(2, 'DEU')]}
            with patch.object(youproxy, 'fetch_order', side_effect=lambda key, order: batches[order]):
                with self.assertRaisesRegex(ValueError, 'США и Германии'):
                    preflight.check(path, ['usa'], 'test-key', now=NOW)
                old_version, inventory = preflight.check(path, ['usa', 'deu', 'deu'], 'test-key', now=NOW)
            self.assertEqual((old_version, inventory), (12, {'USA': 1, 'DEU': 1}))
            self.assertEqual(path.read_bytes(), before)
            with patch.object(db, 'VERSION', 12), closing(db.connect(path)) as old:
                self.assertEqual(store.order(old, 'legacy01')['status'], store.PENDING)
                self.assertEqual(store.product(old, 'proxy')['active'], 1)

    def test_reservation_payment_and_delivery_are_idempotent_and_country_specific(self):
        self.assertEqual(youproxy.import_order(self.conn, [address(1), address(2), address(3, 'DEU')], NOW), 3)
        a = self.buy(1, qty=2)
        self.assertEqual(a['amount_kop'], 198000)
        self.assertEqual(self.buy(1, qty=2)['id'], a['id'])
        self.assertIsNone(self.buy(2, qty=2))
        self.assertEqual(youproxy.inventory(self.conn, NOW), {'DEU': 1})
        self.assertNotEqual(self.buy(1, 'DEU')['id'], a['id'])
        payment = store.new_payment(self.conn, a['id'], 'fake', NOW)
        store.apply_result(self.conn, payment, 'success', a['amount_kop'], 'RUB', NOW)
        self.assertEqual(store.deliver_isp(self.conn, a['id'], NOW)['status'], store.DELIVERED)
        self.assertIsNone(store.deliver_isp(self.conn, a['id'], NOW))
        rows = store.user_proxies(self.conn, 1)
        self.assertEqual(len(rows), 2)
        self.assertFalse(store.user_proxies(self.conn, 2))
        self.assertEqual(rows[0]['ends_at'], NOW + 30 * DAY)
        result = json.loads(youproxy.profile(youproxy.access(self.conn, rows[0]['id']), 'socks5'))
        self.assertEqual((result['schema'], result['protocol'], result['port']), (1, 'socks5', 8001))
        self.assertEqual(result['credentials']['username'], 'login')
        notifications = self.conn.execute("SELECT payload FROM outbox WHERE kind='isp_ready'").fetchall()
        self.assertEqual([json.loads(n['payload']) for n in notifications], [{'chat': 1, 'order': a['id']}])
        self.assertNotIn('password', json.dumps(store.catalog(self.conn, NOW), ensure_ascii=False))

    def test_late_payment_waits_if_the_free_ip_has_already_been_promised(self):
        youproxy.import_order(self.conn, [address(1)], NOW)
        first = self.buy(1)
        later = NOW + store.ORDER_TTL + 1
        second = self.buy(2, now=later)
        self.assertIsNotNone(second)
        store.force_paid(self.conn, first['id'], later)
        self.assertIsNone(store.deliver_isp(self.conn, first['id'], later))
        store.force_paid(self.conn, second['id'], later)
        self.assertEqual(store.deliver_isp(self.conn, second['id'], later)['status'], store.DELIVERED)
        self.assertEqual(youproxy.import_order(self.conn, [address(1)], later), 0)
        self.assertEqual(youproxy.import_order(self.conn, [address(2)], later), 1)
        self.assertEqual(store.deliver_isp(self.conn, first['id'], later)['status'], store.DELIVERED)

    def test_supplier_response_is_scoped_to_the_imported_order(self):
        def groups(url, timeout):
            self.assertTrue(url.endswith('/test-key/ipAddress?proxyType=ISP'))
            found = {'orderId': 'wanted', 'ipAddressId': 'vend1', 'ipAddressIp': '203.0.113.1', 'country': 'USA',
                     'dateEnd': '2026-12-31T00:00:00+00:00', 'httpsPort': '8000', 'socks5Port': '8001',
                     'authInfo': {'login': 'user', 'password': 'test'}}
            result = {'success': True, 'data': {'ISP': [{'orderId': 'different', 'ipAddresses': [{}]},
                                                       {'orderId': 'wanted', 'ipAddresses': [found]}]}}
            return io.BytesIO(json.dumps(result).encode())
        self.assertEqual(youproxy.fetch_order('test-key', 'wanted', request=groups)[0][0], 'vend1')
        self.assertEqual(youproxy.order_summary('test-key', request=groups), [('different', 1), ('wanted', 1)])
        with self.assertRaises(youproxy.SupplierError):
            youproxy.fetch_order('test-key', 'missing', request=groups)
        with self.assertRaises(youproxy.SupplierError):
            youproxy.import_order(self.conn, [address(1, days=30)], NOW)

    def test_supplier_rejects_unrelated_orders_and_duplicate_exact_references(self):
        def group(order_id, reference=None):
            row = {'orderId': order_id, 'ipAddressId': order_id + '-ip', 'ipAddressIp': '203.0.113.1',
                   'country': 'SGP', 'dateStart': '2026-11-21T22:32:34.520+00:00',
                   'dateEnd': '2026-11-28T23:59:59.520+00:00', 'httpsPort': '8000', 'socks5Port': '8001',
                   'authInfo': {'login': 'user', 'password': 'test'}}
            return {'orderId': order_id, 'orderNumber': reference, 'ipAddresses': [row]}

        def fetch(reference, *groups):
            payload = {'success': True, 'data': {'ISP': list(groups)}}
            return youproxy.fetch_order('test-key', reference,
                                        request=lambda *a, **kw: io.BytesIO(json.dumps(payload).encode()))

        ref = 'PD-1795300354214-ab'
        unrelated = group('unrelated')
        self.assertEqual(fetch('exact-order', unrelated, group('exact-order'))[0][0], 'exact-order-ip')
        self.assertEqual(fetch(ref, unrelated, group('exact-order', ref))[0][0], 'exact-order-ip')
        with self.assertRaises(youproxy.SupplierError):
            fetch(ref, unrelated)
        with self.assertRaises(youproxy.SupplierError):
            fetch(ref, group('one', ref), group('two', ref))

    def test_checkout_signature_binds_country_and_quantity(self):
        key = service.link_key('fake')
        sig = service.pay_sig(key, 'proxy-isp', 1, 'isp:USA', 2)
        self.assertNotEqual(sig, service.pay_sig(key, 'proxy-isp', 1, 'isp:DEU', 2))
        self.assertNotEqual(sig, service.pay_sig(key, 'proxy-isp', 1, 'isp:USA', 1))

    def test_same_isp_checkout_does_not_open_a_second_payment(self):
        youproxy.import_order(self.conn, [address(1)], NOW)
        args = self.conn, 1, 'proxy-isp', 'isp:USA', NOW
        calls = []

        class Gateway:
            name = 'fake'

            def create(inner_self, pid, title, amount, buyer, urls):
                calls.append(pid)
                self.assertEqual(len(calls), 1, 'a second redirect must not create another invoice')
                self.assertIsNone(service.checkout(args[0], inner_self, *args[1:], {}))
                return pid, 'https://payment.example/' + pid

        gate = Gateway()
        link = service.checkout(args[0], gate, *args[1:], {})
        self.assertEqual(service.checkout(args[0], gate, *args[1:], {}), link)
        self.assertEqual(len(calls), 1)

    def test_failed_isp_checkout_can_be_retried(self):
        youproxy.import_order(self.conn, [address(1)], NOW)
        calls = []

        class Gateway:
            name = 'fake'

            def create(self, pid, title, amount, buyer, urls):
                calls.append(pid)
                if len(calls) == 1:
                    raise ProviderError('payment temporarily unavailable')
                return pid, 'https://payment.example/' + pid

        gate = Gateway()
        args = (self.conn, gate, 1, 'proxy-isp', 'isp:USA', NOW, {})
        with self.assertRaises(ProviderError):
            service.checkout(*args)
        self.assertEqual(service.checkout(*args), 'https://payment.example/' + calls[-1])
        self.assertNotEqual(*calls)

    def test_pending_isp_renewal_blocks_an_overlapping_checkout(self):
        a = store.add_proxy(self.conn, 1, 'proxy-isp', NOW + 30 * DAY, NOW)
        b = store.add_proxy(self.conn, 1, 'proxy-isp', NOW + 30 * DAY, NOW)
        source = 'renew:%d' % a['id']
        first = store.create_order(self.conn, 1, 'proxy-isp', source, NOW)
        self.assertEqual(store.create_order(self.conn, 1, 'proxy-isp', source, NOW)['id'], first['id'])
        self.assertIsNone(store.create_order(self.conn, 1, 'proxy-isp', 'renewall', NOW))
        self.assertIsNotNone(store.create_order(self.conn, 1, 'proxy-isp', 'renew:%d' % b['id'], NOW))

    def test_late_overlapping_isp_renewal_waits_for_review_after_payment(self):
        proxy = store.add_proxy(self.conn, 1, 'proxy-isp', NOW + 30 * DAY, NOW)
        source = 'renew:%d' % proxy['id']
        old = store.create_order(self.conn, 1, 'proxy-isp', source, NOW)
        old_payment = store.new_payment(self.conn, old['id'], 'fake', NOW)
        later = NOW + store.ORDER_TTL + 1
        store.expire_orders(self.conn, later)
        current = store.create_order(self.conn, 1, 'proxy-isp', source, later)
        current_payment = store.new_payment(self.conn, current['id'], 'fake', later)
        self.assertEqual(store.apply_result(self.conn, current_payment, 'success', 99000, 'RUB', later).kind, 'paid')
        self.assertEqual(store.apply_result(self.conn, old_payment, 'success', 99000, 'RUB', later).kind, 'review')
        self.assertIsNone(store.force_paid(self.conn, old['id'], later))
        store.deliver_proxy(self.conn, current['id'], later)
        self.assertEqual(store.proxy(self.conn, proxy['id'])['ends_at'], NOW + 60 * DAY)
        self.assertEqual(store.force_paid(self.conn, old['id'], later)['status'], store.PAID)
        store.deliver_proxy(self.conn, old['id'], later)
        self.assertEqual(store.proxy(self.conn, proxy['id'])['ends_at'], NOW + 90 * DAY)

    def test_retired_proxy_checkout_keeps_the_pending_order_without_making_a_new_one(self):
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku='proxy'")
        order = store.create_order(self.conn, 1, 'proxy', '', NOW, qty=2)
        store.run(self.conn, "UPDATE products SET active=0 WHERE sku='proxy'")
        resumed = store.create_order(self.conn, 1, 'proxy', '', NOW, qty=2)
        self.assertIsNotNone(resumed)
        self.assertEqual(resumed['id'], order['id'])
        self.assertIsNone(store.create_order(self.conn, 1, 'proxy', '', NOW, qty=1))
        self.assertIsNone(store.create_order(self.conn, 2, 'proxy', '', NOW, qty=2))
        self.assertIsNone(store.create_order(self.conn, 1, 'proxy', '', NOW + store.ORDER_TTL, qty=2))

    def test_renewal_cannot_finish_beyond_supplier_expiry(self):
        youproxy.import_order(self.conn, [address(1, days=40)], NOW)
        order = self.buy(1)
        store.force_paid(self.conn, order['id'], NOW)
        store.deliver_isp(self.conn, order['id'], NOW)
        proxy = store.user_proxies(self.conn, 1)[0]
        renewal = store.create_order(self.conn, 1, 'proxy-isp', 'renew:%d' % proxy['id'], NOW + 1)
        store.force_paid(self.conn, renewal['id'], NOW + 1)
        with self.assertRaisesRegex(ValueError, 'YouProxy'):
            store.deliver_proxy(self.conn, renewal['id'], NOW + 1)
        self.assertEqual(store.order(self.conn, renewal['id'])['status'], store.PAID)
        self.assertEqual(store.proxy(self.conn, proxy['id'])['ends_at'], NOW + 30 * DAY)
        youproxy.import_order(self.conn, [address(1, days=90)], NOW + 1)
        delivered, rows = store.deliver_proxy(self.conn, renewal['id'], NOW + 1)
        self.assertEqual((delivered['status'], rows[0]['ends_at']), (store.DELIVERED, NOW + 60 * DAY))

    def test_preview_and_confirmation_only_queue_once_and_exclude_banned_users(self):
        store.run(self.conn, 'UPDATE users SET banned=1 WHERE id=3')
        nid = news.draft(self.conn, 1, 'restock', 'chatgpt-go', 20, 17, NOW)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
        with self.assertRaises(ValueError):
            news.queue(self.conn, nid, 2, True, NOW, json.dumps)
        self.assertEqual(news.queue(self.conn, nid, 1, True, NOW, json.dumps), 2)
        with self.assertRaises(ValueError):
            news.queue(self.conn, nid, 1, True, NOW, json.dumps)
        payloads = [json.loads(row[0]) for row in self.conn.execute('SELECT payload FROM outbox ORDER BY id')]
        self.assertEqual([p['chat'] for p in payloads], [1, 2])
        self.assertIn('20 шт.', payloads[0]['text'])
        self.assertIn('17 шт.', payloads[0]['text'])
        self.assertIn('p:chatgpt-go:', payloads[0]['markup'])

    def test_isp_announcement_waits_for_both_countries(self):
        nid = news.draft(self.conn, 1, 'isp', None, None, None, NOW)
        preview = self.conn.execute('SELECT preview_text FROM shop_news WHERE id=?', (nid,)).fetchone()[0]
        for part in ('Резидентские прокси стали доступнее', 'Премиум-прокси', '700 ₽', '780 ₽', '10%', '20%',
                     'Германии', 'Казахстане', 'до конца оплаченного срока', 'После оплаты',
                     'Моих прокси', 'напомню о продлении'):
            self.assertIn(part, preview)
        self.assertNotIn('ISP', preview)
        self.assertNotIn(chr(183), preview)
        self.assertNotIn(chr(8212), preview)
        for countries in (None, set(), {'USA'}, {'DEU'}):
            with self.assertRaises(ValueError):
                news.queue(self.conn, nid, 1, True, NOW, json.dumps, countries)
        for field, value in (('active', 0), ('price_kop', 129000)):
            store.run(self.conn, 'UPDATE products SET %s=? WHERE sku=?' % field, (value, 'proxy-isp'))
            with self.assertRaises(ValueError):
                news.queue(self.conn, nid, 1, True, NOW, json.dumps, {'USA', 'DEU'})
            store.run(self.conn, 'UPDATE products SET active=1,price_kop=99000 WHERE sku=?', ('proxy-isp',))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
        self.assertEqual(youproxy.inventory(self.conn, NOW), {})
        self.assertEqual(news.queue(self.conn, nid, 1, True, NOW, json.dumps, {'USA', 'DEU'}), 3)
        payloads = [json.loads(row[0]) for row in self.conn.execute("SELECT payload FROM outbox WHERE kind='broadcast'")]
        self.assertEqual({p['text'] for p in payloads}, {preview})
        self.assertTrue(all(not p['markup'] for p in payloads))
        other = news.draft(self.conn, 1, 'isp', None, None, None, NOW)
        with self.assertRaises(ValueError):
            news.queue(self.conn, other, 1, True, NOW, json.dumps, {'USA', 'DEU'})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox WHERE kind='broadcast'").fetchone()[0], 3)

    def test_bulk_tiers_match_the_card_and_checkout(self):
        sku = 'chatgpt-plus'
        fields = {'op': 'set', 'sku': sku, 'field': 'bulk_prices', 'value': '10 1700\n20 1600'}
        store.apply_action(self.conn, fields, NOW, 1)
        totals = [store.quote(self.conn, 1, sku, qty, NOW)['total'] for qty in (1, 9, 10, 20)]
        self.assertEqual(totals, [180000, 9 * 180000, 10 * 170000, 20 * 160000])
        order = store.create_order(self.conn, 1, sku, '', NOW, qty=20)
        self.assertEqual((order['qty'], order['amount_kop']), (20, totals[-1]))
        card = texts.product(store.product(self.conn, sku), total=totals[-1], qty=20)
        self.assertIn('Оптовые цены', card)
        self.assertIn(texts.rub(totals[-1]), card)

    def test_repeat_of_the_same_isp_bonus_button_spends_only_once(self):
        youproxy.import_order(self.conn, [address(1), address(2)], NOW)
        args = self.conn, 1, 'proxy-isp', 'isp:USA', NOW, True
        self.assertIsNone(store.create_order(*args, bonus_token='new'))
        self.assertEqual(youproxy.inventory(self.conn, NOW), {'USA': 2})
        store.run(self.conn, "INSERT INTO ledger(user_id,delta_kop,kind,order_id,ts) VALUES (1,250000,'bonus','credit',?)", (NOW,))
        first = store.create_order(*args, bonus_token='new')
        self.assertEqual(first['status'], store.PAID)
        store.deliver_isp(self.conn, first['id'], NOW)
        self.assertIsNone(store.create_order(*args, bonus_token='new'))
        self.assertEqual(youproxy.inventory(self.conn, NOW), {'USA': 1})
        self.assertEqual(store.balance(self.conn, 1), 151000)

    def test_preview_cannot_send_a_different_price_than_admin_saw(self):
        nid = news.draft(self.conn, 1, 'new', 'chatgpt-go', None, 1, NOW)
        store.apply_action(self.conn, {'op': 'price', 'sku': 'chatgpt-go', 'rub': 900}, NOW, 1)
        with self.assertRaisesRegex(ValueError, 'изменился'):
            news.queue(self.conn, nid, 1, True, NOW, json.dumps)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
