import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, seed, store, texts  # noqa: E402

NOW = 3_000_000


def esc_text(value):
    return texts.esc(value)


class SeedAndTextTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self.dir.name) / 'shop.sqlite')
        self.conn = db.connect(self.path)
        store.seed_products(self.conn, seed.PRODUCTS, NOW)

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def test_every_product_has_a_full_description(self):
        for item in seed.PRODUCTS:
            for key in ('title', 'tagline', 'details', 'delivery', 'category', 'emoji'):
                self.assertTrue(item[key], (item['sku'], key))
            self.assertTrue(item['includes'] and item['needs'], item['sku'])
            self.assertLessEqual(len(item['tagline']), 120, 'the Launcher cuts the description at 120 characters')

    def test_callback_data_fits_the_telegram_limit(self):
        for item in seed.PRODUCTS:
            self.assertRegex(item['sku'], r'^[a-z0-9-]{2,32}$')
            for data in ('b:%s:%s' % (item['sku'], 'x' * 20), 'p:%s:' % item['sku'], 'sec:' + item['section']):
                self.assertLessEqual(len(data.encode()), 64, data)
        self.assertLessEqual(len(('pay:%s:%s' % ('a' * 8, 'antilopay')).encode()), 64)
        self.assertLessEqual(len(('paid:' + 'a' * 8).encode()), 64)

    def test_the_card_tells_everything_in_one_message(self):
        row = store.product(self.conn, 'claude-pro')
        text = texts.product(row)
        for part in ('Claude Pro', 'Что входит', 'Что нужно от тебя', 'Срок: 1 месяц', 'Выдача: до 30 минут', 'Цена: ' + texts.rub(200000),
                     esc_text(row['details'])):
            self.assertIn(part, text)
        self.assertIn('<blockquote expandable>', text, 'the long explanation folds itself, no button needed')
        self.assertLess(len(text), 2000)

    def test_user_text_is_escaped(self):
        store.save_product(self.conn, 'evil', '<b>x</b> & co', 100, NOW, emoji='!')
        self.assertNotIn('<b>x</b>', texts.product(store.product(self.conn, 'evil')).replace('<b>%s</b>' % '&lt;b&gt;x&lt;/b&gt; &amp; co', ''))

    def test_every_product_belongs_to_a_known_section(self):
        keys = {section['key'] for section in seed.SECTIONS}
        self.assertEqual({item['section'] for item in seed.PRODUCTS}, keys)

    def test_the_transfer_screen_has_everything_to_copy(self):
        row = {'id': 'abc12345', 'title': 'Claude Pro', 'amount_kop': 200000}
        text = texts.pay_sbp(row, '+79193514358', 'Т-Банк', texts.docs_line(seed.DOCS))
        for part in ('<code>+7 919 351-43-58</code>', '<b>Т-Банк</b>', '<code>2000</code> ₽', '<code>Заказ abc12345</code>', 'Я оплатил', 'offer.html'):
            self.assertIn(part, text)
        self.assertEqual(texts.plain_rub(55000), '550')
        self.assertEqual(texts.plain_rub(55050), '550.50')

    def test_the_support_screen_has_no_close_button_text(self):
        self.assertNotIn('Вопрос решён', texts.support({'id': 1}))

    def test_reseed_updates_texts_but_keeps_owner_price_and_visibility(self):
        store.run(self.conn, 'UPDATE products SET price_kop=?, active=0 WHERE sku=?', (123000, 'claude-pro'))
        store.run(self.conn, "UPDATE products SET details='old' WHERE sku='claude-pro'")
        store.seed_products(self.conn, seed.PRODUCTS, NOW + 1)
        row = store.product(self.conn, 'claude-pro')
        self.assertEqual((row['price_kop'], row['active']), (123000, 0))
        self.assertEqual(row['details'], [p for p in seed.PRODUCTS if p['sku'] == 'claude-pro'][0]['details'])

    def test_catalog_json_keeps_the_launcher_contract_and_adds_details(self):
        item = store.catalog(self.conn, NOW)['products'][0]
        for key in ('id', 'title', 'description', 'price_rub', 'delivery', 'icon'):
            self.assertIn(key, item)
        self.assertIsInstance(item['includes'], list)
        self.assertEqual((item['id'], item['price_rub']), ('chatgpt-plus', 2000))

    def test_dates_are_moscow_time(self):
        self.assertEqual(texts.date(1_700_000_000), '15.11.2023')  # 22:13 UTC on the 14th is already the 15th in Moscow

    def test_the_paid_message_asks_for_the_data_only_when_the_product_needs_it(self):
        row = {'id': 'abc', 'title': 'Claude Pro'}
        self.assertIn('Нажми кнопку ниже', texts.paid(row, 'до 30 минут', 'Пришли почту.'))
        self.assertNotIn('Нажми кнопку ниже', texts.paid(row, 'до 30 минут'))


class MigrationTests(unittest.TestCase):
    def test_a_version_1_database_is_upgraded_without_losing_data(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'old.sqlite')
            raw = sqlite3.connect(path)
            for statement in db.SCHEMA.split(';\n'):
                if statement.strip():
                    raw.execute(statement)
            raw.execute("INSERT INTO products(sku, title, price_kop, updated_at) VALUES ('proxy','Proxy',90000,1)")
            raw.execute('PRAGMA user_version=1')
            raw.commit()
            raw.close()
            conn = db.connect(path)
            row = store.product(conn, 'proxy')
            self.assertEqual((row['title'], row['price_kop'], row['category'], row['includes']), ('Proxy', 90000, '', ''))
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], db.VERSION)
            conn.close()
            db.connect(path).close()  # a second start changes nothing

    def test_version_5_puts_claude_pro_at_exactly_2000_and_leaves_other_prices_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'v4.sqlite')
            conn = db.connect(path)
            store.save_product(conn, 'claude-pro', 'Claude Pro', 210000, NOW)
            store.save_product(conn, 'proxy', 'Proxy', 90000, NOW)
            conn.execute('PRAGMA user_version=4')
            conn.execute('ALTER TABLE products DROP COLUMN section')
            conn.execute('DROP TABLE outbox')  # the schema of version 6, which an old database did not have
            conn.close()
            conn = db.connect(path)
            self.assertEqual((store.product(conn, 'claude-pro')['price_kop'], store.product(conn, 'proxy')['price_kop']), (200000, 90000))
            self.assertEqual(store.product(conn, 'proxy')['section'], '')
            conn.close()

    def test_a_newer_database_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'new.sqlite')
            raw = sqlite3.connect(path)
            raw.execute('PRAGMA user_version=99')
            raw.close()
            with self.assertRaises(RuntimeError):
                db.connect(path)


if __name__ == '__main__':
    unittest.main()
