"""Telegram side: catalog, purchase, support through forum topics and the owner's order cards."""
import asyncio
import contextvars
import logging
import re
import secrets
import time
from pathlib import Path
from urllib.parse import quote

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BotCommand, CallbackQuery, FSInputFile, InlineKeyboardMarkup, InputMediaPhoto, LinkPreviewOptions, Message, ReplyKeyboardRemove

from . import assistant, checkout_terms, db, emoji, flows, inventory, metrics, outbox, seed, service, store, texts, tickets, youproxy, youproxy_api
from .receipt_email import normalize_receipt_email
from .admin import CatalogDesk
from .isp_work import IspDesk, quote_renewal
from .news import NewsDesk
from .proxies import PX_HELP, ProxyDesk
from .support import SupportDesk
from .texts import esc, rub
from .ui import kb

log = logging.getLogger('shop')
PRODUCT_LIST_SECTIONS = {'claude', 'google-ai'}
_flow_screen = contextvars.ContextVar('shop_flow_screen', default=None)
_flow_parent = contextvars.ContextVar('shop_flow_parent', default=None)
_flow_path = contextvars.ContextVar('shop_flow_path', default=None)
_flow_version = contextvars.ContextVar('shop_flow_version', default=None)
_flow_choices = contextvars.ContextVar('shop_flow_choices', default=None)
ADMIN_HELP = ('<b>Команды для команды</b>\n/shop магазин: товары, цены, описания, разделы\n/inbox вопросы поддержки ко мне\n'
              '/ispattach заказ номерYouProxy, сверить закупку прокси\n/ispimport orderId, синхронизировать адреса\n'
              '/isplaunch, предпросмотр новости о прокси\n'
              '/tickets открытые обращения\n/open открытые заказы\n/stats оплачено заказов и сумма\n'
              '/testpay тестовая оплата на 1 рубль\n/promo промокоды: /promo КОД 30 5 создать, /promo КОД off выключить\n/pending неоплаченные за 48 часов, /paid номер принять оплату вручную\n\n'
              'Магазин меняешь в /shop или просто сообщением боту: «подними Plus до 1900», «скрой Go». '
              'Перед изменением бот покажет, что поменяется, и применит только по кнопке.\n\n'
              '<b>Заказ</b>: после оплаты в группе появляется тема покупателя с карточкой заказа. Пиши прямо в теме: сообщение, файл профиля '
              'или текст уйдёт покупателю. Отвечает любой из команды, заказ ни за кем не закреплён. «Взять в работу» только отмечает, что вы взялись '
              '(покупатель получит «Начали оформлять»). Когда всё отправлено, нажми «Выдано»: покупатель получит «Заказ выдан», тема закроется.\n'
              'Перевод по СБП: когда покупатель нажимает «Я оплатил», карточка с кнопками «Оплата пришла» и «Не пришла» приходит в его тему.\n\n'
              '<b>Обращения</b>: тема на каждое обращение, 🔴 покупатель ждёт, 🟡 отвечено, ✅ закрыто. '
              'Сообщение, которое начинается с //, покупателю не уходит. Закрыть обращение можно кнопкой «Закрыть» на карточке.\n\n'
              '<b>Прокси покупателей</b>\n' + PX_HELP.replace('<', '&lt;') + '\n'
              'После оплаты продления на карточке заказа нажми «Продлено» (или /pxend): срок сдвинется на месяц, покупателю уйдёт «Прокси продлён».')


OLD_BUTTONS = ('📦 Заказы', '📦 Мои заказы', '💬 Поддержка', 'ℹ️ Помощь', '🛍 Каталог', '💬 Тех. поддержка')  # the bottom menu of earlier versions


class Shop(CatalogDesk, SupportDesk, ProxyDesk, NewsDesk, IspDesk):
    def __init__(self, bot, conn, providers, cfg):
        self.bot, self.conn, self.providers, self.cfg = bot, conn, providers, cfg
        self.context = {}  # user id -> what the next message is about: a question for the team, the data of an order or a receipt
        self.link_key = service.link_key(cfg.get('token', ''))
        self.acked = {}  # user id -> time of the last "we got your message" answer
        self.reminded = set()
        self.warned = {}  # ticket id -> time of the last warning in its topic
        self.activation_lock = asyncio.Lock()  # the webhook and background delivery may overlap
        self.assistant_lock = asyncio.Lock()
        self.isp_lock = asyncio.Lock()
        self.banner_ids = {}  # picture file name -> Telegram file id after the first upload
        self.flow_views = {}  # recently displayed screen for callbacks which predate the graph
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

    async def channel_member(self, user_id):
        if self.is_admin(user_id):
            return True
        try:
            member = await self.bot.get_chat_member(chat_id='@TheFactChain', user_id=user_id)
        except Exception as error:
            log.warning('Subscription check failed: %s', type(error).__name__)
            return None
        return member.status in ('creator', 'administrator', 'member') or (member.status == 'restricted' and member.is_member)

    async def allow_shop(self, target):
        member = await self.channel_member(target.from_user.id)
        if member:
            if await self.terms_ok(target.from_user.id):
                return True
            await self.show_terms(target)
            return False
        message = ('❗️ <b>Не удалось проверить подписку</b>\n\nПопробуй нажать «Проверить подписку» чуть позже.' if member is None else
                   '📣 <b>Доступ к магазину FactChain Store</b>\n\n'
                   'Чтобы открыть каталог и покупки:\n'
                   '1. Нажми «Подписаться на канал» и подпишись на @TheFactChain.\n'
                   '2. Вернись в этот чат и нажми «Проверить подписку».')
        await self.show(target, message, kb([('Подписаться на канал', 'https://t.me/TheFactChain', 'primary', '📣')],
                                           [('Проверить подписку', 'subscription:check', 'success', '✅')]))
        return False

    async def terms_ok(self, user_id):
        if not self.cfg.get('terms_gate') or self.is_admin(user_id):
            return True
        current = checkout_terms.revision()
        if current is None:
            log.warning('Terms gate skipped: the site documents are missing')
            return True  # shortcut: a broken site deploy must not lock buyers out; checkout still records its own acceptance
        return await self.db(store.terms_accepted, user_id, current[0])

    async def show_terms(self, target):
        docs = dict(seed.DOCS)
        await self.show(target, texts.terms_gate(), kb(
            [('Оферта', docs['Оферта'], None, '📝'), ('Соглашение', docs['Пользовательское соглашение'], None, '📄')],
            [('Политика данных', docs['Политика данных'], None, '🔒'), ('Возврат', docs['Возврат и отмена'], None, '💸')],
            [('Да, принимаю', 'terms:yes', 'success', '✅'), ('Нет', 'terms:no', None, '✖️')]))

    async def on_terms(self, call: CallbackQuery):
        if call.data == 'terms:yes':
            current = checkout_terms.revision()
            if current is not None:
                await self.db(store.accept_terms, call.from_user.id, current[0], current[1], self.now())
            await call.answer('Условия приняты')
            return await self.show_home(call)
        if call.data == 'terms:no':
            return await self.show(call, texts.terms_declined(), kb(
                [('Принять условия', 'terms:show', 'success', '📄')],
                [('Мои заказы', 'orders'), ('Мои прокси', 'pxs')], [('Написать в поддержку', 'sup')]))
        await self.show_terms(call)

    async def gate_message(self, handler, message, data):
        if message.chat.type == 'private' and message.from_user and store.user_banned(self.conn, message.from_user.id):
            return
        return await handler(message, data)

    async def gate_callback(self, handler, call, data):
        if store.user_banned(self.conn, call.from_user.id):
            return await call.answer('Доступ ограничен.', show_alert=True)
        message = call.message
        if not self.is_admin(call.from_user.id) and (not message or message.chat.type != 'private'):
            return await call.answer('Недоступно.', show_alert=True)
        if (not self.is_admin(call.from_user.id)
                and call.data not in ('sup', 'sup:home', 'sup:order', 'sup:proxy', 'sup:pocket', 'info', 'orders', 'orders:home', 'pxs', 'terms:yes', 'terms:no', 'terms:show')
                and not (call.data or '').startswith(('ans:', 'paid:', 'pay:', 'px:', 'pxs:'))
                and not await self.allow_shop(call)):
            return
        recent = self.flow_views.get(call.from_user.id)
        if recent and recent['until'] >= self.now():
            button, country, term = recent['buttons'].get(call.data or '', self.flow_button_id(call.data or '', recent['node']))
            if button:
                await self.track_view(call.from_user.id, 'button_click', node=recent['node'],
                                      revision=recent['revision'], button=button,
                                      direction='back' if button in ('back', '__open', '__back') else 'forward')
            if country or term:
                await self.track_view(call.from_user.id, 'choice', node=recent['node'],
                                      revision=recent['revision'], sku=youproxy.SKU,
                                      button=button, country=country, term=term)
        return await handler(call, data)

    async def db(self, function, *args, **kwargs):
        return await asyncio.to_thread(function, self.conn, *args, **kwargs)

    @staticmethod
    def record_view(conn, user_id, kind, now, sku='', token='', node='', revision='', **details):
        with db.tx(conn):
            if token:
                metrics.bind_user(conn, user_id, token, now)
            current = metrics.telegram_visit(conn, user_id, now)
            metrics.capture(conn, secrets.token_hex(16), kind, now, session=current['session'], channel='telegram',
                            source=current['source'], sku=sku, node=node, revision=revision, **details)

    async def track_view(self, user_id, kind, sku='', token='', node='', revision='', **details):
        try:
            await self.db(self.record_view, user_id, kind, self.now(), sku, token, node, revision, **details)
        except Exception:
            log.exception('shop view event')

    @staticmethod
    def purge_navigation(conn, now):
        with db.tx(conn):
            metrics.purge_navigation(conn, now)

    @staticmethod
    def flow_button_id(data, node='', label=''):
        if data.startswith('fp:'):
            parts = data.split(':', 2)
            data = 'fg:0:screen:' + parts[2] if len(parts) == 3 else ''
        parsed = flows.parse_callback(data)
        if parsed:
            button = parsed[2]
            country = re.fullmatch(r'country-([A-Z]{3})', button)
            term = re.fullmatch(r'term-([A-Z]{3})-(7|30)', button)
            if country:
                return 'country:' + country.group(1), country.group(1), ''
            if term:
                return 'term:' + term.group(2), term.group(1), term.group(2)
            return button, '', ''
        country = re.fullmatch(r'qn:proxy-isp:\d+:isp:([A-Z]{3})(?::(7|30))?(?:\|home)?', data)
        if country:
            code, term = country.groups()
            if node.endswith(('-quantity', '-product')) and term:
                return ('quantity-up' if label == '+' else 'quantity-down' if label in ('-', '−') else 'quantity'), '', ''
            return ('term:' + term if term else 'country:' + code), code, term or ''
        if data.startswith('sec:'):
            return 'section:' + data[4:32], '', ''
        if data.startswith('p:'):
            return 'product:' + data.split(':')[1], '', ''
        if data in ('home', 'cat', 'prof', 'bal', 'partner', 'sup', 'sup:home', 'orders', 'orders:home', 'pxs', 'info', 'promo', 'ref'):
            return data.split(':')[0], '', ''
        if data.startswith(('qn:', 'qty:', 'qc:')):
            return ('quantity-up' if label == '+' else 'quantity-down' if label in ('-', '−') else 'quantity'), '', ''
        if data.startswith(('bn:', 'b:', 'bb:', 'bbn:', 'ib:')):
            return 'checkout', '', ''
        if data.startswith('https://'):
            return 'link', '', ''
        return '', '', ''

    def urls(self):
        link = 'https://t.me/' + self.cfg['bot_username']
        return {'success': link, 'fail': link}

    def buy_button(self, label, sku, user_id, source='', qty=1):
        """With a gateway the button is the payment itself: a signed link to our server, which makes the order and opens the payment page.
        Without one it starts the transfer by hand."""
        if self.providers:
            if sku != 'test-rub':
                item = store.product(self.conn, sku)
                url = checkout_terms.telegram_link(self.conn, self.link_key, item, user_id, source, qty, self.now()) if item else None
                if url:
                    return (label, url, 'success', '🛒')
                return ('Открыть товар', 'p:%s:%s' % (sku, source[:20]))
            sig = service.pay_sig(self.link_key, sku, user_id, source, qty)
            query = '&'.join(part for part in ('s=' + source if source else '', 'q=%d' % qty if qty > 1 else '') if part)
            return (label, '%s/pocket-shop/v1/pay/%s/%d/%s%s' % (seed.SITE, sku, user_id, sig, '?' + query if query else ''), 'success', '🛒')
        return (label, ('bn:%d:%s:%s' % (qty, sku, source[:20])) if qty > 1 else 'b:%s:%s' % (sku, source[:20]), 'success', '🛒')

    def receipt_options(self, user_id, sku, source, qty):
        if not self.providers:
            return '', []
        pending_id, address = store.checkout_receipt(self.conn, user_id, sku, source, self.now(), qty)
        label = 'Изменить email' if address else 'Указать email для чека'
        text = '\n\nЧек придёт на <code>%s</code>.' % esc(address) if address else ''
        if pending_id and store.receipt_email_locked(self.conn, pending_id):
            if not address:
                text = '\n\nЭтот счёт открыт без email.'
            return text + '\n\n' + checkout_terms.disclosure(), [('Email для будущих чеков', 'receipt-email', None, '✉️')]
        return text + '\n\n' + checkout_terms.disclosure(), [(label, 'rem:%d:%s:%s' % (qty, sku, source[:20]), None, '✉️')]

    @staticmethod
    def checkout_open_button(label, sku, source='', qty=1):
        return (label, 'rco:%d:%s:%s' % (qty, sku, source[:20]), 'success', '🛒')

    @staticmethod
    def parse_buy(data):
        """b:<sku>:<source> or bn:<qty>:<sku>:<source> (also bb and bbn for a payment by bonuses): (sku, qty, source)."""
        parts = data.split(':', 3)
        if parts[0] in ('bn', 'bbn', 'bcn'):
            return parts[2], int(parts[1]) if parts[1].isascii() and parts[1].isdigit() else 1, parts[3] if len(parts) > 3 else ''
        _, sku, source = data.split(':', 2)
        return sku, 1, source

    async def show(self, target, text, markup=None, hide_preview=False):
        """Screens replace each other in one message; a command or an old message gets a fresh one."""
        options = {'link_preview_options': LinkPreviewOptions(is_disabled=True)} if hide_preview else {}
        if isinstance(target, CallbackQuery):
            message = target.message
            if getattr(message, 'photo', None):  # a picture cannot become text: the screen is sent anew
                await self.drop(message)
                await message.answer(text, reply_markup=markup, **options)
            else:
                try:
                    await message.edit_text(text, reply_markup=markup, **options)
                except Exception:
                    await message.answer(text, reply_markup=markup, **options)
            await target.answer()
        else:
            await target.answer(text, reply_markup=markup, **options)

    @staticmethod
    async def drop(message):
        try:
            await message.delete()
        except Exception:
            log.debug('old screen not deleted', exc_info=True)

    def banner(self, key):
        """Choose the common shop artwork, then the screen or home image."""
        folder = self.cfg.get('banners')
        if not folder:
            return None
        for name in ('store-front', key, 'home'):
            path = Path(folder) / ('%s.png' % name)
            if path.is_file():
                return path
        return None

    def flow_banner(self, value):
        match = re.fullmatch(r'/pocket-shop/v1/(banner|media)/([A-Za-z0-9_-]{1,64}\.(?:png|jpg|jpeg|webp))', value or '')
        if not match:
            return None
        group, filename = match.groups()
        if group == 'media':
            if not re.fullmatch(r'[a-f0-9]{64}\.(?:png|jpg|webp)', filename):
                return None
            folder = self.cfg.get('data')
            folder = Path(folder) / 'storefront' if folder else None
        else:
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,50}\.(?:png|jpg|jpeg|webp)', filename):
                return None
            folder = self.cfg.get('banners')
        path = Path(folder) / filename if folder else None
        return path if path and path.is_file() else None

    @staticmethod
    def flow_icon(value):
        if not value:
            return ''
        if value.isdigit():
            symbol = (next((pair[1] for pair in emoji.UI_ICONS.values() if pair[0] == value), None)
                      or next((b['emoji'] for b in emoji.BRAND_ICONS if b['id'] == value and b['emoji']), '⭐️'))
            return '<tg-emoji emoji-id="%s">%s</tg-emoji>' % (value, esc(symbol))
        return emoji.dress(esc(value))

    def notice(self, kind, fallback, order_id='', user_id=0):
        snapshot = flows.public(self.conn)
        graph = snapshot['graph']
        custom = graph.get('templates', {}).get(kind, '') if graph else ''
        if not custom:
            return fallback
        user = self.conn.execute('SELECT name FROM users WHERE id=?', (user_id,)).fetchone() if user_id else None
        name = user['name'] if user and user['name'] else ''
        text = esc(custom).replace('{order}', esc(str(order_id))).replace('{name}', esc(name))
        return text + '\n\n' + fallback

    async def show_screen(self, target, banner, text, markup=None, *, flow_key=None, flow_data=None):
        """A screen with a header picture above the text. Long texts (over Telegram's 1024 for a caption) stay plain messages."""
        data = flow_data or {}
        snapshot, node = {'published': None, 'graph': None}, _flow_screen.get()
        path_token = None
        if node and not flow_key:
            version = flows.parse_callback(getattr(target, 'data', '') or '')
            snapshot = flows.public(self.conn, _flow_version.get() or (version[0] if version else None))
            path = _flow_path.get()
            if path:
                path_token = await self.db(flows.remember_path, target.from_user.id, snapshot['published'], path, self.now(), _flow_choices.get())
        if flow_key:
            version = flows.parse_callback(getattr(target, 'data', '') or '')
            snapshot = flows.public(self.conn, _flow_version.get() or (version[0] if version else None))
            graph = snapshot['graph']
            selected = _flow_screen.get()
            raw = getattr(target, 'data', '') or getattr(target, 'text', '') or ''
            product_match = re.search(r'(?:^p:|^qty:|^qn:|buy_)([a-z0-9-]{2,32})', raw)
            section_match = re.match(r'^sec:([a-z0-9-]+)', raw)
            specific = next((n for n in graph['telegram']['nodes'] if n['data'].get('native') == flow_key
                             and ((product_match and n['data'].get('sku') == product_match.group(1)) or
                                  (section_match and n['data'].get('section') == section_match.group(1)))), None) if graph else None
            node = (selected if selected and selected['data'].get('native') == flow_key else
                    specific or next((n for n in graph['telegram']['nodes'] if n['data'].get('native') == flow_key), None)) if graph else None
            if node:
                path = _flow_path.get()
                path_token = await self.db(flows.remember_path, target.from_user.id, snapshot['published'], path, self.now(), _flow_choices.get()) if path else None
                def callback(button):
                    return 'fp:%s:%s' % (path_token, button) if path_token else flows.callback_data(snapshot['published'], node['id'], button)
                data = node['data']
                if data.get('text'):
                    name = getattr(target.from_user, 'first_name', None) or target.from_user.full_name
                    custom = esc(data['text']).replace('{name}', esc(name))
                    if flow_key in ('country', 'term'):
                        product = store.product(self.conn, youproxy.SKU)
                        matched = re.search(r'(?:isp:|country-)([A-Z]{3})', getattr(target, 'data', '') or '')
                        country_code = matched.group(1) if matched else (_flow_choices.get() or {}).get('country', '')
                        country = youproxy.COUNTRIES.get(country_code, '')
                        custom = (custom.replace('{week_price}', rub(youproxy.WEEK_PRICE_KOP))
                                  .replace('{month_price}', rub(product['price_kop']) if product else '')
                                  .replace('{country}', esc(country)))
                    text = custom + ('\n\n' + text if flow_key in ('product', 'quantity', 'checkout', 'order_result', 'rules') else '')
                buttons = data.get('buttons', [])
                if data.get('dynamic') in ('country', 'term') and markup:
                    configured = {button['id']: button for button in buttons}
                    available = {}
                    other_rows = []
                    for row in markup.inline_keyboard:
                        other = []
                        for original in row:
                            match = re.fullmatch(r'qn:proxy-isp:\d+:isp:([A-Z]{3})(?::(7|30))?(?:\|home)?',
                                                 original.callback_data or '')
                            if not match:
                                other.append(original)
                                continue
                            code, days = match.groups()
                            button_id = 'term-' + days if days else 'country-' + code
                            button = configured.get(button_id)
                            if not button:
                                continue
                            callback_id = 'term-' + code + '-' + days if days else button_id
                            label = button['label']
                            if days:
                                item = store.product(self.conn, youproxy.SKU)
                                label = label.replace('{price}', rub(youproxy.plan_price(item, int(days))))
                            icon = button.get('icon', '')
                            icon_id = emoji.icon_id(icon) if icon else None
                            if icon and not icon_id and not label.startswith(icon):
                                label = icon + ' ' + label
                            available[button_id] = original.model_copy(update={
                                'text': label,
                                'callback_data': callback(callback_id),
                                'icon_custom_emoji_id': icon_id if 'icon' in button else original.icon_custom_emoji_id,
                            })
                        if other:
                            other_rows.append(other)
                    ordered = [available[button['id']] for button in buttons if button['id'] in available]
                    width = 2 if data.get('dynamic') == 'country' else 1
                    dynamic_rows = [ordered[i:i + width] for i in range(0, len(ordered), width)] + other_rows
                    markup = InlineKeyboardMarkup(inline_keyboard=dynamic_rows)
                    buttons = [button for button in buttons if not (
                        button['id'].startswith('country-') or button['id'] in ('term-7', 'term-30'))]
                if buttons or data.get('managed') and not data.get('dynamic'):
                    rows = []
                    for button in buttons:
                        if button.get('id') == 'proxy':
                            item = store.product(self.conn, youproxy.SKU)
                            if not item or not item['active']:
                                continue
                        if button.get('section') and not any(section['key'] == button['section'] for section in store.grouped(self.conn)):
                            continue
                        if button.get('sku'):
                            product = store.product(self.conn, button['sku'])
                            if not product or not product['active'] or data.get('section') and product['section'] != data['section']:
                                continue
                        row = button.get('row')
                        label = button['label']
                        if button.get('sku'):
                            label = label.replace('{price}', rub(product['price_kop']))
                        item = (label, callback(button['id']),
                                'primary' if button.get('id') == 'proxy' else None, button.get('icon'))
                        if row is not None and rows and rows[-1][0] == row:
                            rows[-1][1].append(item)
                        else:
                            rows.append((row, [item]))
                    custom_markup = kb(*[row for _, row in rows])
                    if flow_key in ('home', 'catalog') or flow_key == 'section' and data.get('managed'):
                        markup = custom_markup
                    elif markup:
                        markup = InlineKeyboardMarkup(inline_keyboard=markup.inline_keyboard[:-1] + custom_markup.inline_keyboard + markup.inline_keyboard[-1:])
                    else:
                        markup = custom_markup
                if markup and data.get('controls'):
                    controls = {entry['id']: entry for entry in data['controls']}
                    docs = dict(seed.DOCS)
                    document_ids = {docs['Оферта']: 'offer', docs['Возврат и отмена']: 'refund',
                                    docs['Политика данных']: 'privacy', docs['Пользовательское соглашение']: 'agreement'}
                    rows = []
                    for row in markup.inline_keyboard:
                        changed = []
                        for original in row:
                            callback = original.callback_data or ''
                            quantity_change = re.fullmatch(r'qn:proxy-isp:(\d{1,2}):isp:([A-Z]{3}):(7|30)(?:\|home)?', callback)
                            if flow_key == 'quantity' and path_token and quantity_change:
                                callback = 'fp:%s:quantity-%s' % (path_token, quantity_change.group(1))
                                original = original.model_copy(update={'callback_data': callback})
                            label = original.text.strip()
                            ident, _, _ = self.flow_button_id(callback, node['id'], label)
                            if callback.startswith('paid:'):
                                ident = 'paid'
                            elif callback.startswith(('pay:',)):
                                ident = 'pay'
                            elif original.url and '/pocket-shop/v1/pay/' in original.url:
                                ident = 'pay' if flow_key == 'orders' else 'buy'
                            elif original.url in document_ids:
                                ident = document_ids[original.url]
                            elif callback.startswith(('b:', 'bn:', 'bb:', 'bbn:', 'bc:', 'bcn:', 'ib:')):
                                ident = 'buy'
                            elif label.endswith(('Назад', 'Категория', 'Каталог')):
                                ident = 'back'
                            elif callback == 'ref':
                                ident = 'referral'
                            control = controls.get(ident)
                            if not control:
                                changed.append(original)
                                continue
                            price = re.search(r'[0-9][0-9\s ,.]*₽', label)
                            count = re.search(r'\d+', label)
                            order = re.search(r'№([A-Za-z0-9_-]+)', label)
                            if '{price}' in control['label'] and not price:
                                changed.append(original)
                                continue
                            replacement = (control['label'].replace('{price}', price.group(0) if price else '')
                                           .replace('{count}', count.group(0) if count else '1')
                                           .replace('{order}', order.group(1) if order else ''))
                            icon = control.get('icon', '')
                            icon_id = emoji.icon_id(icon) if icon else None
                            if icon and not icon_id:
                                replacement = icon + ' ' + replacement
                            changed.append(original.model_copy(update={'text': replacement,
                                                                       'icon_custom_emoji_id': icon_id}))
                        rows.append(changed)
                    markup = InlineKeyboardMarkup(inline_keyboard=rows)
        parent = _flow_parent.get()
        if parent and markup and snapshot.get('published'):
            parent_node, version = parent
            back_callback = 'fp:%s:__back' % path_token if _flow_path.get() and path_token else flows.callback_data(version, parent_node, '__open')
            rows = []
            for row in markup.inline_keyboard:
                rows.append([
                    button.model_copy(update={'callback_data': back_callback, 'url': None})
                    if button.text.strip().endswith(('Назад', 'Категория', 'Каталог')) and button.callback_data else button
                    for button in row
                ])
            markup = InlineKeyboardMarkup(inline_keyboard=rows)
        if data.get('icon'):
            text = self.flow_icon(data['icon']) + ' ' + text
        path = self.flow_banner(data.get('banner')) or self.banner(banner)
        if path is None or len(text) > 1024:
            await self.show(target, text, markup, hide_preview=(banner == 'claude'))
            return await self.record_screen(target, flow_key, node, snapshot, markup)
        photo = self.banner_ids.get(path.name) or FSInputFile(path)
        sent = None
        if isinstance(target, CallbackQuery):
            message = target.message
            if getattr(message, 'photo', None):
                try:
                    sent = await message.edit_media(InputMediaPhoto(media=photo, caption=text), reply_markup=markup)
                except TelegramBadRequest as error:
                    if 'not modified' not in str(error):
                        sent = await self.resend(message, photo, text, markup)
            else:
                sent = await self.resend(message, photo, text, markup)
            await target.answer()
        else:
            sent = await target.answer_photo(photo, caption=text, reply_markup=markup)
        if getattr(sent, 'photo', None):
            self.banner_ids[path.name] = sent.photo[-1].file_id  # uploaded once, then sent by id
        await self.record_screen(target, flow_key, node, snapshot, markup)

    async def record_screen(self, target, flow_key, node, snapshot, markup):
        if not flow_key and not node:
            return
        node_id = node['id'] if node else 'telegram-' + flow_key
        revision = str(snapshot.get('published') or '')
        buttons = []
        button_map = {}
        if markup:
            for row in markup.inline_keyboard:
                for button in row:
                    callback = button.callback_data or button.url or ''
                    ident, country, term = self.flow_button_id(callback, node_id, button.text.strip())
                    if ident and len(buttons) < 40:
                        buttons.append({'id': ident, 'label': button.text[:80]})
                        if button.callback_data:
                            button_map[button.callback_data] = (ident, country, term)
        sku = node['data'].get('sku', '') if node else ''
        self.flow_views[target.from_user.id] = {'node': node_id, 'revision': revision, 'buttons': button_map,
                                                'until': self.now() + 1800}
        await self.track_view(target.from_user.id, 'screen_view', sku=sku, node=node_id, revision=revision, buttons=buttons)

    async def resend(self, message, photo, text, markup):
        await self.drop(message)
        return await message.answer_photo(photo, caption=text, reply_markup=markup)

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
        targets = store.order_targets(self.conn, order['id']) if store.is_renewal(order['source']) else []
        if targets:
            mode = ('Бот продлевает выбранные адреса у YouProxy.' if order['status'] in (store.PAID, store.TAKEN)
                    else 'Сроки прокси в личном кабинете.')
            if not store.isp_manages_order(self.conn, order):
                mode = 'Продли у поставщика, потом нажми «Продлено».'
            lines.append('Продление прокси: %d. %s\n%s' % (
                len(targets), mode, '\n'.join('№%d %s, до %s' % (
                    t['id'], texts.px_name(t), texts.date_time(t['ends_at'])) for t in targets[:15])))
        elif order['sku'] == youproxy.SKU and youproxy.country_of(order['source']):
            if order['status'] == store.DELIVERED:
                lines.append('Подключения доступны в «Моих прокси». Профили HTTP, SOCKS5 и ссылка Happ отправляются покупателю ботом.')
            elif order['status'] in (store.PAID, store.TAKEN):
                lines.append('Бот готовит прокси к выдаче. При задержке появится уведомление.')
        elif order['sku'] in seed.PROXY_KINDS:
            lines.append('Новых прокси: %d. Отправь %s в этой теме по одному, потом «Выдано». Подключения появятся у покупателя в «Мои прокси».'
                         % (order['qty'], 'файл профиля' if order['qty'] == 1 else '%d файлов профиля' % order['qty']))
        if order['bonus_kop']:
            lines.append('Бонусами: %s' % rub(order['bonus_kop']))
        if order['promo']:
            lines.append('Промокод: %s, скидка %s' % (esc(order['promo']), rub(order['discount_kop'])))
        elif order['discount_kop']:
            lines.append('Скидка постоянного клиента: %s' % rub(order['discount_kop']))
        referrer = self.conn.execute('SELECT referrer_id FROM users WHERE id=?', (order['user_id'],)).fetchone()
        if referrer and referrer[0]:
            lines.append('Пригласил: %s' % self.buyer_line(referrer[0]))
        if order['source']:
            lines.append('Откуда: %s' % esc(order['source']))
        if order['late']:
            lines.append('Оплата пришла после закрытия заказа.')
        if order['note']:
            lines.append(esc(order['note']))
        return '\n'.join(lines)

    def card_buttons(self, order):
        oid, status = order['id'], order['status']
        done = 'Продлено' if store.is_renewal(order['source']) else 'Выдано'
        auto_isp = order['sku'] == youproxy.SKU and (youproxy.country_of(order['source']) or store.isp_manages_order(self.conn, order))
        if (order['sku'] == seed.WINDOWS_PRO_SKU or auto_isp) and status in (store.PAID, store.TAKEN):
            return kb([('Возврат', 'a:ref:' + oid)])
        if status == store.PAID:
            return kb([('Взять в работу', 'a:take:' + oid), (done, 'a:done:' + oid, 'success')], [('Возврат', 'a:ref:' + oid)])
        if status == store.TAKEN:
            return kb([(done, 'a:done:' + oid, 'success'), ('Возврат', 'a:ref:' + oid)])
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
            elif order['sku'] == youproxy.SKU and youproxy.country_of(order['source']) and order['status'] in (store.PAID, store.DELIVERED):
                if order['status'] == store.DELIVERED:
                    what = '✅ ISP-прокси по заказу %s выданы.' % order['id']
                elif youproxy.plan_of(order['source']):
                    what = '💰 Оплачен заказ %s. Бот запрашивает адреса у YouProxy.' % order['id']
                else:
                    what = '💰 Оплачен заказ %s. Бот выдаст прокси из резерва. Если адресов не хватит, пополни склад.' % order['id']
            elif store.is_renewal(order['source']) and store.isp_manages_order(self.conn, order) and order['status'] in (store.PAID, store.DELIVERED):
                what = ('✅ Прокси по заказу %s продлены.' if order['status'] == store.DELIVERED
                        else '💰 Оплачено продление %s. Бот обновляет срок в YouProxy.') % order['id']
            else:
                what = ('🔎 Нужно проверить перевод по заказу %s.' if order['status'] == store.REVIEW else '💰 Оплачен заказ %s.') % order['id']
                what += ' Ответь покупателю в этой теме, когда возьмёшься.'
            await self.note_in_topic(ticket, '%s %s' % (what, self.team_mentions()))
            await self.refresh_ticket(ticket)

    async def safe_card(self, order):
        """The payment is already recorded; if the card cannot be sent now, the background pass sends it later."""
        if store.isp_paused(self.conn, order['user_id']):
            return
        try:
            await self.post_card(order)
        except Exception:
            log.exception('card for order %s', order['id'])

    async def edit_card(self, order):
        """The card in the owner's topic shows the latest state, for example the data the buyer just sent."""
        if not order['card_msg'] or store.isp_paused(self.conn, order['user_id']):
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
        order = await self.db(store.order, order['id'])
        if not order or order['status'] not in (store.PAID, store.TAKEN) or store.isp_paused(self.conn, order['user_id']):
            return
        if not await self.db(store.delivery_ready, order['id'], self.now()):
            await self.tell(order['user_id'], self.notice('stock_wait', '📦 Оплата получена. Для выдачи требуется пополнение. Сообщим, когда заказ будет готов.', order['id'], order['user_id']),
                            key='stock-wait:' + order['id'])
            return
        if order['sku'] == youproxy.SKU and (youproxy.country_of(order['source']) or store.isp_manages_order(self.conn, order)):
            await self.issue_isp(order)
            return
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
        if await self.tell_proxy_paid(order):
            return
        product = store.product(self.conn, order['sku'])
        ask = product['ask'] if product else ''
        await self.tell(order['user_id'], self.notice('paid', texts.paid(order, product['delivery'] if product else '', ask), order['id'], order['user_id']),
                        kb([('Отправить данные', 'ans:' + order['id'], 'primary')]) if ask else None, key='paid:' + order['id'])

    async def retry_activations(self):
        for order in await self.db(store.pending_activations):
            await self.tell_paid(order)

    async def retry_shortages(self):
        def waiting(conn):
            return conn.execute("SELECT o.* FROM orders o JOIN shop_stock_holds h ON h.order_id=o.id "
                                "WHERE h.state='shortage' AND o.status IN (?,?) ORDER BY o.paid_at LIMIT 100",
                                (store.PAID, store.TAKEN)).fetchall()
        for order in await self.db(waiting):
            stock = await self.db(inventory.info, order['sku'], self.now())
            if stock['available'] is None or stock['available'] >= order['qty']:
                await self.tell_paid(order)

    async def announce(self, outcome):
        order, kind = outcome.order, outcome.kind
        if order is not None and store.isp_paused(self.conn, order['user_id']):
            return
        if kind == 'paid':
            await self.safe_card(order)
            await self.tell_paid(order)
        elif kind == 'review':
            await self.safe_card(order)
            await self.tell(order['user_id'], '🔎 Платёж по заказу %s получен. Проверим его и ответим здесь.' % order['id'],
                            key='review:' + order['id'])
        elif kind in ('duplicate', 'disputed'):
            await self.to_buyer(order['user_id'], '⚠️ Внимание, заказ %s.\n%s' % (order['id'], esc(order['note'] or 'Спор по оплате.')),
                                self.card_buttons(order), subject='Заказ ' + order['id'], reply_to=order['card_msg'])
        elif kind == 'failed' and order['status'] in (store.PENDING, store.EXPIRED):
            await self.tell(order['user_id'], '❌ Платёж по заказу %s не прошёл. Можно попробовать снова.' % order['id'],
                            kb([self.checkout_open_button('Попробовать снова', order['sku'], order['source'], order['qty'])]),
                            key='failed:%s:%d' % (order['id'], self.now() // 3600))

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
                await self.tell_bonuses()
                await self.retry_isp()
                await self.retry_shortages()
                await self.flush_due()
                await self.retry_activations()
                await self.nudge_waiting()
                await self.remind_proxies()
                await self.backup_if_due(now)
                if tick % 60 == 0:
                    await self.clean_topics()
                    await self.db(store.purge_unpaid, now)
                    await self.db(outbox.purge, now)
                    await self.db(assistant.purge, now, self.cfg['topic_keep_days'])
                if tick % 1440 == 0:
                    await self.db(self.purge_navigation, now)
                if tick % 60 == 0:
                    await self.db(flows.purge_paths, now)
                if tick % 10 == 0:
                    for row in await asyncio.to_thread(store.due_renewals, self.conn, now):
                        await self.remind(row)
                    for order in await asyncio.to_thread(store.overdue, self.conn, now, self.cfg['overdue_minutes']):
                        rem_key = 'overdue-reminded:' + order['id']
                        if (order['id'] not in self.reminded and not tickets.kv_get(self.conn, rem_key)
                                and not store.isp_paused(self.conn, order['user_id'])
                                and not store.isp_manages_order(self.conn, order)):
                            ticket = tickets.current(self.conn, order['user_id'])
                            await self.to_buyer(order['user_id'], 'Не выдан дольше %d минут: заказ %s.\n%s' % (
                                self.cfg['overdue_minutes'], order['id'], self.team_mentions(ticket)), self.card_buttons(order),
                                subject='Заказ ' + order['id'], reply_to=order['card_msg'])
                            self.reminded.add(order['id'])
                            await self.db(tickets.kv_set, rem_key, now)
                    for order in await asyncio.to_thread(store.abandoned_pending, self.conn, now):
                        if store.isp_paused(self.conn, order['user_id']):
                            continue
                        markup = kb([('Открыть товар', 'p:%s:' % order['sku'], 'primary', '🛍')]).model_dump_json(exclude_none=True)
                        await self.db(outbox.add, 'nudge-pay:' + order['id'], 'broadcast',
                                      {'chat': order['user_id'], 'text': texts.abandoned_order(order), 'markup': markup}, now)
                    for sku in await asyncio.to_thread(store.waitlist_skus, self.conn):
                        def _drain(c, s=sku, t=now):
                            with db.tx(c):
                                return inventory.notify_waitlist(c, s, t)
                        await asyncio.to_thread(_drain, self.conn)
            except Exception:
                log.exception('background')

    async def tell_bonuses(self):
        for row in await self.db(store.unnotified_bonuses):
            msg = texts.cashback_earned(row['delta_kop']) if row['kind'] == 'cashback' else texts.bonus_earned(row['delta_kop'])
            await self.tell(row['user_id'], msg, key='bonus:%d' % row['id'])
            await self.db(store.mark_notified, row['id'])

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
        await self.tell(row['user_id'], self.notice('proxy_renewal', texts.renewal(row, end), row['id'], row['user_id']), kb([self.checkout_open_button('Продлить за %s' % rub(product['price_kop']), row['sku'])]),
                        key='renew:' + row['id'])
        store.mark_renew_sent(self.conn, row['id'])

    # ----- handlers -----
    def _register(self):
        r = self.router
        private = F.chat.type == 'private'
        r.message.outer_middleware(self.gate_message)
        r.callback_query.outer_middleware(self.gate_callback)
        r.message.register(self.on_start, CommandStart(), private)
        r.message.register(self.on_catalog_command, Command('catalog', 'menu'), private)
        r.message.register(self.on_help_command, Command('help'), private)
        r.message.register(self.on_support_message, Command('support'), private)
        r.message.register(self.on_admin_command, Command('admin', 'open', 'stats', 'price', 'hide', 'show', 'add', 'testpay', 'paid', 'pending', 'promo'))
        r.message.register(self.on_tickets_command, Command('tickets'))
        r.message.register(self.on_inbox_command, Command('inbox'), private)
        r.message.register(self.on_old_button, F.text.in_(OLD_BUTTONS), private)
        r.callback_query.register(self.on_catalog, F.data == 'cat')
        r.callback_query.register(self.on_ask_other, F.data == 'ask-other')
        r.callback_query.register(self.on_home, F.data.in_({'home', 'proxy-news'}))
        r.callback_query.register(self.on_support, F.data.in_({'sup', 'sup:home'}))
        r.callback_query.register(self.on_support_quick, F.data.in_({'sup:order', 'sup:proxy', 'sup:pocket'}))
        r.callback_query.register(self.on_orders, F.data.in_({'orders', 'orders:home'}))
        r.callback_query.register(self.on_info, F.data == 'info')
        r.callback_query.register(self.on_profile, F.data == 'prof')
        r.callback_query.register(self.on_balance, F.data == 'bal')
        r.callback_query.register(self.on_partner, F.data == 'partner')
        r.callback_query.register(self.on_partner_apply, F.data == 'partner:apply')
        r.callback_query.register(self.on_waitlist, F.data.startswith('wl:'))
        r.callback_query.register(self.on_receipt_settings, F.data == 'receipt-email')
        r.callback_query.register(self.on_checkout_open, F.data.startswith('rco:'))
        r.callback_query.register(self.on_receipt_edit, F.data.startswith('rem:'))
        r.callback_query.register(self.on_receipt_cancel, F.data == 'receipt-cancel')
        r.callback_query.register(self.on_receipt_delete, F.data == 'receipt-delete')
        r.callback_query.register(self.on_referral, F.data == 'ref')
        r.callback_query.register(self.on_promo, F.data == 'promo')
        r.callback_query.register(self.on_proxies, (F.data == 'pxs') | F.data.startswith('pxs:'))
        r.callback_query.register(self.on_subscription, F.data == 'subscription:check')
        r.callback_query.register(self.on_terms, F.data.in_({'terms:yes', 'terms:no', 'terms:show'}))
        r.callback_query.register(self.on_flow_button, F.data.startswith(('fg:', 'fp:')))
        r.message.register(self.on_proxy_command, Command('pxadd', 'pxfile', 'pxend', 'pxlist', 'pxclose', 'extra'))
        r.message.register(self.on_shop_command, Command('shop'), private)
        r.message.register(self.on_isp_import, Command('ispimport'), private)
        r.message.register(self.on_isp_attach, Command('ispattach'), private)
        r.message.register(self.on_isp_resolve, Command('ispresolve'), private)
        r.message.register(self.on_isp_launch, Command('isplaunch'), private)
        r.callback_query.register(self.on_news_confirm, F.data.startswith('news:'))
        r.callback_query.register(self.on_isp_bonus, F.data.startswith('ib:'))
        for prefix, handler in (('sec:', self.on_section), ('p:', self.on_product), ('ans:', self.on_answer), ('b:', self.on_buy), ('bn:', self.on_buy), ('bb:', self.on_bonus_buy), ('bbn:', self.on_bonus_buy), ('bc:', self.on_bonus_buy), ('bcn:', self.on_bonus_buy),
                                ('qty:', self.on_qty), ('qn:', self.on_qty_number), ('qc:', self.on_qty_custom),
                                ('pay:', self.on_pay), ('paid:', self.on_paid), ('a:', self.on_admin_action), ('tk:', self.on_ticket_action),
                                ('ow:', self.on_owner_button), ('sh:', self.on_shop_button), ('px:', self.on_proxy)):
            r.callback_query.register(handler, F.data.startswith(prefix))
        r.message.register(self.on_topic_service_message, F.chat.id == self.cfg['support_chat'],
                           F.forum_topic_edited | F.forum_topic_closed | F.forum_topic_reopened)
        r.message.register(self.on_owner_reply, F.chat.id == self.cfg['support_chat'])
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
        token = ''
        if payload.startswith('site_'):
            token = payload[5:]
        elif payload.startswith('buy_'):
            token = payload.partition('__')[2]
        token = token if re.fullmatch(r'[A-Za-z0-9_-]{1,20}', token) else ''
        await self.track_view(message.from_user.id, 'visit', token=token)
        await self.drop_keyboard(message)
        if payload.startswith('report_'):
            return await self.claim_support_report(message, payload[7:])
        if payload.startswith('r_') and payload[2:].isdigit():
            await self.db(store.set_referrer, message.from_user.id, int(payload[2:]), self.now())
        if payload.startswith('support'):
            return await self.open_support(message, 'Из Pocket Windows')
        if payload.startswith('ask'):
            self.expect(message.from_user.id, 'question', 'Вопрос с сайта: другая подписка на нейросеть')
            return await message.answer(texts.ask_other())
        if not await self.allow_shop(message):
            return
        if payload.startswith('checkout_'):
            sku = payload[len('checkout_'):]
            if re.fullmatch(r'[a-z0-9-]{1,32}', sku) and store.product(self.conn, sku):
                return await self.show_product(message, sku, '')
        if payload.startswith('buy_'):
            sku, _, source = payload[4:].partition('__')
            source = re.sub(r'[^A-Za-z0-9_-]', '', source)[:20]
            if store.product(self.conn, sku):
                return await self.show_product(message, sku, source)
        targets = {'flow_profile': self.on_profile, 'flow_support': self.on_support,
                   'flow_orders': self.on_orders, 'flow_proxies': self.on_proxies}
        if payload in targets:
            return await targets[payload](message)
        snapshot = flows.public(self.conn)
        if snapshot['graph']:
            flow = snapshot['graph']['telegram']
            entry = next((node for node in flow['nodes'] if node['type'] == 'entry'), None)
            node = flows.resolve(snapshot['graph'], 'telegram', entry['id'], {'lookup': self.flow_lookup}) if entry else None
            if node and (node['type'] == 'screen' and not node['data'].get('native')
                         or node['data'].get('native') in ('catalog', 'profile', 'support', 'orders', 'proxies')
                         or node['type'] == 'action'):
                return await self.show_flow_node(message, snapshot, node)
        await self.show_home(message)

    def flow_lookup(self, data):
        item = store.product(self.conn, data['sku'])
        if data['field'] == 'category':
            return item['section'] if item else ''
        if not item or not item['active']:
            return 'false'
        available = inventory.info(self.conn, item['sku'], self.now())['available']
        return 'true' if available is None or available > 0 else 'false'

    async def on_flow_button(self, call):
        path = None
        choices = {}
        if call.data.startswith('fp:'):
            parts = call.data.split(':', 2)
            saved = await self.db(flows.read_path, parts[1], call.from_user.id, self.now()) if len(parts) == 3 else None
            if not saved:
                return await call.answer('Экран устарел. Открой магазин заново.', show_alert=True)
            path = saved['path']
            choices = saved.get('choices', {})
            parsed = (saved['version'], path[-1], parts[2])
        else:
            parsed = flows.parse_callback(call.data)
        if not parsed:
            return await call.answer('Открой магазин заново.', show_alert=True)
        version, source, button = parsed
        path = path or [source]
        term = re.fullmatch(r'term-([A-Z]{3})-(7|30)', button)
        choice = re.fullmatch(r'country-([A-Z]{3})', button)
        quantity = re.fullmatch(r'quantity-(\d{1,2})', button)
        if choice:
            choices = {'country': choice.group(1)}
        elif term:
            choices.update(country=term.group(1), term=term.group(2))
        handle = 'term-' + term.group(2) if term else button
        await self.track_view(call.from_user.id, 'node', node=source, revision=str(version))
        snapshot = flows.public(self.conn, version)
        graph = snapshot['graph']
        source_node = next((item for item in graph['telegram']['nodes'] if item['id'] == source), None) if graph else None
        if (quantity and source_node and source_node['data'].get('native') == 'quantity' and
                choices.get('country') and choices.get('term') and 1 <= int(quantity.group(1)) <= store.MAX_QTY):
            route = 'isp:' + choices['country'] + ':' + choices['term']
            path_token, screen_token = _flow_path.set(path), _flow_screen.set(source_node)
            version_token, choices_token = _flow_version.set(version), _flow_choices.set(choices)
            parent_token = _flow_parent.set((path[-2], version) if len(path) > 1 else None)
            try:
                await self.track_view(call.from_user.id, 'quantity', sku=youproxy.SKU)
                return await self.show_product(call, youproxy.SKU, route, qty=int(quantity.group(1)))
            finally:
                _flow_path.reset(path_token)
                _flow_screen.reset(screen_token)
                _flow_version.reset(version_token)
                _flow_choices.reset(choices_token)
                _flow_parent.reset(parent_token)
        if button == '__back':
            path = path[:-1]
            if not path:
                return await self.show_home(call)
        node = (flows.resolve(graph, 'telegram', path[-1], {'lookup': self.flow_lookup}) if button in ('__open', '__back') else
                flows.next_node(graph, 'telegram', source, handle, {'choice': button, 'lookup': self.flow_lookup})) if graph else None
        if not node:
            return await self.show_home(call)
        native = node['data'].get('native')
        if button not in ('__open', '__back'):
            path = path + [node['id']]
        if len(path) > 30:
            return await call.answer('Слишком длинный путь. Открой магазин заново.', show_alert=True)
        if choice and native == 'term' or term and native == 'quantity':
            route = 'isp:' + (choice.group(1) if choice else term.group(1) + ':' + term.group(2))
            path_token, screen_token = _flow_path.set(path), _flow_screen.set(node)
            version_token = _flow_version.set(version)
            choices_token = _flow_choices.set(choices)
            parent_token = _flow_parent.set((path[-2], version) if len(path) > 1 else None)
            try:
                return await self.show_product(call, youproxy.SKU, route)
            finally:
                _flow_path.reset(path_token)
                _flow_screen.reset(screen_token)
                _flow_version.reset(version_token)
                _flow_choices.reset(choices_token)
                _flow_parent.reset(parent_token)
        await self.show_flow_node(call, snapshot, node, parent=path[-2] if len(path) > 1 else None, path=path, choices=choices)

    async def show_flow_node(self, target, snapshot, node, parent=None, path=None, choices=None):
        data = node['data']
        kind = data.get('native') if node['type'] == 'screen' else data.get('action')
        handlers = {'home': self.show_home, 'catalog': self.show_catalog, 'profile': self.on_profile,
                    'support': self.on_support, 'orders': self.on_orders, 'proxies': self.on_proxies}
        token = _flow_screen.set(node)
        parent_token = _flow_parent.set((parent, snapshot['published']) if parent else None)
        path_context = _flow_path.set(path)
        version_context = _flow_version.set(snapshot['published'])
        choices_context = _flow_choices.set(choices)
        try:
            if kind in handlers:
                return await handlers[kind](target)
            if kind == 'term' and choices and choices.get('country'):
                return await self.show_product(target, youproxy.SKU, 'isp:' + choices['country'])
            if kind == 'quantity' and choices and choices.get('country') and choices.get('term'):
                return await self.show_product(target, youproxy.SKU, 'isp:' + choices['country'] + ':' + choices['term'])
            if kind in ('country', 'term'):
                return await self.show_product(target, youproxy.SKU, '')
            if kind == 'rules':
                return await self.on_info(target)
            if kind == 'order_result':
                return await self.on_orders(target)
            if kind == 'section' and data.get('section'):
                return await self.show_section(target, data['section'])
            if kind in ('product', 'quantity', 'checkout') and data.get('sku'):
                return await self.show_product(target, data['sku'], '')
        finally:
            _flow_screen.reset(token)
            _flow_parent.reset(parent_token)
            _flow_path.reset(path_context)
            _flow_version.reset(version_context)
            _flow_choices.reset(choices_context)
        if node['type'] != 'screen' or kind:
            return await self.show_home(target)
        name = getattr(target.from_user, 'first_name', None) or target.from_user.full_name
        text = esc(data.get('text') or data.get('title') or 'Магазин').replace('{name}', esc(name))
        path_token = await self.db(flows.remember_path, target.from_user.id, snapshot['published'], path, self.now(), choices) if path else None
        grouped = []
        for button in data.get('buttons', []):
            item = (button['label'], ('fp:%s:%s' % (path_token, button['id'])) if path_token else flows.callback_data(snapshot['published'], node['id'], button['id']),
                    None, button.get('icon'))
            row = button.get('row')
            if row is not None and grouped and grouped[-1][0] == row:
                grouped[-1][1].append(item)
            else:
                grouped.append((row, [item]))
        rows = [items for _, items in grouped]
        if parent:
            back = 'fp:%s:__back' % path_token if path_token else flows.callback_data(snapshot['published'], parent, '__open')
            rows.append([('Назад', back, None, '⬅️')])
        elif not rows:
            rows.append([('Главное меню', 'home', None, '⬅️')])
        token = _flow_screen.set(node)
        path_context = _flow_path.set(path)
        version_context = _flow_version.set(snapshot['published'])
        choices_context = _flow_choices.set(choices)
        try:
            await self.show_screen(target, 'home', text, kb(*rows), flow_data=data)
        finally:
            _flow_screen.reset(token)
            _flow_path.reset(path_context)
            _flow_version.reset(version_context)
            _flow_choices.reset(choices_context)

    async def open_support(self, message, subject):
        """A link "Тех. поддержка" (from the program): the ticket and its topic exist at once, the buyer only has to write what happened."""
        user, now = message.from_user, self.now()
        ticket, kind = await self.db(tickets.for_message, user.id, subject, now)
        await self.send_out('open:%d:%d:%d' % (user.id, ticket['id'], now // 600), 'topic_note',
                            {'ticket': ticket['id'], 'reopen': kind == 'reopened', 'text': '📲 Покупатель открыл обращение (%s) и сейчас напишет.' % esc(subject)})
        await message.answer(texts.support_opened(ticket, kind))
    async def show_home(self, target):
        name = (target.from_user.first_name if getattr(target.from_user, 'first_name', None) else target.from_user.full_name)
        isp = store.product(self.conn, youproxy.SKU)
        premium = bool(isp and isp['active'] and self.cfg.get('youproxy_api_key'))
        price = 'от ' + rub(youproxy.WEEK_PRICE_KOP) if premium else ''
        await self.show_screen(target, 'home', texts.home(name, price), kb(
            [('Каталог товаров', 'cat', 'primary', '🛍')],
            [('Профиль', 'prof', None, '👤'), ('Баланс', 'bal', None, '💰')],
            [('Информация', 'info', None, 'ℹ️'), ('Поддержка', 'sup:home', None, '💬')],
            [('Стать партнёром', 'partner', None, '🤝')]), flow_key='home')

    async def on_home(self, call: CallbackQuery):
        await self.show_home(call)

    async def on_subscription(self, call: CallbackQuery):
        await self.show_home(call)

    async def show_catalog(self, target):
        await self.track_view(target.from_user.id, 'catalog')
        sections = store.grouped(self.conn)
        rows, row = [], []
        for info in sections:
            isp = next((item for item in info['items'] if item['sku'] == youproxy.SKU), None) if info['key'] == 'proxy' else None
            if isp:
                if row:
                    rows.append(row)
                    row = []
                price = 'от ' + rub(youproxy.WEEK_PRICE_KOP) if self.cfg.get('youproxy_api_key') else rub(isp['price_kop'])
                rows.append([('ISP-прокси %s' % price, 'p:proxy-isp:', 'primary', '🌐')])
                continue
            row.append((info['title'], 'sec:' + info['key'], None, info['logo'] or info['emoji']))
            if len(row) == 2 or info is sections[-1]:
                rows.append(row)
                row = []
        await self.show_screen(target, 'catalog', texts.catalog_text(),
                               kb(*rows, [('Другой тариф под заказ', 'ask-other', None, '➕')], [('Главное меню', 'home', None, '⬅️')]),
                               flow_key='catalog')

    async def on_ask_other(self, call: CallbackQuery):
        self.expect(call.from_user.id, 'question', 'Запрос из каталога: другая подписка на нейросеть')
        await self.show_screen(call, 'support', texts.ask_other(), kb([('Назад', 'cat', None, '⬅️')]))

    async def on_balance(self, call: CallbackQuery):
        uid = call.from_user.id
        bal = await self.db(store.balance, uid)
        history = await self.db(store.ledger_recent, uid, 5)
        await self.show_screen(call, 'profile', texts.balance_text(bal, history), kb(
            [('Потратить в каталоге', 'cat', 'primary', '🛍')],
            [('Реферальная программа', 'ref', None, '⭐️'), ('Стать партнёром', 'partner', None, '🤝')],
            [('Меню', 'home', None, '🏠')]))

    async def on_partner(self, call: CallbackQuery):
        await self.show_screen(call, 'referral', texts.partner_text(), kb(
            [('Подать заявку', 'partner:apply', 'primary', '✍️')],
            [('Моя реферальная ссылка', 'ref', None, '🔗')],
            [('Меню', 'home', None, '🏠')]))

    async def on_partner_apply(self, call: CallbackQuery):
        self.expect(call.from_user.id, 'question', 'Заявка в партнёры FactChain Store')
        await self.show_screen(call, 'support', texts.partner_apply_prompt(), kb([('Назад', 'partner', None, '⬅️')]))

    async def on_waitlist(self, call: CallbackQuery):
        sku = call.data.split(':', 1)[1]
        item = store.product(self.conn, sku)
        sec = self.conn.execute('SELECT active FROM sections WHERE key=?', (item['section'],)).fetchone() if item else None
        if not item or not item['active'] or item['section'] == store.HIDDEN or (sec is not None and not sec['active']):
            return await call.answer('Товар недоступен.', show_alert=True)
        stock = await self.db(inventory.info, sku, self.now())
        if stock['mode'] != 'tracked' or (stock['available'] or 0) > 0:
            return await self.show_product(call, sku, '')
        added = await self.db(store.waitlist_add, sku, call.from_user.id, self.now())
        if not added:
            return await call.answer('Ты уже в списке ожидания.')
        await self.show_product(call, sku, '')

    async def on_profile(self, call: CallbackQuery):
        user = call.from_user
        info = await self.db(store.profile, user.id, self.now())
        await self.show_screen(call, 'profile', texts.profile_text(user.full_name, user.id, info), kb(
            [('Мои прокси', 'pxs', None, '🔒'), ('Мои заказы', 'orders', None, '📦')],
            [('Промокод', 'promo', None, '🏷'), ('Реферальная программа', 'ref', None, '⭐️')],
            [('Email для чеков', 'receipt-email', None, '✉️')],
            [('Назад', 'home', None, '⬅️')]), flow_key='profile')

    async def on_receipt_settings(self, target):
        address = await self.db(store.receipt_email, target.from_user.id)
        text = '✉️ <b>Email для чеков</b>\n\n' + ('Чеки по новым заказам будут приходить на <code>%s</code>.' % esc(address) if address else 'Укажи email, чтобы получать чеки за заказы.')
        buttons = [[('Изменить email' if address else 'Указать email', 'rem:0::', None, '✉️')]]
        if address:
            buttons.append([('Удалить email', 'receipt-delete')])
        await self.show_screen(target, 'profile', text, kb(*buttons, [('Назад', 'prof', None, '⬅️')]))

    async def on_checkout_open(self, call):
        parts = call.data.split(':', 3)
        if len(parts) != 4 or not parts[1].isascii() or not parts[1].isdigit() or not 1 <= int(parts[1]) <= store.MAX_QTY:
            return await call.answer('Открой услугу заново.', show_alert=True)
        _, qty, sku, source = parts
        return await self.show_receipt_checkout(call, sku, source, int(qty))

    async def on_receipt_edit(self, call):
        parts = call.data.split(':', 3)
        if len(parts) != 4 or not parts[1].isascii() or not parts[1].isdigit():
            return await call.answer('Открой услугу заново.', show_alert=True)
        qty, sku, source = int(parts[1]), parts[2], parts[3]
        if qty and (qty > store.MAX_QTY or not store.product(self.conn, sku)):
            return await call.answer('Открой услугу заново.', show_alert=True)
        order_id = None
        if qty:
            order_id, _ = store.checkout_receipt(self.conn, call.from_user.id, sku, source, self.now(), qty)
        self.expect(call.from_user.id, 'receipt_email')
        self.context[call.from_user.id].update({'sku': sku, 'source': source, 'qty': qty, 'receipt_order': order_id})
        await self.show_screen(call, 'profile', '✉️ Пришли email для получения чеков одним сообщением.', kb([('Отмена', 'receipt-cancel')]))

    async def receipt_return(self, target, ctx):
        sku, qty, source = ctx['sku'], ctx['qty'], ctx['source']
        if not qty:
            return await self.on_receipt_settings(target)
        if store.is_renewal(source):
            return await self.show_receipt_checkout(target, sku, source, qty)
        if sku in seed.PROXY_KINDS and sku != youproxy.SKU:
            return await self.show_qty_sum(target, sku, qty, source)
        return await self.show_product(target, sku, source, qty)

    async def on_receipt_cancel(self, call):
        ctx = self.context.get(call.from_user.id)
        if not ctx or ctx['kind'] != 'receipt_email':
            return await self.on_receipt_settings(call)
        self.context.pop(call.from_user.id, None)
        await self.receipt_return(call, ctx)

    async def on_receipt_delete(self, call):
        await self.db(store.set_receipt_email, call.from_user.id, None)
        await self.on_receipt_settings(call)

    async def receipt_input(self, message, ctx):
        address = normalize_receipt_email(message.text) if message.text else None
        if not address:
            return await message.answer('Не удалось распознать email. Проверь адрес и пришли его ещё раз.', reply_markup=kb([('Отмена', 'receipt-cancel')]))
        saved = await self.db(store.set_receipt_email, message.from_user.id, address, order_id=ctx['receipt_order'])
        self.context.pop(message.from_user.id, None)
        if not saved:
            return await message.answer('Счёт уже открыт или заказ изменился. Адрес для новых заказов можно задать в профиле.',
                                        reply_markup=kb([('Email для чеков', 'receipt-email')]))
        await self.receipt_return(message, ctx)

    async def show_receipt_checkout(self, target, sku, source, qty):
        item = store.product(self.conn, sku)
        if not item or not item['active']:
            return await self.show(target, 'Эта услуга сейчас недоступна.', kb([('Назад', 'cat')]))
        details = checkout_terms.quote(self.conn, item, target.from_user.id, source, qty, self.now())
        if not details:
            return await self.show(target, 'Заказ недоступен. Открой услугу заново.', kb([('Каталог', 'cat')]))
        qty, amount = details
        receipt_text, receipt_row = self.receipt_options(target.from_user.id, sku, source, qty) if amount else ('', [])
        text = '<b>%s</b>\n\nК оплате <b>%s</b>%s' % (esc(item['title']), rub(amount), receipt_text)
        if amount:
            buy = self.buy_button('Оплатить', sku, target.from_user.id, source, qty)
        else:
            prefix = 'bc' if sku == 'claude-pro' else 'bb'
            callback = '%sn:%d:%s:%s' % (prefix, qty, sku, source) if qty > 1 else '%s:%s:%s' % (prefix, sku, source)
            buy = ('Оплатить бонусами', callback, 'success', '⭐️')
        await self.show_screen(target, item['section'], text, kb([buy], receipt_row, [('Назад', 'pxs')]), flow_key='checkout')

    async def on_promo(self, call: CallbackQuery):
        self.expect(call.from_user.id, 'promo')
        await self.show_screen(call, 'profile', texts.promo_ask(), kb([('Назад', 'prof', None, '⬅️')]))

    async def promo_input(self, message):
        """The text after the Промокод button: the code is applied to the buyer's next purchase or the reason why not is told."""
        self.context.pop(message.from_user.id, None)
        await self.register_user(message.from_user)
        row, problem = await self.db(store.apply_promo, message.from_user.id, message.text.strip()[:64], self.now())
        if problem:
            return await message.answer('❌ ' + problem, reply_markup=kb([('Ввести другой', 'promo', None, '🏷'), ('Профиль', 'prof', None, '👤')]))
        await message.answer(texts.promo_applied(row['code'], row['percent']), reply_markup=kb([('Каталог', 'cat', None, '🛍')]))

    def ref_link(self, user_id):
        return 'https://t.me/%s?start=r_%d' % (self.cfg['bot_username'], user_id)

    async def on_referral(self, call: CallbackQuery):
        link = self.ref_link(call.from_user.id)
        stats = await self.db(store.ref_stats, call.from_user.id)
        share = 'https://t.me/share/url?url=%s&text=%s' % (quote(link, safe=''), quote('ISP-прокси и сопровождение онлайн-сервисов', safe=''))
        await self.show_screen(call, 'referral', texts.referral_text(stats, link), kb(
            [('Поделиться ссылкой', share, None, '🔗')], [('Назад', 'prof', None, '⬅️')]))

    async def on_orders(self, call: CallbackQuery):
        rows = store.user_orders(self.conn, call.from_user.id, 10)
        pending = [row for row in rows if row['status'] == store.PENDING and row['expires_at'] > self.now()
                   and (self.providers or row['sku'] == youproxy.SKU and youproxy.country_of(row['source']))]
        payments = [[self.checkout_open_button('Оплатить заказ №%s' % row['id'], row['sku'], row['source'], row['qty'])
                     if self.providers else ('Оплатить заказ №%s' % row['id'], 'pay:' + row['id'], 'success', '💳')] for row in pending]
        shown = [row for row in rows if row['status'] != store.PENDING or row in pending]
        back = 'home' if getattr(call, 'data', '') == 'orders:home' else 'prof'
        await self.show_screen(call, 'profile', texts.my_orders(shown), kb(*payments, [('Назад', back, None, '⬅️')]), flow_key='orders')

    async def on_info(self, call: CallbackQuery):
        docs = dict(seed.DOCS)
        await self.show_screen(call, 'support', texts.help_short(), kb(
            [('Оферта', docs['Оферта'], None, '📝'), ('Возврат', docs['Возврат и отмена'], None, '💸')],
            [('Политика данных', docs['Политика данных'], None, '🔒'), ('Соглашение', docs['Пользовательское соглашение'], None, '📄')],
            [('Назад', 'home', None, '⬅️')]), flow_key='rules')

    async def on_old_button(self, message: Message):
        """A phone still shows the bottom menu of an earlier version: take it away and show the menu instead of opening a ticket."""
        await self.drop_keyboard(message)
        if not await self.allow_shop(message):
            return
        await self.show_home(message)

    def support_markup(self):
        return kb(
            [('📦 Где мой заказ?', 'sup:order'), ('🌐 Проблема с прокси', 'sup:proxy')],
            [('💻 Не запускается Pocket', 'sup:pocket')],
            [('Назад', 'home', None, '⬅️')],
        )

    async def on_support(self, call: CallbackQuery):
        await self.show_screen(call, 'support', self.support_screen(call.from_user.id), self.support_markup(), flow_key='support')

    async def on_support_quick(self, call: CallbackQuery):
        uid, now = call.from_user.id, self.now()
        action = call.data.split(':', 1)[1]
        if action == 'order':
            rows = store.user_orders(self.conn, uid, 3)
            if not rows:
                text = '📦 <b>Мои заказы</b>\n\nУ тебя пока нет заказов. Если вопрос по покупке вне бота — напиши дату и товар прямо в этот чат.'
            else:
                lines = ['📦 <b>Последние заказы</b>']
                for o in rows:
                    q = self.conn.execute('SELECT state, needs_review FROM isp_requests WHERE order_id=?', (o['id'],)).fetchone()
                    extra = ' (прокси сейчас оформляются, обычно 2–5 мин)' if q and q['state'] == 'started' else ''
                    lines.append('• <b>%s</b> — %s (%s)%s' % (o['id'], esc(o['title']), texts.status_word(o['status']), extra))
                lines.append('\nЕсли что-то пошло не так — напиши номер заказа прямо в этот чат.')
                text = '\n'.join(lines)
            return await self.show_screen(call, 'support', text, kb([('Мои заказы', 'orders'), ('Мои прокси', 'pxs')], [('Назад', 'sup', None, '⬅️')]))
        if action == 'proxy':
            await call.answer('Проверяю активные прокси...')
            note = await self.buyer_self_probe(uid)
            return await self.show_screen(call, 'support', note, kb([('Мои прокси', 'pxs', 'primary', '🔒')], [('Назад', 'sup', None, '⬅️')]))
        text = (
            '💻 <b>Если не запускается Pocket</b>\n\n'
            '• <b>Завис экран TianoCore:</b> выключи Windows, в Настройках выбери <b>1 процессор</b> и запусти снова.\n'
            '• <b>CONNECTION_FAILED:</b> проверь прокси кнопкой «Проблема с прокси» и заново импортируй JSON-файл из «Мои прокси».\n'
            '• <b>Синий экран 0x5A (CRITICAL_SERVICE_FAILED):</b> не выбирай «Сбросить компьютер» — напиши сюда, поможем безопасно сохранить файлы.\n'
            '• <b>Отчёт из лаунчера:</b> раздел «Поддержка» → синяя кнопка «Отправить» (или пришли сохранённый ZIP-архив прямо сюда файлом).\n\n'
            'Если не помогло — опиши проблему или пришли скриншот в этот чат.'
        )
        await self.show_screen(call, 'support', text, kb([('🌐 Проблема с прокси', 'sup:proxy')], [('Назад', 'sup', None, '⬅️')]))

    async def on_catalog(self, call: CallbackQuery):
        await self.show_catalog(call)

    async def on_catalog_command(self, message: Message):
        if not await self.allow_shop(message):
            return
        await self.register_user(message.from_user)
        await self.show_home(message)

    async def on_section(self, call: CallbackQuery):
        """A section with one tariff opens it at once: the buyer sees the description and the price without an extra tap."""
        return await self.show_section(call, call.data.split(':')[1])

    async def show_section(self, call, key):
        info = next((s for s in store.grouped(self.conn) if s['key'] == key), None)
        if info is None:
            return await call.answer('Раздел не найден.', show_alert=True)
        if len(info['items']) == 1 and key not in PRODUCT_LIST_SECTIONS and _flow_screen.get() is None:
            return await self.show_product(call, info['items'][0]['sku'], '')
        rows = []
        for item in info['items']:
            label = ('Google AI Plus (6 мес), %s' % rub(item['price_kop']) if item['sku'] == store.GOOGLE_AI_PLUS_SKU
                     else '%s, %s' % (item['title'], rub(item['price_kop'])))
            rows.append([(label, 'p:%s:' % item['sku'], None, item['logo'] or item['emoji'])])
        await self.show_screen(call, key, texts.section(info), kb(*rows, [('Назад', 'cat', None, '⬅️')]), flow_key='section')

    def back_target(self, item):
        info = next((s for s in store.grouped(self.conn) if item['sku'] in [p['sku'] for p in s['items']]), None)
        return 'sec:' + info['key'] if info and (info['key'] in PRODUCT_LIST_SECTIONS or len(info['items']) > 1) else 'cat'

    async def show_product(self, target, sku, source, qty=1):
        item = store.product(self.conn, sku)
        if item is None or not item['active']:
            return await self.show(target, 'Эта услуга сейчас недоступна.', kb([('Назад', 'cat', None, '⬅️')]))
        await self.track_view(target.from_user.id, 'product', sku)
        if qty > 1:
            await self.track_view(target.from_user.id, 'quantity', sku)
        if sku == youproxy.SKU:
            return await self.show_isp_quantity(target, item, qty, source)
        if sku in seed.PROXY_KINDS:  # proxies are bought by quantity
            return await self.show_screen(target, item['section'], texts.product(item), kb(
                [('Купить', 'qty:%s:%s' % (sku, source[:20]), 'success', '🛒')], [('Назад', self.back_target(item), None, '⬅️')]), flow_key='product')
        now, user = self.now(), target.from_user.id
        tiers, selector = store.bulk_prices(item), []
        qty = max(1, min(qty, store.MAX_QTY)) if tiers else 1
        pending_id, _ = store.checkout_receipt(self.conn, user, sku, source, now, qty) if self.providers else (None, None)
        stock = await self.db(inventory.info, sku, now)
        available = stock['available']
        shown_available = None if sku == store.GOOGLE_AI_PLUS_SKU else available
        bought_month = store.monthly_sales(self.conn, sku, now)
        back = self.back_target(item)
        back_label = 'Категория' if back.startswith('sec:') else 'Каталог'
        nav_row = [(back_label, back, None, '⬅️'), ('Меню', 'home', None, '🏠')]
        if available is not None and available <= 0 and not pending_id:
            await self.track_view(target.from_user.id, 'empty_view', sku)
            waiting = store.waitlist_has(self.conn, sku, user)
            wait_btn = ('Напишем при поступлении', 'wl:' + sku, None, '✅') if waiting else ('Сообщить о поступлении', 'wl:' + sku, 'primary', '🔔')
            card = texts.product(item, bought_month=bought_month, available=0, waiting=waiting, sold_out=True)
            return await self.show_screen(target, item['section'], card, kb([wait_btn], nav_row), flow_key='product')
        maximum = min(store.MAX_QTY, available) if available is not None else store.MAX_QTY
        if not pending_id:
            qty = min(qty, maximum)
        quote = await self.db(store.quote, user, sku, qty, now, None, True, source=source, reuse_pending=bool(self.providers))
        to_pay = quote['to_pay']
        if tiers and maximum >= qty:
            selector = self.quantity_row(sku, source[:20], qty, maximum)
        if to_pay == 0:
            callback = '%s:%s:%s' % ('bc' if sku == 'claude-pro' else 'bb', sku, source[:20])
            if qty > 1:
                callback = '%s:%d:%s:%s' % ('bcn' if sku == 'claude-pro' else 'bbn', qty, sku, source[:20])
            buy = ('Оплатить бонусами', callback, 'success', '⭐️')
        else:
            buy = self.buy_button('Оплатить %s' % rub(to_pay), sku, user, source, qty)
        shown_in_stock = None if (pending_id and (available or 0) <= 0) else shown_available
        card = texts.product(item, quote['bonus'], quote['code'], quote['discount'],
                             total=quote['total'], qty=qty, bought_month=bought_month, available=shown_in_stock, sold_out=False)
        receipt_text, receipt_row = self.receipt_options(user, sku, source, qty) if to_pay else ('', [])
        await self.show_screen(target, item['section'], card + receipt_text,
                               kb(selector, [buy], receipt_row, nav_row),
                               flow_key='product')

    async def on_bonus_buy(self, call: CallbackQuery):
        """The whole price is covered by bonuses: the order is paid at once and goes on like any paid order."""
        sku, qty, source = self.parse_buy(call.data)
        if sku == youproxy.SKU and youproxy.country_of(source):
            return await self.show_product(call, sku, source, qty)
        if sku == 'claude-pro' and not call.data.startswith(('bc:', 'bcn:')):
            return await self.show_product(call, sku, source, qty)
        await self.register_user(call.from_user)
        renewal = None
        if sku == youproxy.SKU and store.is_renewal(source):
            try:
                renewal = await quote_renewal(self.conn, self.cfg.get('youproxy_api_key', ''), call.from_user.id, source)
            except youproxy.SupplierError as error:
                return await call.answer(str(error), show_alert=True)
        order = await self.db(store.create_order, call.from_user.id, sku, source, self.now(), True, qty,
                              renewal_quote=renewal, bonus_token=call.id if renewal and renewal[1] else None)
        if order is None:
            return await call.answer('Эта услуга сейчас недоступна.', show_alert=True)
        if order['status'] != store.PAID:
            return await self.show_product(call, sku, source)
        await call.answer('Оплачено бонусами.')
        await self.safe_card(order)
        await self.tell_paid(order)

    async def on_product(self, call: CallbackQuery):
        _, sku, tag = (call.data + ':').split(':', 3)[:3]
        if store.product(self.conn, sku):
            source = '|home' if call.data == 'p:proxy-isp:home' else ''
            if tag.startswith('news_') and self.conn.execute(
                    'SELECT 1 FROM shop_news WHERE id=? AND sku=? AND queued_at IS NOT NULL', (tag[5:], sku)).fetchone():
                await self.db(metrics.campaign_visit, call.from_user.id, tag, sku, self.now())
                if sku != youproxy.SKU:
                    source = tag
            await self.show_product(call, sku, source)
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
        sku, qty, source = self.parse_buy(call.data)
        user = call.from_user
        await self.register_user(user)
        if self.providers:
            return await self.show_product(call, sku, source, qty)
        if not self.cfg['sbp_phone']:
            return await call.answer('Оплата сейчас недоступна, напиши в тех. поддержку.', show_alert=True)
        plan = youproxy.plan_of(source) if sku == youproxy.SKU else None
        if plan:
            try:
                await asyncio.to_thread(youproxy_api.quote, self.cfg.get('youproxy_api_key', ''), *plan, qty)
            except youproxy.SupplierError:
                return await call.answer('Этот вариант прокси временно недоступен.', show_alert=True)
        renewal = None
        if sku == youproxy.SKU and store.is_renewal(source):
            try:
                renewal = await quote_renewal(self.conn, self.cfg.get('youproxy_api_key', ''), user.id, source)
            except youproxy.SupplierError as error:
                return await call.answer(str(error), show_alert=True)
        order = await self.db(store.create_order, user.id, sku, source, self.now(), False, qty, renewal_quote=renewal)
        if order is None:
            return await call.answer('Эта услуга сейчас недоступна.', show_alert=True)
        await self.show_transfer(call, order)

    async def on_pay(self, call: CallbackQuery):
        order = store.order(self.conn, call.data.split(':')[1])
        if order is None or order['user_id'] != call.from_user.id or not self.cfg['sbp_phone']:
            return await call.answer('Заказ не найден.', show_alert=True)
        await self.show_transfer(call, order)

    async def show_transfer(self, call, order):
        if order['status'] not in (store.PENDING, store.EXPIRED):
            return await call.answer('Статус: %s.' % texts.status_word(order['status']), show_alert=True)
        plan = youproxy.plan_of(order['source']) if order['sku'] == youproxy.SKU else None
        item = store.product(self.conn, order['sku']) if plan else None
        subtotal = order['amount_kop'] + order['discount_kop'] + order['bonus_kop'] if item else 0
        savings = youproxy.savings_percent(item, plan[1], order['qty'], subtotal) if item else 0
        text = texts.pay_sbp(order, self.cfg['sbp_phone'], self.cfg['sbp_bank'], texts.docs_line(seed.DOCS), savings=savings)
        await self.show_screen(call, 'profile', text, kb([('Я оплатил', 'paid:' + order['id'], 'success')],
                                                         [('Назад', 'p:%s:' % order['sku'])]), flow_key='checkout')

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
        await self.show_screen(call, 'profile', texts.checking(order), flow_key='order_result')

    async def on_support_message(self, message: Message):
        await self.show(message, self.support_screen(message.from_user.id))

    async def on_help_command(self, message: Message):
        await self.show(message, texts.help_text(texts.docs_line(seed.DOCS)))

    async def on_private_message(self, message: Message):
        ctx = self.context.get(message.from_user.id)
        if ctx and ctx['kind'] == 'receipt_email':
            if ctx['until'] < self.now():
                self.context.pop(message.from_user.id, None)
                return await message.answer('Время ввода истекло. Открой настройку email заново.',
                                            reply_markup=kb([('Email для чеков', 'receipt-email')]))
            if not await self.allow_shop(message):
                return
            return await self.receipt_input(message, ctx)
        if ctx and ctx['kind'] in ('promo', 'qty') and ctx['until'] >= self.now() and message.text and not await self.allow_shop(message):
            return
        if ctx and ctx['kind'] == 'promo' and ctx['until'] >= self.now() and message.text:
            return await self.promo_input(message)
        if ctx and ctx['kind'] == 'qty' and ctx['until'] >= self.now() and message.text:
            return await self.qty_input(message, ctx)
        if self.is_admin(message.from_user.id) and await self.on_shop_input(message):
            return
        if await self.handle_owner_advice(message):
            return
        if self.assistant_enabled() and message.from_user.id == self.cfg.get('bug_admin'):
            return await self.on_supervisor_message(message)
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
        moves = {'take': lambda: store.take(self.conn, order_id, call.from_user.id, now),
                 'done': lambda: store.deliver(self.conn, order_id, now, actor=call.from_user.id),
                 'ref': lambda: store.request_refund(self.conn, order_id, call.from_user.id, now),
                 'ok': lambda: store.accept_review(self.conn, order_id, now),
                 'no': lambda: store.reject_review(self.conn, order_id, now)}
        proxy_rows = None
        if action == 'done' and current is not None and current['sku'] in seed.PROXY_KINDS:
            try:
                result = await self.deliver_proxy_order(current, now)
            except ValueError as error:
                return await call.answer(str(error), show_alert=True)
            order, proxy_rows = result if result else (None, None)
        else:
            try:
                order = await asyncio.to_thread(moves[action])
            except ValueError:
                await call.message.answer('Открой заказ в админке и выбери платёж.',
                                          reply_markup=kb([('Открыть заказ', seed.SITE + '/admin/#orders?id=' + order_id)]))
                return await call.answer('Нужно выбрать платёж.', show_alert=True)
        if order is None:
            return await call.answer('Этот шаг сейчас недоступен.', show_alert=True)
        if action == 'ref':
            await call.message.answer('Возврат отмечен для обработки. Запиши фактический возврат в админке после перевода.',
                                      reply_markup=kb([('Открыть заказ', seed.SITE + '/admin/#orders?id=' + order_id)]))
            return await call.answer('Возврат ожидает обработки.', show_alert=True)
        if action == 'done' and proxy_rows is not None:
            await self.tell_proxy_done(order, proxy_rows)
            missing = [row['id'] for row in proxy_rows if not row['file_id'] and row['order_id'] == order['id']]
            if missing:
                await call.message.answer('⚠️ Нет файла профиля у подключений: %s. В «Мои прокси» его не будет. Ответом на файл: /pxfile номер.'
                                          % ', '.join('№%d' % number for number in missing))
        elif action == 'done':
            await self.tell(order['user_id'], self.notice('delivered', texts.delivered(order), order['id'], order['user_id']), key='done:' + order['id'])
        elif action == 'take':
            await self.tell(order['user_id'], '🛠 Начали оформлять заказ %s. Напишем, когда он будет готов.' % order['id'], key='take:' + order['id'])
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
        if store.isp_paused(self.conn, order['user_id']):
            return
        ticket = tickets.current(self.conn, order['user_id'])
        if action == 'done' and ticket is not None and not self.conn.execute(
                'SELECT 1 FROM orders WHERE user_id=? AND status IN (?,?,?)', (order['user_id'], store.PAID, store.TAKEN, store.REVIEW)).fetchone():
            has_dialog = self.conn.execute(
                "SELECT 1 FROM support_reports WHERE ticket_id=? UNION SELECT 1 FROM support_messages WHERE ticket_id=? AND role='user' LIMIT 1",
                (ticket['id'], ticket['id'])).fetchone()
            if has_dialog is None:
                await self.close_ticket(ticket['id'], notify=False)
            else:
                await self.refresh_ticket(ticket)
        elif ticket is not None:
            await self.refresh_ticket(ticket)

    async def finish_isp_ticket(self, order):
        if store.isp_paused(self.conn, order['user_id']):
            return
        async with self.assistant_lock:
            ticket = tickets.current(self.conn, order['user_id'])
            if not ticket:
                return
            subject = ('Заказ %s: %s' % (order['id'], order['title']))[:200]
            if ticket['subject'] == subject and ticket['last_in'] <= ticket['last_out']:
                await self.finish_or_refresh(order, 'done')
            else:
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
            bonus = self.conn.execute("SELECT COALESCE(SUM(CASE WHEN kind IN ('bonus','cancel','cashback','cashback-cancel') THEN delta_kop END),0), "
                                      "COALESCE(-SUM(CASE WHEN kind IN ('spend','unspend') THEN delta_kop END),0) FROM ledger").fetchone()
            return await message.answer('Оплачено заказов: %d на %s.\nБонусов начислено: %s, оплачено бонусами: %s.\nТем в группе: %d из %d.\n'
                                        'Очередь отправки: %d, не доставлено: %d.\nКопия базы: %s.'
                                        % (total[0], rub(total[1]), rub(bonus[0]), rub(bonus[1]), tickets.live_topics(self.conn), self.cfg.get('topic_limit', 400),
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
        if name == 'promo':
            if len(parts) == 3 and re.fullmatch(r'[A-Za-z0-9_-]{2,32}', parts[0]) and parts[1].isdigit() and 0 < int(parts[1]) < 100 \
                    and parts[2].isdigit() and int(parts[2]) > 0:
                await self.db(store.save_promo, parts[0], int(parts[1]), int(parts[2]))
            elif len(parts) == 2 and parts[1] == 'off' and store.promo(self.conn, parts[0]):
                store.run(self.conn, 'UPDATE promos SET active=0 WHERE code=?', (parts[0],))
            elif parts:
                return await message.answer('Так: /promo КОД 30 5 (скидка 30%, 5 покупателей) или /promo КОД off.')
            rows = store.promo_list(self.conn, now)
            return await message.answer('\n'.join('%s: %d%%, использовано %d из %d%s' % (esc(p['code']), p['percent'], used, p['max_uses'],
                                                                                          '' if p['active'] else ', выключен') for p, used in rows)
                                        or 'Промокодов нет.')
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
                return await message.answer('Товар сохранён, он в разделе «Другое». Описание, шаги и раздел меняются в /shop.')
        await message.answer(ADMIN_HELP)
