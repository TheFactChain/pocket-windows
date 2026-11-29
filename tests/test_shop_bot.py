"""Bot screens with a fake Telegram. Needs aiogram (installed on the server, not in the project runtime), so it is skipped without it."""
import asyncio
import hashlib
import hmac
import itertools
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, MagicMock, patch
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT / 'shop-bot', ROOT):
    sys.path.insert(0, str(folder))
try:
    import aiogram  # noqa: F401
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
    from aiogram.methods import GetUpdates, SendMessage
    from shop import bot as botmod, checkout_terms, db, emoji, net, outbox, providers as prov, seed, service, store, texts, tickets, ui
    HAVE = True
except ImportError:
    HAVE = False

NOW = 4_000_000
MESSAGE_IDS = itertools.count(100)  # Telegram never repeats a message id, and the outbox relies on that
CFG = {'support_chat': -1001, 'admins': {1, 2}, 'bot_username': 'TestBot', 'overdue_minutes': 30, 'nudge_minutes': 15, 'topic_keep_days': 30,
       'sbp_phone': '', 'sbp_bank': 'Т-Банк'}
CFG_SBP = dict(CFG, sbp_phone='+79193514358')


class FakeBot:
    def __init__(self):
        self.sent, self.copied, self.calls, self.topics = [], [], [], 0
        self.albums = []

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status='member')

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))
        return SimpleNamespace(message_id=5)

    async def send_media_group(self, chat_id, media, **kw):
        self.albums.append((chat_id, media, kw))
        return [SimpleNamespace(message_id=5 + index) for index in range(len(media))]

    async def copy_message(self, chat_id, from_chat_id, message_id, **kw):
        self.copied.append((chat_id, from_chat_id, message_id, kw))

    async def edit_message_text(self, text, **kw):
        self.sent.append(('edit', text, kw))

    async def create_forum_topic(self, chat_id, name):
        self.topics += 1
        self.calls.append(('create', name))
        return SimpleNamespace(message_thread_id=76 + self.topics)

    async def edit_forum_topic(self, chat_id, message_thread_id, name=None):
        self.calls.append(('rename', message_thread_id, name))

    async def close_forum_topic(self, chat_id, message_thread_id):
        self.calls.append(('close', message_thread_id))

    async def reopen_forum_topic(self, chat_id, message_thread_id):
        self.calls.append(('reopen', message_thread_id))

    async def delete_forum_topic(self, chat_id, message_thread_id):
        self.calls.append(('delete', message_thread_id))


class FlakyBot(FakeBot):
    """A Telegram that can be switched off: every call then fails the way a lost connection does."""
    down = False

    def check(self):
        if self.down:
            raise ConnectionError('network down')

    async def send_message(self, chat_id, text, **kw):
        self.check()
        return await super().send_message(chat_id, text, **kw)

    async def copy_message(self, chat_id, from_chat_id, message_id, **kw):
        self.check()
        return await super().copy_message(chat_id, from_chat_id, message_id, **kw)

    async def create_forum_topic(self, chat_id, name):
        self.check()
        return await super().create_forum_topic(chat_id, name)


class FakeGateway:
    name, label = 'fake', 'СБП'

    def __init__(self, broken=False):
        self.broken = broken

    def create(self, pid, title, amount_kop, buyer, urls):
        if self.broken:
            raise prov.ProviderError('down')
        return None, 'https://pay.example/form'


class Target:
    """Stands for a Message and for a CallbackQuery alike: every answer is recorded."""
    def __init__(self, user_id=7, data='', text=None, photo=None):
        self.from_user = SimpleNamespace(id=user_id, username='buyer', full_name='Buyer')
        self.data, self.text, self.message_id, self.shown = data, text, next(MESSAGE_IDS), []
        self.photo, self.document, self.caption = photo, None, None
        self.message = self
        self.chat = SimpleNamespace(id=user_id)

    async def answer(self, text=None, **kw):
        self.shown.append((text, kw))

    async def edit_text(self, text, **kw):
        self.shown.append((text, kw))


def buttons(target):
    markup = target.shown[-1][1].get('reply_markup')
    return [(b.text, b.callback_data or b.url) for row in markup.inline_keyboard for b in row] if markup else []


def sent_buttons(message):
    markup = message[2].get('reply_markup')
    return [b.callback_data or b.url for row in markup.inline_keyboard for b in row] if markup else []


@unittest.skipUnless(HAVE, 'aiogram is not installed')
class BotScreens(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku='proxy'")
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        self.fake = FakeBot()
        self.shop = botmod.Shop(self.fake, self.conn, {}, CFG_SBP)

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def run_(self, coroutine):
        return asyncio.run(coroutine)

    def buy(self, sku='chatgpt-go'):
        target = Target(data='b:%s:' % sku)
        self.run_(self.shop.on_buy(target))
        return store.user_orders(self.conn, 7)[0], target

    def test_start_removes_the_old_bottom_menu_and_greets_with_the_main_menu(self):
        target = Target()
        self.run_(self.shop.on_start(target, SimpleNamespace(args=None)))
        self.assertIsInstance(target.shown[-2][1]['reply_markup'], botmod.ReplyKeyboardRemove)
        self.assertEqual([b[1] for b in buttons(target)], ['cat', 'prof', 'bal', 'info', 'sup:home', 'partner'])
        self.assertIn('Привет', target.shown[-1][0])

    def test_the_same_shop_banner_stays_above_the_storefront_screens(self):
        folder = Path(self.dir.name)
        self.shop.cfg = dict(self.shop.cfg, banners=folder)
        home = folder / 'home.png'
        home.touch()
        self.assertEqual(self.shop.banner('catalog'), home)
        cover = folder / 'store-front.png'
        cover.touch()
        (folder / 'catalog.png').touch()
        for screen in ('home', 'catalog', 'profile', 'proxy'):
            self.assertEqual(self.shop.banner(screen), cover)

    def test_the_catalog_lists_the_sections_and_goes_home(self):
        target = Target(data='cat')
        self.run_(self.shop.on_catalog(target))
        self.assertEqual([b[1] for b in buttons(target)], ['p:proxy-isp:', 'sec:chatgpt', 'sec:claude', 'ask-other', 'home'])
        other = Target(data='ask-other')
        self.run_(self.shop.on_ask_other(other))
        self.assertIn('Другая подписка', other.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(other)], ['cat'])

    def test_the_profile_shows_the_id_purchases_and_the_bonus_balance(self):
        order = store.create_order(self.conn, 7, 'proxy', '', NOW)
        store.run(self.conn, "UPDATE orders SET status='paid' WHERE id=?", (order['id'],))
        store.run(self.conn, "INSERT INTO ledger(user_id, delta_kop, kind, order_id, ts) VALUES (7, 4500, 'bonus', 'x', ?)", (NOW,))
        target = Target(data='prof')
        self.run_(self.shop.on_profile(target))
        text = target.shown[-1][0]
        for part in ('<code>7</code>', 'Покупок: 1', texts.rub(order['amount_kop']), texts.rub(4500)):
            self.assertIn(part, text)
        self.assertEqual([b[1] for b in buttons(target)], ['pxs', 'orders', 'promo', 'ref', 'receipt-email', 'home'])
        orders = Target(data='orders')
        self.run_(self.shop.on_orders(orders))
        self.assertEqual(buttons(orders)[-1][1], 'prof')

    def test_the_promo_button_asks_for_a_code_and_the_next_message_applies_it(self):
        target = Target(data='promo')
        self.run_(self.shop.on_promo(target))
        self.assertIn('Отправь промокод', target.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(target)], ['prof'])
        wrong = Target(text='nope')
        self.run_(self.shop.on_private_message(wrong))
        self.assertIn('Такого промокода нет', wrong.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(wrong)], ['promo', 'prof'])
        self.run_(self.shop.on_promo(Target(data='promo')))
        right = Target(text='pocketandroid')
        self.run_(self.shop.on_private_message(right))
        self.assertIn('Промокод <b>PocketAndroid</b> применён', right.shown[-1][0])
        card = Target(data='p:chatgpt-go:')
        self.run_(self.shop.on_product(card))
        self.assertIn('Промокод PocketAndroid: скидка %s' % texts.rub(18000), card.shown[-1][0])
        self.assertIn(texts.rub(42000), buttons(card)[0][0])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tickets').fetchone()[0], 0, 'the code is not a question for support')

    def test_the_referral_screen_has_the_personal_link_and_a_share_button(self):
        shop = botmod.Shop(self.fake, self.conn, {}, dict(CFG_SBP, bot_username='FactChainStore_bot'))
        target = Target(data='ref')
        self.run_(shop.on_referral(target))
        self.assertIn('https://t.me/FactChainStore_bot?start=r_7', target.shown[-1][0])
        self.assertIn('3%', target.shown[-1][0])
        share = buttons(target)[0][1]
        self.assertTrue(share.startswith('https://t.me/share/url?url=https%3A%2F%2Ft.me%2FFactChainStore_bot'), share)
        self.assertEqual(buttons(target)[1][1], 'prof')

    def test_the_rules_screen_lists_only_documents_and_back(self):
        target = Target(data='info')
        self.run_(self.shop.on_info(target))
        data = [b[1] for b in buttons(target)]
        self.assertEqual(set(data[:-1]), {url for _, url in seed.DOCS})
        self.assertEqual(data[-1], 'home')

    def test_a_start_link_with_a_referrer_binds_a_new_buyer_once(self):
        target = Target(user_id=8)
        self.run_(self.shop.on_start(target, SimpleNamespace(args='r_7')))
        self.assertEqual(self.conn.execute('SELECT referrer_id FROM users WHERE id=8').fetchone()[0], 7)
        self.run_(self.shop.on_start(Target(user_id=8), SimpleNamespace(args='r_1')))
        self.assertEqual(self.conn.execute('SELECT referrer_id FROM users WHERE id=8').fetchone()[0], 7)
        self.assertEqual([b[1] for b in buttons(target)], ['cat', 'prof', 'bal', 'info', 'sup:home', 'partner'])

    def test_bonuses_lower_the_price_on_the_card_and_pay_all_of_it_at_once(self):
        store.run(self.conn, "INSERT INTO ledger(user_id, delta_kop, kind, order_id, ts) VALUES (7, 50000, 'bonus', 'x', ?)", (NOW,))
        target = Target(data='p:chatgpt-plus:')
        self.run_(self.shop.on_product(target))
        self.assertIn('Спишем бонусами %s' % texts.rub(50000), target.shown[-1][0])
        self.assertIn(texts.rub(130000), buttons(target)[0][0])
        store.run(self.conn, "UPDATE ledger SET delta_kop=500000")
        target = Target(data='p:chatgpt-plus:')
        self.run_(self.shop.on_product(target))
        self.assertEqual(buttons(target)[0], ('Оплатить бонусами', 'bb:chatgpt-plus:'))
        self.run_(self.shop.on_bonus_buy(Target(data='bb:chatgpt-plus:')))
        order = store.user_orders(self.conn, 7)[0]
        self.assertEqual((order['status'], order['amount_kop'], order['bonus_kop']), (store.PAID, 0, 180000))
        self.assertEqual(store.balance(self.conn, 7), 320000)
        self.assertTrue([s for s in self.fake.sent if s[0] == -1001 and 'Бонусами' in s[1]], 'the owner sees the bonus payment')


    def test_old_claude_bonus_button_cannot_buy_the_retired_product(self):
        store.run(self.conn, "INSERT INTO ledger(user_id, delta_kop, kind, order_id, ts) VALUES (7, 500000, 'bonus', 'x', ?)", (NOW,))
        target = Target(data='bb:claude-pro:')
        self.run_(self.shop.on_bonus_buy(target))
        self.assertIn('недоступна', target.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(target)], ['cat'])
        self.assertEqual(store.user_orders(self.conn, 7), [])
        self.assertEqual(store.balance(self.conn, 7), 500000)


    def test_the_support_link_of_the_program_opens_a_ticket_and_its_topic_at_once_once_per_ten_minutes(self):
        target = Target()
        self.run_(self.shop.on_start(target, SimpleNamespace(args='support')))
        self.assertIn('Обращение №1 открыто', target.shown[-1][0])
        self.assertEqual(tickets.current(self.conn, 7)['subject'], 'Из Pocket Windows')
        self.assertIn(('create', '🤖 №1 @buyer'), self.fake.calls)
        notes = [s for s in self.fake.sent if s[0] == -1001 and 'открыл обращение' in s[1]]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0][2]['message_thread_id'], 77)
        again = Target()
        self.run_(self.shop.on_start(again, SimpleNamespace(args='support')))
        self.assertIn('уже открыто', again.shown[-1][0])
        self.assertEqual(len([s for s in self.fake.sent if s[0] == -1001 and 'открыл обращение' in s[1]]), 1, 'no second note for a double click')
        self.assertEqual(self.fake.topics, 1)
        message = Target(text='не запускается')
        self.run_(self.shop.on_private_message(message))
        self.assertEqual(self.fake.copied[-1][3]['message_thread_id'], 77, 'what the buyer writes next lands in that topic')

    def test_the_support_button_explains_how_to_write_and_goes_back(self):
        target = Target(data='sup')
        self.run_(self.shop.on_support(target))
        self.assertIn('Тех. поддержка', target.shown[-1][0])
        self.assertIn('прямо в этот чат', target.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(target)], ['sup:order', 'sup:proxy', 'sup:pocket', 'home'])
        target = Target(data='sup:home')
        self.run_(self.shop.on_support(target))
        self.assertEqual([b[1] for b in buttons(target)], ['sup:order', 'sup:proxy', 'sup:pocket', 'home'])
        target = Target(data='orders:home')
        self.run_(self.shop.on_orders(target))
        self.assertEqual([b[1] for b in buttons(target)], ['home'])

    def test_a_section_with_two_tariffs_lists_them_with_prices(self):
        target = Target(data='sec:chatgpt')
        self.run_(self.shop.on_section(target))
        self.assertEqual([b[1] for b in buttons(target)], ['p:chatgpt-plus:', 'p:chatgpt-go:', 'cat'])
        self.assertIn(texts.rub(180000), buttons(target)[0][0])
        self.assertIn(texts.rub(60000), buttons(target)[1][0])

    def test_claude_section_lists_kyc_before_opening_the_card(self):
        section = Target(data='sec:claude')
        self.run_(self.shop.on_section(section))
        entries = buttons(section)
        self.assertEqual([data for _, data in entries], ['p:claude-kyc:', 'cat'])
        self.assertIn('KYC', entries[0][0])
        target = Target(data=entries[0][1])
        self.run_(self.shop.on_product(target))
        text = target.shown[-1][0]
        for part in ('Запрос на верификацию Claude (KYC)', 'Что входит и как получить', 'Условия и важное', 'возврат оплаты', texts.rub(25000)):
            self.assertIn(part, text)
        self.assertEqual([b[1] for b in buttons(target)], ['b:claude-kyc:', 'sec:claude', 'home'])

    def test_the_card_has_no_extra_buttons_and_back_leads_to_its_section(self):
        target = Target(data='p:chatgpt-go:')
        self.run_(self.shop.on_product(target))
        self.assertEqual([b[1] for b in buttons(target)], ['b:chatgpt-go:', 'sec:chatgpt', 'home'])

    def test_balance_partner_and_waitlist_screens(self):
        bal = Target(data='bal')
        self.run_(self.shop.on_balance(bal))
        self.assertIn('Твой баланс', bal.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(bal)], ['cat', 'ref', 'partner', 'home'])
        partner = Target(data='partner')
        self.run_(self.shop.on_partner(partner))
        self.assertIn('Стать партнёром', partner.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(partner)], ['partner:apply', 'ref', 'home'])
        apply = Target(data='partner:apply')
        self.run_(self.shop.on_partner_apply(apply))
        self.assertIn('Заявка в партнёры', apply.shown[-1][0])
        self.assertEqual(self.shop.context[7]['kind'], 'question')
        from shop import inventory
        with db.tx(self.conn):
            inventory.configure(self.conn, 'chatgpt-go', 'tracked', 0, 0, None, 1, NOW, 'empty')
        empty = Target(data='p:chatgpt-go:')
        self.run_(self.shop.on_product(empty))
        self.assertEqual([b[1] for b in buttons(empty)], ['wl:chatgpt-go', 'sec:chatgpt', 'home'])
        wl = Target(data='wl:chatgpt-go')
        self.run_(self.shop.on_waitlist(wl))
        self.assertTrue(store.waitlist_has(self.conn, 'chatgpt-go', 7))
        self.assertIn('уже в списке ожидания', wl.shown[-1][0])

    def test_deep_link_opens_the_product_with_the_source(self):
        target = Target()
        self.run_(self.shop.on_start(target, SimpleNamespace(args='buy_claude-kyc__site')))
        self.assertIn('Запрос на верификацию Claude (KYC)', target.shown[-1][0])
        self.assertIn('b:claude-kyc:site', [b[1] for b in buttons(target)])

    def test_claude_card_hides_the_external_link_preview(self):
        target = Target(data='p:claude-kyc:')
        self.run_(self.shop.on_product(target))
        self.assertTrue(target.shown[-1][1]['link_preview_options'].is_disabled)
        self.assertIn('b:claude-kyc:', [b[1] for b in buttons(target)])

    def test_long_claude_card_replaces_a_photo_with_text_and_buy_button(self):
        store.run(self.conn, "UPDATE products SET notes=notes || ? WHERE sku='claude-kyc'", (' Уточнение.' * 100,))
        target = MagicMock(spec=botmod.CallbackQuery)
        target.data = 'p:claude-kyc:'
        target.from_user = SimpleNamespace(id=7)
        target.answer = AsyncMock()
        target.message = SimpleNamespace(photo=[object()], delete=AsyncMock(), answer=AsyncMock())
        self.run_(self.shop.on_product(target))
        target.message.delete.assert_awaited_once()
        args, kwargs = target.message.answer.await_args
        self.assertIn('<b>Что входит и как получить</b>', args[0])
        self.assertTrue(kwargs['link_preview_options'].is_disabled)
        self.assertIn('b:claude-kyc:', [b.callback_data for row in kwargs['reply_markup'].inline_keyboard for b in row])

    def test_old_links_do_not_show_a_buy_button_for_a_hidden_product(self):
        target = Target()
        self.run_(self.shop.on_start(target, SimpleNamespace(args='buy_claude-pro__site')))
        self.assertIn('недоступна', target.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(target)], ['cat'])
        target = Target(data='p:claude-pro:')
        self.run_(self.shop.on_product(target))
        self.assertIn('недоступн', target.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(target)], ['cat'])
        self.shop.providers = {'fake': FakeGateway()}
        target = Target(data='b:claude-pro:')
        self.run_(self.shop.on_buy(target))
        self.assertIn('недоступн', target.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(target)], ['cat'])

    def test_the_buttons_of_the_old_bottom_menu_are_not_forwarded_to_support(self):
        handlers = [h.callback.__name__ for h in self.shop.router.message.handlers]
        self.assertLess(handlers.index('on_old_button'), handlers.index('on_private_message'))
        self.assertNotIn('on_orders_command', handlers)

    def test_the_main_buttons_are_green_or_blue_and_the_rest_are_plain(self):
        order, target = self.buy()
        markup = target.shown[-1][1]['reply_markup']
        self.assertEqual([b.style for row in markup.inline_keyboard for b in row], ['success', None])

    def test_the_price_is_exactly_what_the_owner_announced(self):
        store.run(self.conn, "UPDATE products SET active=0 WHERE sku='proxy'")
        prices = {row['sku']: row['price_kop'] for row in store.active_products(self.conn)}
        self.assertEqual(prices, {'chatgpt-plus': 180000, 'chatgpt-go': 60000, 'claude-kyc': 25000,
                                  'proxy-isp': 99000})

    def test_paying_by_transfer_shows_the_details_the_sum_and_the_comment(self):
        order, target = self.buy('proxy')
        text = target.shown[-1][0]
        for part in ('+7 919 351-43-58', 'Т-Банк', '<code>900</code>', '<code>Заказ %s</code>' % order['id'], 'Даниил'):
            self.assertIn(part, text)
        self.assertEqual([b[1] for b in buttons(target)], ['paid:' + order['id'], 'p:proxy:'])
        self.assertEqual(order['expires_at'] - order['created_at'], 24 * 3600)

    def test_buying_with_no_way_to_pay_is_refused_honestly(self):
        shop = botmod.Shop(self.fake, self.conn, {}, CFG)
        target = Target(data='b:proxy:')
        self.run_(shop.on_buy(target))
        self.assertIn('Оплата сейчас недоступна', target.shown[-1][0])

    def test_i_paid_gives_the_team_a_card_and_the_owner_accepts_with_one_tap(self):
        order, _ = self.buy('chatgpt-go')
        paid = Target(data='paid:' + order['id'])
        self.run_(self.shop.on_paid(paid))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.REVIEW)
        card = [s for s in self.fake.sent if s[0] == -1001 and s[1].startswith('<b>Заказ')][-1]
        self.assertEqual(sent_buttons(card), ['a:ok:' + order['id'], 'a:no:' + order['id'], 'a:ref:' + order['id']])
        self.assertIn('Проверяем перевод', paid.shown[-1][0])
        again = Target(data='paid:' + order['id'])
        self.run_(self.shop.on_paid(again))
        self.assertIn('уже проверяется', again.shown[-1][0])
        self.run_(self.shop.on_admin_action(Target(user_id=1, data='a:ok:' + order['id'])))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.PAID)
        message = [s for s in self.fake.sent if s[0] == 7][-1]
        self.assertIn('Оплата получена', message[1])
        self.assertEqual(sent_buttons(message), [])

    def test_a_transfer_that_did_not_arrive_reopens_the_order_and_tells_the_buyer(self):
        order, _ = self.buy('proxy')
        self.run_(self.shop.on_paid(Target(data='paid:' + order['id'])))
        self.run_(self.shop.on_admin_action(Target(user_id=2, data='a:no:' + order['id'])))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.PENDING)
        message = [s for s in self.fake.sent if s[0] == 7][-1]
        self.assertIn('не нашли', message[1])
        self.assertEqual(sent_buttons(message), ['pay:%s:sbp' % order['id']])

    def test_only_admins_decide_about_a_transfer(self):
        order, _ = self.buy('proxy')
        self.run_(self.shop.on_paid(Target(data='paid:' + order['id'])))
        self.run_(self.shop.on_admin_action(Target(user_id=99, data='a:ok:' + order['id'])))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.REVIEW)

    def test_someone_elses_order_cannot_be_reported_as_paid(self):
        order, _ = self.buy('proxy')
        store.upsert_user(self.conn, 8, 'other', 'Other', NOW)
        self.run_(self.shop.on_paid(Target(user_id=8, data='paid:' + order['id'])))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.PENDING)

    def test_a_screenshot_after_i_paid_goes_under_the_order_card(self):
        order, _ = self.buy('proxy')
        self.run_(self.shop.on_paid(Target(data='paid:' + order['id'])))
        store.set_card(self.conn, order['id'], 55)
        photo = Target(photo=[object()])
        self.run_(self.shop.on_private_message(photo))
        chat, source, _, kw = self.fake.copied[-1]
        self.assertEqual((chat, source), (-1001, 7))
        self.assertEqual(kw['reply_parameters'].message_id, 55)
        self.assertIn('Чек передали', photo.shown[-1][0])

    def test_with_a_gateway_the_buy_button_is_a_signed_link_that_is_the_payment_itself(self):
        shop = botmod.Shop(self.fake, self.conn, {'fake': FakeGateway()}, dict(CFG_SBP, token='t0ken'))
        target = Target()
        self.run_(shop.on_start(target, SimpleNamespace(args='buy_proxy__site')))
        self.assertEqual(buttons(target)[0], ('Купить', 'qty:proxy:site'))  # proxies are bought by quantity
        pick = Target(data='qn:proxy:1:site')
        self.run_(shop.on_qty_number(pick))
        label, url = buttons(pick)[0]
        self.assertEqual(label, 'Оплатить ' + texts.rub(90000))
        base = 'https://shop.polove.ru/pocket-shop/v1/pay/proxy/7/'
        self.assertTrue(url.startswith(base), url)
        self.assertEqual(parse_qs(urlsplit(url).query)['s'], ['site'])
        signature = url[len(base):].split('?')[0]
        self.assertEqual(signature, service.pay_sig(service.link_key('t0ken'), 'proxy', 7))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0, 'looking at a card makes no order')

    def test_the_old_buy_button_with_a_gateway_just_shows_the_card_again(self):
        shop = botmod.Shop(self.fake, self.conn, {'fake': FakeGateway()}, CFG_SBP)
        target = Target(data='b:proxy:')
        self.run_(shop.on_buy(target))
        self.assertIn('Proxy', target.shown[-1][0])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0)

    def test_a_button_of_the_old_menu_removes_the_menu_shows_the_new_one_and_opens_no_ticket(self):
        for text in ('📦 Заказы', '🛍 Каталог', '💬 Тех. поддержка'):
            target = Target(text=text)
            self.run_(self.shop.on_old_button(target))
            self.assertIsInstance(target.shown[-2][1]['reply_markup'], botmod.ReplyKeyboardRemove)
            self.assertIn('info', [b[1] for b in buttons(target)])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tickets').fetchone()[0], 0)
        self.assertIn('🛍 Каталог', botmod.OLD_BUTTONS)

    def test_testpay_gives_an_admin_a_one_ruble_buy_button_and_nobody_else(self):
        shop = botmod.Shop(self.fake, self.conn, {'fake': FakeGateway()}, dict(CFG_SBP, token='t0ken'))
        stranger = Target(user_id=99, text='/testpay')
        self.run_(shop.on_admin_command(stranger, SimpleNamespace(args=None, command='testpay')))
        self.assertEqual(stranger.shown, [])
        admin = Target(user_id=1, text='/testpay')
        self.run_(shop.on_admin_command(admin, SimpleNamespace(args=None, command='testpay')))
        label, url = buttons(admin)[0]
        self.assertEqual(label, 'Оплатить 1 ₽')
        self.assertTrue(url.startswith('https://shop.polove.ru/pocket-shop/v1/pay/test-rub/1/'), url)
        self.assertEqual(store.product(self.conn, 'test-rub')['price_kop'], 100)

    def test_my_orders_lists_started_orders_only(self):
        self.assertNotIn('on_orders_command', [h.callback.__name__ for h in self.shop.router.message.handlers])
        order = store.create_order(self.conn, 7, 'proxy', '', NOW)
        target = Target(data='orders')
        self.run_(self.shop.on_orders(target))
        self.assertNotIn(order['id'], target.shown[-1][0], 'an unpaid order is not an order yet')
        self.assertEqual([b[1] for b in buttons(target)], ['prof'])

    # ----- the shop editor -----
    def admin(self, data='', text=None):
        target = Target(user_id=1, data=data, text=text)
        self.run_(self.shop.on_shop_button(target) if data else self.shop.on_private_message(target))
        return target

    def test_only_the_team_opens_the_shop_editor(self):
        target = Target(data='sh:h')
        self.run_(self.shop.on_shop_button(target))
        self.assertEqual(target.shown[-1], ('Недоступно.', {'show_alert': True}))
        target = self.admin('sh:h')
        self.assertIn('sh:s:chatgpt', [b[1] for b in buttons(target)])

    def test_a_price_typed_after_the_button_is_saved_and_can_be_undone(self):
        target = self.admin('sh:e:chatgpt-go:price')
        self.assertIn('600 ₽', target.shown[-1][0])
        target = self.admin(text='650 ₽')
        self.assertEqual(store.product(self.conn, 'chatgpt-go')['price_kop'], 65000)
        self.assertIn('Сохранено', target.shown[-1][0])
        undo = buttons(target)[0][1]
        self.assertTrue(undo.startswith('sh:u:'), undo)
        self.admin(undo)
        self.assertEqual(store.product(self.conn, 'chatgpt-go')['price_kop'], 60000)
        self.assertNotIn(1, self.shop.context)
        self.assertEqual(self.fake.copied, [], 'the typed value is not forwarded anywhere')

    def test_a_price_with_zero_kopecks_is_rubles_and_real_kopecks_are_refused(self):
        self.admin('sh:e:chatgpt-go:price')
        self.admin(text='1 900.00 ₽')
        self.assertEqual(store.product(self.conn, 'chatgpt-go')['price_kop'], 190000)
        self.admin('sh:e:chatgpt-go:price')
        target = self.admin(text='19.99')
        self.assertIn('Пришли ещё раз', target.shown[-1][0])
        self.assertEqual(store.product(self.conn, 'chatgpt-go')['price_kop'], 190000)

    def test_moving_a_product_uses_short_buttons_and_a_stale_button_only_explains(self):
        target = self.admin('sh:mv:proxy')
        moves = [b[1] for b in buttons(target)][:-1]
        self.assertTrue(all(len(data.encode()) <= 64 for data in moves))
        self.admin(moves[1])
        self.assertEqual(store.product(self.conn, 'proxy')['section'], 'chatgpt')
        stale = self.admin('sh:m:proxy:99')
        self.assertEqual(stale.shown[-1][1], {'show_alert': True})
        stale = self.admin('sh:u:abc')
        self.assertEqual(stale.shown[-1][1], {'show_alert': True})

    def test_a_wrong_value_is_asked_again_and_a_new_product_starts_from_a_title_and_a_price(self):
        self.admin('sh:np:chatgpt')
        target = self.admin(text='просто текст')
        self.assertIn('Пришли ещё раз', target.shown[-1][0])
        target = self.admin(text='ChatGPT Pro — 20000 ₽')
        row = store.product(self.conn, 'chatgpt-pro')
        self.assertEqual((row['title'], row['price_kop'], row['section'], row['active']), ('ChatGPT Pro', 2000000, 'chatgpt', 1))
        self.assertIn('Товар добавлен', target.shown[-1][0])

    def test_changes_asked_in_words_wait_for_the_button_and_can_be_rolled_back(self):
        self.run_(self.shop.propose_catalog(1, [{'op': 'price', 'sku': 'chatgpt-plus', 'rub': 1900}, {'op': 'hide', 'sku': 'chatgpt-go'},
                                                {'op': 'hide', 'sku': 'nope'}], 'owner-chat'))
        chat, text, kw = self.fake.sent[-1]
        self.assertEqual(chat, 1)
        self.assertIn('1800 ₽ → 1900 ₽', text)
        self.assertIn('Не понял: товара nope нет', text)
        self.assertEqual(store.product(self.conn, 'chatgpt-plus')['price_kop'], 180000, 'nothing changes before the button')
        apply, cancel = sent_buttons(self.fake.sent[-1])
        stranger = Target(user_id=2, data=apply)
        self.run_(self.shop.on_shop_button(stranger))
        self.assertIn('уже обработано', stranger.shown[-1][0])
        target = self.admin(apply)
        self.assertEqual((store.product(self.conn, 'chatgpt-plus')['price_kop'], store.product(self.conn, 'chatgpt-go')['active']), (190000, 0))
        self.assertIn('1800 ₽ → 1900 ₽', target.shown[-1][0])
        again = self.admin(apply)
        self.assertIn('уже обработано', again.shown[-1][0])
        self.admin(buttons(target)[0][1])
        self.assertEqual((store.product(self.conn, 'chatgpt-plus')['price_kop'], store.product(self.conn, 'chatgpt-go')['active']), (180000, 1))
        self.admin(cancel)
        self.assertEqual(store.product(self.conn, 'chatgpt-plus')['price_kop'], 180000)

    def test_paid_claude_kyc_order_opens_a_request_for_the_team(self):
        order = store.create_order(self.conn, 7, 'claude-kyc', '', NOW)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', NOW)
        outcome = store.apply_result(self.conn, pid, 'success', 25000, 'RUB', NOW + 1)
        self.run_(self.shop.announce(outcome))
        buyer_message = [s for s in self.fake.sent if s[0] == 7][-1]
        self.assertIn('Нажми кнопку ниже', buyer_message[1])
        self.assertIn('ans:' + order['id'], sent_buttons(buyer_message))
        store.set_card(self.conn, order['id'], 55)
        prompt = Target(data='ans:' + order['id'])
        self.run_(self.shop.on_answer(prompt))
        self.assertIn('Опиши словами', prompt.shown[-1][0])
        self.assertIn('Не присылай данные для входа', prompt.shown[-1][0])
        reply = Target(text='Claude не показывает форму')
        self.run_(self.shop.on_private_message(reply))
        self.assertEqual(store.order(self.conn, order['id'])['answer'], reply.text)
        self.assertIn(reply.text, self.fake.sent[-2][1])
        edit = self.fake.sent[-1]
        self.assertEqual(edit[0], 'edit')
        self.assertIn('Данные от покупателя: <code>%s</code>' % reply.text, edit[1])
        self.assertIn('Записали', reply.shown[-1][0])


    def test_another_buyer_cannot_send_data_for_my_order(self):
        order = store.create_order(self.conn, 7, 'claude-kyc', '', NOW)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', NOW)
        store.apply_result(self.conn, pid, 'success', 25000, 'RUB', NOW + 1)
        store.upsert_user(self.conn, 8, 'other', 'Other', NOW)
        stranger = Target(user_id=8, data='ans:' + order['id'])
        self.run_(self.shop.on_answer(stranger))
        self.assertEqual(self.shop.context, {})

    def test_renewal_reminder_offers_one_tap_renewal_and_is_sent_once(self):
        order = store.create_order(self.conn, 7, 'chatgpt-go', '', NOW)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', NOW)
        store.apply_result(self.conn, pid, 'success', 60000, 'RUB', NOW)
        store.deliver(self.conn, order['id'], NOW)
        due = store.due_renewals(self.conn, NOW + 28 * 86400)
        self.run_(self.shop.remind(due[0]))
        message = self.fake.sent[-1]
        self.assertEqual(message[0], 7)
        self.assertIn('Скоро заканчивается', message[1])
        self.assertEqual(sent_buttons(message), ['rco:1:chatgpt-go:'])
        self.assertEqual(store.due_renewals(self.conn, NOW + 28 * 86400), [])

    def test_a_question_from_the_site_link_starts_a_ticket_with_that_subject(self):
        self.run_(self.shop.on_start(Target(), SimpleNamespace(args='ask')))
        message = Target(text='есть Gemini?')
        self.run_(self.shop.on_private_message(message))
        card = [s for s in self.fake.sent if '🎫' in s[1]][-1][1]
        self.assertIn('другая подписка на нейросеть', card)
        self.assertEqual(self.fake.copied[-1][0], -1001)
        self.assertIn('Обращение №1 принято', message.shown[-1][0])

    def test_owner_cards_and_actions_are_for_admins_only(self):
        order = store.create_order(self.conn, 7, 'proxy', '', NOW)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', NOW)
        store.apply_result(self.conn, pid, 'success', 90000, 'RUB', NOW + 1)
        stranger = Target(user_id=99, data='a:done:' + order['id'])
        self.run_(self.shop.on_admin_action(stranger))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.PAID)
        admin = Target(user_id=1, data='a:done:' + order['id'])
        self.run_(self.shop.on_admin_action(admin))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.DELIVERED)
        self.assertIn('выдан', self.fake.sent[-1][1])
        self.assertEqual(self.fake.sent[-1][0], 7)



@unittest.skipUnless(HAVE, 'aiogram is not installed')
class Reliability(unittest.TestCase):
    """Nothing the buyer writes, nothing the team answers and no payment notice is lost when Telegram or the network fails."""
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku='proxy'")
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        self.fake = FlakyBot()
        self.shop = botmod.Shop(self.fake, self.conn, {}, CFG_SBP)
        self.clock = NOW
        self.shop.now = lambda: self.clock

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def run_(self, coroutine):
        return asyncio.run(coroutine)

    def rows(self):
        return self.conn.execute('SELECT * FROM outbox ORDER BY id').fetchall()

    def buyer_writes(self, text='помогите'):
        message = Target(text=text)
        self.run_(self.shop.on_private_message(message))
        return message

    def paid_order(self, sku='proxy', amount=90000):
        order = store.create_order(self.conn, 7, sku, '', NOW)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', NOW)
        return order, store.apply_result(self.conn, pid, 'success', amount, 'RUB', NOW + 1)

    def test_a_buyer_message_written_while_telegram_is_down_is_delivered_later_exactly_once(self):
        self.fake.down = True
        message = self.buyer_writes()
        self.assertIn('Обращение №1 принято', message.shown[-1][0], 'the buyer is told that it is accepted: it is written down')
        self.assertEqual([(r['status'], r['tries']) for r in self.rows()], [('pending', 1)])
        self.assertEqual(self.fake.copied, [])
        self.fake.down = False
        self.run_(self.shop.flush_due())
        self.assertEqual(self.fake.copied, [], 'too early: the pause has not passed')
        self.clock = NOW + 60
        self.run_(self.shop.flush_due())
        self.run_(self.shop.flush_due())
        self.assertEqual(len(self.fake.copied), 1)
        self.assertEqual(self.fake.copied[0][3]['message_thread_id'], 77)
        self.assertEqual(self.rows()[0]['status'], 'done')

    def test_the_same_message_is_never_sent_twice(self):
        message = Target(text='раз')
        self.run_(self.shop.on_private_message(message))
        self.run_(self.shop.relay_to_support(message, 'раз'))  # the same Telegram message handled again
        self.assertEqual(len(self.fake.copied), 1)

    def test_an_answer_of_the_team_written_while_telegram_is_down_reaches_the_buyer_later(self):
        self.buyer_writes()
        self.fake.down = True
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 1, 'вот ответ', name='Anna')))
        self.assertEqual(len(self.fake.copied), 1, 'only the buyer\'s message so far')
        self.fake.down = False
        self.clock = NOW + 60
        self.run_(self.shop.flush_due())
        self.assertEqual([c[:2] for c in self.fake.copied], [(-1001, 7), (7, -1001)])

    def test_a_buyer_who_blocked_the_bot_is_reported_to_the_team_and_not_retried_forever(self):
        self.buyer_writes()

        async def blocked(chat_id, from_chat_id, message_id, **kw):
            raise TelegramForbiddenError(method=SendMessage(chat_id=7, text='x'), message='Forbidden: bot was blocked by the user')
        self.fake.copy_message = blocked
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 1, 'ответ', name='Anna')))
        out = [r for r in self.rows() if r['key'].startswith('out:')][0]
        self.assertEqual(out['status'], 'failed')
        self.assertTrue(any(s[0] == -1001 and 'Не доставлено покупателю' in s[1] and 'заблокировал' in s[1] for s in self.fake.sent))

    def test_the_payment_notice_survives_an_outage_and_is_never_sent_twice(self):
        order, outcome = self.paid_order()
        self.fake.down = True
        self.run_(self.shop.announce(outcome))
        self.assertEqual([s for s in self.fake.sent if s[0] == 7], [])
        self.assertEqual([o['id'] for o in store.unannounced(self.conn)], [order['id']], 'the card is sent again by the background pass')
        self.fake.down = False
        self.clock = NOW + 60
        self.run_(self.shop.flush_due())
        for pending in store.unannounced(self.conn):
            self.run_(self.shop.safe_card(pending))
        self.run_(self.shop.tell_paid(order))  # a repeat of the same notice
        self.assertEqual(len([s for s in self.fake.sent if s[0] == 7 and 'Оплата получена' in s[1]]), 1)
        self.assertEqual(store.unannounced(self.conn), [])

    def test_a_message_that_can_never_be_sent_is_given_up_after_many_tries(self):
        self.fake.down = True
        self.buyer_writes()
        for step in range(1, outbox.MAX_TRIES + 2):
            self.clock = NOW + step * 4000
            self.run_(self.shop.flush_due())
        row = self.rows()[0]
        self.assertEqual((row['status'], row['tries']), ('failed', outbox.MAX_TRIES))

    def test_the_group_that_cannot_make_topics_still_gets_the_message(self):
        async def refuse(chat_id, name):
            raise TelegramBadRequest(method=SendMessage(chat_id=1, text='x'), message='Bad Request: the chat is not a forum')
        self.fake.create_forum_topic = refuse
        self.buyer_writes()
        for step in range(1, 5):
            self.clock = NOW + step * 4000
            self.run_(self.shop.flush_due())
        self.assertEqual(len(self.fake.copied), 1)
        self.assertNotIn('message_thread_id', self.fake.copied[0][3])

    def test_pending_lists_unpaid_orders_and_paid_accepts_one_by_hand(self):
        order = store.create_order(self.conn, 7, 'proxy', 'x', NOW)
        store.new_payment(self.conn, order['id'], 'payanyway', NOW)
        stranger = Target(user_id=99, text='/pending')
        self.run_(self.shop.on_admin_command(stranger, SimpleNamespace(args=None, command='pending')))
        self.assertEqual(stranger.shown, [])
        admin = Target(user_id=1, text='/pending')
        self.run_(self.shop.on_admin_command(admin, SimpleNamespace(args=None, command='pending')))
        self.assertIn(order['id'], admin.shown[-1][0])
        self.assertIn('попыток оплаты 1', admin.shown[-1][0])
        accept = Target(user_id=1, text='/paid')
        self.run_(self.shop.on_admin_command(accept, SimpleNamespace(args=order['id'], command='paid')))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.PAID)
        self.assertTrue(any(s[0] == 7 and 'Оплата получена' in s[1] for s in self.fake.sent))
        self.assertTrue(any(s[0] == -1001 and order['id'] in s[1] for s in self.fake.sent), 'the card is in the topic')
        again = Target(user_id=1, text='/paid')
        self.run_(self.shop.on_admin_command(again, SimpleNamespace(args=order['id'], command='paid')))
        self.assertIn('Нужен номер заказа', again.shown[-1][0])

    def test_stats_show_the_state_of_the_machinery(self):
        self.fake.down = True
        self.buyer_writes()
        admin = Target(user_id=1, text='/stats')
        self.run_(self.shop.on_admin_command(admin, SimpleNamespace(args=None, command='stats')))
        self.assertIn('Очередь отправки: 1', admin.shown[-1][0])
        self.assertIn('Тем в группе: 0 из 400', admin.shown[-1][0])

    def test_a_copy_of_the_database_is_made_once_a_day(self):
        with tempfile.TemporaryDirectory() as folder:
            shop = botmod.Shop(self.fake, self.conn, {}, dict(CFG_SBP, data=Path(folder)))
            self.run_(shop.backup_if_due(NOW))
            self.run_(shop.backup_if_due(NOW + 3600))
            files = list((Path(folder) / 'backups').glob('shop-*.sqlite'))
            self.assertEqual(len(files), 1)
            copy = sqlite3.connect(str(files[0]))
            self.assertEqual(copy.execute('SELECT COUNT(*) FROM products').fetchone()[0], len(seed.PRODUCTS))
            copy.close()
            self.run_(shop.backup_if_due(NOW + 21 * 3600))
            self.assertEqual(len(list((Path(folder) / 'backups').glob('shop-*.sqlite'))), 2)


@unittest.skipUnless(HAVE, 'aiogram is not installed')
class NetResilience(unittest.TestCase):
    """Telegram's limits and a flaky connection: the call is repeated, the group is not flooded."""
    def middleware(self):
        self.slept, self.now = [], 0.0

        async def sleep(seconds):
            self.slept.append(round(seconds, 1))
        return net.Resilient(group_chat=-1001, sleep=sleep, clock=lambda: self.now)

    def call(self, mw, results, chat=-1001, method=None):
        calls = []

        async def make_request(bot, method):
            calls.append(1)
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return asyncio.run(mw(make_request, None, method or SendMessage(chat_id=chat, text='x'))), len(calls)

    def test_a_flood_limit_is_waited_out_and_the_call_repeated(self):
        mw, probe = self.middleware(), SendMessage(chat_id=1, text='x')
        self.assertEqual(self.call(mw, [TelegramRetryAfter(method=probe, message='Flood', retry_after=3), 'ok']), ('ok', 2))
        self.assertEqual(self.slept, [4.0])

    def test_a_dropped_connection_is_repeated_with_growing_pauses_then_the_error_is_raised(self):
        mw, probe = self.middleware(), SendMessage(chat_id=1, text='x')
        self.assertEqual(self.call(mw, [TelegramNetworkError(method=probe, message='down'), 'ok']), ('ok', 2))
        self.assertEqual(self.slept, [1])
        self.slept.clear()
        with self.assertRaises(TelegramNetworkError):
            self.call(mw, [TelegramNetworkError(method=probe, message='down')] * 4)
        self.assertEqual(self.slept, [1, 4, 12])

    def test_a_very_long_limit_is_left_to_the_outbox_and_other_errors_are_not_repeated(self):
        mw, probe = self.middleware(), SendMessage(chat_id=1, text='x')
        with self.assertRaises(TelegramRetryAfter):
            self.call(mw, [TelegramRetryAfter(method=probe, message='Flood', retry_after=600), 'never'])
        with self.assertRaises(TelegramBadRequest):
            self.call(mw, [TelegramBadRequest(method=probe, message='Bad Request: chat not found'), 'never'])
        self.assertEqual(self.slept, [])

    def test_polling_is_not_wrapped(self):
        mw = self.middleware()
        with self.assertRaises(TelegramNetworkError):
            self.call(mw, [TelegramNetworkError(method=GetUpdates(), message='down'), 'never'], method=GetUpdates())
        self.assertEqual(self.slept, [])

    def test_the_group_gets_at_most_eighteen_calls_a_minute_other_chats_are_free(self):
        mw = self.middleware()
        for _ in range(18):
            self.call(mw, ['ok'])
        self.assertEqual(self.slept, [])
        self.call(mw, ['ok'], chat=5)
        self.assertEqual(self.slept, [])
        self.call(mw, ['ok'])
        self.assertEqual(self.slept, [60.1], 'the 19th call within the minute waits for the oldest to age out')


@unittest.skipUnless(HAVE, 'aiogram is not installed')
class PayLink(unittest.TestCase):
    """The address behind the buy button: a signed link that makes the order and sends the buyer to the payment page."""
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku='proxy'")
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        self.key = service.link_key('t0ken')

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def get(self, path, gateway=None):
        from aiohttp.test_utils import TestClient, TestServer
        from shop import web

        async def announce(outcome):
            pass

        async def go():
            providers = {'fake': gateway} if gateway else {}
            client = TestClient(TestServer(web.make_app(self.conn, providers, announce, self.key, {'success': 'https://t.me/x', 'fail': 'https://t.me/x'},
                                                        member_check=AsyncMock(return_value=True))))
            await client.start_server()
            try:
                response = await client.get(path, allow_redirects=False)
                return response.status, response.headers.get('Location'), await response.text()
            finally:
                await client.close()
        return asyncio.run(go())

    def link(self, sku='proxy', uid=7, sig=None, source=''):
        item = store.product(self.conn, sku)
        if sig is None and item and item['active']:
            uri = urlsplit(checkout_terms.telegram_link(self.conn, self.key, item, uid, source, 1, int(time.time())))
            return uri.path + '?' + uri.query
        return '/pocket-shop/v1/pay/%s/%d/%s' % (sku, uid, sig or service.pay_sig(self.key, sku, uid))

    def test_a_valid_link_makes_the_order_and_the_payment_and_redirects(self):
        status, location, _ = self.get(self.link(source='site'), FakeGateway())
        self.assertEqual((status, location), (302, 'https://pay.example/form'))
        order = store.user_orders(self.conn, 7)[0]
        self.assertEqual((order['sku'], order['source'], order['amount_kop'], order['status']), ('proxy', 'site', 90000, store.PENDING))
        self.assertEqual(self.conn.execute('SELECT provider, url FROM payments').fetchone()[:], ('fake', 'https://pay.example/form'))

    def test_old_claude_link_is_refused_but_new_link_uses_current_price(self):
        old_sig = hmac.new(self.key, b'claude-pro:7', hashlib.sha256).hexdigest()[:24]
        status, location, text = self.get(self.link(sku='claude-pro', sig=old_sig), FakeGateway())
        self.assertEqual((status, location), (403, None))
        self.assertIn('бот', text)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0)
        status, location, _ = self.get(self.link(sku='claude-kyc'), FakeGateway())
        self.assertEqual((status, location), (302, 'https://pay.example/form'))
        order = store.user_orders(self.conn, 7)[0]
        self.assertEqual((order['sku'], order['amount_kop']), ('claude-kyc', 25000))

    def test_a_signed_link_to_the_disabled_product_creates_no_order_or_payment(self):
        status, location, _ = self.get(self.link(sku='claude-pro'), FakeGateway())
        self.assertEqual((status, location), (503, None))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM payments').fetchone()[0], 0)

    def test_pressing_twice_reuses_one_order_and_payment_attempt(self):
        self.get(self.link(), FakeGateway())
        self.get(self.link(), FakeGateway())
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM payments').fetchone()[0], 1)

    def test_a_forged_link_or_another_buyers_id_is_refused_and_nothing_is_created(self):
        for path in (self.link(sig='0' * 24), self.link(uid=8, sig=service.pay_sig(self.key, 'proxy', 7)), self.link(sku='claude-pro', sig=service.pay_sig(self.key, 'proxy', 7))):
            self.assertEqual(self.get(path, FakeGateway())[0], 403)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0)

    def test_without_a_gateway_the_link_is_closed(self):
        self.assertEqual(self.get(self.link())[0], 403)

    def test_a_gateway_failure_gives_a_plain_page_not_a_crash(self):
        status, _, text = self.get(self.link(), FakeGateway(broken=True))
        self.assertEqual(status, 503)
        self.assertIn('тех. поддержку', text)

    def test_an_unknown_buyer_or_product_gets_no_payment(self):
        store.upsert_user(self.conn, 8, 'x', 'X', NOW)
        self.assertEqual(self.get(self.link(sku='nope'), FakeGateway())[0], 503)
        self.assertEqual(self.get(self.link(uid=999), FakeGateway())[0], 503)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0], 0)


@unittest.skipUnless(HAVE, 'aiogram is not installed')
class NotificationEndpoint(unittest.TestCase):
    """Only a matched new PayAnyWay payment authorizes the XML receipt response."""
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku='proxy'")
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        self.provider = prov.PayAnyWay('42152249', 'code')
        self.order = store.create_order(self.conn, 7, 'proxy', '', NOW)
        self.pid = store.new_payment(self.conn, self.order['id'], 'payanyway', NOW)
        self.announced = []

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def query(self, amount='900.00', code='code', operation='77', test='0', pid=None):
        import hashlib
        import urllib.parse
        pid = self.pid if pid is None else pid
        parts = ('42152249', pid, operation, amount, 'RUB', '', test)
        return urllib.parse.urlencode({'MNT_ID': '42152249', 'MNT_TRANSACTION_ID': pid, 'MNT_OPERATION_ID': operation,
                                       'MNT_AMOUNT': amount, 'MNT_CURRENCY_CODE': 'RUB', 'MNT_TEST_MODE': test,
                                       'MNT_SIGNATURE': hashlib.md5((''.join(parts) + code).encode()).hexdigest()})

    def call(self, method, query):
        from aiohttp.test_utils import TestClient, TestServer
        from shop import web

        async def announce(outcome):
            self.announced.append(outcome.kind)

        async def go():
            client = TestClient(TestServer(web.make_app(self.conn, {'payanyway': self.provider}, announce)))
            await client.start_server()
            try:
                url = '/pocket-shop/v1/notify/payanyway'
                response = await (client.get(url + '?' + query) if method == 'GET' else client.post(url, data=query,
                                  headers={'Content-Type': 'application/x-www-form-urlencoded'}))
                return response.status, await response.text()
            finally:
                await client.close()
        return asyncio.run(go())

    def receipt_items(self, response, pid=None, customer=None):
        pid = self.pid if pid is None else pid
        status, body = response
        self.assertEqual(200, status)
        self.assertTrue(body.startswith('<?xml'), body)
        root = ElementTree.fromstring(body)
        self.assertEqual('MNT_RESPONSE', root.tag)
        self.assertEqual('200', root.findtext('MNT_RESULT_CODE'))
        self.assertEqual(pid, root.findtext('MNT_TRANSACTION_ID'))
        self.assertEqual(hashlib.md5(('20042152249' + pid + 'code').encode()).hexdigest(),
                         root.findtext('MNT_SIGNATURE'))
        attributes = {entry.findtext('KEY'): entry.findtext('VALUE')
                      for entry in root.findall('./MNT_ATTRIBUTES/ATTRIBUTE')}
        self.assertEqual({'INVENTORY', 'CUSTOMER'} if customer else {'INVENTORY'}, set(attributes))
        self.assertEqual(customer, attributes.get('CUSTOMER'))
        return json.loads(attributes['INVENTORY'])

    def test_a_good_notice_by_get_returns_the_receipt_and_pays(self):
        items = self.receipt_items(self.call('GET', self.query()))
        self.assertEqual([(900, 1)], [(item['price'], item['quantity']) for item in items])
        self.assertEqual(store.order(self.conn, self.order['id'])['status'], store.PAID)
        self.assertEqual(store.find_payment(self.conn, 'payanyway', pid=self.pid)['ext_id'], '77')
        self.assertEqual(self.announced, ['paid'])

    def test_customer_uses_the_order_email_and_does_not_change_on_retry(self):
        store.fail_payment(self.conn, self.pid, 'fixture', NOW)
        self.assertTrue(store.set_receipt_email(self.conn, 7, 'order@example.com', order_id=self.order['id']))
        self.pid = store.new_payment(self.conn, self.order['id'], 'payanyway', NOW)
        self.assertFalse(store.set_receipt_email(self.conn, 7, 'other@example.com', order_id=self.order['id']))
        self.assertTrue(store.set_receipt_email(self.conn, 7, 'profile@example.com'))
        body = self.query()
        response = self.call('POST', body)
        self.receipt_items(response, customer='order@example.com')
        self.assertFalse(store.set_receipt_email(self.conn, 7, 'other@example.com', order_id=self.order['id']))
        self.assertTrue(store.set_receipt_email(self.conn, 7, None))
        self.assertEqual(response, self.call('POST', body))

    def test_missing_order_email_does_not_fall_back_to_new_profile_email(self):
        self.assertTrue(store.set_receipt_email(self.conn, 7, 'later@example.com'))
        self.receipt_items(self.call('POST', self.query()))

    def test_a_post_retry_returns_the_same_xml_without_announcing_twice(self):
        response = self.call('POST', self.query())
        self.receipt_items(response)
        self.assertEqual(response, self.call('POST', self.query()))
        self.assertEqual((200, 'SUCCESS'), self.call('POST', self.query(operation='78')))
        self.assertEqual((200, 'SUCCESS'), self.call('POST', self.query(amount='900.01')))
        self.assertEqual(self.announced, ['paid'])

    def test_the_inventory_keeps_quantity_and_exact_total_after_rounding(self):
        store.run(self.conn, 'UPDATE orders SET qty=3, amount_kop=90001, title=? WHERE id=?',
                  ('Proxy & "Test" <3>', self.order['id']))
        items = self.receipt_items(self.call('POST', self.query(amount='900.01')))
        self.assertEqual(3, sum(item['quantity'] for item in items))
        self.assertEqual(90001, sum(Decimal(str(item['price'])) * 100 * item['quantity'] for item in items))
        self.assertEqual({'Proxy Test 3'}, {item['name'] for item in items})

    def test_legacy_payment_replay_is_not_reissued(self):
        first = store.apply_result(self.conn, self.pid, 'success', 90000, 'RUB', NOW)
        self.assertEqual('paid', first.kind)
        self.assertEqual((200, 'SUCCESS'), self.call('POST', self.query()))
        self.assertIsNone(store.find_payment(self.conn, 'payanyway', pid=self.pid)['ext_id'])

    def test_an_operation_cannot_pay_two_orders(self):
        self.receipt_items(self.call('POST', self.query()))
        store.upsert_user(self.conn, 8, 'second', 'Second', NOW)
        second = store.create_order(self.conn, 8, 'proxy', '', NOW)
        second_pid = store.new_payment(self.conn, second['id'], 'payanyway', NOW)
        self.assertEqual((200, 'SUCCESS'), self.call('POST', self.query(pid=second_pid)))
        self.assertEqual(store.PENDING, store.order(self.conn, second['id'])['status'])

    def test_test_mode_is_acknowledged_without_a_receipt(self):
        self.assertEqual((200, 'SUCCESS'), self.call('POST', self.query(test='1')))
        self.assertEqual(store.PENDING, store.order(self.conn, self.order['id'])['status'])

    def test_received_mismatched_payment_gets_its_actual_total_without_fulfilling(self):
        notice = self.query(amount='1.00')
        response = self.call('POST', notice)
        items = self.receipt_items(response)
        self.assertEqual([(1, 1)], [(item['price'], item['quantity']) for item in items])
        self.assertEqual(store.REVIEW, store.order(self.conn, self.order['id'])['status'])
        self.assertEqual(response, self.call('POST', notice))
        self.assertEqual(self.announced, ['review'])

    def test_second_captured_attempt_is_fiscalized_without_delivering_twice(self):
        second_pid = store.new_payment(self.conn, self.order['id'], 'payanyway', NOW)
        self.receipt_items(self.call('POST', self.query()))
        notice = self.query(pid=second_pid, operation='78')
        response = self.call('POST', notice)
        self.receipt_items(response, second_pid)
        self.assertEqual(response, self.call('POST', notice))
        self.assertFalse(store.find_payment(self.conn, 'payanyway', pid=second_pid)['applied'])
        self.assertEqual(self.announced, ['paid', 'duplicate'])

    def test_a_forged_notice_is_refused(self):
        status, _ = self.call('GET', self.query(code='guess'))
        self.assertEqual(status, 403)
        self.assertEqual(store.order(self.conn, self.order['id'])['status'], store.PENDING)


@unittest.skipUnless(HAVE, 'aiogram is not installed')
class PremiumEmoji(unittest.TestCase):
    def tearDown(self):
        emoji.enabled = True

    def test_dress_wraps_the_chosen_emoji_and_keeps_the_character_as_fallback(self):
        text = emoji.dress('✅ Готово ⚡️ <b>да</b> 🎁 🪟')
        self.assertEqual(text.count('<tg-emoji emoji-id="'), 3)
        self.assertIn('<tg-emoji emoji-id="6032937473162614352">🎁</tg-emoji>', text)
        self.assertIn('>✅</tg-emoji>', text)
        self.assertIn('>⚡️</tg-emoji>', text)
        self.assertTrue(text.endswith('🪟'))
        self.assertEqual(emoji.dress(text), text, 'a text that is already dressed stays as it is')

    def test_a_button_gets_colour_and_icon_and_a_plain_one_gets_neither(self):
        markup = ui.kb([('Купить', 'b:x:', 'success', '🛍')], [('Назад', 'cat')])
        first, second = markup.inline_keyboard[0][0], markup.inline_keyboard[1][0]
        self.assertEqual((first.style, bool(first.icon_custom_emoji_id), first.text), ('success', True, 'Купить'))
        self.assertEqual((second.style, second.icon_custom_emoji_id), (None, None))
        emoji.enabled = False
        self.assertEqual(ui.kb([('Купить', 'x', None, '🛍')]).inline_keyboard[0][0].text, '🛍 Купить')

    def test_android_pack_supplies_catalog_and_checkout_icons_without_matching_stickers(self):
        stickers = [SimpleNamespace(emoji='📦', custom_emoji_id='123'),
                    SimpleNamespace(emoji='💰', custom_emoji_id='456'),
                    SimpleNamespace(emoji='🎁', custom_emoji_id='789')]
        bot = SimpleNamespace(get_sticker_set=AsyncMock(return_value=SimpleNamespace(stickers=stickers)))
        with patch.dict(emoji.UI_ICONS):
            asyncio.run(emoji.load_android_icons(bot))
            self.assertEqual(emoji.icon_id('🛍'), '123')
            self.assertEqual(emoji.icon_id('🛒'), '456')
            self.assertEqual(emoji.icon_id('📣'), emoji.IDS['📣'])
            self.assertIn('<tg-emoji emoji-id="789">🎁</tg-emoji>', emoji.dress('🎁 Скидка'))

    def test_brand_pack_loads_app_set_and_writes_manifest(self):
        stickers = [SimpleNamespace(emoji='🤖', custom_emoji_id='9001'),
                    SimpleNamespace(emoji='🔥', custom_emoji_id='9002'),
                    SimpleNamespace(emoji='🔥', custom_emoji_id='9002')]
        bot = SimpleNamespace(get_sticker_set=AsyncMock(return_value=SimpleNamespace(stickers=stickers)))
        original = list(emoji.BRAND_ICONS)
        try:
            with tempfile.TemporaryDirectory() as folder:
                out = Path(folder)
                asyncio.run(emoji.load_brand_icons(bot, 'app_set', folder=out))
                self.assertEqual([item['id'] for item in emoji.BRAND_ICONS], ['9001', '9002'])
                manifest = json.loads((out / 'app_set.json').read_text(encoding='utf-8'))
                self.assertEqual([item['id'] for item in manifest], ['9001', '9002'])
        finally:
            emoji.BRAND_ICONS[:] = original

    def test_without_buttons_there_is_no_keyboard(self):
        self.assertIsNone(ui.kb())

    def test_if_telegram_refuses_the_premium_emoji_the_message_is_repeated_plain(self):
        calls = []

        async def make_request(bot, method):
            calls.append((method.text, method.reply_markup))
            if '<tg-emoji' in method.text:
                raise TelegramBadRequest(method=method, message='Bad Request: DOCUMENT_INVALID')
            return 'sent'

        method = SendMessage(chat_id=1, text='✅ да', reply_markup=ui.kb([('Ок', 'x', 'success', '🛍')]))
        self.assertEqual(asyncio.run(emoji.Fancy()(make_request, None, method)), 'sent')
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][0], '✅ да')
        self.assertIsNone(calls[1][1].inline_keyboard[0][0].style)
        self.assertFalse(emoji.enabled)

    def test_other_errors_are_not_swallowed(self):
        async def make_request(bot, method):
            raise TelegramBadRequest(method=method, message='Bad Request: chat not found')

        with self.assertRaises(TelegramBadRequest):
            asyncio.run(emoji.Fancy()(make_request, None, SendMessage(chat_id=1, text='✅ да')))
        self.assertTrue(emoji.enabled)


class GroupMessage:
    """A message an admin writes inside a ticket topic of the support group."""
    def __init__(self, topic, user_id, text='ответ', name='Admin', reply_to=None):
        self.message_thread_id, self.text, self.caption, self.message_id = topic, text, None, next(MESSAGE_IDS)
        self.reply_to_message = SimpleNamespace(message_id=reply_to) if reply_to else None
        self.from_user = SimpleNamespace(id=user_id, is_bot=False, full_name=name, username=name.lower())
        self.chat = SimpleNamespace(id=-1001)


@unittest.skipUnless(HAVE, 'aiogram is not installed')
class SupportDesk(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku='proxy'")
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        self.fake = FakeBot()
        self.shop = botmod.Shop(self.fake, self.conn, {}, CFG_SBP)
        self.shop.now = lambda: NOW  # the tests move time by hand where it matters

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def run_(self, coroutine):
        return asyncio.run(coroutine)

    def buyer_writes(self, text='не работает'):
        message = Target(text=text)
        self.run_(self.shop.on_private_message(message))
        return message

    def ticket(self):
        return tickets.current(self.conn, 7) or tickets.by_id(self.conn, 1)

    def test_first_message_makes_a_ticket_with_its_own_topic_and_a_card(self):
        message = self.buyer_writes()
        ticket = self.ticket()
        self.assertEqual((ticket['status'], ticket['topic_id'], ticket['assignee']), ('open', 77, None))
        self.assertIn(('create', '🤖 №1 @buyer'), self.fake.calls)
        card = [s for s in self.fake.sent if '🎫' in s[1]][0]
        self.assertEqual(card[2]['message_thread_id'], 77)
        self.assertEqual([b.callback_data for row in card[2]['reply_markup'].inline_keyboard for b in row],
                         ['tk:close:1', 'tk:human:1', 'tk:probe:1', 'tk:pxfiles:1'])
        self.assertEqual(self.fake.copied[-1][3]['message_thread_id'], 77)
        self.assertIn('Обращение №1 принято', message.shown[-1][0])

    def test_more_messages_go_to_the_same_topic_without_a_new_topic_or_a_new_greeting(self):
        self.buyer_writes('раз')
        second = self.buyer_writes('два')
        self.assertEqual(self.fake.topics, 1)
        self.assertEqual(len(self.fake.copied), 2)
        self.assertEqual(second.shown, [])

    def test_any_admin_answers_in_the_topic_and_the_buyer_gets_it_and_the_topic_turns_yellow(self):
        self.buyer_writes()
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 1, name='Anna')))
        self.assertTrue(any(call[0] == 'rename' and call[2].startswith('🟡') and 'ведёт' not in call[2] for call in self.fake.calls))
        buyer_copy = self.fake.copied[-1]
        self.assertEqual(buyer_copy[0], 7)
        self.assertNotIn('reply_markup', buyer_copy[3], 'the buyer never closes a ticket, so there is no button to press')
        self.buyer_writes('ещё вопрос')
        self.assertTrue(any(call[0] == 'rename' and call[2].startswith('🔴') for call in self.fake.calls[-3:]), 'the buyer writes again: red')

    def test_a_second_admin_can_answer_too_nothing_is_tied_to_one_person(self):
        self.buyer_writes()
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 1, name='Anna')))
        before = len(self.fake.copied)
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 2, 'я тоже отвечу', name='Boris')))
        self.assertEqual(len(self.fake.copied), before + 1)
        self.assertEqual(self.fake.copied[-1][:2], (7, -1001))

    def test_a_message_that_starts_with_two_slashes_is_a_note_and_is_not_sent(self):
        self.buyer_writes()
        before = len(self.fake.copied)
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 1, '// проверь заказ')))
        self.assertEqual((len(self.fake.copied), self.ticket()['assignee']), (before, None))

    def test_people_who_are_not_admins_cannot_answer_or_press_the_buttons(self):
        self.buyer_writes()
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 99)))
        self.assertEqual(self.ticket()['assignee'], None)
        stranger = Target(user_id=99, data='tk:close:1')
        self.run_(self.shop.on_ticket_action(stranger))
        self.assertEqual(self.ticket()['status'], 'open')

    def test_the_team_closes_the_ticket_the_topic_is_closed_and_a_new_message_reopens_it(self):
        message = self.buyer_writes()
        self.assertIsNone(message.shown[-1][1].get('reply_markup'))
        self.run_(self.shop.on_ticket_action(Target(user_id=1, data='tk:close:1')))
        self.assertIsNone(self.fake.sent[-1][2].get('reply_markup'))
        self.assertEqual(tickets.by_id(self.conn, 1)['status'], 'closed')
        self.assertIn(('close', 77), self.fake.calls)
        self.assertTrue(any(call[0] == 'rename' and call[2].startswith('✅') for call in self.fake.calls))
        again = self.buyer_writes('снова')
        self.assertIn(('reopen', 77), self.fake.calls)
        self.assertEqual((self.ticket()['id'], self.ticket()['status']), (1, 'open'))
        self.assertIn('Продолжаем обращение №1', again.shown[-1][0])
        self.assertEqual(self.fake.topics, 1, 'no second topic for the same conversation')

    def test_an_admin_closes_and_reopens_from_the_card_and_the_buyer_is_told(self):
        self.buyer_writes()
        self.run_(self.shop.on_ticket_action(Target(user_id=1, data='tk:close:1')))
        self.assertEqual(tickets.by_id(self.conn, 1)['status'], 'closed')
        self.assertEqual(self.fake.sent[-1][0], 7)
        self.assertIn('закрыто', self.fake.sent[-1][1])
        self.run_(self.shop.on_ticket_action(Target(user_id=1, data='tk:reopen:1')))
        self.assertEqual(tickets.by_id(self.conn, 1)['status'], 'open')

    def test_a_deleted_topic_is_replaced_and_the_message_still_arrives(self):
        self.buyer_writes()
        original = self.fake.copy_message
        calls = {'n': 0}

        async def flaky(chat_id, from_chat_id, message_id, **kw):
            calls['n'] += 1
            if calls['n'] == 1:
                raise RuntimeError('message thread not found')
            return await original(chat_id, from_chat_id, message_id, **kw)
        self.fake.copy_message = flaky
        self.buyer_writes('ещё')
        self.assertEqual(self.fake.topics, 2)
        self.assertEqual(tickets.by_id(self.conn, 1)['topic_id'], 78)

    def test_a_waiting_buyer_calls_the_whole_team_once(self):
        self.buyer_writes()
        self.shop.now = lambda: NOW + 16 * 60
        before = len(self.fake.sent)
        self.run_(self.shop.nudge_waiting())
        self.run_(self.shop.nudge_waiting())
        self.assertEqual(len(self.fake.sent), before + 1)
        self.assertIn('tg://user?id=1', self.fake.sent[-1][1])
        self.assertIn('tg://user?id=2', self.fake.sent[-1][1])
        # Even after a reply and another message the same day, the 24h cooldown blocks repeat nudges.
        tickets.note_out(self.conn, 1, NOW + 20 * 60)
        tickets.note_in(self.conn, 1, NOW + 30 * 60)
        self.shop.now = lambda: NOW + 60 * 60
        self.run_(self.shop.nudge_waiting())
        self.assertEqual(len(self.fake.sent), before + 1)

    def test_old_closed_topics_are_deleted_once(self):
        self.buyer_writes()
        self.run_(self.shop.on_ticket_action(Target(user_id=1, data='tk:close:1')))
        self.shop.now = lambda: NOW + 31 * 86400
        self.run_(self.shop.clean_topics())
        self.run_(self.shop.clean_topics())
        self.assertEqual([c for c in self.fake.calls if c[0] == 'delete'], [('delete', 77)])
        self.assertEqual(tickets.by_id(self.conn, 1)['topic_deleted'], 1)

    def test_an_answer_to_an_order_card_goes_to_that_buyer_and_nothing_else_does(self):
        order = store.create_order(self.conn, 7, 'proxy', '', NOW)
        store.set_card(self.conn, order['id'], 55)
        self.run_(self.shop.on_owner_reply(GroupMessage(80, 1, 'вот файл', reply_to=55)))
        self.assertEqual([c[:2] for c in self.fake.copied], [(7, -1001)])
        self.assertIn('Отправлено покупателю', self.fake.sent[-1][1])
        before = len(self.fake.copied)
        self.run_(self.shop.on_owner_reply(GroupMessage(80, 1, 'просто разговор')))
        self.run_(self.shop.on_owner_reply(GroupMessage(80, 1, 'на чужое', reply_to=999)))
        self.run_(self.shop.on_owner_reply(GroupMessage(80, 99, 'не админ', reply_to=55)))
        self.assertEqual(len(self.fake.copied), before)

    def test_the_list_of_tickets_has_links_and_who_is_in_charge(self):
        self.buyer_writes()
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 1, name='Anna')))
        message = Target(user_id=1, text='/tickets')
        self.run_(self.shop.on_tickets_command(message))
        text = message.shown[-1][0]
        self.assertIn('https://t.me/c/1/77', text)
        self.assertIn('🟡 отвечено', text)

    def test_the_order_card_goes_into_the_topic_of_its_buyer_which_is_made_once_and_shared_with_the_conversation(self):
        order = store.create_order(self.conn, 7, 'proxy', '', NOW)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', NOW)
        outcome = store.apply_result(self.conn, pid, 'success', 90000, 'RUB', NOW + 1)
        self.run_(self.shop.announce(outcome))
        self.buyer_writes('когда выдадите?')
        self.assertEqual([c for c in self.fake.calls if c[0] == 'create'], [('create', '🔴 №1 @buyer 💰')])
        card = [s for s in self.fake.sent if s[1].startswith('<b>Заказ %s' % order['id']) and s[0] == -1001][0]
        self.assertEqual(card[2]['message_thread_id'], 77)
        self.assertEqual(sent_buttons(card), ['a:take:' + order['id'], 'a:done:' + order['id'], 'a:ref:' + order['id']])
        self.assertEqual(self.fake.copied[-1][3]['message_thread_id'], 77, 'the buyer\'s question lands in the same topic')

    def test_delivery_is_in_the_topic_the_file_goes_to_the_buyer_and_done_closes_the_topic_without_a_second_message(self):
        order = store.create_order(self.conn, 7, 'proxy', '', NOW)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', NOW)
        self.run_(self.shop.announce(store.apply_result(self.conn, pid, 'success', 90000, 'RUB', NOW + 1)))
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 1, 'вот профиль', name='Anna')))
        self.assertEqual(self.fake.copied[-1][:2], (7, -1001))
        sent_before = len([s for s in self.fake.sent if s[0] == 7])
        self.run_(self.shop.on_admin_action(Target(user_id=1, data='a:done:' + order['id'])))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.DELIVERED)
        to_buyer = [s for s in self.fake.sent if s[0] == 7][sent_before:]
        self.assertEqual(len(to_buyer), 1, 'one message "выдан", not also "обращение закрыто"')
        self.assertIn('выдан', to_buyer[0][1])
        self.assertEqual(tickets.by_id(self.conn, 1)['status'], 'closed')
        self.assertIn(('close', 77), self.fake.calls)

    def test_a_new_paid_order_calls_the_whole_team_into_the_topic(self):
        order = store.create_order(self.conn, 7, 'proxy', '', NOW)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', NOW)
        self.run_(self.shop.announce(store.apply_result(self.conn, pid, 'success', 90000, 'RUB', NOW + 1)))
        note = [s for s in self.fake.sent if s[0] == -1001 and 'Оплачен заказ' in s[1]][-1][1]
        self.assertIn('tg://user?id=1', note)
        self.assertIn('tg://user?id=2', note)

    def test_taking_an_order_only_marks_it_and_tells_the_buyer_nothing_is_tied_to_the_admin(self):
        order = store.create_order(self.conn, 7, 'proxy', '', NOW)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', NOW)
        self.run_(self.shop.announce(store.apply_result(self.conn, pid, 'success', 90000, 'RUB', NOW + 1)))
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 1, 'уточню', name='Anna')))
        self.run_(self.shop.on_admin_action(Target(user_id=2, data='a:take:' + order['id'])))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.TAKEN)
        self.assertTrue(any(s[0] == 7 and 'Начали оформлять' in s[1] for s in self.fake.sent))
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 1, 'вот профиль', name='Anna')))
        self.run_(self.shop.on_owner_reply(GroupMessage(77, 2, 'и ещё файл', name='Boris')))
        self.assertEqual([c[:2] for c in self.fake.copied[-2:]], [(7, -1001), (7, -1001)], 'both of them can write to the buyer')
        card = [s for s in self.fake.sent if s[1].startswith('<b>Заказ')][0]
        self.assertNotIn('В работе', card[1])

    def test_the_support_screen_shows_the_open_ticket(self):
        self.buyer_writes()
        text = self.shop.support_screen(7)
        self.assertIn('Обращение №1', text)
        self.assertNotIn('ведёт', text)

