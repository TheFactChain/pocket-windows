import base64
import json
import sys
import time
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, office_auth, seed, store
from shop.web import make_app


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip('=')


class LoginTests(unittest.TestCase):
    def test_signature_audience_nonce_and_owner_are_verified(self):
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = private.public_key().public_numbers()
        keys = {'keys': [{'kty': 'RSA', 'kid': 'demo', 'n': b64(numbers.n.to_bytes(256, 'big')), 'e': 'AQAB'}]}
        now = int(time.time())
        claims = dict(iss=office_auth.ISSUER, aud='123', id=456, nonce='nonce', iat=now, exp=now + 60)

        def signed():
            data = b64(b'{"alg":"RS256","kid":"demo"}') + '.' + b64(json.dumps(claims).encode())
            return data + '.' + b64(private.sign(data.encode(), padding.PKCS1v15(), hashes.SHA256()))

        self.assertEqual(456, office_auth.verify(signed(), keys, '123', 'nonce', now))
        with self.assertRaises(ValueError):
            office_auth.verify(signed(), keys, 'other', 'nonce', now)
        with self.assertRaises(ValueError):
            office_auth.verify(signed(), keys, '123', 'other', now)
        with self.assertRaises(ValueError):
            office_auth.verify(signed(), keys, '123', 'nonce', now + 60)
        head, body, sig = signed().split('.')
        with self.assertRaises(ValueError):
            office_auth.verify('.'.join((head, body, ('A' if sig[0] != 'A' else 'B') + sig[1:])),
                               keys, '123', 'nonce', now)


class OfficeTests(AioHTTPTestCase):
    async def get_application(self):
        self.conn = db.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.cfg = office_auth.Settings(456, '123', 'test-only', 'https://shop.example', b'a' * 32)
        self.prefix = '/pocket-shop/v1/admin'
        store.seed_catalog(self.conn, seed.SECTIONS, seed.PRODUCTS, int(time.time()))

        async def announce(_outcome):
            pass

        return make_app(self.conn, {}, announce, office=self.cfg)

    def auth(self):
        token = office_auth.create_session(self.conn, self.cfg, int(time.time()))
        return {'Cookie': '%s=%s' % (office_auth.SESSION_COOKIE, token),
                'Origin': self.cfg.origin, 'X-CSRF-Token': office_auth.csrf(self.cfg, token)}

    async def test_private_routes_and_writes_are_guarded(self):
        denied = await self.client.get(self.prefix + '/products')
        self.assertEqual(denied.status, 401)
        headers = self.auth()
        session = await self.client.get(self.prefix + '/session', headers=headers)
        self.assertEqual((await session.json())['owner'], 456)
        wrong_origin = dict(headers, Origin='https://external.example')
        bad = await self.client.post(self.prefix + '/products', headers=wrong_origin,
                                     json={'title': 'Пробный товар', 'price_kop': 9900})
        self.assertEqual(bad.status, 403)
        missing = {key: value for key, value in headers.items() if key != 'X-CSRF-Token'}
        bad = await self.client.post(self.prefix + '/products', headers=missing, json={})
        self.assertEqual(bad.status, 403)
        out = await self.client.post(self.prefix + '/logout', headers=headers)
        self.assertEqual(out.status, 200)
        self.assertEqual((await self.client.get(self.prefix + '/session', headers=headers)).status, 401)

    async def test_catalog_price_and_stock_use_same_source_and_detect_edits(self):
        headers = self.auth()
        made = await self.client.post(self.prefix + '/products', headers=headers,
                                      json={'sku': 'demo-item', 'title': 'Пробный товар', 'price_kop': 9900,
                                            'mode': 'tracked', 'quantity': 2, 'cost_kop': 4000})
        self.assertEqual(made.status, 201, await made.text())
        value = await made.json()
        self.assertEqual(value['available'], 2)
        self.assertIn('Пробный товар', value['announcement']['text'])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox WHERE kind='broadcast'").fetchone()[0], 0)
        store.apply_action(self.conn, {'op': 'price', 'sku': 'demo-item', 'rub': 110}, int(time.time()), 456)
        stale = await self.client.put(self.prefix + '/products/demo-item', headers=headers,
                                      json={'revision': value['revision'], 'price_kop': 12000})
        self.assertEqual(stale.status, 409)
        public = await self.client.get('/pocket-shop/v1/catalog.json')
        product = next(entry for entry in (await public.json())['products'] if entry['id'] == 'demo-item')
        self.assertEqual((product['price_rub'], product['available']), (110, 2))
        self.assertNotIn('cost_kop', product)

    async def test_owner_pair_binds_this_browser_and_is_one_use(self):
        from urllib.parse import urlsplit
        paired = office_auth.Settings(456, '', '', 'https://shop.example', b'a' * 32, 'ShopDemo_bot')
        pair, secret = office_auth._pair(self.conn, paired, int(time.time()))
        self.assertIsNone(office_auth.approval(self.conn, paired, pair, 999, int(time.time()), confirm=True))
        self.assertIsNone(office_auth._browser_pair(self.conn, paired, pair + '.' + 'a' * 43, int(time.time())))
        code = office_auth.approval(self.conn, paired, pair, 456, int(time.time()), confirm=True)
        self.assertEqual(len(code), 6)
        self.assertIsNone(office_auth.approval(self.conn, paired, pair, 456, int(time.time()), confirm=True))
        self.assertTrue(office_auth._browser_pair(self.conn, paired, pair + '.' + secret, int(time.time()))['approved'])

    async def test_web_confirmation_and_full_refund_are_durable(self):
        now = int(time.time())
        store.upsert_user(self.conn, 15, '', '', now)
        store.save_product(self.conn, 'manual-item', 'Ручной товар', 9900, now)
        order = store.create_order(self.conn, 15, 'manual-item', 'main', now)
        oid = order['id']
        store.report_paid(self.conn, oid, now, 'Перевод')
        headers = self.auth()
        path = self.prefix + '/orders/' + oid
        result = await self.client.post(path, headers=headers, json={'action': 'accept_review'})
        self.assertEqual(result.status, 200)
        self.assertIsNotNone(self.conn.execute('SELECT 1 FROM outbox WHERE key=?', ('paid:' + oid,)).fetchone())
        first = {'action': 'refund_record', 'amount_kop': 4900, 'reference': 'tx-a', 'reason': 'Частичный'}
        self.assertEqual((await self.client.post(path, headers=headers, json=first)).status, 200)
        self.assertEqual(store.PAID, store.order(self.conn, oid)['status'])
        last = {'action': 'refund_record', 'amount_kop': 5000, 'reference': 'tx-b', 'reason': 'Полный'}
        for _ in range(2):
            self.assertEqual((await self.client.post(path, headers=headers, json=last)).status, 200)
        self.assertEqual(store.REFUNDED, store.order(self.conn, oid)['status'])
        self.assertIsNone(store.deliver(self.conn, oid, now + 1))
        self.assertEqual(9900, self.conn.execute("SELECT sum(amount_kop) FROM shop_refunds").fetchone()[0])

    async def test_refunding_extra_payment_keeps_fulfillment_and_records_recipient(self):
        now = int(time.time())
        store.upsert_user(self.conn, 78, 'shop_test', 'Покупатель', now)
        store.save_product(self.conn, 'manual-two', 'Товар', 99000, now)
        oid = store.create_order(self.conn, 78, 'manual-two', 'main', now)['id']
        first = store.new_payment(self.conn, oid, 'lava', now)
        extra = store.new_payment(self.conn, oid, 'lava', now)
        store.apply_result(self.conn, first, 'success', 99000, 'RUB', now)
        store.apply_result(self.conn, extra, 'success', 99000, 'RUB', now)
        headers = self.auth()
        path = self.prefix + '/orders/' + oid
        content = await (await self.client.get(path, headers=headers)).json()
        self.assertEqual(content['buyer']['label'], 'Покупатель')
        self.assertEqual([p['pid'] for p in content['payments'] if p['applied']], [first])
        response = await self.client.post(path, headers=headers, json={
            'action': 'refund_record', 'payment_id': extra, 'reference': 'extra-1',
            'occurred_at': now, 'amount_kop': 99000, 'reason': 'Двойная оплата'})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(store.PAID, store.order(self.conn, oid)['status'])
        response = await self.client.post(path, headers=headers, json={'action': 'deliver', 'note': 'Передано в чате'})
        result = await response.json()
        self.assertEqual((result['issuance']['recipient']['id'], result['issuance']['quantity']), (78, 1))
        self.assertEqual(result['issuance']['note'], 'Передано в чате')
        self.assertEqual(result['refunds'][0]['payment_id'], extra)
        self.assertNotIn('url', result['payments'][0])

    async def test_historical_refund_without_amount_label(self):
        now = int(time.time())
        store.upsert_user(self.conn, 15, '', '', now)
        store.save_product(self.conn, 'manual-old', 'Старый товар', 9900, now)
        oid = store.create_order(self.conn, 15, 'manual-old', 'main', now)['id']
        store.force_paid(self.conn, oid, now)
        store.refund(self.conn, oid, now + 1)
        result = await (await self.client.get(self.prefix + '/orders/' + oid, headers=self.auth())).json()
        self.assertEqual(result['order']['refund_state_label'], 'Сумма не подтверждена')

    async def test_return_of_unaccepted_payment_is_cash_flow_without_sale(self):
        from shop import metrics
        now = int(time.time())
        store.upsert_user(self.conn, 15, '', '', now)
        store.save_product(self.conn, 'refund-review', 'Ручной товар', 9900, now)
        oid = store.create_order(self.conn, 15, 'refund-review', 'main', now)['id']
        pid = store.new_payment(self.conn, oid, 'lava', now)
        result = store.apply_result(self.conn, pid, 'success', 5000, 'RUB', now)
        self.assertEqual(result.order['status'], store.REVIEW)
        reply = await self.client.post(self.prefix + '/orders/' + oid, headers=self.auth(), json={
            'action': 'refund_record', 'payment_id': pid, 'amount_kop': 5000, 'reference': 'review-refund',
            'occurred_at': now, 'reason': 'Ошибка суммы'})
        self.assertEqual(reply.status, 200)
        totals = metrics.report(self.conn, now + 1, sku='refund-review')['totals']
        self.assertEqual((totals['paid_orders'], totals['cash_kop'], totals['confirmed_refunds_kop']), (0, 5000, 5000))

    async def test_refund_for_started_proxy_purchase_keeps_supplier_check(self):
        now = int(time.time())
        store.upsert_user(self.conn, 15, '', '', now)
        oid = store.create_order(self.conn, 15, 'proxy-isp', 'isp:USA:7', now)['id']
        pid = store.new_payment(self.conn, oid, 'lava', now)
        store.apply_result(self.conn, pid, 'success', 39000, 'RUB', now)
        self.assertTrue(store.claim_isp_purchase(self.conn, oid, now))
        path = self.prefix + '/orders/' + oid
        headers = self.auth()
        reply = await self.client.post(path, headers=headers, json={
            'action': 'refund_record', 'payment_id': pid, 'amount_kop': 39000, 'reference': 'proxy-refund'})
        result = await reply.json()
        self.assertEqual(reply.status, 200, result)
        self.assertTrue(result['order']['supplier_refund_pending'])
        self.assertIsNone(store.deliver_isp(self.conn, oid, now))
        self.assertTrue(store.bind_isp_purchase(self.conn, oid, 'test-vendor-001'))
        reply = await self.client.post(path, headers=headers,
                                       json={'action': 'resolve_supplier_refund', 'note': 'Сверено с поставщиком'})
        details = await reply.json()
        self.assertFalse(details['order']['supplier_refund_pending'])
        self.assertEqual(details['order']['status'], store.REFUNDED)

    async def test_bonus_only_refund_stops_fulfillment_without_cash_record(self):
        now = int(time.time())
        store.upsert_user(self.conn, 15, '', '', now)
        store.save_product(self.conn, 'bonus-product', 'Товар за бонусы', 9900, now)
        store.run(self.conn, "INSERT INTO ledger(user_id,delta_kop,kind,order_id,ts) VALUES (15,9900,'bonus','test-credit',?)", (now,))
        order = store.create_order(self.conn, 15, 'bonus-product', 'main', now, allow_free=True)
        self.assertEqual((order['status'], order['amount_kop']), (store.PAID, 0))
        path = self.prefix + '/orders/' + order['id']
        headers = self.auth()
        for _ in range(2):
            reply = await self.client.post(path, headers=headers, json={'action': 'refund_bonus'})
            item = (await reply.json())['order']
            self.assertEqual(item['refund_state_label'], 'Бонусы возвращены')
        self.assertEqual(store.balance(self.conn, 15), 9900)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM shop_refunds').fetchone()[0], 0)

    async def test_stock_update_changes_announcement_preview(self):
        headers = self.auth()
        item = await self.client.post(self.prefix + '/products', headers=headers,
                                      json={'title': 'Складской товар', 'price_kop': 19000,
                                            'mode': 'tracked', 'quantity': 2})
        item = await item.json()
        path = '%s/stock/%s' % (self.prefix, item['sku'])
        updates = await self.client.post(path, headers=headers, json={
            'revision': item['revision'], 'quantity': 12, 'reason': 'Новая партия'})
        self.assertEqual(updates.status, 200, await updates.text())
        drafted = await self.client.post(self.prefix + '/news', headers=headers,
                                         json={'kind': 'restock', 'sku': item['sku'], 'added': 10})
        self.assertEqual(drafted.status, 201, await drafted.text())
        text = (await drafted.json())['text']
        self.assertIn('10 шт.', text)
        self.assertIn('12 шт.', text)
        self.assertIn('190 ₽', text)


if __name__ == '__main__':
    unittest.main()
