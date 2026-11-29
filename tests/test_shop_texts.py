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

    def test_the_admin_can_preview_the_retired_claude_pro(self):
        row = store.product(self.conn, 'claude-pro')
        text = texts.admin_product(row, 'Claude')
        self.assertIn('скрыт', text)
        self.assertIn('По старому заказу', text)
        self.assertNotIn('SessionKey', text)


    def test_every_product_has_a_full_description(self):
        for item in seed.PRODUCTS:
            for key in ('title', 'tagline', 'delivery', 'emoji', 'steps', 'notes'):
                self.assertTrue(item[key], (item['sku'], key))
            self.assertLessEqual(len(item['tagline']), 120, 'the Launcher cuts the description at 120 characters')

    def test_callback_data_fits_the_telegram_limit(self):
        for item in seed.PRODUCTS:
            self.assertRegex(item['sku'], r'^[a-z0-9-]{2,32}$')
            for data in ('b:%s:%s' % (item['sku'], 'x' * 20), 'p:%s:' % item['sku'], 'sec:' + item['section']):
                self.assertLessEqual(len(data.encode()), 64, data)
        self.assertLessEqual(len(('pay:%s:%s' % ('a' * 8, 'antilopay')).encode()), 64)
        self.assertLessEqual(len(('paid:' + 'a' * 8).encode()), 64)

    def test_the_card_tells_everything_in_one_message(self):
        row = store.product(self.conn, 'claude-kyc')
        text = texts.product(row)
        for part in ('Запрос на верификацию Claude (KYC)', 'Что входит и как получить', '– После оплаты', 'Условия и важное',
                     '──────────────────────', 'пройди её самостоятельно', 'возврат оплаты', 'Выдача:</b> вручную в чате',
                     texts.rub(25000), esc_text(row['description'])):
            self.assertIn(part, text)
        self.assertNotIn('• ', text)
        self.assertLess(len(texts.product(row, bonus=100, promo='X' * 64, discount=100)), 4096)


    def test_edited_claude_notes_are_never_hidden(self):
        row = dict(store.product(self.conn, 'claude-kyc'))
        row['notes'] = 'Первое условие\nВторое условие'
        text = texts.product(row)
        self.assertIn('Первое условие', text)
        self.assertIn('Второе условие', text)

    def test_reordered_claude_notes_do_not_get_wrong_headings(self):
        row = dict(store.product(self.conn, 'claude-kyc'))
        row['notes'] = '\n'.join(reversed(row['notes'].splitlines()))
        text = texts.product(row)
        self.assertNotIn('<b>Требования к аккаунту</b>', text)
        for line in row['notes'].splitlines():
            self.assertIn(esc_text(line), text)

    def test_no_long_dash_or_middle_dot_in_what_the_buyer_reads(self):
        stats = {'invited': 1, 'bought': 1, 'earned': 100, 'percent': 3, 'left': 6}
        info = {'count': 1, 'sum': 100, 'balance': 100}
        samples = [texts.home('A'), texts.home('A', 'от 390 ₽'), texts.catalog_text(), texts.profile_text('A', 1, info),
                   texts.balance_text(15000, []), texts.partner_text(), texts.partner_apply_prompt(),
                   texts.cashback_earned(24500), texts.abandoned_order({'id': 'abc', 'title': 'Тариф', 'amount_kop': 10000}),
                   texts.referral_text(stats, 'l'), texts.help_short(), texts.help_text('docs'),
                   texts.paid({'id': 'abc', 'title': 'Тариф'}, 'вручную, до 30 минут'),
                   texts.BOT_DESCRIPTION, texts.BOT_SHORT, texts.bonus_earned(100), texts.my_orders([])]
        samples += [texts.product(store.product(self.conn, item['sku']), 100) for item in seed.PRODUCTS]
        for section in seed.SECTIONS:
            samples += [str(value) for value in section.values()]
        for item in seed.PRODUCTS:
            samples += [str(value) for value in item.values()]
        for text in samples:
            self.assertNotIn('—', text)
            self.assertNotIn('·', text)

    def test_user_text_is_escaped(self):
        store.save_product(self.conn, 'evil', '<b>x</b> & co', 100, NOW, emoji='!')
        self.assertNotIn('<b>x</b>', texts.product(store.product(self.conn, 'evil')).replace('<b>%s</b>' % '&lt;b&gt;x&lt;/b&gt; &amp; co', ''))

    def test_every_product_belongs_to_a_known_section(self):
        keys = {section['key'] for section in seed.SECTIONS}
        self.assertEqual({item['section'] for item in seed.PRODUCTS}, keys)

    def test_the_transfer_screen_has_everything_to_copy(self):
        row = {'id': 'abc12345', 'title': 'Claude Pro', 'amount_kop': 200000}
        text = texts.pay_sbp(row, '+79193514358', 'Т-Банк', texts.docs_line(seed.DOCS))
        for part in ('<code>+7 919 351-43-58</code>', '<b>Т-Банк</b>', '<code>2000</code> ₽', '<code>Заказ abc12345</code>', 'Я оплатил', '/offer'):
            self.assertIn(part, text)
        self.assertEqual(texts.plain_rub(55000), '550')
        self.assertEqual(texts.plain_rub(55050), '550.50')

    def test_the_support_screen_has_no_close_button_text(self):
        self.assertNotIn('Вопрос решён', texts.support({'id': 1}))

    def test_a_restart_keeps_what_the_owner_changed_in_the_bot(self):
        store.apply_action(self.conn, {'op': 'price', 'sku': 'chatgpt-go', 'rub': 650}, NOW, 1)
        store.apply_action(self.conn, {'op': 'set', 'sku': 'chatgpt-go', 'field': 'tagline', 'value': 'Своё описание'}, NOW, 1)
        store.apply_action(self.conn, {'op': 'delete', 'sku': 'proxy'}, NOW, 1)
        store.seed_products(self.conn, seed.PRODUCTS, NOW + 1)
        store.seed_catalog(self.conn, seed.SECTIONS, seed.PRODUCTS, NOW + 2, seed.TEXTS_VERSION + 1)
        row = store.product(self.conn, 'chatgpt-go')
        self.assertEqual(row['price_kop'], 60000, 'a new texts version sets the prices of the repository once')
        store.apply_action(self.conn, {'op': 'set', 'sku': 'chatgpt-go', 'field': 'tagline', 'value': 'Своё описание'}, NOW, 1)
        store.seed_products(self.conn, seed.PRODUCTS, NOW + 3)
        self.assertEqual(store.product(self.conn, 'chatgpt-go')['description'], 'Своё описание')
        self.assertIsNone(store.product(self.conn, 'proxy'), 'a product the owner deleted does not come back')

    def test_catalog_changes_are_checked_and_can_be_undone(self):
        good, bad = store.check_actions(self.conn, [
            {'op': 'price', 'sku': 'chatgpt-plus', 'rub': 1900}, {'op': 'price', 'sku': 'nope', 'rub': 5},
            {'op': 'price', 'sku': 'proxy', 'rub': '100'}, {'op': 'set', 'sku': 'proxy', 'field': 'price_kop', 'value': '1'},
            {'op': 'add', 'title': 'Подписка Макс', 'rub': 9000, 'section': 'chatgpt'}, 'drop table'])
        self.assertEqual([a['op'] for a in good], ['price', 'add'])
        self.assertEqual(good[1]['sku'], 'podpiska-maks')
        self.assertEqual(len(bad), 4)
        self.assertIn('1800 ₽ → 1900 ₽', store.describe(self.conn, good[0]))
        price = store.apply_action(self.conn, good[0], NOW, 1)
        added = store.apply_action(self.conn, good[1], NOW, 1)
        gone = store.apply_action(self.conn, {'op': 'delete', 'sku': 'proxy'}, NOW, 1)
        self.assertEqual(store.product(self.conn, 'chatgpt-plus')['price_kop'], 190000)
        self.assertEqual(store.product(self.conn, 'podpiska-maks')['section'], 'chatgpt')
        self.assertIsNone(store.product(self.conn, 'proxy'))
        for event in (gone, added, price):
            store.undo_action(self.conn, event, NOW)
        self.assertEqual(store.product(self.conn, 'chatgpt-plus')['price_kop'], 180000)
        self.assertIsNone(store.product(self.conn, 'podpiska-maks'))
        self.assertEqual(store.product(self.conn, 'proxy')['price_kop'], 90000)

    def test_an_old_or_repeated_undo_does_not_roll_back_later_changes(self):
        first = store.apply_action(self.conn, {'op': 'price', 'sku': 'chatgpt-go', 'rub': 650}, NOW, 1)
        second = store.apply_action(self.conn, {'op': 'set', 'sku': 'chatgpt-go', 'field': 'tagline', 'value': 'Новое'}, NOW, 1)
        with self.assertRaisesRegex(ValueError, 'меняли позже'):
            store.undo_action(self.conn, first, NOW)
        self.assertEqual(store.product(self.conn, 'chatgpt-go')['description'], 'Новое')
        store.undo_action(self.conn, second, NOW)
        with self.assertRaisesRegex(ValueError, 'уже отменено'):
            store.undo_action(self.conn, second, NOW)
        store.undo_action(self.conn, first, NOW)
        self.assertEqual(store.product(self.conn, 'chatgpt-go')['price_kop'], 60000)

    def test_catalog_json_keeps_the_launcher_contract_and_adds_details(self):
        item = store.catalog(self.conn, NOW)['products'][0]
        for key in ('id', 'title', 'description', 'price_rub', 'delivery', 'icon'):
            self.assertIn(key, item)
        self.assertIsInstance(item['includes'], list)
        self.assertEqual((item['id'], item['price_rub'], item['section']), ('proxy-isp', 990, 'proxy'))
        self.assertTrue(item['steps'] and item['notes'])
        self.assertEqual(item['image_url'], '')
        store.run(self.conn, "UPDATE products SET active=0 WHERE sku='windows-11-pro'")
        data = store.catalog(self.conn, NOW, 'https://x/v1')
        self.assertEqual(data['products'][0]['image_url'], 'https://x/v1/emoji/%s.png' % seed.LOGO['proxy'])
        self.assertEqual([s['key'] for s in data['sections']], ['proxy', 'chatgpt'], 'a section without visible products is left out')

    def test_dates_are_moscow_time(self):
        self.assertEqual(texts.date(1_700_000_000), '15.11.2023')  # 22:13 UTC on the 14th is already the 15th in Moscow

    def test_the_paid_message_asks_for_the_data_only_when_the_product_needs_it(self):
        row = {'id': 'abc', 'title': 'Claude Pro'}
        self.assertIn('Нажми кнопку ниже', texts.paid(row, 'до 30 минут', 'Пришли почту.'))
        self.assertNotIn('Нажми кнопку ниже', texts.paid(row, 'до 30 минут'))
        self.assertIn('вручную, до 30 минут', texts.paid(row, 'до 30 минут'))
        chatgpt_paid = texts.paid(row, 'вручную, обычно до 30 минут, не более 24 часов')
        self.assertIn('Оформляем заказ вручную, обычно до 30 минут, не более 24 часов.', chatgpt_paid)
        self.assertEqual(chatgpt_paid.lower().count('обычно'), 1)
        self.assertEqual(chatgpt_paid.lower().count('вручную'), 1)
        self.assertIn('Оформляем заказ вручную в ближайшее время.', texts.paid(row, ''))
        self.assertIn('Оформляем заказ вручную в ближайшее время.', texts.paid(row, None))
        self.assertIn('Оформляем заказ: ручная выдача.', texts.paid(row, 'ручная выдача.'))
        self.assertNotIn('..', texts.paid(row, 'до 30 минут.'))

    def test_manual_delivery_is_explicit_for_everything_except_proxies(self):
        store.save_product(self.conn, 'perplexity-1m', 'Perplexity 1 мес', 239000, NOW, delivery='до 30 минут', section='chatgpt')
        store.save_product(self.conn, 'grok-prem', 'Grok Premium', 399000, NOW, delivery='', section='chatgpt')
        self.assertIn('Выдача:</b> вручную, до 30 минут', texts.product(store.product(self.conn, 'perplexity-1m')))
        self.assertIn('Выдача:</b> вручную', texts.product(store.product(self.conn, 'grok-prem')))
        self.assertIn('Выдача:</b> автоматически', texts.product(store.product(self.conn, 'proxy-isp')))
        self.assertIn('вручную', texts.home('A').lower())
        self.assertIn('вручную', texts.help_text('docs').lower())
        self.assertNotIn('Windows', texts.BOT_DESCRIPTION)
        self.assertNotIn('Windows', texts.BOT_SHORT)
        self.assertLessEqual(len(texts.BOT_SHORT), 120)

    def test_owner_card_is_backward_compatible_and_shows_rich_context(self):
        minimal = texts.owner_card('Иван Петров', {'problem': 'Не открывается сайт.', 'question': 'Что ответить?'})
        self.assertIn('Иван Петров', minimal)
        self.assertIn('Не открывается сайт.', minimal)
        self.assertTrue(minimal.endswith('Что ответить?'))

        rich = texts.owner_card(
            'Иван <tag>',
            {
                'problem': 'Файлы не открываются.',
                'found': [{'source': 'logs/host.log', 'quote': 'NullReferenceException <err>', 'meaning': 'падение помощника'}],
                'question': 'Откатываем или ждём фикс?',
                'options': ['Откатить версию.', 'Ждать исправления.'],
            },
            ticket_id=42,
            link='https://t.me/c/12345/77',
            facts='Заказ abcd1234 (ISP-прокси, delivered, 990 ₽)',
            kind='bug',
        )
        self.assertIn('🐛 Баг', rich)
        self.assertIn('<a href="https://t.me/c/12345/77">#42</a>', rich)
        self.assertIn('Иван &lt;tag&gt;', rich)
        self.assertIn('Заказ abcd1234', rich)
        self.assertIn('logs/host.log', rich)
        self.assertIn('NullReferenceException &lt;err&gt;', rich)
        self.assertIn('1. Откатить версию.', rich)
        self.assertIn('2. Ждать исправления.', rich)
        self.assertNotIn('<tag>', rich)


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
            conn = sqlite3.connect(path)
            conn.row_factory = sqlite3.Row
            for statement in db.SCHEMA.split(';\n'):
                if statement.strip():
                    conn.execute(statement)
            for version in range(2, 5):
                for statement in db.MIGRATIONS[version]:
                    conn.execute(statement)
            conn.executemany('INSERT INTO products(sku,title,price_kop,updated_at) VALUES (?,?,?,?)',
                             [('claude-pro', 'Claude Pro', 210000, NOW), ('proxy', 'Proxy', 90000, NOW)])
            conn.execute('PRAGMA user_version=4')
            conn.commit()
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
