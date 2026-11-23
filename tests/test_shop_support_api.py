"""Only the authenticated receiver may register a private support report."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'shop-bot'))
try:
    from aiohttp.test_utils import TestClient, TestServer
    from shop import db
    from shop.web import make_app
    HAVE = True
except ImportError:
    HAVE = False


@unittest.skipUnless(HAVE, 'aiohttp is not installed')
class SupportApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.temp.name) / 'shop.sqlite'))
        self.client = TestClient(TestServer(make_app(self.conn, {}, None, support_key='test-only-secret', bot_username='FactChainStore_bot')))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.conn.close()
        self.temp.cleanup()

    async def test_public_or_wrong_key_cannot_register_reports(self):
        for headers in ({}, {'Authorization': 'Bearer wrong'}):
            response = await self.client.post('/pocket-shop/v1/support/reports', json={'report_id': 'a' * 32, 'what': 'private'}, headers=headers)
            self.assertEqual(response.status, 403)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM support_reports').fetchone()[0], 0)

    async def test_authenticated_receiver_gets_stable_claim_url_and_bad_id_is_rejected(self):
        headers = {'Authorization': 'Bearer test-only-secret'}
        payload = {'report_id': 'a' * 32, 'what': 'Windows stopped', 'logs': []}
        first = await self.client.post('/pocket-shop/v1/support/reports', json=payload, headers=headers)
        self.assertEqual(first.status, 200)
        ack = await first.json()
        again = await self.client.post('/pocket-shop/v1/support/reports', json=dict(payload, issue_number=10), headers=headers)
        self.assertEqual(ack['support_url'], (await again.json())['support_url'])
        bad = await self.client.post('/pocket-shop/v1/support/reports', json=dict(payload, report_id='../../private'), headers=headers)
        self.assertEqual(bad.status, 400)


if __name__ == '__main__':
    unittest.main()
