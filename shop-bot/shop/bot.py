"""Telegram side: catalog, purchase, support through forum topics and the owner's order cards."""
import asyncio
import logging
import re
import time

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BotCommand, CallbackQuery, Message, ReplyKeyboardRemove

from . import db, outbox, seed, service, store, texts, tickets
from .support import SupportDesk
from .texts import esc, rub
from .ui import kb

log = logging.getLogger('shop')
ADMIN_HELP = ('<b>Команды для команды</b>\n/tickets открытые обращения\n/open открытые заказы\n/stats оплачено заказов и сумма\n/price sku рубли изменить цену\n'
              '/hide sku скрыть товар, /show sku показать, /testpay тестовая оплата на 1 рубль\n/pending неоплаченные за 48 часов, /paid номер принять оплату вручную\n'
              '/add sku|название|рубли|срок|описание новый товар\n\n'
              'Тексты товаров лежат в репозитории (shop/seed.py), цену и видимость меняешь здесь.\n\n'
              '<b>Заказ</b>: после оплаты в группе появляется тема покупателя с карточкой заказа. Пиши прямо в теме: сообщение, файл профиля '
              'или текст уйдёт покупателю. Отвечает любой из команды, заказ ни за кем не закреплён. «Взять в работу» только отмечает, что вы взялись '
              '(покупатель получит «Начали оформлять»). Когда всё отправлено, нажми «Выдано»: покупатель получит «Заказ выдан», тема закроется.\n'
              'Перевод по СБП: когда покупатель нажимает «Я оплатил», карточка с кнопками «Оплата пришла» и «Не пришла» приходит в его тему.\n\n'
              '<b>Обращения</b>: тема на каждое обращение, 🔴 покупатель ждёт, 🟡 отвечено, ✅ закрыто. '
              'Сообщение, которое начинается с //, покупателю не уходит. Закрыть обращение можно кнопкой «Закрыть» на карточке.')


OLD_BUTTONS = ('📦 Заказы', '📦 Мои заказы', '💬 Поддержка', 'ℹ️ Помощь', '🛍 Каталог', '💬 Тех. поддержка')  # the bottom menu of earlier versions


class Shop(SupportDesk):
    def __init__(self, bot, conn, providers, cfg):
        self.bot, self.conn, self.providers, self.cfg = bot, conn, providers, cfg
        self.context = {}  # user id -> what the next message is about: a question for the team, the data of an order or a receipt
        self.link_key = service.link_key(cfg.get('token', ''))
        self.acked = {}  # user id -> time of the last "we got your message" answer
        self.reminded = set()
        self.warned = {}  # ticket id -> time of the last warning in its topic
        self.activation_lock = asyncio.Lock()  # the webhook and background delivery may overlap
        self.router = Router()
        self._register()

    # ----- helpers -----
    @staticmethod
    def now():
        return int(time.time())

    def expect(self, user_id, kind, text='', order_id=''):
        self.context[user_id] = {'kind': kind, 'text': text, 'order': order_id, 'until': self.now() + 1800}

    def is_admin(self, user_id):
        return user_id in self.cfg['admins']

    async def db(self, function, *args):
        return await asyncio.to_thread(function, self.conn, *args)

    def urls(self):
        link = 'https://t.me/' + self.cfg['bot_username']
        return {'success': link, 'fail': link}

    def buy_button(self, label, sku, user_id, source=''):
        """With a gateway the button is the payment itself: a signed link to our server, which makes the order and opens the payment page.
        Without one it starts the transfer by hand."""
        if self.providers:
            sig = service.pay_sig(self.link_key, sku, user_id)
            return (label, '%s/pocket-shop/v1/pay/%s/%d/%s%s' % (seed.SITE, sku, user_id, sig, '?s=' + source if source else ''), 'success')
        return (label, 'b:%s:%s' % (sku, source[:20]), 'success')

    async def show(self, target, text, markup=None):
        """Screens replace each other in one message; a command or an old message gets a fresh one."""
        if isinstance(target, CallbackQuery):
            try:
                await target.message.edit_text(text, reply_markup=markup)
            except Exception:
                await target.message.answer(text, reply_markup=markup)
            await target.answer()
        else:
            await target.answer(text, reply_markup=markup)

    async def setup_profile(self):
        """Command list and the texts Telegram shows before the first /start; not critical, so failures are only logged."""
        try:
            await self.bot.set_my_commands([BotCommand(command=name, description=text) for name, text in texts.COMMANDS])
            await self.bot.set_my_description(texts.BOT_DESCRIPTION)
            await self.bot.set_my_short_description(texts.BOT_SHORT)
        except Exception:
            log.exception('bot profile')

    def buyer_line(self, user_id):
        buyer = self.conn.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        who = '@%s' % buyer['username'] if buyer['username'] else esc(buyer['name'] or str(buyer['id']))
        return '%s (%d)' % (who, buyer['id'])

    # ----- order cards for the owner -----
    def card_text(self, order):
        lines = ['<b>Заказ %s: %s</b>' % (order['id'], esc(order['title'])), 'Сумма: %s' % rub(order['amount_kop']),
                 'Покупатель: %s' % self.buyer_line(order['user_id']), 'Статус: %s' % texts.status_word(order['status'])]
        product = store.product(self.conn, order['sku'])
        if order['answer']:
            lines.append('Данные от покупателя: <code>%s</code>' % esc(order['answer']))
        elif product and product['ask'] and order['status'] in (store.PAID, store.TAKEN):
            lines.append('Данные от покупателя: ещё не прислал (%s)' % esc(product['ask']))
        if order['source']:
            lines.append('Откуда: %s' % esc(order['source']))
        if order['late']:
            lines.append('Оплата пришла после закрытия заказа.')
        if order['note']:
            lines.append(esc(order['note']))
        return '\n'.join(lines)

    @staticmethod
    def card_buttons(order):
        oid, status = order['id'], order['status']
        if order['sku'] == seed.WINDOWS_PRO_SKU and status in (store.PAID, store.TAKEN):
            return kb([('Возврат', 'a:ref:' + oid)])
        if status == store.PAID:
            return kb([('Взять в работу', 'a:take:' + oid), ('Выдано', 'a:done:' + oid, 'success')], [('Возврат', 'a:ref:' + oid)])
        if status == store.TAKEN:
            return kb([('Выдано', 'a:done:' + oid, 'success'), ('Возврат', 'a:ref:' + oid)])
        if status == store.REVIEW:
            return kb([('Оплата пришла', 'a:ok:' + oid, 'success'), ('Не пришла', 'a:no:' + oid, 'danger')], [('Возврат', 'a:ref:' + oid)])
        if status in (store.DISPUTED, store.DELIVERED):
            return kb([('Возврат', 'a:ref:' + oid)])
        return None

    async def post_card(self, order):
        message = await self.to_buyer(order['user_id'], self.card_text(order), self.card_buttons(order), subject='Заказ %s: %s' % (order['id'], order['title']))
        store.set_card(self.conn, order['id'], message.message_id)
        ticket = tickets.current(self.conn, order['user_id'])
        if ticket is not None:
            if order['sku'] == seed.WINDOWS_PRO_SKU and order['status'] in (store.PAID, store.DELIVERED):
                what = ('✅ Заказ %s выдан автоматически.' if order['status'] == store.DELIVERED
                        else '💰 Оплачен заказ %s. Ключ и инструкция выдаются автоматически.') % order['id']
            else:
                what = ('🔎 Нужно проверить перевод по заказу %s.' if order['status'] == store.REVIEW else '💰 Оплачен заказ %s.') % order['id']
                what += ' Ответь покупателю в этой теме, когда возьмёшься.'
            await self.note_in_topic(ticket, '%s %s' % (what, self.team_mentions()))
            await self.refresh_ticket(ticket)

    async def safe_card(self, order):
        """The payment is already recorded; if the card cannot be sent now, the background pass sends it later."""
        try:
            await self.post_card(order)
        except Exception:
            log.exception('card for order %s', order['id'])

    async def edit_card(self, order):
        """The card in the owner's topic shows the latest state, for example the data the buyer just sent."""
        if not order['card_msg']:
            return
        try:
            await self.bot.edit_message_text(self.card_text(order), chat_id=self.cfg['support_chat'], message_id=order['card_msg'],
                                             reply_markup=self.card_buttons(order))
        except Exception:
            log.exception('edit card')

    async def refresh_card(self, call, order):
        try:
            await call.message.edit_text(self.card_text(order), reply_markup=self.card_buttons(order))
        except Exception:
            log.exception('refresh card')

    # ----- reactions to payments -----
    async def tell_paid(self, order):
        """The payment is accepted, by the provider or by the owner: the buyer learns what happens next and may send the data."""
        if order['sku'] == seed.WINDOWS_PRO_SKU:
            order = store.order(self.conn, order['id'])
            if order is None or order['status'] not in (store.PAID, store.TAKEN):
                return
            sent = await self.send_out('key:' + order['id'], 'text',
                                       {'chat': order['user_id'], 'text': texts.windows_key(order), 'delivery_order': order['id']})
            if sent == 'done':
                delivered = await self.db(store.deliver, order['id'], self.now())
                if delivered is not None:
                    await self.edit_card(delivered)
                    await self.refresh_for_user(delivered['user_id'])
            return
        product = store.product(self.conn, order['sku'])
        ask = product['ask'] if product else ''
        await self.tell(order['user_id'], texts.paid(order, product['delivery'] if product else '', ask),
                        kb([('Отправить данные', 'ans:' + order['id'], 'primary')]) if ask else None, key='paid:' + order['id'])

    async def retry_activations(self):
        for order in await self.db(store.pending_activations):
            await self.tell_paid(order)

    async def announce(self, outcome):
        order, kind = outcome.order, outcome.kind
        if kind == 'paid':
            await self.safe_card(order)
            await self.tell_paid(order)
        elif kind == 'review':
            await self.safe_card(order)
            await self.tell(order['user_id'], '🔎 Платёж по заказу %s получен, но сумма не совпала. Мы проверим и ответим здесь.' % order['id'],
                            key='review:' + order['id'])
        elif kind in ('duplicate', 'disputed'):
            await self.to_buyer(order['user_id'], '⚠️ Внимание, заказ %s.\n%s' % (order['id'], esc(order['note'] or 'Спор по оплате.')),
                                self.card_buttons(order), subject='Заказ ' + order['id'], reply_to=order['card_msg'])
        elif kind == 'failed' and order['status'] in (store.PENDING, store.EXPIRED):
            await self.tell(order['user_id'], '❌ Платёж по заказу %s не прошёл. Можно попробовать снова.' % order['id'],
                            kb([self.buy_button('Попробовать снова', order['sku'], order['user_id'])]), key='failed:%s:%d' % (order['id'], self.now() // 3600))

    async def background(self):
        tick = 0
        while True:
            await asyncio.sleep(60)
            tick += 1
            try:
                now = self.now()
                for outcome in await asyncio.to_thread(service.reconcile, self.conn, self.providers, now, tick % 10 == 0):
                    try:
                        await self.announce(outcome)
                    except Exception:
                        log.exception('announce')
                for order in await asyncio.to_thread(store.unannounced, self.conn):
                    await self.safe_card(order)
                await self.db(store.expire_orders, now)
                await self.flush_due()
                await self.retry_activations()
                await self.nudge_waiting()
                await self.backup_if_due(now)
                if tick % 60 == 0:
                    await self.clean_topics()
                    await self.db(store.purge_unpaid, now)
                    await self.db(outbox.purge, now)
                if tick % 10 == 0:
                    for row in await asyncio.to_thread(store.due_renewals, self.conn, now):
                        await self.remind(row)
                    for order in await asyncio.to_thread(store.overdue, self.conn, now, self.cfg['overdue_minutes']):
                        if order['id'] not in self.reminded:
                            ticket = tickets.current(self.conn, order['user_id'])
                            await self.to_buyer(order['user_id'], 'Не выдан дольше %d минут: заказ %s.\n%s' % (
                                self.cfg['overdue_minutes'], order['id'], self.team_mentions(ticket)), self.card_buttons(order),
                                subject='Заказ ' + order['id'], reply_to=order['card_msg'])
                            self.reminded.add(order['id'])
            except Exception:
                log.exception('background')

    async def backup_if_due(self, now):
        """A copy of the database once a day (the last fourteen are kept next to it); a failure is only logged."""
        folder = self.cfg.get('data')
        if folder is None or now - int(tickets.kv_get(self.conn, 'last_backup') or 0) < 20 * 3600:
            return
        try:
            await asyncio.to_thread(db.backup, self.conn, folder / 'backups', now)
            tickets.kv_set(self.conn, 'last_backup', now)
        except Exception:
            log.exception('backup')

    async def remind(self, row):
        """One reminder before a limited product ends, with the way to renew in one tap."""
        product = store.product(self.conn, row['sku'])
        if product is None or not product['active']:
            return store.mark_renew_sent(self.conn, row['id'])
        end = row['delivered_at'] + row['period_days'] * 86400
        await self.tell(row['user_id'], texts.renewal(row, end), kb([self.buy_button('Продлить за %s' % rub(product['price_kop']), row['sku'], row['user_id'], 'renew')]),
                        key='renew:' + row['id'])
        store.mark_renew_sent(self.conn, row['id'])

    # ----- handlers -----
    def _register(self):
        r = self.router
        private = F.chat.type == 'private'
        r.message.register(self.on_start, CommandStart(), private)
        r.message.register(self.on_catalog_command, Command('catalog', 'menu'), private)
        r.message.register(self.on_help_command, Command('help'), private)
        r.message.register(self.on_support_message, Command('support'), private)
        r.message.register(self.on_admin_command, Command('admin', 'open', 'stats', 'price', 'hide', 'show', 'add', 'testpay', 'paid', 'pending'))
        r.message.register(self.on_tickets_command, Command('tickets'))
        r.message.register(self.on_old_button, F.text.in_(OLD_BUTTONS), private)
        r.callback_query.register(self.on_catalog, F.data == 'cat')
        r.callback_query.register(self.on_support, F.data == 'sup')
        for prefix, handler in (('sec:', self.on_section), ('p:', self.on_product), ('ans:', self.on_answer), ('b:', self.on_buy),
                                ('pay:', self.on_pay), ('paid:', self.on_paid), ('a:', self.on_admin_action), ('tk:', self.on_ticket_action)):
            r.callback_query.register(handler, F.data.startswith(prefix))
        r.message.register(self.on_owner_reply, F.chat.id == self.cfg['support_chat'], F.message_thread_id)
        r.message.register(self.on_private_message, private)

    async def register_user(self, user):
        await self.db(store.upsert_user, user.id, user.username, user.full_name, self.now())

    async def drop_keyboard(self, message):
        """The bottom menu of earlier versions is removed from the phone: everything is in the message of /start."""
        try:
            sent = await message.answer('👋', reply_markup=ReplyKeyboardRemove())
            if sent is not None:
                await sent.delete()
        except Exception:
            log.debug('keyboard not removed', exc_info=True)

    async def on_start(self, message: Message, command: CommandObject):
        await self.register_user(message.from_user)
        payload = command.args or ''
        await self.drop_keyboard(message)
        if payload.startswith('buy_'):
            sku, _, source = payload[4:].partition('__')
            source = re.sub(r'[^A-Za-z0-9_-]', '', source)[:20]
            if store.product(self.conn, sku):
                return await self.show_product(message, sku, source)
        if payload.startswith('support'):
            return await self.open_support(message, 'Из Pocket Windows')
        if payload.startswith('ask'):
            self.expect(message.from_user.id, 'question', 'Вопрос с сайта: другая подписка на нейросеть')
            return await message.answer(texts.ask_other())
        await self.show_home(message)

    async def open_support(self, message, subject):
        """A link "Тех. поддержка" (from the program): the ticket and its topic exist at once, the buyer only has to write what happened."""
        user, now = message.from_user, self.now()
        ticket, kind = await self.db(tickets.for_message, user.id, subject, now)
        await self.send_out('open:%d:%d:%d' % (user.id, ticket['id'], now // 600), 'topic_note',
                            {'ticket': ticket['id'], 'reopen': kind == 'reopened', 'text': '📲 Покупатель открыл обращение (%s) и сейчас напишет.' % esc(subject)})
        await message.answer(texts.support_opened(ticket, kind))
    async def show_home(self, target):
        """The menu: one button per section, and the technical support under them."""
        sections = store.grouped(self.conn)
        rows, row = [], []
        for info in sections:
            row.append((info['title'], 'sec:' + info['key'], None, info['emoji']))
            if len(row) == 2 or info is sections[-1]:
                rows.append(row)
                row = []
        await self.show(target, texts.home(), kb(*rows, [('Тех. поддержка', 'sup', None, '💬')]))

    async def on_old_button(self, message: Message):
        """A phone still shows the bottom menu of an earlier version: take it away and show the menu instead of opening a ticket."""
        await self.drop_keyboard(message)
        await self.show_home(message)

    async def on_support(self, call: CallbackQuery):
        await self.show(call, self.support_screen(call.from_user.id), kb([('Назад', 'cat')]))

    async def on_catalog(self, call: CallbackQuery):
        await self.show_home(call)

    async def on_catalog_command(self, message: Message):
        await self.register_user(message.from_user)
        await self.show_home(message)

    async def on_section(self, call: CallbackQuery):
        """A section with one tariff opens it at once: the buyer sees the description and the price without an extra tap."""
        key = call.data.split(':')[1]
        info = next((s for s in store.grouped(self.conn) if s['key'] == key), None)
        if info is None:
            return await call.answer('Раздел не найден.', show_alert=True)
        if len(info['items']) == 1:
            return await self.show_product(call, info['items'][0]['sku'], '')
        rows = [[('%s, %s' % (p['title'], rub(p['price_kop'])), 'p:%s:' % p['sku'], 'success')] for p in info['items']]
        await self.show(call, texts.section(info), kb(*rows, [('Назад', 'cat')]))

    def back_target(self, item):
        info = next((s for s in store.grouped(self.conn) if item['sku'] in [p['sku'] for p in s['items']]), None)
        return 'sec:' + info['key'] if info and len(info['items']) > 1 else 'cat'

    async def show_product(self, target, sku, source):
        item = store.product(self.conn, sku)
        buy = self.buy_button('Купить за %s' % rub(item['price_kop']), sku, target.from_user.id, source)
        await self.show(target, texts.product(item), kb([buy], [('Назад', self.back_target(item))]))

    async def on_product(self, call: CallbackQuery):
        sku = call.data.split(':')[1]
        if store.product(self.conn, sku):
            await self.show_product(call, sku, '')
        else:
            await call.answer('Товар не найден.', show_alert=True)

    async def on_answer(self, call: CallbackQuery):
        order = store.order(self.conn, call.data.split(':')[1])
        if order is None or order['user_id'] != call.from_user.id or order['status'] not in (store.PAID, store.TAKEN):
            return await call.answer('Сейчас данные не нужны.', show_alert=True)
        product = store.product(self.conn, order['sku'])
        if not product or not product['ask']:
            return await call.answer('Для этого заказа данные не нужны.', show_alert=True)
        self.expect(call.from_user.id, 'answer', order_id=order['id'])
        await self.show(call, texts.answer_prompt(product['ask']))

    async def on_buy(self, call: CallbackQuery):
        """Only the transfer by hand comes here; with a gateway the buy button is a link and an old button just shows the card again."""
        _, sku, source = call.data.split(':', 2)
        user = call.from_user
        await self.register_user(user)
        if self.providers:
            return await self.show_product(call, sku, source)
        order = await self.db(store.create_order, user.id, sku, source, self.now())
        if order is None:
            return await call.answer('Этот товар сейчас недоступен.', show_alert=True)
        if not self.cfg['sbp_phone']:
            return await call.answer('Оплата сейчас недоступна, напиши в тех. поддержку.', show_alert=True)
        await self.show_transfer(call, order)

    async def on_pay(self, call: CallbackQuery):
        order = store.order(self.conn, call.data.split(':')[1])
        if order is None or order['user_id'] != call.from_user.id or not self.cfg['sbp_phone']:
            return await call.answer('Заказ не найден.', show_alert=True)
        await self.show_transfer(call, order)

    async def show_transfer(self, call, order):
        if order['status'] not in (store.PENDING, store.EXPIRED):
            return await call.answer('Статус: %s.' % texts.status_word(order['status']), show_alert=True)
        text = texts.pay_sbp(order, self.cfg['sbp_phone'], self.cfg['sbp_bank'], texts.docs_line(seed.DOCS))
        await self.show(call, text, kb([('Я оплатил', 'paid:' + order['id'], 'success')], [('Назад', 'p:%s:' % order['sku'])]))

    async def on_paid(self, call: CallbackQuery):
        """The buyer says the transfer is made: the team gets a card to find the money and answer with one tap."""
        order = store.order(self.conn, call.data.split(':')[1])
        if order is None or order['user_id'] != call.from_user.id:
            return await call.answer('Заказ не найден.', show_alert=True)
        note = 'Покупатель сообщил о переводе по СБП. Найди его в приложении банка: сумма %s, комментарий «Заказ %s».' % (rub(order['amount_kop']), order['id'])
        order = await self.db(store.report_paid, order['id'], self.now(), note)
        if order is None:
            return await call.answer('Этот заказ уже проверяется или закрыт.', show_alert=True)
        self.expect(call.from_user.id, 'receipt', order_id=order['id'])
        await self.safe_card(order)
        await self.show(call, texts.checking(order))

    async def on_support_message(self, message: Message):
        await self.show(message, self.support_screen(message.from_user.id))

    async def on_help_command(self, message: Message):
        await self.show(message, texts.help_text(texts.docs_line(seed.DOCS)))

    async def on_private_message(self, message: Message):
        user = message.from_user
        await self.register_user(user)
        if self.conn.execute('SELECT banned FROM users WHERE id=?', (user.id,)).fetchone()['banned']:
            return
        ctx = self.context.pop(user.id, None)
        if ctx and ctx['until'] < self.now():
            ctx = None
        if ctx and ctx['kind'] == 'answer':
            if not message.text:
                self.context[user.id] = ctx
                return await message.answer('Пришли ответ текстом, одним сообщением.')
            order = await self.db(store.set_answer, ctx['order'], message.text.strip(), self.now())
            if order is None:
                return await message.answer('Этот заказ уже не принимает данные. Напиши сюда, если нужна помощь.')
            try:
                await self.to_buyer(order['user_id'], '📝 Данные по заказу %s: <code>%s</code>' % (order['id'], esc(order['answer'])),
                                    subject='Заказ ' + order['id'], reply_to=order['card_msg'])
            except Exception:
                log.exception('answer note')
            await self.edit_card(order)
            return await message.answer(texts.answer_saved(), reply_markup=kb([('Отправить данные', 'ans:' + order['id'], 'primary')]))
        if ctx and ctx['kind'] == 'receipt' and (message.photo or message.document):
            order = store.order(self.conn, ctx['order'])
            if order is not None and order['status'] == store.REVIEW:
                try:
                    await self.receipt_to_team(message, order)
                    return await message.answer(texts.receipt_saved())
                except Exception:
                    log.exception('receipt')
        if not self.cfg['support_chat']:
            return await message.answer('Поддержка пока недоступна.')
        subject = ctx['text'] if ctx and ctx['kind'] == 'question' else (message.text or message.caption or '')
        await self.relay_to_support(message, subject, note=ctx['text'] if ctx and ctx['kind'] == 'question' else '')

    async def on_admin_action(self, call: CallbackQuery):
        if not self.is_admin(call.from_user.id):
            return await call.answer('Недоступно.', show_alert=True)
        _, action, order_id = call.data.split(':')
        current = store.order(self.conn, order_id)
        if current is not None and current['sku'] == seed.WINDOWS_PRO_SKU and action in ('take', 'done'):
            return await call.answer('Ключ и инструкция выдаются автоматически после подтверждения оплаты.', show_alert=True)
        now = self.now()
        await self.db(tickets.touch_staff, call.from_user.id, call.from_user.full_name, call.from_user.username, now)
        moves = {'take': lambda: store.take(self.conn, order_id, call.from_user.id, now), 'done': lambda: store.deliver(self.conn, order_id, now),
                 'ref': lambda: store.refund(self.conn, order_id, now), 'ok': lambda: store.accept_review(self.conn, order_id, now),
                 'no': lambda: store.reject_review(self.conn, order_id, now)}
        order = await asyncio.to_thread(moves[action])
        if order is None:
            return await call.answer('Этот шаг сейчас недоступен.', show_alert=True)
        if action == 'done':
            await self.tell(order['user_id'], texts.delivered(order), key='done:' + order['id'])
        elif action == 'take':
            await self.tell(order['user_id'], '🛠 Начали оформлять заказ %s. Напишем, когда он будет готов.' % order['id'], key='take:' + order['id'])
        elif action == 'ref':
            await self.tell(order['user_id'], '↩️ По заказу %s оформляем возврат. Деньги вернутся тем же способом, обычно в течение нескольких дней.' % order['id'],
                            key='ref:' + order['id'])
        elif action == 'ok':
            await self.tell_paid(order)
            order = store.order(self.conn, order['id'])
        elif action == 'no':
            await self.tell(order['user_id'], texts.not_found(order), kb([('Реквизиты для оплаты', 'pay:%s:sbp' % order['id'])]),
                            key='no:%s:%d' % (order['id'], now))
        await self.refresh_card(call, order)
        await self.finish_or_refresh(order, action)
        await call.answer()

    async def finish_or_refresh(self, order, action):
        """After a delivery the topic of the buyer is closed (a question later reopens it); other steps only update its name."""
        ticket = tickets.current(self.conn, order['user_id'])
        if action == 'done' and ticket is not None and not self.conn.execute(
                'SELECT 1 FROM orders WHERE user_id=? AND status IN (?,?,?)', (order['user_id'], store.PAID, store.TAKEN, store.REVIEW)).fetchone():
            await self.close_ticket(ticket['id'], notify=False)
        elif ticket is not None:
            await self.refresh_ticket(ticket)

    async def on_admin_command(self, message: Message, command: CommandObject):
        if message.from_user is None or not self.is_admin(message.from_user.id):
            return
        now, args, name = self.now(), (command.args or '').strip(), command.command
        if name == 'open':
            rows = self.conn.execute('SELECT * FROM orders WHERE status IN (?,?,?,?) ORDER BY paid_at', (store.PAID, store.TAKEN, store.REVIEW, store.DISPUTED)).fetchall()
            text = '\n'.join('%s %s, %s, %s' % (o['id'], o['title'], rub(o['amount_kop']), texts.status_word(o['status'])) for o in rows)
            return await message.answer(esc(text) or 'Открытых заказов нет.')
        if name == 'stats':
            total = self.conn.execute("SELECT COUNT(*), COALESCE(SUM(amount_kop),0) FROM orders WHERE status IN ('paid','taken','delivered')").fetchone()
            queue = outbox.counts(self.conn)
            last = int(tickets.kv_get(self.conn, 'last_backup') or 0)
            return await message.answer('Оплачено заказов: %d на %s.\nТем в группе: %d из %d.\nОчередь отправки: %d, не доставлено: %d.\nКопия базы: %s.'
                                        % (total[0], rub(total[1]), tickets.live_topics(self.conn), self.cfg.get('topic_limit', 400),
                                           queue.get('pending', 0), queue.get('failed', 0), texts.date(last) if last else 'ещё не делали'))
        if name == 'pending':
            rows = store.unpaid_recent(self.conn, now)
            lines = ['%s %s, %s, %s, попыток оплаты %d, %d мин назад' % (o['id'], o['title'], rub(o['amount_kop']), self.buyer_line(o['user_id']),
                                                                       o['attempts'], (now - o['created_at']) // 60) for o in rows]
            return await message.answer(('<b>Не оплачено за 48 часов</b>\nЕсли покупатель говорит, что заплатил, а заказа в работе нет, проверь операцию в кабинете '
                                         'Монеты и введи /paid и номер заказа.\n\n' + '\n'.join(lines)) if lines else 'Неоплаченных заказов за 48 часов нет.')
        if name == 'paid':
            parts = args.split()
            order = await self.db(store.force_paid, parts[0], now) if len(parts) == 1 else None
            if order is None:
                return await message.answer('Нужен номер заказа, который ещё не оплачен: /paid номер. Список: /pending.')
            await self.safe_card(order)
            await self.tell_paid(order)
            return await message.answer('Заказ %s принят как оплаченный, покупатель уведомлён, карточка в его теме.' % order['id'])
        if name == 'testpay':
            await self.register_user(message.from_user)
            store.save_product(self.conn, 'test-rub', 'Тестовый платёж', 100, now, description='Проверка оплаты на 1 рубль', delivery='сразу',
                               section=store.HIDDEN, emoji='🧪')
            return await message.answer('🧪 <b>Тестовый платёж на 1 ₽</b>\nТовара нет в каталоге, купить его можно только по этой кнопке.',
                                        reply_markup=kb([self.buy_button('Оплатить 1 ₽', 'test-rub', message.from_user.id)]))
        parts = args.split()
        if name in ('hide', 'show') and len(parts) == 1 and store.product(self.conn, parts[0]):
            store.run(self.conn, 'UPDATE products SET active=?, updated_at=? WHERE sku=?', (int(name == 'show'), now, parts[0]))
            return await message.answer('Готово.')
        if name == 'price' and len(parts) == 2 and re.fullmatch(r'[0-9]{1,7}', parts[1]) and int(parts[1]) > 0 and store.product(self.conn, parts[0]):
            store.run(self.conn, 'UPDATE products SET price_kop=?, updated_at=? WHERE sku=?', (int(parts[1]) * 100, now, parts[0]))
            return await message.answer('Цена обновлена. Открытые заказы остаются по старой цене. Цена на сайте обновится сама.')
        if name == 'add':
            fields = [part.strip() for part in args.split('|')]
            if len(fields) >= 3 and re.fullmatch(r'[a-z0-9-]{2,32}', fields[0]) and re.fullmatch(r'[0-9]{1,7}', fields[2]) and int(fields[2]) > 0:
                if store.product(self.conn, fields[0]):
                    return await message.answer('Такой sku уже есть: цену меняет /price, скрывает /hide.')
                store.save_product(self.conn, fields[0], fields[1], int(fields[2]) * 100, now, delivery=fields[3] if len(fields) > 3 else '',
                                   description=fields[4] if len(fields) > 4 else '', emoji='🛍')
                return await message.answer('Товар сохранён, он в разделе «Другое». Расширенное описание добавляется в shop/seed.py.')
        await message.answer(ADMIN_HELP)
