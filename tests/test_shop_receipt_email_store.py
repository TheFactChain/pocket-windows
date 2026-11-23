import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, store
from shop.receipt_email import normalize_receipt_email


class ReceiptEmailTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = str(Path(self.folder.name) / 'shop.sqlite')
        self.conn = db.connect(self.path)
        store.upsert_user(self.conn, 1, 'buyer', 'Buyer', 100)
        store.upsert_user(self.conn, 2, 'other', 'Other', 100)
        store.save_product(self.conn, 'test-product', 'Product', 100, 100)

    def tearDown(self):
        self.conn.close()
        self.folder.cleanup()

    def test_validation(self):
        self.assertEqual(normalize_receipt_email(' User+tag@EXAMPLE.COM '), 'User+tag@example.com')
        self.assertEqual(normalize_receipt_email('a' * 58 + '@b.com'), 'a' * 58 + '@b.com')
        for value in (None, '', 'a' * 59 + '@b.com', 'user', '@example.com', 'a@localhost',
                      '.a@example.com', 'a..b@example.com', 'a@-example.com', 'a@example..com',
                      'a"b@example.com', "a'b@example.com", 'a&b@example.com', 'a$b@example.com',
                      'a#b@example.com', 'a/b@example.com', 'a\\b@example.com', 'a b@example.com'):
            with self.subTest(value=value):
                self.assertIsNone(normalize_receipt_email(value))

    def test_order_snapshot_and_profile_changes(self):
        self.assertTrue(store.set_receipt_email(self.conn, 1, 'one@example.com'))
        first = store.create_order(self.conn, 1, 'test-product', 'main', 101)
        self.assertEqual(first['receipt_email'], 'one@example.com')
        self.assertTrue(store.set_receipt_email(self.conn, 1, 'two@example.com'))
        self.assertEqual(store.checkout_receipt(self.conn, 1, 'test-product', 'main', 102),
                         (first['id'], 'one@example.com'))
        self.assertEqual(store.create_order(self.conn, 1, 'test-product', 'main', 102)['receipt_email'], 'one@example.com')
        self.assertTrue(store.set_receipt_email(self.conn, 1, None))
        self.assertIsNone(store.receipt_email(self.conn, 1))
        self.assertEqual(store.order(self.conn, first['id'])['receipt_email'], 'one@example.com')

    def test_explicit_edit_only_changes_own_pending_order(self):
        order = store.create_order(self.conn, 1, 'test-product', 'main', 101)
        self.assertFalse(store.set_receipt_email(self.conn, 2, 'other@example.com', order_id=order['id']))
        self.assertIsNone(store.receipt_email(self.conn, 2))
        self.assertTrue(store.set_receipt_email(self.conn, 1, 'new@example.com', order_id=order['id']))
        self.assertEqual(store.order(self.conn, order['id'])['receipt_email'], 'new@example.com')
        self.conn.execute('UPDATE orders SET status=? WHERE id=?', (store.PAID, order['id']))
        self.assertFalse(store.set_receipt_email(self.conn, 1, 'late@example.com', order_id=order['id']))
        self.assertEqual(store.receipt_email(self.conn, 1), 'new@example.com')
        with self.assertRaises(ValueError):
            store.set_receipt_email(self.conn, 1, 'bad@example')

    def test_signed_checkout_context_rejects_stale_email_or_order(self):
        context = store.checkout_receipt(self.conn, 1, 'test-product', 'main', 101)
        store.set_receipt_email(self.conn, 1, 'new@example.com')
        self.assertIsNone(store.create_order(self.conn, 1, 'test-product', 'main', 102, receipt_context=context))
        context = store.checkout_receipt(self.conn, 1, 'test-product', 'main', 103)
        order = store.create_order(self.conn, 1, 'test-product', 'main', 103, receipt_context=context)
        self.assertIsNotNone(order)
        self.assertEqual(store.create_order(self.conn, 1, 'test-product', 'main', 104, receipt_context=context)['id'], order['id'])
        self.assertIsNone(store.create_order(self.conn, 1, 'test-product', 'main', 104,
                                             receipt_context=('wrong', 'new@example.com')))

    def test_version_23_migration_preserves_existing_rows(self):
        self.conn.execute('ALTER TABLE users DROP COLUMN receipt_email')
        self.conn.execute('ALTER TABLE orders DROP COLUMN receipt_email')
        self.conn.execute('PRAGMA user_version=23')
        self.conn.close()
        self.conn = db.connect(self.path)
        self.assertIsNone(store.receipt_email(self.conn, 1))
        self.assertEqual(self.conn.execute('PRAGMA user_version').fetchone()[0], db.VERSION)
        self.assertEqual(self.conn.execute('SELECT username FROM users WHERE id=1').fetchone()[0], 'buyer')


if __name__ == '__main__':
    unittest.main()
