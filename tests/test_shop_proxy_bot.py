"""The proxy cabinet with a fake Telegram: «Мои прокси», the file, renewal, reminders and the team's commands. Needs aiogram (server)."""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT / 'shop-bot', ROOT, ROOT / 'tests'):
    sys.path.insert(0, str(folder))
from test_shop_bot import CFG_SBP, HAVE, NOW, FakeBot, GroupMessage, Target, buttons, sent_buttons  # noqa: E402

if HAVE:
    from shop import bot as botmod, db, seed, store, texts, tickets, youproxy  # noqa: E402

DAY = 86400


class Bot(FakeBot):
    def __init__(self):
        super().__init__()
        self.documents = []

    async def send_document(self, chat_id, document, **kw):
        self.documents.append((chat_id, document))


class AdminMessage(GroupMessage):
    def __init__(self, topic, user_id=1, document=None, reply_document=None):
        super().__init__(topic, user_id, '')
        self.document = document
        self.reply_to_message = SimpleNamespace(message_id=1, document=reply_document) if reply_document else None
        self.shown = []

    async def answer(self, text=None, **kw):
        self.shown.append(text)


def doc(file_id='F1', name='profile.json'):
    return SimpleNamespace(file_id=file_id, file_name=name)


@unittest.skipUnless(HAVE, 'aiogram is not installed')
class ProxyCabinet(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku IN ('proxy','proxy-mobile')")
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        store.upsert_user(self.conn, 8, 'other', 'Other', NOW)
        self.fake = Bot()
        self.shop = botmod.Shop(self.fake, self.conn, {}, CFG_SBP)
        self.clock = NOW
        self.shop.now = lambda: self.clock

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def run_(self, coroutine):
        return asyncio.run(coroutine)

    def pay(self, source=''):
        order = store.create_order(self.conn, 7, 'proxy', source, self.clock)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', self.clock)
        outcome = store.apply_result(self.conn, pid, 'success', order['amount_kop'], 'RUB', self.clock + 1)
        self.run_(self.shop.announce(outcome))
        return order

    def to_buyer(self):
        return [s for s in self.fake.sent if s[0] == 7]

    def delivered_proxy(self):
        order = self.pay()
        profile = GroupMessage(77, 1, '', name='Anna')
        profile.document = doc()
        self.run_(self.shop.on_owner_reply(profile))
        self.run_(self.shop.on_admin_action(Target(user_id=1, data='a:done:' + order['id'])))
        return order, store.user_proxies(self.conn, 7)[0]

    def test_done_adds_the_proxy_with_the_file_sent_in_the_topic(self):
        order, row = self.delivered_proxy()
        self.assertEqual((row['file_id'], row['order_id'], row['status']), ('F1', order['id'], 'active'))
        self.assertGreater(row['ends_at'], NOW + 29 * DAY)
        self.assertIsNone(tickets.kv_get(self.conn, 'pxfile:7'), 'the remembered file is used once')
        self.assertEqual(sent_buttons(self.to_buyer()[-1]), ['px:%d' % row['id']])
        self.assertIn('24 часа', self.to_buyer()[-1][1])
        self.assertIn('https://shop.polove.ru/refund', self.to_buyer()[-1][1])

    def test_done_without_a_file_warns_the_team(self):
        order = self.pay()
        call = Target(user_id=1, data='a:done:' + order['id'])
        self.run_(self.shop.on_admin_action(call))
        self.assertTrue(any('Нет файла' in (text or '') for text, _ in call.shown))

    def test_the_card_shows_term_and_price_and_the_file_goes_only_to_its_owner(self):
        _, row = self.delivered_proxy()
        card = Target(data='px:%d' % row['id'])
        self.run_(self.shop.on_proxy(card))
        text = card.shown[-1][0]
        self.assertIn('Действует до', text)
        self.assertIn(texts.rub(90000), text)
        self.assertEqual([b[1] for b in buttons(card)], ['b:proxy:renew:%d' % row['id'], 'px:f:%d' % row['id'],
                                                        'p:proxy-isp:', 'sup', 'pxs'])
        self.run_(self.shop.on_proxy(Target(data='px:f:%d' % row['id'])))
        self.assertEqual(self.fake.documents, [(7, 'F1')])
        stranger = Target(user_id=8, data='px:f:%d' % row['id'])
        self.run_(self.shop.on_proxy(stranger))
        self.run_(self.shop.on_proxy(Target(user_id=8, data='px:%d' % row['id'])))
        self.assertEqual(self.fake.documents, [(7, 'F1')])

    def test_the_cabinet_is_in_the_profile_and_empty_it_leads_to_the_proxy_section(self):
        home = Target(data='home')
        self.run_(self.shop.on_home(home))
        self.assertNotIn('pxs', [b[1] for b in buttons(home)])
        profile = Target(data='prof')
        self.run_(self.shop.on_profile(profile))
        self.assertEqual([b[1] for b in buttons(profile)], ['pxs', 'orders', 'promo', 'ref', 'receipt-email', 'home'])
        empty = Target(data='pxs')
        self.run_(self.shop.on_proxies(empty))
        self.assertIn('Подключений пока нет', empty.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(empty)], ['sec:proxy', 'prof'])

    def test_the_list_and_the_profile_lead_to_the_cabinet(self):
        _, row = self.delivered_proxy()
        listing = Target(data='pxs')
        self.run_(self.shop.on_proxies(listing))
        self.assertEqual([b[1] for b in buttons(listing)], ['px:%d' % row['id'], 'qty:proxy:', 'p:proxy-isp:', 'sup', 'prof'])

    def test_isp_buyer_can_open_the_last_profile_and_download_it_only_in_private(self):
        for _ in range(12):
            store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        youproxy.import_order(self.conn, [('isp1', 'USA', NOW + 40 * DAY, '203.0.113.22', 8000, 8001, 'login', 'test')], NOW)
        order = store.create_order(self.conn, 7, 'proxy-isp', 'isp:USA', NOW)
        pid = store.new_payment(self.conn, order['id'], 'fake', NOW)
        outcome = store.apply_result(self.conn, pid, 'success', order['amount_kop'], 'RUB', NOW)
        self.run_(self.shop.announce(outcome))
        self.assertIn('Прокси готовы', self.to_buyer()[-1][1])
        self.assertIn('24 часа', self.to_buyer()[-1][1])
        self.assertIn('https://shop.polove.ru/refund', self.to_buyer()[-1][1])
        listing = Target(data='pxs')
        self.run_(self.shop.on_proxies(listing))
        self.assertIn('pxs:1', [data for _, data in buttons(listing)])
        page = Target(data='pxs:1')
        self.run_(self.shop.on_proxies(page))
        card = Target(data=buttons(page)[0][1])
        self.run_(self.shop.on_proxy(card))
        self.assertIn('pxs:1', [data for _, data in buttons(card)])
        target_data = next(data for _, data in buttons(card) if data.endswith(':socks5'))
        for user_id, chat_type in ((8, 'private'), (7, 'supergroup')):
            denied = Target(user_id=user_id, data=target_data)
            denied.chat.type = chat_type
            self.run_(self.shop.on_proxy(denied))
        self.assertFalse(self.fake.documents)
        buyer = Target(data=target_data)
        buyer.chat.type = 'private'
        self.run_(self.shop.on_proxy(buyer))
        chat, document = self.fake.documents[0]
        self.assertEqual(chat, 7)
        self.assertIn(b'"port": 8001', document.data)
        profile = Target(data='prof')
        self.run_(self.shop.on_profile(profile))
        self.assertIn('pxs', [b[1] for b in buttons(profile)])
        self.assertIn('Скидка на прокси: 0%', profile.shown[-1][0])
        self.assertIn('Ещё 3 заказа до скидки 5%', profile.shown[-1][0])

    def test_renewal_is_paid_then_the_team_extends_and_the_buyer_is_told_twice(self):
        _, row = self.delivered_proxy()
        self.run_(self.shop.on_buy(Target(data='b:proxy:renew:%d' % row['id'])))
        renewal = store.user_orders(self.conn, 7)[0]
        self.assertEqual(renewal['source'], 'renew:%d' % row['id'])
        pid = store.new_payment(self.conn, renewal['id'], 'antilopay', self.clock)
        self.run_(self.shop.announce(store.apply_result(self.conn, pid, 'success', renewal['amount_kop'], 'RUB', self.clock + 5)))
        self.assertEqual(store.proxy(self.conn, row['id'])['status'], 'renewing')
        self.assertIn('Продлеваем резервирование IP', self.to_buyer()[-1][1])
        self.assertTrue(all('поставщик' not in sent[1] for sent in self.to_buyer()))  # the buyer never hears about suppliers
        card = [s for s in self.fake.sent if s[0] == -1001 and s[1].startswith('<b>Заказ %s' % renewal['id'])][0]
        self.assertIn('Продление прокси', card[1])
        self.assertIn('a:done:' + renewal['id'], sent_buttons(card))
        shown = Target(data='px:%d' % row['id'])
        self.run_(self.shop.on_proxy(shown))
        self.assertIn('оплачено, продлеваем', shown.shown[-1][0])
        self.assertNotIn('b:proxy:renew:%d' % row['id'], [b[1] for b in buttons(shown)])
        self.clock += 3600
        self.run_(self.shop.on_admin_action(Target(user_id=1, data='a:done:' + renewal['id'])))
        after = store.proxy(self.conn, row['id'])
        self.assertEqual((after['status'], after['ends_at']), ('active', row['ends_at'] + 30 * DAY))
        self.assertIn('Прокси продлён', self.to_buyer()[-1][1])

    def test_a_discount_is_shown_on_the_card_and_in_the_reminder(self):
        row = store.add_proxy(self.conn, 7, 'proxy', NOW + 2 * DAY, NOW)
        for n in range(4):
            order = store.create_order(self.conn, 7, 'proxy', 'x%d' % n, NOW + n)
            store.run(self.conn, "UPDATE orders SET status='delivered', amount_kop=90000 WHERE id=?", (order['id'],))
        card = Target(data='px:%d' % row['id'])
        self.run_(self.shop.on_proxy(card))
        self.assertIn('Продление: <b>855 ₽</b> (скидка 45 ₽)', card.shown[-1][0])
        self.assertEqual([b[1] for b in buttons(card)][0], 'b:proxy:renew:%d' % row['id'])
        self.run_(self.shop.remind_proxies())
        message = self.to_buyer()[-1]
        self.assertIn('Продление с твоей скидкой: 855 ₽', message[1])

    def test_reminders_are_sent_once_per_stage_and_stop_after_the_end_date_moves(self):
        end = NOW + 8 * DAY
        row = store.add_proxy(self.conn, 7, 'proxy', end, NOW, 'Коннект 6')
        self.run_(self.shop.remind_proxies())
        self.assertEqual(len(self.to_buyer()), 0)
        self.clock = end - 7 * DAY
        self.run_(self.shop.remind_proxies())
        self.run_(self.shop.remind_proxies())
        first = self.to_buyer()
        self.assertEqual(len(first), 1)
        self.assertIn('Коннект 6', first[0][1])
        self.assertIn('не позднее', first[0][1])
        self.clock = end - 3000
        self.run_(self.shop.remind_proxies())
        self.assertIn('Сохранить тот же IP может уже не получиться', self.to_buyer()[-1][1])
        self.assertEqual(len(self.to_buyer()), 2, 'the days between were skipped, only the hour stage came')
        store.set_proxy_end(self.conn, row['id'], end + 30 * DAY, self.clock)
        self.run_(self.shop.remind_proxies())
        self.assertEqual(len(self.to_buyer()), 2)

    def test_a_paid_renewal_that_waits_too_long_calls_the_team_once(self):
        row = store.add_proxy(self.conn, 7, 'proxy', NOW + 3600, NOW)
        self.pay('renew:%d' % row['id'])
        self.fake.sent.clear()
        self.run_(self.shop.remind_proxies())
        self.run_(self.shop.remind_proxies())
        notes = [s for s in self.fake.sent if s[0] == -1001 and 'не продлён у поставщика' in s[1]]
        self.assertEqual(len(notes), 1)

    def test_pxadd_with_a_file_and_pxend_by_the_team(self):
        add = AdminMessage(None, reply_document=doc('F9', 'old.json'))
        self.run_(self.shop.on_proxy_command(add, SimpleNamespace(command='pxadd', args='@buyer isp 11.12.2026 Коннект 3')))
        row = store.user_proxies(self.conn, 7)[0]
        self.assertEqual((row['sku'], row['label'], row['file_id']), ('proxy-isp', 'Коннект 3', 'F9'))
        self.assertIn(texts.date_time(row['ends_at']), '11.12.2026, 23:59')
        end = AdminMessage(None)
        self.run_(self.shop.on_proxy_command(end, SimpleNamespace(command='pxend', args='%d 20.12.2026 12:00' % row['id'])))
        self.assertEqual(texts.date_time(store.proxy(self.conn, row['id'])['ends_at']), '20.12.2026, 12:00')
        stranger = AdminMessage(None, user_id=99)
        self.run_(self.shop.on_proxy_command(stranger, SimpleNamespace(command='pxend', args='%d 01.01.2030' % row['id'])))
        self.assertEqual(stranger.shown, [])
        bad = AdminMessage(None)
        self.run_(self.shop.on_proxy_command(bad, SimpleNamespace(command='pxadd', args='@buyer isp 31.02.2026')))
        self.assertIn('Не понял дату', bad.shown[-1])
        self.assertEqual(len(store.user_proxies(self.conn, 7)), 1)

    def test_pxend_on_a_renewing_proxy_finishes_the_waiting_order_and_tells_the_buyer(self):
        row = store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        order = self.pay('renew:%d' % row['id'])
        self.run_(self.shop.on_proxy_command(AdminMessage(None), SimpleNamespace(command='pxend', args='%d 20.12.2026' % row['id'])))
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.DELIVERED)
        self.assertEqual(store.proxy(self.conn, row['id'])['status'], 'active')
        self.assertIn('Прокси продлён', self.to_buyer()[-1][1])

    def test_the_admin_help_fits_one_telegram_message(self):
        self.assertLess(len(botmod.ADMIN_HELP), 4096)

    def test_the_text_of_the_cabinet_has_no_long_dash_or_middle_dot(self):
        row = store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW, 'Коннект 6')
        out = [texts.px_card(row, NOW, 90000, 100000, 'soon'), texts.px_paid([row]), texts.px_renewed([row]), texts.px_admin_stalled(row, NOW),
               texts.loyalty_line({'percent': 5, 'count': 4, 'left': 2, 'next': 7}, 1)]
        out += [texts.px_reminder(row, stage, row['ends_at'], 90000, 100000) for stage in store.STAGES]
        out += [texts.px_reminder_many([(row, 90000), (row, 90000)], stage, 180000, 200000) for stage in store.STAGES]
        item = store.product(self.conn, 'proxy')
        quote = store.quote(self.conn, 7, 'proxy', 3, NOW)
        out += [texts.product(item), texts.px_qty(item, False), texts.px_qty(item, True), texts.px_qty_ask(),
                texts.px_qty_sum(item, 3, False, 90000, 30000, quote), texts.px_list([row], NOW)]
        for sku in seed.PROXY_KINDS:
            out.append(texts.product(store.product(self.conn, sku)))
        for text in out:
            self.assertNotIn('—', text)
            self.assertNotIn('·', text)

    # ----- iteration 2: three kinds, quantity, cheaper extra IP, renew all -----
    def test_the_quantity_screen_has_the_buttons_and_the_big_order_price(self):
        screen = Target(data='qty:proxy:')
        self.run_(self.shop.show_qty(screen, 'proxy'))
        self.assertEqual([b[1] for b in buttons(screen)], ['qn:proxy:1:', 'qn:proxy:2:', 'qn:proxy:3:', 'qn:proxy:5:', 'qn:proxy:10:',
                                                         'qn:proxy:50:', 'qc:proxy:', 'p:proxy:'])
        self.assertEqual(buttons(screen)[5][0], '50 шт, %s' % texts.rub(90000 + 49 * 30000))
        self.assertIn('Выбери количество', screen.shown[-1][0])

    def test_the_sum_screen_prices_the_first_ip_and_the_rest_and_warns(self):
        screen = Target(data='qn:proxy:3:')
        self.run_(self.shop.on_qty_number(screen))
        text = screen.shown[-1][0]
        self.assertIn('1 по %s и 2 по %s' % (texts.rub(90000), texts.rub(30000)), text)
        self.assertIn('К оплате: <b>%s</b>' % texts.rub(150000), text)
        self.assertIn('IP потеряется точно', text)
        self.assertEqual(buttons(screen)[0], ('Купить 3 за %s' % texts.rub(150000), 'bn:3:proxy:'))
        for bad in ('qn:proxy:0:', 'qn:proxy:51:', 'qn:proxy:x:'):
            screen = Target(data=bad)
            self.run_(self.shop.on_qty_number(screen))
            self.assertIn('недоступна', screen.shown[-1][0])

    def test_a_buyer_with_a_proxy_sees_the_extra_price_for_everything(self):
        store.add_proxy(self.conn, 7, 'proxy', NOW + DAY, NOW)
        screen = Target(data='qn:proxy:2:')
        self.run_(self.shop.on_qty_number(screen))
        self.assertIn('2 по %s' % texts.rub(30000), screen.shown[-1][0])
        self.assertIn('К оплате: <b>%s</b>' % texts.rub(60000), screen.shown[-1][0])

    def test_with_a_gateway_the_quantity_goes_into_the_signed_link(self):
        shop = botmod.Shop(self.fake, self.conn, {'fake': object()}, dict(CFG_SBP, token='t0ken'))
        shop.now = lambda: NOW
        youproxy.import_order(self.conn, [
            (str(i), 'USA', NOW + 60 * DAY, '203.0.113.%d' % i, 8000, 8001, 'user', 'test') for i in range(1, 6)
        ], NOW)
        screen = Target(data='qn:proxy-isp:5:isp:USA')
        self.run_(shop.on_qty_number(screen))
        label, url = next((label, url) for label, url in buttons(screen) if url.startswith('https://'))
        self.assertEqual(label, 'Оплатить %s' % texts.rub(5 * 99000))
        query = parse_qs(urlsplit(url).query)
        self.assertEqual((query['s'], query['q']), (['isp:USA'], ['5']))
        self.assertEqual([label for label, _ in buttons(screen)[:3]], ['−', '5 шт.', '+'])
        quantity_keys = screen.shown[-1][1]['reply_markup'].inline_keyboard[0]
        self.assertTrue(all(btn.icon_custom_emoji_id is None for btn in quantity_keys))

    def test_the_custom_quantity_is_asked_by_a_message_and_wrong_numbers_are_asked_again(self):
        self.run_(self.shop.on_qty_custom(Target(data='qc:proxy-mobile:')))
        ask = Target(text='abc')
        self.run_(self.shop.on_private_message(ask))
        self.assertIn('от 1 до 50', ask.shown[-1][0])
        ask = Target(text='51')
        self.run_(self.shop.on_private_message(ask))
        self.assertIn('от 1 до 50', ask.shown[-1][0])
        good = Target(text='4')
        self.run_(self.shop.on_private_message(good))
        self.assertIn('К оплате: <b>%s</b>' % texts.rub(339000 + 3 * 259000), good.shown[-1][0])

    def test_without_a_gateway_the_quantity_order_is_made_with_its_quantity(self):
        self.run_(self.shop.on_buy(Target(data='bn:3:proxy:')))
        order = store.user_orders(self.conn, 7)[0]
        self.assertEqual((order['qty'], order['amount_kop']), (3, 150000))

    def test_legacy_cards_say_to_renew_and_isp_waits_for_stock(self):
        for sku in ('proxy', 'proxy-mobile'):
            card = Target(data='p:%s:' % sku)
            self.run_(self.shop.on_product(card))
            self.assertEqual(buttons(card)[0][1], 'qty:%s:' % sku)
            text = card.shown[-1][0]
            self.assertIn('заранее', text)
            self.assertIn('IPv4', text)
            self.assertIn('Pocket Android', text)
        self.assertIn('нейросет', texts.product(store.product(self.conn, 'proxy-mobile')))
        card = Target(data='p:proxy-isp:')
        self.run_(self.shop.on_product(card))
        self.assertIn('все страны распроданы', card.shown[-1][0])

    def three(self, sku='proxy'):
        order = store.create_order(self.conn, 7, sku, '', self.clock, qty=3)
        pid = store.new_payment(self.conn, order['id'], 'antilopay', self.clock)
        outcome = store.apply_result(self.conn, pid, 'success', order['amount_kop'], 'RUB', self.clock + 1)
        self.run_(self.shop.announce(outcome))
        for n in range(3):
            profile = GroupMessage(77, 1, '', name='Anna')
            profile.document = doc('F%d' % n, 'p%d.json' % n)
            self.run_(self.shop.on_owner_reply(profile))
        self.run_(self.shop.on_admin_action(Target(user_id=1, data='a:done:' + order['id'])))
        return order

    def test_three_files_go_to_three_proxies_in_order(self):
        order = self.three()
        rows = store.user_proxies(self.conn, 7)
        self.assertEqual(sorted(r['file_id'] for r in rows), ['F0', 'F1', 'F2'])
        self.assertEqual([r['extra'] for r in sorted(rows, key=lambda r: r['id'])], [0, 1, 1])
        self.assertEqual(sent_buttons(self.to_buyer()[-1]), ['pxs'])

    def test_the_cabinet_offers_renew_all_and_buy_more_per_kind(self):
        self.three()
        listing = Target(data='pxs')
        self.run_(self.shop.on_proxies(listing))
        labels = [b[0] for b in buttons(listing)]
        self.assertIn('Продлить все обычный (3) за %s' % texts.rub(150000), labels)
        self.assertIn('Докупить обычный', labels)
        self.assertEqual(buttons(listing)[-1][1], 'prof')

    def test_renew_all_is_paid_once_and_one_message_tells_what_is_renewed(self):
        self.three()
        self.run_(self.shop.on_buy(Target(data='b:proxy:renewall')))
        renewal = store.user_orders(self.conn, 7)[0]
        self.assertEqual((renewal['source'], renewal['qty'], renewal['amount_kop']), ('renewall', 3, 150000))
        pid = store.new_payment(self.conn, renewal['id'], 'antilopay', self.clock)
        self.run_(self.shop.announce(store.apply_result(self.conn, pid, 'success', renewal['amount_kop'], 'RUB', self.clock + 5)))
        self.assertIn('Оплата получена', self.to_buyer()[-1][1])
        card = [s for s in self.fake.sent if s[0] == -1001 and s[1].startswith('<b>Заказ %s' % renewal['id'])][0]
        self.assertIn('Продление прокси: 3', card[1])
        self.run_(self.shop.on_admin_action(Target(user_id=1, data='a:done:' + renewal['id'])))
        self.assertIn('Прокси продлены: 3', self.to_buyer()[-1][1])
        self.assertEqual({r['status'] for r in store.user_proxies(self.conn, 7)}, {'active'})

    def test_reminders_of_several_proxies_come_as_one_message(self):
        end = NOW + 8 * DAY
        for number in range(3):
            store.add_proxy(self.conn, 7, 'proxy', end, NOW, 'IP %d' % number)
        self.clock = end - 7 * DAY
        self.run_(self.shop.remind_proxies())
        self.run_(self.shop.remind_proxies())
        got = self.to_buyer()
        self.assertEqual(len(got), 1)
        self.assertIn('Скоро заканчиваются прокси: 3', got[0][1])
        self.assertIn('IP будет потерян', got[0][1])
        self.assertEqual(sent_buttons(got[0]), ['pxs'])

    def test_the_single_reminder_warns_about_losing_the_ip(self):
        end = NOW + 8 * DAY
        store.add_proxy(self.conn, 7, 'proxy', end, NOW)
        self.clock = end + 10
        self.run_(self.shop.remind_proxies())
        self.assertIn('IP будет потерян', self.to_buyer()[-1][1])

    def test_the_team_sets_the_extra_price(self):
        say = AdminMessage(None)
        self.run_(self.shop.on_proxy_command(say, SimpleNamespace(command='extra', args='proxy 250')))
        self.assertEqual(store.product(self.conn, 'proxy')['extra_price_kop'], 25000)
        wrong = AdminMessage(None)
        self.run_(self.shop.on_proxy_command(wrong, SimpleNamespace(command='extra', args='chatgpt-go 10')))
        self.assertIn('Формат', wrong.shown[-1])
        self.assertEqual(store.product(self.conn, 'proxy')['extra_price_kop'], 25000)


if __name__ == '__main__':
    unittest.main()
