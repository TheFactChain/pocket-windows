import sys
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, proxy_subscription, seed, store


class SubscriptionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.conn = db.connect(':memory:')
        self.now = int(time.time())
        store.seed_products(self.conn, seed.PRODUCTS, self.now)
        store.upsert_user(self.conn, 7, None, '', self.now)
        self.order = store.create_order(self.conn, 7, 'proxy-isp', 'isp:USA:7', self.now, qty=2)
        store.force_paid(self.conn, self.order['id'], self.now)
        store.claim_isp_purchase(self.conn, self.order['id'], self.now)
        store.bind_isp_purchase(self.conn, self.order['id'], 'test-order')
        rows = [('id1', 'USA', self.now + 604800, '203.0.113.1', 8000, 8001, 'a@b', 'p:a'),
                ('id2', 'USA', self.now + 604800, '203.0.113.2', 9000, 9001, 'user', 'pass')]
        self.assertTrue(store.deliver_isp(self.conn, self.order['id'], self.now, rows))
        app = web.Application()
        proxy_subscription.add_routes(app, self.conn, b'test-key')
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.path = urlsplit(proxy_subscription.url(b'test-key', self.order['id'])).path

    async def asyncTearDown(self):
        await self.client.close()
        self.conn.close()

    async def test_multiline_and_invalid_or_revoked_links(self):
        response = await self.client.get(self.path)
        self.assertEqual(response.status, 200)
        body = await response.text()
        self.assertEqual(len(body.strip().splitlines()), 2)
        self.assertIn('socks://a%40b:p%3Aa@203.0.113.1:8001#', body)
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        forged = await self.client.get(self.path[:-1] + ('0' if self.path[-1] != '0' else '1'))
        self.assertEqual(forged.status, 404)
        self.conn.execute("UPDATE orders SET status='refunded' WHERE id=?", (self.order['id'],))
        self.assertEqual((await self.client.get(self.path)).status, 404)
        self.conn.execute("UPDATE orders SET status='delivered' WHERE id=?", (self.order['id'],))
        self.conn.execute("UPDATE proxies SET ends_at=?", (self.now - 1,))
        self.assertEqual((await self.client.get(self.path)).status, 404)


if __name__ == '__main__':
    unittest.main()
