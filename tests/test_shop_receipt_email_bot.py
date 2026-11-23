"""Receipt address input must stay private and return to the selected purchase."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from test_shop_bot import CFG_SBP, HAVE, NOW, FakeBot, FakeGateway, Target, buttons

if HAVE:
    from shop import bot as botmod, db, seed, store


@unittest.skipUnless(HAVE, 'aiogram is not installed')
class ReceiptEmailScreens(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.folder.name) / 'shop.sqlite'))
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        self.shop = botmod.Shop(FakeBot(), self.conn, {}, CFG_SBP)
        self.shop.now = lambda: NOW
        self.shop.allow_shop = AsyncMock(return_value=True)
        self.shop.receipt_return = AsyncMock()

    def tearDown(self):
        self.conn.close()
        self.folder.cleanup()

    def run_(self, coroutine):
        return asyncio.run(coroutine)

    def context(self, order_id=None):
        self.shop.expect(7, 'receipt_email')
        self.shop.context[7].update({'sku': 'chatgpt-go', 'source': '', 'qty': 1, 'receipt_order': order_id})

    def test_invalid_address_keeps_context_and_does_not_relay_to_support(self):
        self.context()
        self.shop.relay_to_support = AsyncMock()
        message = Target(text='invalid email')
        self.run_(self.shop.on_private_message(message))
        self.assertIsNone(store.receipt_email(self.conn, 7))
        self.assertEqual(self.shop.context[7]['kind'], 'receipt_email')
        self.shop.relay_to_support.assert_not_awaited()
        self.assertIn('email', message.shown[-1][0])

    def test_valid_address_saves_and_returns_to_same_order(self):
        order = store.create_order(self.conn, 7, 'chatgpt-go', '', NOW)
        self.context(order['id'])
        message = Target(text='buyer@example.org')
        self.run_(self.shop.on_private_message(message))
        self.assertEqual(store.receipt_email(self.conn, 7), 'buyer@example.org')
        self.assertEqual(store.order(self.conn, order['id'])['receipt_email'], 'buyer@example.org')
        self.assertNotIn(7, self.shop.context)
        self.assertEqual(self.shop.receipt_return.await_args.args[1]['sku'], 'chatgpt-go')

    def test_cancel_restores_selected_checkout_without_changing_address(self):
        store.set_receipt_email(self.conn, 7, 'buyer@example.org')
        self.context()
        self.run_(self.shop.on_receipt_cancel(Target(data='receipt-cancel')))
        self.assertEqual(store.receipt_email(self.conn, 7), 'buyer@example.org')
        self.assertEqual(self.shop.receipt_return.await_args.args[1]['sku'], 'chatgpt-go')

    def test_closed_order_does_not_update_profile_or_open_checkout(self):
        order = store.create_order(self.conn, 7, 'chatgpt-go', '', NOW)
        self.context(order['id'])
        store.run(self.conn, "UPDATE orders SET status='paid' WHERE id=?", (order['id'],))
        message = Target(text='buyer@example.org')
        self.run_(self.shop.on_private_message(message))
        self.assertIsNone(store.receipt_email(self.conn, 7))
        self.shop.receipt_return.assert_not_awaited()
        self.assertIn('заказ изменился', message.shown[-1][0])

    def test_checkout_still_opens_when_the_buyer_reserved_the_last_item(self):
        self.shop.providers = {'fake': FakeGateway()}
        store.run(self.conn, "INSERT INTO shop_inventory(sku,mode,quantity,low_threshold) VALUES ('chatgpt-go','tracked',1,0)")
        order = store.create_order(self.conn, 7, 'chatgpt-go', '', NOW)
        self.assertIsNotNone(order)
        target = Target()
        self.run_(self.shop.show_product(target, 'chatgpt-go', ''))
        self.assertNotIn('Нет в наличии', target.shown[-1][0])
        self.assertTrue(any(url.startswith('https://') for _, url in buttons(target)))
        self.assertIn('rem:1:chatgpt-go:', [key for _, key in buttons(target)])
        store.new_payment(self.conn, order['id'], 'payanyway', NOW)
        target = Target()
        self.run_(self.shop.show_product(target, 'chatgpt-go', ''))
        self.assertIn('Этот счёт открыт без email', target.shown[-1][0])
        self.assertIn('receipt-email', [key for _, key in buttons(target)])
