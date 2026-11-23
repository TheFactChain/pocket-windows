import sys
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, office_auth
from shop.web import make_app


class TelemetryTests(AioHTTPTestCase):
    async def get_application(self):
        self.conn = db.connect(':memory:')
        self.addCleanup(self.conn.close)
        cfg = office_auth.Settings(1, '', '', 'https://shop.example', b'a' * 32, 'ExampleBot')
        return make_app(self.conn, {}, None, office=cfg)

    async def test_screen_view_persists_button_snapshot_without_sensitive_data(self):
        payload = {'event': 'screen_view', 'id': 'case-1', 'node': 'home',
                   'revision': '1', 'buttons': [{'id': 'catalog', 'label': 'Каталог'}]}
        response = await self.client.post('/pocket-shop/v1/telemetry', json=payload,
                                          headers={'Origin': 'https://shop.example'})
        self.assertEqual(response.status, 200)
        event = self.conn.execute("SELECT kind,details FROM metric_events WHERE kind='screen_view'").fetchone()
        self.assertIn('Каталог', event['details'])
        self.assertNotIn('user', event['details'])

    async def test_invalid_button_snapshot_does_not_save_a_session(self):
        payload = {'event': 'screen_view', 'id': 'case-2', 'node': 'home',
                   'buttons': [{'id': 'x', 'label': 'x' * 81}]}
        response = await self.client.post('/pocket-shop/v1/telemetry', json=payload,
                                          headers={'Origin': 'https://shop.example'})
        self.assertEqual(response.status, 400)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM metric_sessions").fetchone()[0], 0)
