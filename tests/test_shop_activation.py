"""A paid Windows order delivers the shared key, with no stock or manual fulfilment."""
import asyncio
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, seed, store, texts
from test_shop_bot import CFG_SBP, HAVE, FlakyBot, Target

if HAVE:
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import SendMessage
    from shop import net, outbox
    from shop.bot import Shop

NOW = 4_000_000
SKU = 'windows-11-pro'
KEY = 'W269N-WFGWX-YVC9B-4J6C9-T83GX'


class ActivationCatalog(unittest.TestCase):
    def test_the_catalog_keeps_history_but_disables_windows_sales(self):
        conn = db.connect(':memory:')
        self.addCleanup(conn.close)
        store.seed_products(conn, seed.PRODUCTS, NOW)
        item = store.product(conn, SKU)
        self.assertIsNotNone(item, 'Windows must remain in the database for existing orders')
        self.assertEqual((item['price_kop'], item['period_days'], item['ask']), (15000, 0, ''))
        self.assertFalse(item['active'])
        self.assertNotIn(SKU, [p['sku'] for group in store.grouped(conn) for p in group['items']])
        card = texts.product(item)
        self.assertIn('150 ₽', card)
        self.assertIn('а не покупка лицензии Microsoft', card)
        self.assertNotIn(SKU, [p['id'] for p in store.catalog(conn, NOW)['products']])
        self.assertNotIn(KEY, card, 'the delivery stays in the paid order message')


@unittest.skipUnless(HAVE, 'aiogram is not installed')
class ActivationDelivery(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = str(Path(self.folder.name) / 'shop.sqlite')
        self.conn = db.connect(self.path)
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku=?", (SKU,))  # prepare a historical order fixture
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku='proxy'")
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        self.fake = FlakyBot()
        self.clock = NOW
        self.restart()

    def tearDown(self):
        self.conn.close()
        self.folder.cleanup()

    def restart(self):
        self.shop = Shop(self.fake, self.conn, {}, CFG_SBP)
        self.shop.now = lambda: self.clock

    def run_(self, coroutine):
        return asyncio.run(coroutine)

    def payment(self, amount=15000, currency='RUB', user_id=7):
        order = store.create_order(self.conn, user_id, SKU, '', NOW)
        self.assertIsNotNone(order, 'Windows must be available for purchase')
        pid = store.new_payment(self.conn, order['id'], 'antilopay', NOW)
        return pid, store.apply_result(self.conn, pid, 'success', amount, currency, NOW + 1)

    def deliveries(self, user_id=7):
        return [text for chat, text, _ in self.fake.sent if chat == user_id and KEY in text]

    def test_two_buyers_receive_the_same_key_and_all_three_commands_without_manual_fulfilment(self):
        for user_id in (7, 8):
            store.upsert_user(self.conn, user_id, 'buyer', 'Buyer', NOW)
            _, outcome = self.payment(user_id=user_id)
            self.run_(self.shop.announce(outcome))
            self.assertEqual(store.order(self.conn, outcome.order['id'])['status'], store.DELIVERED)
            self.assertEqual(len(self.deliveries(user_id)), 1)
            text = self.deliveries(user_id)[0]
            for command in ('slmgr /ipk ' + KEY, 'slmgr /skms kms.digiboy.ir', 'slmgr /ato'):
                self.assertIn(command, text)
            self.assertIn('от имени администратора', text)
            self.assertNotIn('Отправить данные', text)

    def test_pending_underpaid_and_wrong_currency_orders_never_receive_a_key(self):
        for amount, currency in ((14999, 'RUB'), (15000, 'USD')):
            with self.subTest(amount=amount, currency=currency):
                _, outcome = self.payment(amount, currency)
                self.assertEqual(outcome.kind, 'review')
                self.run_(self.shop.announce(outcome))
                self.run_(self.shop.tell_paid(outcome.order))
                self.assertEqual(self.deliveries(), [])
        pending = store.create_order(self.conn, 7, SKU, '', NOW)
        self.run_(self.shop.tell_paid(pending))
        self.assertEqual(self.deliveries(), [])
        self.assertEqual(store.order(self.conn, pending['id'])['status'], store.PENDING)

    def test_a_repeated_notification_or_delivery_pass_does_not_send_another_key(self):
        pid, outcome = self.payment()
        self.run_(self.shop.announce(outcome))
        repeat = store.apply_result(self.conn, pid, 'success', 15000, 'RUB', NOW + 2)
        self.run_(self.shop.announce(repeat))
        self.run_(self.shop.tell_paid(outcome.order))
        self.run_(self.shop.retry_activations())
        self.assertEqual(len(self.deliveries()), 1)

    def test_simultaneous_delivery_attempts_do_not_send_the_key_twice(self):
        _, outcome = self.payment()
        send = self.fake.send_message

        async def slow(chat_id, text, **kwargs):
            await asyncio.sleep(0.02)
            return await send(chat_id, text, **kwargs)

        async def concurrent():
            await asyncio.gather(self.shop.tell_paid(outcome.order), self.shop.tell_paid(outcome.order))

        self.fake.send_message = slow
        self.run_(concurrent())
        self.assertEqual(len(self.deliveries()), 1)

    def test_manual_payment_confirmation_also_delivers_and_updates_the_admin_card(self):
        order = store.create_order(self.conn, 7, SKU, '', NOW)
        self.run_(self.shop.on_paid(Target(data='paid:' + order['id'])))
        self.assertEqual(self.deliveries(), [], 'the buyer saying I paid is not confirmation')
        admin = Target(user_id=1, data='a:ok:' + order['id'])
        self.run_(self.shop.on_admin_action(admin))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.DELIVERED)
        self.assertEqual(len(self.deliveries()), 1)
        self.assertIn('выдан', admin.shown[-2][0])
        markup = admin.shown[-2][1]['reply_markup']
        self.assertEqual([b.callback_data for row in markup.inline_keyboard for b in row], ['a:ref:' + order['id']])

    def test_the_paid_admin_command_uses_the_same_automatic_delivery(self):
        order = store.create_order(self.conn, 7, SKU, '', NOW)
        self.run_(self.shop.on_admin_command(Target(user_id=1), SimpleNamespace(command='paid', args=order['id'])))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.DELIVERED)
        self.assertEqual(len(self.deliveries()), 1)

    def test_a_queued_key_survives_a_database_reopen_and_is_delivered_when_telegram_recovers(self):
        _, outcome = self.payment()
        self.fake.down = True
        self.run_(self.shop.announce(outcome))
        self.assertEqual(store.order(self.conn, outcome.order['id'])['status'], store.PAID)
        self.assertEqual(self.deliveries(), [])
        self.conn.close()
        self.conn = db.connect(self.path)
        self.restart()
        self.fake.down = False
        self.clock += 60
        self.run_(self.shop.flush_due())
        self.run_(self.shop.retry_activations())
        self.assertEqual(store.order(self.conn, outcome.order['id'])['status'], store.DELIVERED)
        self.assertEqual(len(self.deliveries()), 1)

    def test_a_refund_cancels_a_key_already_waiting_in_the_outbox(self):
        _, outcome = self.payment()
        self.fake.down = True
        self.run_(self.shop.tell_paid(outcome.order))
        store.refund(self.conn, outcome.order['id'], NOW + 2)
        self.fake.down = False
        self.clock += 60
        self.run_(self.shop.flush_due())
        self.run_(self.shop.retry_activations())
        self.assertEqual(self.deliveries(), [])
        self.assertEqual(store.order(self.conn, outcome.order['id'])['status'], store.REFUNDED)

    def test_an_admin_cannot_mark_a_queued_key_as_delivered(self):
        _, outcome = self.payment()
        self.fake.down = True
        self.run_(self.shop.tell_paid(outcome.order))
        buttons = self.shop.card_buttons(store.order(self.conn, outcome.order['id']))
        self.assertEqual([b.callback_data for row in buttons.inline_keyboard for b in row], ['a:ref:' + outcome.order['id']])
        self.run_(self.shop.on_admin_action(Target(user_id=1, data='a:done:' + outcome.order['id'])))
        self.assertEqual(store.order(self.conn, outcome.order['id'])['status'], store.PAID)
        self.fake.down = False
        self.clock += 60
        self.run_(self.shop.flush_due())
        self.run_(self.shop.retry_activations())
        self.assertEqual(len(self.deliveries()), 1)

    def test_a_long_temporary_outage_keeps_the_paid_key_retryable(self):
        _, outcome = self.payment()
        self.fake.down = True
        self.run_(self.shop.tell_paid(outcome.order))
        for _ in range(outbox.MAX_TRIES + 1):
            self.clock += 4000
            self.run_(self.shop.flush_due())
        row = self.conn.execute("SELECT * FROM outbox WHERE key=?", ('key:' + outcome.order['id'],)).fetchone()
        self.assertEqual(row['status'], 'pending')
        self.fake.down = False
        self.clock += 4000
        self.run_(self.shop.flush_due())
        self.run_(self.shop.retry_activations())
        self.assertEqual(len(self.deliveries()), 1)
        self.assertEqual(store.order(self.conn, outcome.order['id'])['status'], store.DELIVERED)

    def test_network_middleware_cannot_retry_a_key_after_it_was_refunded(self):
        _, outcome = self.payment()
        send = self.fake.send_message
        attempts = 0

        async def pause(seconds):
            store.refund(self.conn, outcome.order['id'], NOW + 2)

        middleware = net.Resilient(sleep=pause)

        async def transport(bot, method):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TelegramNetworkError(method=method, message='temporary network failure')
            return await send(method.chat_id, method.text)

        async def send_through_middleware(chat_id, text, **kwargs):
            return await middleware(transport, None, SendMessage(chat_id=chat_id, text=text))

        self.fake.send_message = send_through_middleware
        self.run_(self.shop.tell_paid(outcome.order))
        store.refund(self.conn, outcome.order['id'], NOW + 3)
        self.clock += 60
        self.run_(self.shop.flush_due())
        self.assertEqual(self.deliveries(), [])
        self.assertEqual(store.order(self.conn, outcome.order['id'])['status'], store.REFUNDED)

    def test_a_payment_saved_just_before_restart_is_delivered_without_another_webhook(self):
        _, outcome = self.payment()
        self.restart()
        self.run_(self.shop.retry_activations())
        self.assertEqual(store.order(self.conn, outcome.order['id'])['status'], store.DELIVERED)
        self.assertEqual(len(self.deliveries()), 1)

    def test_a_sent_message_is_not_repeated_if_marking_the_order_delivered_was_interrupted(self):
        _, outcome = self.payment()
        with patch('shop.store.deliver', side_effect=sqlite3.OperationalError('interrupted')):
            with self.assertRaises(sqlite3.OperationalError):
                self.run_(self.shop.tell_paid(outcome.order))
        self.assertEqual(len(self.deliveries()), 1)
        self.restart()
        self.run_(self.shop.retry_activations())
        self.assertEqual(len(self.deliveries()), 1)
        self.assertEqual(store.order(self.conn, outcome.order['id'])['status'], store.DELIVERED)

    def test_the_admin_card_can_recover_even_if_the_key_was_already_delivered(self):
        send = self.fake.send_message

        async def group_down(chat_id, text, **kwargs):
            if chat_id == CFG_SBP['support_chat']:
                raise ConnectionError('group unreachable')
            return await send(chat_id, text, **kwargs)

        self.fake.send_message = group_down
        _, outcome = self.payment()
        self.run_(self.shop.announce(outcome))
        self.assertEqual(store.order(self.conn, outcome.order['id'])['status'], store.DELIVERED)
        self.fake.send_message = send
        for order in store.unannounced(self.conn):
            self.run_(self.shop.safe_card(order))
        self.assertIsNotNone(store.order(self.conn, outcome.order['id'])['card_msg'])

    def test_other_products_still_wait_for_the_team_after_payment(self):
        order = store.create_order(self.conn, 7, 'proxy', '', NOW)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', NOW)
        outcome = store.apply_result(self.conn, pid, 'success', 90000, 'RUB', NOW + 1)
        self.run_(self.shop.announce(outcome))
        self.run_(self.shop.retry_activations())
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.PAID)
        self.assertEqual(self.deliveries(), [])


if __name__ == '__main__':
    unittest.main()
