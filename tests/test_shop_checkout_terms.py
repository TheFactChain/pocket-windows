import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))

try:
    from aiohttp.test_utils import TestClient, TestServer
    from shop import checkout_terms, db, seed, service, store, web
    from test_shop_bot import FakeGateway
    HAVE_WEB = True
except ImportError:
    HAVE_WEB = False


@unittest.skipUnless(HAVE_WEB, 'aiohttp/aiogram required')
class CheckoutAcceptance(unittest.TestCase):
    def test_telegram_pay_button_redirects_and_records_acceptance_once(self):
        async def run():
            conn = db.connect(':memory:')
            self.addCleanup(conn.close)
            store.seed_products(conn, seed.PRODUCTS, 1)
            store.upsert_user(conn, 7, '', '', 1)
            key = service.link_key('checkout-fixture')
            sku = 'chatgpt-plus'
            store.run(conn, "INSERT INTO ledger(user_id,delta_kop,kind,order_id,ts) VALUES (?,?,'bonus','fixture',?)", (7, 100, 1))
            now = int(time.time())
            item = store.product(conn, sku)
            legacy = '/pocket-shop/v1/pay/%s/7/%s' % (sku, service.pay_sig(key, sku, 7))
            address = 'test@example.com'
            store.set_receipt_email(conn, 7, address)
            uri = urlsplit(checkout_terms.telegram_link(conn, key, item, 7, '', 1, now))
            link = uri.path + '?' + uri.query
            self.assertNotIn(address, link)
            async with TestClient(TestServer(web.make_app(
                conn, {'fake': FakeGateway()}, AsyncMock(), key, bot_username='storebot',
                member_check=AsyncMock(return_value=True)
            ))) as client:
                old = await client.get(legacy, allow_redirects=False)
                self.assertEqual((302, 'https://t.me/storebot?start=checkout_chatgpt-plus'), (old.status, old.headers['Location']))
                self.assertEqual(204, (await client.head(link)).status)
                self.assertEqual(204, (await client.get(link, headers={'Sec-Purpose': 'prefetch;prerender'})).status)
                self.assertEqual(0, conn.execute('SELECT count(*) FROM orders').fetchone()[0])
                invalid = await client.post(link, data={'accept': 'invalid'}, allow_redirects=False)
                self.assertEqual(403, invalid.status)
                store.set_receipt_email(conn, 7, 'changed@example.com')
                self.assertEqual(403, (await client.get(link, allow_redirects=False)).status)
                self.assertEqual(0, conn.execute('SELECT count(*) FROM payments').fetchone()[0])
                store.set_receipt_email(conn, 7, address)
                for _ in range(2):
                    confirmed = await client.get(link, allow_redirects=False)
                    self.assertEqual((302, 'https://pay.example/form'), (confirmed.status, confirmed.headers['Location']))
                self.assertEqual(1, conn.execute('SELECT count(*) FROM payments').fetchone()[0])
                self.assertEqual(100, store.user_orders(conn, 7)[0]['bonus_kop'])
                row, = conn.execute("SELECT order_id,detail FROM events WHERE kind='checkout-accepted'")
                self.assertEqual(store.user_orders(conn, 7)[0]['id'], row['order_id'])
                self.assertEqual(address, store.user_orders(conn, 7)[0]['receipt_email'])
                self.assertNotIn(address, row['detail'])
                proof = json.loads(row['detail'])
                self.assertEqual(7, proof['telegram_id'])
                self.assertEqual('telegram-pay-button', proof['channel'])
                self.assertTrue(proof['accepted_at'] > 0)
                self.assertRegex(proof['offer_version'], r'^[a-f0-9]{64}$')
                self.assertRegex(proof['refund_version'], r'^[a-f0-9]{64}$')
                self.assertRegex(proof['card_text_hash'], r'^[a-f0-9]{64}$')
        asyncio.run(run())

