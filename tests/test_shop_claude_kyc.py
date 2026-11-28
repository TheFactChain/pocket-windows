import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, seed, store
from shop_schema_fixture import remove_office_schema

NOW = 1_000_000


class ClaudeKycTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / 'shop.sqlite')
        self.conn = db.connect(self.path)
        self.addCleanup(lambda: self.conn.close())

    def test_claude_products_and_section_are_retired_from_sale(self):
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        old = store.product(self.conn, 'claude-pro')
        item = store.product(self.conn, 'claude-kyc')
        sec = self.conn.execute("SELECT active FROM sections WHERE key='claude'").fetchone()
        self.assertEqual(old['active'], 0)
        self.assertEqual(item['active'], 0)
        self.assertEqual(sec['active'], 0)
        self.assertNotIn('SessionKey', old['notes'])
        self.assertEqual(seed.TEXTS_VERSION, 4)
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        self.assertIsNone(store.create_order(self.conn, 7, 'claude-pro', 'site', NOW))
        self.assertIsNone(store.create_order(self.conn, 7, 'claude-kyc', 'site', NOW))
        self.assertEqual([p['id'] for p in store.catalog(self.conn, NOW)['products'] if p['section'] == 'claude'], [])

    def test_migration_retires_old_offer_without_changing_orders_or_payments(self):
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.save_product(self.conn, 'claude-pro', 'Claude Pro', 210000, NOW,
                           section='claude', ask='Пришли SessionKey', needs='SessionKey',
                           details='Cookies', includes='Organization ID')
        store.run(self.conn, "UPDATE products SET steps='Открой Cookies', notes='Пришли SessionKey' WHERE sku='claude-pro'")
        store.run(self.conn, "UPDATE sections SET active=1, blurb='Claude Pro на твой аккаунт.' WHERE key='claude'")
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        order = store.create_order(self.conn, 7, 'claude-pro', 'site', NOW)
        pid = store.new_payment(self.conn, order['id'], 'lava', NOW)
        store.run(self.conn, 'UPDATE payments SET ext_id=?, url=? WHERE pid=?',
                  ('old-invoice', 'https://payments.example/old-invoice', pid))
        store.run(self.conn, "UPDATE products SET title='Мой ChatGPT', price_kop=123456 WHERE sku='chatgpt-plus'")
        store.run(self.conn, "DELETE FROM products WHERE sku='claude-kyc'")
        for sku in ('proxy-isp', 'proxy'):
            store.run(self.conn, 'INSERT INTO orders(id,user_id,sku,title,amount_kop,status,created_at,expires_at,updated_at) '
                      'VALUES (?,?,?,?,?,?,?,?,?)',
                      (sku, 7, sku, 'Резидентский ISP-прокси, США ' + chr(183) + ' 30 дней',
                       99000, store.DELIVERED, NOW, NOW + 100, NOW))
            store.run(self.conn, 'INSERT INTO proxies(user_id,sku,label,ends_at,order_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?)',
                      (7, sku, 'US ' + chr(183) + ' ISP', NOW + 100, sku, NOW, NOW))
        before_isp_order = dict(store.order(self.conn, 'proxy-isp'))
        before_isp_profile = dict(self.conn.execute("SELECT * FROM proxies WHERE sku='proxy-isp'").fetchone())
        before_order = dict(store.order(self.conn, order['id']))
        before_payment = dict(self.conn.execute('SELECT * FROM payments WHERE pid=?', (pid,)).fetchone())
        remove_office_schema(self.conn)
        self.conn.execute('PRAGMA user_version=15')
        self.conn.close()
        self.conn = db.connect(self.path)
        store.seed_products(self.conn, seed.PRODUCTS, NOW + 10)
        self.assertEqual(self.conn.execute('PRAGMA user_version').fetchone()[0], db.VERSION)
        old = store.product(self.conn, 'claude-pro')
        self.assertEqual((old['title'], old['price_kop'], old['active']), ('Claude Pro', 210000, 0))
        for field in ('ask', 'needs', 'details', 'includes', 'steps', 'notes'):
            self.assertNotIn('SessionKey', old[field])
            self.assertNotIn('Cookies', old[field])
            self.assertNotIn('Organization ID', old[field])
        before_order['receipt_title'] = ''
        self.assertEqual(dict(store.order(self.conn, order['id'])), before_order)
        self.assertEqual(dict(self.conn.execute('SELECT * FROM payments WHERE pid=?', (pid,)).fetchone()), before_payment)
        before_isp_order['title'] = 'Резидентские прокси, США, 30 дней'
        before_isp_order['receipt_title'] = ''
        before_isp_profile['label'] = 'US, ISP'
        self.assertEqual(dict(store.order(self.conn, 'proxy-isp')), before_isp_order)
        self.assertEqual(dict(self.conn.execute("SELECT * FROM proxies WHERE sku='proxy-isp'").fetchone()), before_isp_profile)
        self.assertIn(chr(183), store.order(self.conn, 'proxy')['title'])
        self.assertIn(chr(183), self.conn.execute("SELECT label FROM proxies WHERE sku='proxy'").fetchone()[0])
        custom = store.product(self.conn, 'chatgpt-plus')
        self.assertEqual((custom['title'], custom['price_kop']), ('Мой ChatGPT', 123456))
        self.assertEqual([p['id'] for p in store.catalog(self.conn, NOW)['products'] if p['section'] == 'claude'], [])
        self.assertEqual(store.apply_result(self.conn, pid, 'success', 210000, 'RUB', NOW + 20).kind, 'paid')


if __name__ == '__main__':
    unittest.main()
