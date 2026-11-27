"""Subscription checks at the Telegram and payment boundaries."""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from test_shop_bot import CFG_SBP, FakeGateway, HAVE, NOW

if HAVE:
    from aiogram import Bot, Dispatcher
    from aiogram.client.session.base import BaseSession
    from aiogram.methods import CreateForumTopic, GetChatMember, SendMessage
    from aiogram.types import Update
    from aiohttp.test_utils import TestClient, TestServer
    from shop import bot as botmod, checkout_terms, db, seed, service, store, web


@unittest.skipUnless(HAVE, 'aiogram is not installed')
class SubscriptionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.temp.name) / 'shop.sqlite'))
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku='proxy'")
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)

        class Telegram(BaseSession):
            status = 'left'
            restricted_is_member = True

            def __init__(self):
                super().__init__()
                self.calls = []

            async def close(self):
                pass

            async def make_request(self, bot, method, timeout=None):
                self.calls.append(method)
                if isinstance(method, GetChatMember):
                    if self.status is None:
                        raise ConnectionError('Telegram unavailable')
                    return SimpleNamespace(status=self.status, is_member=self.restricted_is_member)
                if isinstance(method, CreateForumTopic):
                    return SimpleNamespace(message_thread_id=77)
                if isinstance(method, SendMessage):
                    return SimpleNamespace(message_id=100)
                return True

            async def stream_content(self, *args, **kwargs):
                if False:
                    yield b''

        self.telegram = Telegram()
        self.bot = Bot('123456:TEST_TOKEN_FOR_SUBSCRIPTION', session=self.telegram)
        self.shop = botmod.Shop(self.bot, self.conn, {}, CFG_SBP)
        self.shop.now = lambda: NOW
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(self.shop.router)

    async def asyncTearDown(self):
        await self.bot.session.close()
        self.conn.close()
        self.temp.cleanup()

    async def update(self, text=None, callback=None, user_id=7, chat_type='private'):
        user = {'id': user_id, 'is_bot': False, 'first_name': 'Buyer'}
        message = {'message_id': 42, 'date': NOW, 'chat': {'id': user_id if chat_type == 'private' else -1001, 'type': chat_type}, 'from': user, 'text': text or 'menu'}
        event = {'update_id': 1, 'message': message} if callback is None else {
            'update_id': 1, 'callback_query': {'id': 'query', 'from': user, 'chat_instance': 'private', 'data': callback, 'message': message}}
        await self.dispatcher.feed_update(self.bot, Update.model_validate(event))

    def output(self):
        return [call for call in self.telegram.calls if getattr(call, 'text', None)]

    async def test_unsubscribed_start_offers_the_channel_and_does_not_open_the_shop(self):
        await self.update(text='/start')
        output = self.output()[-1]
        buttons = [button for row in output.reply_markup.inline_keyboard for button in row]
        self.assertIn('подпиш', output.text.lower())
        self.assertIn('📣', output.text)
        self.assertIn('https://t.me/TheFactChain', [button.url for button in buttons])
        self.assertEqual([button.callback_data for button in buttons if button.callback_data], ['subscription:check'])
        self.assertFalse(any(button.callback_data in ('cat', 'orders', 'pxs', 'sup') for button in buttons))

    async def test_subscriber_can_enter_after_pressing_the_check_button(self):
        await self.update(text='/start')
        buttons = [button for row in self.output()[-1].reply_markup.inline_keyboard for button in row]
        check = next(button.callback_data for button in buttons if button.callback_data and 'провер' in button.text.lower())
        self.telegram.status = 'member'
        self.telegram.calls.clear()
        await self.update(callback=check)
        menu = self.output()[-1]
        self.assertTrue(any(button.callback_data == 'cat' for row in menu.reply_markup.inline_keyboard for button in row))

    async def test_telegram_membership_statuses_control_access(self):
        for status, restricted_member, allowed in (
                ('creator', True, True), ('administrator', True, True), ('member', True, True),
                ('restricted', True, True), ('restricted', False, False), ('left', True, False), ('kicked', True, False)):
            with self.subTest(status=status, restricted_member=restricted_member):
                self.telegram.status = status
                self.telegram.restricted_is_member = restricted_member
                self.telegram.calls.clear()
                await self.update(text='/start')
                output = self.output()[-1]
                callbacks = [button.callback_data for row in output.reply_markup.inline_keyboard for button in row]
                self.assertEqual('cat' in callbacks, allowed)
                check = next(call for call in self.telegram.calls if isinstance(call, GetChatMember))
                self.assertEqual((check.chat_id, check.user_id), ('@TheFactChain', 7))

    async def test_referral_is_recorded_even_before_subscribing(self):
        store.upsert_user(self.conn, 8, 'referrer', 'Referrer', NOW)
        await self.update(text='/start r_8')
        self.assertEqual(self.conn.execute('SELECT referrer_id FROM users WHERE id=7').fetchone()[0], 8)
        self.assertIn('подпиш', self.output()[-1].text.lower())

    async def test_old_shop_buttons_are_blocked_after_unsubscribing(self):
        for callback in ('cat', 'sec:proxy', 'bb:proxy:'):
            with self.subTest(callback=callback):
                self.telegram.calls.clear()
                await self.update(callback=callback)
                self.assertIn('подпиш', self.output()[-1].text.lower())
                self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0)

    async def test_telegram_error_does_not_claim_the_user_is_unsubscribed(self):
        self.telegram.status = None
        await self.update(text='/start')
        self.assertIn('не удалось проверить', self.output()[-1].text.lower())

    def callbacks(self):
        return [button.callback_data for row in self.output()[-1].reply_markup.inline_keyboard for button in row]

    async def test_subscriber_accepts_the_documents_once_before_the_shop_opens(self):
        self.shop.cfg = dict(self.shop.cfg, terms_gate=True)
        self.telegram.status = 'member'
        await self.update(text='/start')
        self.assertIn('Принимаешь условия', self.output()[-1].text)
        self.assertIn('terms:yes', self.callbacks())
        self.assertIn('terms:no', self.callbacks())
        self.assertNotIn('cat', self.callbacks())
        urls = [button.url for row in self.output()[-1].reply_markup.inline_keyboard for button in row if button.url]
        self.assertEqual(sorted(urls), sorted(url for _, url in seed.DOCS))
        await self.update(callback='terms:yes')
        self.assertIn('cat', self.callbacks())
        row = self.conn.execute('SELECT docs, versions, accepted_at FROM terms_acceptance WHERE user_id=7').fetchone()
        self.assertEqual(row['docs'], checkout_terms.revision()[0])
        self.assertIn('offer_version', row['versions'])
        self.assertEqual(row['accepted_at'], NOW)
        self.telegram.calls.clear()
        await self.update(text='/start')
        self.assertIn('cat', self.callbacks())

    async def test_declining_the_documents_keeps_the_shop_closed(self):
        self.shop.cfg = dict(self.shop.cfg, terms_gate=True)
        self.telegram.status = 'member'
        await self.update(callback='terms:no')
        self.assertIn('Без согласия', self.output()[-1].text)
        self.assertIn('terms:show', self.callbacks())
        self.assertNotIn('cat', self.callbacks())
        for callback in ('cat', 'bb:proxy:'):
            await self.update(callback=callback)
            self.assertIn('Принимаешь условия', self.output()[-1].text)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM terms_acceptance').fetchone()[0], 0)

    async def test_a_new_revision_of_the_documents_is_asked_again(self):
        self.shop.cfg = dict(self.shop.cfg, terms_gate=True)
        self.telegram.status = 'member'
        store.accept_terms(self.conn, 7, 'an-old-revision', '{}', NOW - 86400)
        await self.update(text='/start')
        self.assertIn('Принимаешь условия', self.output()[-1].text)

    async def test_the_channel_comes_before_the_documents(self):
        self.shop.cfg = dict(self.shop.cfg, terms_gate=True)
        await self.update(text='/start')
        self.assertIn('подпиш', self.output()[-1].text.lower())
        self.assertNotIn('terms:yes', self.callbacks())

    async def test_support_remains_available_without_a_subscription(self):
        await self.update(callback='sup')
        self.assertNotIn('подпиш', self.output()[-1].text.lower())

    async def test_group_callbacks_cannot_create_orders_for_non_admins(self):
        await self.update(callback='bb:proxy:', chat_type='supergroup')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0)
        self.assertTrue(any(getattr(call, 'text', '') == 'Недоступно.' for call in self.telegram.calls))

    async def test_existing_order_and_proxy_remain_available_without_a_subscription(self):
        order = store.create_order(self.conn, 7, 'proxy', '', NOW)
        await self.update(callback='paid:' + order['id'])
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.REVIEW)
        proxy = store.add_proxy(self.conn, 7, 'proxy', NOW + 86400, NOW, file_id='profile-file')
        await self.update(callback='px:%d' % proxy['id'])
        buttons = [button.callback_data for row in self.output()[-1].reply_markup.inline_keyboard for button in row]
        self.assertIn('px:f:%d' % proxy['id'], buttons)
        await self.update(callback='px:f:%d' % proxy['id'])
        self.assertTrue(any(type(call).__name__ == 'SendDocument' for call in self.telegram.calls))

    async def test_signed_payment_link_requires_current_subscription(self):
        key = service.link_key('test-token')
        async def announce(outcome):
            pass

        app = web.make_app(self.conn, {'fake': FakeGateway()}, announce, key,
                           {'success': 'https://t.me/x', 'fail': 'https://t.me/x'}, member_check=self.shop.channel_member)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            item = store.product(self.conn, 'proxy')
            uri = urlsplit(checkout_terms.telegram_link(self.conn, key, item, 7, '', 1, int(time.time())))
            link = uri.path + '?' + uri.query
            response = await client.get(link, allow_redirects=False)
            self.assertEqual(response.status, 403)
            self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0)
            self.telegram.status = None
            response = await client.get(link, allow_redirects=False)
            self.assertEqual(response.status, 503)
            self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0)
            self.telegram.status = 'member'
            response = await client.get(link, allow_redirects=False)
            self.assertEqual(response.status, 302)
            self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 1)
        finally:
            await client.close()
