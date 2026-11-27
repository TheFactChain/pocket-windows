import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'shop-bot'))
sys.path.insert(0, str(ROOT / 'support'))

from shop import db, fiscal, seed, store  # noqa: E402
import inference_broker  # noqa: E402
import pii_shield  # noqa: E402


class ComplianceShieldTests(unittest.TestCase):
    def test_public_catalog_exposes_only_site_visible_skus(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(str(Path(tmp) / 'shop.sqlite'))
            try:
                store.seed_catalog(conn, seed.SECTIONS, seed.PRODUCTS, 1700000000)
                full = store.catalog(conn, 1700000000)
                pub = store.catalog(conn, 1700000000, public_only=True)
                self.assertGreater(len(full['products']), 1)
                self.assertEqual([p['id'] for p in pub['products']], ['proxy-isp'])
                self.assertEqual([s['key'] for s in pub['sections']], ['proxy'])
            finally:
                conn.close()

    def test_fiscal_titles_are_clean_and_specific(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(str(Path(tmp) / 'shop.sqlite'))
            try:
                store.seed_catalog(conn, seed.SECTIONS, seed.PRODUCTS, 1700000000)
                conn.execute('INSERT INTO users(id, username, name, created_at) VALUES (?,?,?,?)', (42, 'buyer', 'Иван', 1700000000))
                order = store.create_order(conn, 42, 'chatgpt-plus', '', 1700000000)
                self.assertEqual(order['title'], 'Подключение тарифа ChatGPT Plus')
                self.assertEqual(fiscal.order_receipt_title(conn, order),
                                 'Сопровождение подключения тарифа ChatGPT Plus (1 мес.)')
                isp = store.product(conn, 'proxy-isp')
                self.assertIn('(7 дн.)', fiscal.resolve_receipt_title(isp, source='isp:USA:7'))
                self.assertIn('Продление', fiscal.resolve_receipt_title(isp, source='renew:1'))
            finally:
                conn.close()

    def test_pii_shield_scrubs_personal_data_and_keeps_error_codes(self):
        raw = (r'Иван Петров (@ivan_tg, ivan@example.com, +7 912 345-67-89) с картой 4111 1111 1111 1111 '
               r'получил ошибку 0x80370102 в C:\Users\IvanPetrov\AppData на 127.0.0.1 и 80.12.164.110')
        clean = pii_shield.scrub_text(raw, known_pii=('Иван Петров',))
        self.assertNotIn('Иван Петров', clean)
        self.assertNotIn('@ivan_tg', clean)
        self.assertNotIn('ivan@example.com', clean)
        self.assertNotIn('912', clean)
        self.assertNotIn('4111', clean)
        self.assertNotIn('IvanPetrov', clean)
        self.assertNotIn('80.12.164.110', clean)
        self.assertIn('0x80370102', clean)
        self.assertIn('127.0.0.1', clean)

    def test_pseudonymize_and_detokenize_roundtrip(self):
        ctx = {
            'ticket_id': 77,
            'agent': {'id': '11111111-1111-1111-1111-111111111111'},
            'orders': [{'id': '3317904f', 'title': 'ISP-прокси'}],
            'user_proxies': [{'id': 5, 'sku': 'proxy-isp', 'label': 'Секретный ник'}],
            'reports': [{'report_id': 'rep-abc123', 'logs': []}],
            'messages': [{'role': 'user', 'text': 'Заказ 3317904f от ivan@test.ru'}],
        }
        clean, vault = pii_shield.pseudonymize_context(ctx)
        self.assertNotEqual(clean['agent']['id'], ctx['agent']['id'])
        self.assertEqual(clean['orders'][0]['id'], 'ORD-1')
        self.assertNotIn('label', clean['user_proxies'][0])
        self.assertNotIn('3317904f', clean['messages'][0]['text'])
        self.assertNotIn('ivan@test.ru', clean['messages'][0]['text'])
        self.assertEqual(pii_shield.detokenize_text('По заказу ORD-1 всё готово.', vault),
                         'По заказу 3317904f всё готово.')

    def test_broker_strips_images_and_scrubs_pii_by_default(self):
        body = {
            'model': 'gpt-6.1-terra',
            'stream': True,
            'input': [{'role': 'user', 'content': [
                {'type': 'input_text', 'text': 'Почта test@mail.ru, тел +79193514358'},
                {'type': 'input_image', 'image_url': 'data:image/jpeg;base64,/9j/4AAQ'},
            ]}],
        }
        clean = inference_broker.prepare_request(body)
        parts = clean['input'][0]['content']
        self.assertFalse(any(p.get('type') == 'input_image' for p in parts))
        self.assertNotIn('test@mail.ru', parts[0]['text'])
        self.assertNotIn('9193514358', parts[0]['text'])

    def test_storefront_bundle_gates_telemetry_on_cookie_consent(self):
        bundle = (ROOT / 'shop-bot' / 'admin-web' / 'dist' / 'assets' / 'storefront.js').read_text(encoding='utf-8')
        self.assertIn('fc_cookie_consent', bundle)


if __name__ == '__main__':
    unittest.main()
