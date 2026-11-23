"""The buyer's proxies: «Мои прокси», renewal, reminders and the team's commands. Mixed into Shop after SupportDesk.
Needs bot, conn, cfg, now(), is_admin(), tell(), to_buyer(), buy_button(), show_screen() from Shop."""
import asyncio
import calendar
import json
import datetime
import logging
import re
import secrets
import time

from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, InputMediaDocument, LinkPreviewOptions

from . import net, outbox, proxy_subscription, seed, store, texts, tickets, youproxy, youproxy_api
from .texts import esc, rub
from .ui import kb

log = logging.getLogger('shop')
KINDS = {'ip': 'proxy', 'isp': 'proxy-isp', 'mobile': 'proxy-mobile'}
DATE = re.compile(r'^(\d{1,2})\.(\d{1,2})\.(\d{4})$')
CLOCK = re.compile(r'^(\d{1,2}):(\d{2})$')
FILE_KEEP = 3 * 86400  # a profile sent to the buyer is remembered this long for the «Выдано» that follows
PROXY_PAGE = 12
ISP_PROTOCOLS = ('http', 'socks5')
PX_HELP = ('/pxadd [@имя или id] ip|isp|mobile дд.мм.гггг [чч:мм] [название]: завести подключение. Ответом на файл профиля, файл прикрепится. '
           'Внутри темы покупателя имя можно не писать. Время по Москве, без него конец дня.\n'
           '/pxfile номер: заменить файл (ответом на файл)\n/pxend номер дд.мм.гггг [чч:мм]: новый срок (это же отмечает продление сделанным)\n'
           '/pxlist [@имя или id]: список\n/pxclose номер: убрать подключение\n/extra sku рубли: цена дополнительного IP (первый по /price)')


def parse_when(date_text, clock_text=None):
    """Moscow date and time to a timestamp; a date alone means the end of that day. None when it is not a real date."""
    match = DATE.match(date_text)
    if not match:
        return None
    day, month, year = (int(part) for part in match.groups())
    hour, minute = 23, 59
    if clock_text:
        clock = CLOCK.match(clock_text)
        if not clock:
            return None
        hour, minute = int(clock.group(1)), int(clock.group(2))
    try:
        datetime.date(year, month, day)  # timegm would roll 31.02 over to March
        if hour > 23 or minute > 59:
            return None
        return calendar.timegm((year, month, day, hour, minute, 0)) - 3 * 3600
    except (ValueError, OverflowError):
        return None


class ProxyDesk:
    # ----- the profile files the team sent to a buyer -----
    def stored_files(self, user_id):
        try:
            return json.loads(tickets.kv_get(self.conn, 'pxfile:%d' % user_id) or '[]')
        except ValueError:
            return []

    def remember_file(self, message, user_id):
        """Documents the team sends to a buyer are kept for FILE_KEEP, in order: a delivered proxy order takes them as its profiles."""
        document = getattr(message, 'document', None)
        if document is None:
            return
        now = self.now()
        kept = [item for item in self.stored_files(user_id) if now - item[2] <= FILE_KEEP][-49:]
        kept.append([document.file_id, document.file_name or '', now])
        tickets.kv_set(self.conn, 'pxfile:%d' % user_id, json.dumps(kept))

    def take_files(self, user_id):
        now = self.now()
        return [(item[0], item[1]) for item in self.stored_files(user_id) if now - item[2] <= FILE_KEEP]

    # ----- delivery and renewal by the team -----
    async def deliver_proxy_order(self, order, now):
        """«Выдано» for a proxy order: a purchase adds its proxies with the profile files in order, a renewal moves the end dates.
        Returns (order, [proxies]) or None."""
        files = [] if store.is_renewal(order['source']) else self.take_files(order['user_id'])  # a renewal needs none, they wait for a purchase
        result = await self.db(store.deliver_proxy, order['id'], now, files)
        if result is not None and files:
            tickets.kv_delete(self.conn, 'pxfile:%d' % order['user_id'])  # used by this delivery or not, they are not kept for the next one
        return result

    async def tell_proxy_done(self, order, rows):
        renewal = store.is_renewal(order['source']) and rows
        target = 'px:%d' % rows[0]['id'] if len(rows) == 1 else 'pxs'
        message = texts.px_renewed(rows) if renewal else texts.delivered(order)
        await self.tell(order['user_id'], self.notice('delivered', message, order['id'], order['user_id']),
                        kb([('Мои прокси', target, None, '🔒')]), key='done:' + order['id'])

    async def tell_proxy_paid(self, order):
        rows = store.order_targets(self.conn, order['id']) if store.is_renewal(order['source']) else []
        if not rows:
            return False
        await self.tell(order['user_id'], texts.px_paid(rows), kb([('Мои прокси', 'px:%d' % rows[0]['id'] if len(rows) == 1 else 'pxs', None, '🔒')]),
                        key='paid:' + order['id'])
        return True

    # ----- the buyer's screens -----
    async def on_proxies(self, call):
        user_id, now = call.from_user.id, self.now()
        rows = await self.db(store.user_proxies, user_id)
        raw_page = (getattr(call, 'data', '') or '').partition(':')[2]
        last = (max(len(rows), 1) - 1) // PROXY_PAGE
        page = min(int(raw_page), last) if raw_page.isascii() and raw_page.isdigit() and len(raw_page) <= 6 else 0
        page_rows = rows[page * PROXY_PAGE:(page + 1) * PROXY_PAGE]
        buttons = [[('%s %s' % (texts.PX_STATE[store.proxy_state(row, now)][0], texts.px_plain(row)),
                     'px:%d:%d' % (row['id'], page) if page else 'px:%d' % row['id'])] for row in page_rows]
        navigation = []
        if page:
            navigation.append(('Предыдущая', 'pxs:%d' % (page - 1), None, '⬅️'))
        if page < last:
            navigation.append(('Следующая', 'pxs:%d' % (page + 1)))
        more = []
        for sku in seed.PROXY_KINDS:
            item = store.product(self.conn, sku)
            mine = [row for row in rows if row['sku'] == sku]
            if not mine or item is None or not item['active']:
                continue
            due = [row for row in mine if row['status'] == 'active']
            if len(due) > 1 and sku == youproxy.SKU:
                try:
                    store.isp_checkout_targets(self.conn, user_id, store.RENEW_ALL)
                except youproxy.SupplierError:
                    due = []
            if len(due) > 1:
                quote = await self.db(store.quote, user_id, sku, len(due), now, due, True,
                                      source=store.RENEW_ALL, reuse_pending=bool(self.providers))
                label = 'Продлить все %s (%d) за %s' % (texts.PX_KIND[sku].lower(), len(due), rub(quote['to_pay']))
                buy = (self.checkout_open_button(label, sku, store.RENEW_ALL, len(due)) if self.providers
                       else self.buy_button(label, sku, user_id, store.RENEW_ALL))
                more.append([('Оплатить бонусами, все %s' % texts.PX_KIND[sku].lower(), 'bb:%s:%s' % (sku, store.RENEW_ALL), 'success') if quote['to_pay'] == 0
                             else buy])
            more.append([('Докупить %s' % texts.PX_KIND[sku].lower(), 'qty:%s:' % sku, None, '➕')])
        if any(row['sku'] == 'proxy' for row in rows):
            more.append([('Резидентские прокси', 'p:proxy-isp:', None, '🔄'), ('Помочь с переходом', 'sup', None, '💬')])
        summary = texts.px_list(rows, now)
        if last:
            summary += '\n\nСтраница %d из %d' % (page + 1, last + 1)
        await self.show_screen(call, 'profile', summary, kb(*buttons, navigation, *more, [] if rows else [('Купить прокси', 'sec:proxy', None, '🛍')],
                                                                              [('Назад', 'prof', None, '⬅️')]))

    async def on_proxy(self, call):
        parts = call.data.split(':')
        if len(parts) == 3 and parts[1] == 'd':
            return await self.send_isp_details(call, parts[2])
        if len(parts) == 3 and parts[1] == 'h':
            return await self.send_isp_happ(call, parts[2])
        if len(parts) == 3 and parts[1] == 'f':
            return await self.send_proxy_file(call, parts[2])
        if len(parts) == 4 and parts[1] == 'i':
            return await self.send_isp_file(call, parts[2], parts[3])
        row = store.proxy(self.conn, int(parts[1])) if parts[1].isdigit() else None
        if row is None or row['user_id'] != call.from_user.id or row['status'] == 'closed':
            return await call.answer('Подключение не найдено.', show_alert=True)
        now = self.now()
        state = store.proxy_state(row, now)
        item = store.product(self.conn, row['sku'])
        rows = []
        price = list_price = None
        if (item is not None and item['active'] and state != 'renewing'
                and not (row['sku'] == youproxy.SKU and store.isp_paused(self.conn, row['user_id']))):
            source = 'renew:%d' % row['id']
            quote = await self.db(store.quote, row['user_id'], row['sku'], 1, now, [row], True,
                                  source=source, reuse_pending=bool(self.providers))
            price, list_price = quote['price'], quote['total']
            renewal = 'Продлить на 30 дней' if row['sku'] == youproxy.SKU else 'Продлить'
            label = '%s за %s' % (renewal, rub(quote['to_pay']))
            buy = (self.checkout_open_button(label, row['sku'], source) if self.providers
                   else self.buy_button(label, row['sku'], row['user_id'], source))
            rows.append([('Продлить за бонусы', 'bb:%s:%s' % (row['sku'], source), 'success') if quote['to_pay'] == 0
                         else buy])
        if row['file_id']:
            rows.append([('Файл профиля', 'px:f:%d' % row['id'], None, '📎')])
        if store.isp_profile(self.conn, row['id'], call.from_user.id, now):
            rows.append([('Данные подключения', 'px:d:%d' % row['id'], None, '🔑')])
            rows.append([('Профиль SOCKS5', 'px:i:%d:socks5' % row['id'], None, '📎'),
                         ('Профиль HTTP', 'px:i:%d:http' % row['id'], None, '📎')])
            rows.append([('Ссылка для Happ', 'px:h:%d' % row['id'], None, '🔗')])
        if row['sku'] == 'proxy':
            rows.append([('Резидентские прокси', 'p:proxy-isp:', None, '🔄'), ('Помочь с переходом', 'sup', None, '💬')])
        back = 'pxs:' + parts[2] if len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() else 'pxs'
        rows.append([('Назад', back, None, '⬅️')])
        await self.show_screen(call, 'proxy', texts.px_card(row, now, price, list_price, state), kb(*rows))

    async def send_proxy_file(self, call, proxy_id):
        row = store.proxy(self.conn, int(proxy_id)) if proxy_id.isdigit() else None
        if row is None or row['user_id'] != call.from_user.id or row['status'] == 'closed' or not row['file_id']:
            return await call.answer('Файл не найден.', show_alert=True)
        try:
            await self.bot.send_document(call.from_user.id, row['file_id'])
            await call.answer()
        except Exception:
            log.exception('proxy file %s', proxy_id)
            await call.answer('Не удалось отправить файл, напиши в поддержку.', show_alert=True)

    async def send_isp_details(self, call, proxy_id):
        if call.message is None or call.message.chat.type != 'private':
            return await call.answer('Данные доступны в личном чате с ботом.', show_alert=True)
        pid = int(proxy_id) if proxy_id.isascii() and proxy_id.isdigit() and len(proxy_id) <= 18 else 0
        address = await self.db(store.isp_profile, pid, call.from_user.id, self.now())
        if address is None:
            return await call.answer('Данные подключения недоступны.', show_alert=True)
        content = ('🌐 <b>Данные подключения</b>\n\n'
                   'Сервер <code>%s</code>\nHTTP-порт <code>%d</code>\nSOCKS5-порт <code>%d</code>\n'
                   'Логин <code>%s</code>\nПароль <code>%s</code>\n\n'
                   '%s'
                   % (esc(address['host']), address['http_port'], address['socks_port'], esc(address['login']), esc(address['password']), texts.ISP_USE))
        try:
            await self.bot.send_message(call.from_user.id, content, protect_content=True)
        except TelegramAPIError as error:
            log.warning('ISP settings %d could not be sent: %s', pid, type(error).__name__)
            return await call.answer('Данные сейчас не отправились. Попробуй ещё раз.', show_alert=True)
        await call.answer()

    async def send_isp_file(self, call, proxy_id, protocol):
        if call.message is None or call.message.chat.type != 'private' or protocol not in ISP_PROTOCOLS:
            return await call.answer('Профиль доступен в личном чате с ботом.', show_alert=True)
        pid = int(proxy_id) if proxy_id.isascii() and proxy_id.isdigit() and len(proxy_id) <= 18 else 0
        address = await self.db(store.isp_profile, pid, call.from_user.id, self.now())
        if address is None:
            return await call.answer('Профиль недоступен.', show_alert=True)
        try:
            await self.bot.send_document(call.from_user.id, self.isp_file(address, protocol))
        except TelegramAPIError as error:
            log.warning('ISP profile %d could not be sent: %s', pid, type(error).__name__)
            return await call.answer('Файл сейчас не отправился. Попробуй ещё раз.', show_alert=True)
        await call.answer()

    @staticmethod
    def isp_file(address, protocol):
        return BufferedInputFile(youproxy.profile(address, protocol),
                                 filename='Residential-%d-%s.json' % (address['proxy_id'], protocol))

    def isp_happ_text(self, order_id):
        link = proxy_subscription.url(self.link_key, order_id)
        return ('🔗 <b>Подписка для Happ</b>\n<code>%s</code>\n\n'
                'Скопируй ссылку и добавь её как подписку в Happ. Она открывает доступ к твоим прокси, храни её у себя.') % esc(link)

    async def send_isp_happ(self, call, proxy_id):
        if call.message is None or call.message.chat.type != 'private':
            return await call.answer('Ссылка доступна в личном чате с ботом.', show_alert=True)
        pid = int(proxy_id) if proxy_id.isascii() and proxy_id.isdigit() and len(proxy_id) <= 18 else 0
        address = await self.db(store.isp_profile, pid, call.from_user.id, self.now())
        if address is None:
            return await call.answer('Подписка недоступна.', show_alert=True)
        try:
            await self.bot.send_message(call.from_user.id, self.isp_happ_text(address['order_id']),
                                        link_preview_options=LinkPreviewOptions(is_disabled=True))
        except TelegramAPIError as error:
            log.warning('Happ link for ISP profile %d could not be sent: %s', pid, type(error).__name__)
            return await call.answer('Ссылка сейчас не отправилась. Попробуй ещё раз.', show_alert=True)
        await call.answer()

    async def send_isp_renewed(self, queued, payload):
        order = await self.db(store.order, payload['order'])
        if not order or order['status'] != store.DELIVERED or order['user_id'] != payload['chat']:
            return
        rows = await self.db(store.order_targets, order['id'])
        if not rows:
            return
        if not payload.get('sent'):
            target = 'px:%d' % rows[0]['id'] if len(rows) == 1 else 'pxs'
            await self.bot.send_message(order['user_id'], texts.px_renewed(rows),
                                        reply_markup=kb([('Мои прокси', target, None, '🔒')]))
            payload['sent'] = True
            await self.db(outbox.update_payload, queued['id'], payload)
        await self.edit_card(order)
        await self.finish_isp_ticket(order)

    async def send_isp_ready(self, queued, payload):
        order = await self.db(store.order, payload['order'])
        if not order or order['status'] != store.DELIVERED or order['user_id'] != payload['chat']:
            return
        uid, now = order['user_id'], self.now()
        profiles = await self.db(store.isp_profiles_for_order, order['id'], uid, now)
        if not profiles:
            return
        token = net.RETRY_IN_OUTBOX.set(True)
        try:
            for profile in profiles:
                pid = profile['proxy_id']
                if pid <= payload.get('sent_through', 0):
                    continue
                address = await self.db(store.isp_profile, pid, uid, self.now())
                if address is None:
                    continue
                media = [InputMediaDocument(media=self.isp_file(address, protocol)) for protocol in ISP_PROTOCOLS]
                await self.bot.send_media_group(uid, media=media)
                payload['sent_through'] = pid
                await self.db(outbox.update_payload, queued['id'], payload)
            if not payload.get('link_sent') and await self.db(store.isp_profiles_for_order, order['id'], uid, self.now()):
                text = ('✅ <b>Прокси готовы</b>\n\n'
                        'На каждый адрес отправлены два JSON-файла, для HTTP и SOCKS5. %s\n\n%s\n\n%s'
                        % (texts.ISP_USE, self.isp_happ_text(order['id']), texts.PROXY_CHECK))
                await self.bot.send_message(uid, text, link_preview_options=LinkPreviewOptions(is_disabled=True),
                                            reply_markup=kb([('Мои прокси', 'pxs', None, '🔒')]))
                payload['link_sent'] = True
                await self.db(outbox.update_payload, queued['id'], payload)
        finally:
            net.RETRY_IN_OUTBOX.reset(token)
        if payload.get('link_sent'):
            await self.edit_card(order)
            await self.finish_isp_ticket(order)

    async def on_isp_attach(self, message, command):
        if not self.is_admin(message.from_user.id):
            return
        args = (command.args or '').split()
        if len(args) != 2 or not re.fullmatch('[a-f0-9]{8}', args[0]) or not youproxy.ORDER_ID.fullmatch(args[1]):
            return await message.answer('Укажи /ispattach НОМЕР_ЗАКАЗА НОМЕР_ЗАКАЗА_YOUPROXY.')
        oid, vendor_id = args
        order = await self.db(store.order, oid)
        if order is None or order['status'] not in (store.PAID, store.TAKEN) or not youproxy.plan_of(order['source']):
            return await message.answer('Оплаченный заказ прокси не найден.')
        try:
            rows = await asyncio.to_thread(youproxy.fetch_order, self.cfg.get('youproxy_api_key', ''), vendor_id)
        except youproxy.SupplierError as error:
            return await message.answer(esc(str(error)))
        if not await self.verify_new_addresses(order, rows):
            return await message.answer('Адреса ещё не прошли проверку подключения и страны.')
        delivered = await self.db(store.deliver_isp, oid, self.now(), rows, reconciled_id=vendor_id)
        if not delivered:
            return await message.answer('Сверь страну, срок, количество и номер закупки в YouProxy. Повтори после завершения запроса к поставщику.')
        await self.edit_card(delivered)
        await message.answer('✅ Адреса закреплены за заказом. Покупатель получит уведомление.')

    async def on_isp_import(self, message, command):
        if not self.is_admin(message.from_user.id):
            return
        key, order_id = self.cfg.get('youproxy_api_key', ''), (command.args or '').strip()
        try:
            if not order_id:
                orders = await asyncio.to_thread(youproxy.order_summary, key)
                if not orders:
                    return await message.answer('В YouProxy пока нет активных заказов прокси.')
                entries = '\n'.join('<code>/ispimport %s</code>, %d IP' % (oid, count) for oid, count in orders[:20])
                extra = '\nЕщё заказов: %d. Укажи нужный orderId вручную.' % (len(orders) - 20) if len(orders) > 20 else ''
                return await message.answer('📦 <b>Активные заказы прокси в YouProxy</b>\n\nСкопируй нужную команду и отправь её боту.\n\n'
                                            + entries + extra)
            rows = await asyncio.to_thread(youproxy.fetch_order, key, order_id)
            count = await self.db(youproxy.import_order, rows, self.now())
        except youproxy.SupplierError as error:
            return await message.answer(esc(str(error)))
        await self.retry_isp()
        stock = await self.db(youproxy.inventory, self.now())
        free = '\n'.join('%s, %d IP' % (title, stock[code]) for code, title in youproxy.COUNTRIES.items() if code in stock)
        result = '✅ Добавлено на склад: <b>%d IP</b>.' % count if count else '✅ Данные заказа обновлены.'
        await message.answer(result + ('\n\n<b>Сейчас доступно для продажи</b>\n' + free if free else '\nСвободных адресов пока нет.'))

    async def choose_isp_country(self, target, item, origin='cat'):
        back = [('Назад', origin, None, '⬅️')]
        key = self.cfg.get('youproxy_api_key')
        if key:
            try:
                countries = await asyncio.to_thread(youproxy_api.available_countries, key)
            except youproxy.SupplierError:
                return await self.show_screen(target, 'proxy', '🌐 Список стран временно недоступен. Попробуй позже.', kb(back))
            header = ('🌐 <b>Резидентские прокси</b>\n'
                      'Премиум-прокси с личным IP и выдачей после оплаты.\n\n'
                      '7 дней за <b>%s</b>\n30 дней за <b>%s</b>' %
                      (rub(youproxy.WEEK_PRICE_KOP), rub(item['price_kop'])))
        else:
            countries = (await self.db(youproxy.inventory, self.now())).keys()
            header = texts.product(item)
        suffix = '|home' if origin == 'home' else ''
        buttons = [(youproxy.COUNTRIES[code] + (' (рекомендуем)' if code == 'USA' else ''),
                    'qn:proxy-isp:1:isp:' + code + suffix) for code in youproxy.SALE_COUNTRIES if code in countries]
        rows = [buttons[i:i+2] for i in range(0, len(buttons), 2)]
        await self.show_screen(target, 'proxy', header + '\n\n' +
                               ('🌐 <b>Выбери страну</b>' if rows else '📦 Сейчас все страны распроданы.'),
                               kb(*rows, back), flow_key='country')

    async def show_isp_quantity(self, target, item, count, source):
        source, _, origin = source.partition('|')
        origin = 'home' if origin == 'home' else 'cat'
        suffix = '|home' if origin == 'home' else ''
        country_button = 'p:proxy-isp:' + ('home' if suffix else '')
        country = youproxy.country_of(source)
        if country not in youproxy.SALE_COUNTRIES:
            return await self.choose_isp_country(target, item, origin)
        country_source = 'isp:' + country
        plan = youproxy.plan_of(source)
        key = self.cfg.get('youproxy_api_key')
        if key and not plan:
            terms = [[('%d дней за %s' % (days, rub(youproxy.plan_price(item, days))),
                       'qn:proxy-isp:1:%s:%d%s' % (country_source, days, suffix), None, '📅')] for days in (7, 30)]
            text = '🌐 <b>%s</b>\n\nВыбери срок подключения.' % esc(youproxy.COUNTRIES[country])
            return await self.show_screen(target, 'proxy', text, kb(*terms, [('Назад', country_button, None, '⬅️')]), flow_key='term')
        if plan and not key:
            return await self.choose_isp_country(target, item, origin)
        maximum = store.MAX_QTY if plan else min(store.MAX_QTY, (await self.db(youproxy.inventory, self.now())).get(country, 0))
        if not maximum:
            return await self.choose_isp_country(target, item, origin)
        count = max(1, min(count, maximum))
        sku, user_id = item['sku'], target.from_user.id
        now = self.now()
        quote = await self.db(store.quote, user_id, sku, count, now, None, True, source=source, reuse_pending=bool(self.providers))
        pair = await self.db(store.quote, user_id, sku, 2, now, None, True, source=source) if plan and count == 1 else None
        bonus_cb = 'ib:%s:%s:%d' % (secrets.token_hex(6), country, count)
        if plan:
            bonus_cb += ':%d' % plan[1]
        buy = (('Оплатить бонусами', bonus_cb, 'success', '⭐️') if quote['to_pay'] == 0
               else self.buy_button('Оплатить %s' % rub(quote['to_pay']), sku, user_id, source, count))
        rows = self.quantity_row(sku, source + suffix, count, maximum)
        back = 'qn:proxy-isp:1:' + country_source + suffix if plan else country_button
        receipt_text, receipt_row = self.receipt_options(user_id, sku, source, count) if quote['to_pay'] else ('', [])
        text = texts.isp_quantity(item, youproxy.COUNTRIES[country], count, None if plan else maximum, quote,
                                  days=plan[1] if plan else 30, pair_total=pair['total'] if pair else None)
        await self.show_screen(target, 'proxy', text + receipt_text,
                               kb(rows, [buy], receipt_row, [('Назад', back, None, '⬅️')]), flow_key='quantity')

    async def on_isp_bonus(self, call):
        match = re.fullmatch(r'ib:([a-f0-9]{12}):([A-Z]{3}):([0-9]{1,2})(?::(7|30))?', call.data)
        if match is None:
            return await call.answer('Открой карточку прокси заново.', show_alert=True)
        token, country, count, term = match.groups()
        if term:
            try:
                await asyncio.to_thread(youproxy_api.quote, self.cfg.get('youproxy_api_key', ''), country, int(term), int(count))
            except youproxy.SupplierError:
                return await call.answer('Этот вариант прокси временно недоступен.', show_alert=True)
        source = 'isp:' + country + (':' + term if term else '')
        await self.register_user(call.from_user)
        order = await self.db(store.create_order, call.from_user.id, youproxy.SKU, source,
                              self.now(), True, int(count), bonus_token=token)
        if order is None:
            return await call.answer('Проверь «Мои заказы» или открой карточку прокси заново.', show_alert=True)
        await call.answer('Оплачено бонусами.')
        await self.safe_card(order)
        await self.tell_paid(order)

    @staticmethod
    def quantity_row(sku, source, count, maximum):
        return [('−', 'qn:%s:%d:%s' % (sku, max(1, count - 1), source)),
                ('%d шт.' % count, 'qn:%s:%d:%s' % (sku, count, source)),
                ('+', 'qn:%s:%d:%s' % (sku, min(count + 1, maximum), source))]

    # ----- quantity: one screen to choose, one to confirm -----
    async def show_qty(self, target, sku, source=''):
        item = store.product(self.conn, sku)
        if item is None or not item['active'] or sku not in seed.PROXY_KINDS:
            return await self.show(target, 'Эта услуга сейчас недоступна.', kb([('Назад', 'cat', None, '⬅️')]))
        if sku == youproxy.SKU:
            return await self.show_isp_quantity(target, item, 1, source)
        user_id, source = target.from_user.id, source[:20]

        def number(count):
            return (str(count), 'qn:%s:%d:%s' % (sku, count, source))
        big = await self.db(store.quote, user_id, sku, store.MAX_QTY, self.now(), None, False)
        await self.show_screen(target, item['section'], texts.px_qty(item, store.owns(self.conn, user_id, sku)), kb(
            [number(1), number(2), number(3)], [number(5), number(10)],
            [('%d шт, %s' % (store.MAX_QTY, rub(big['to_pay'])), number(store.MAX_QTY)[1])],
            [('Свой объём', 'qc:%s:%s' % (sku, source), None, '✏️')], [('Назад', 'p:%s:' % sku, None, '⬅️')]))

    async def show_qty_sum(self, target, sku, count, source=''):
        item = store.product(self.conn, sku)
        if item is None or not item['active'] or sku not in seed.PROXY_KINDS or not 1 <= count <= store.MAX_QTY:
            return await self.show(target, 'Эта услуга сейчас недоступна.', kb([('Назад', 'cat', None, '⬅️')]))
        if sku == youproxy.SKU:
            return await self.show_isp_quantity(target, item, count, source)
        user_id, source = target.from_user.id, source[:20]
        quote = await self.db(store.quote, user_id, sku, count, self.now(), None, True, source=source, reuse_pending=bool(self.providers))
        first, extra = store.unit_prices(item)
        if quote['to_pay'] == 0:
            buy = ('Оплатить бонусами', ('bbn:%d:%s:%s' % (count, sku, source)) if count > 1 else 'bb:%s:%s' % (sku, source), 'success')
        else:
            amount = rub(quote['to_pay'])
            count_label = '%d ' % count if count > 1 else ''
            label = 'Оплатить %s' % amount if self.providers else 'Купить %sза %s' % (count_label, amount)
            buy = self.buy_button(label, sku, user_id, source, count)
        receipt_text, receipt_row = self.receipt_options(user_id, sku, source, count) if quote['to_pay'] else ('', [])
        await self.show_screen(target, item['section'], texts.px_qty_sum(item, count, store.owns(self.conn, user_id, sku), first, extra, quote) + receipt_text, kb(
            [buy], receipt_row, [('Другое количество', 'qty:%s:%s' % (sku, source), None, '🔢')], [('Назад', 'p:%s:' % sku, None, '⬅️')]))

    async def on_qty(self, call):
        _, sku, source = call.data.split(':', 2)
        await self.show_qty(call, sku, source)

    async def on_qty_number(self, call):
        _, sku, count, source = call.data.split(':', 3)
        count = int(count) if count.isascii() and count.isdigit() and len(count) <= 2 else 0
        if count:
            await self.track_view(call.from_user.id, 'quantity', sku)
        if sku in seed.PROXY_KINDS:
            return await self.show_qty_sum(call, sku, count, source)
        await self.show_product(call, sku, source, qty=count)

    async def on_qty_custom(self, call):
        _, sku, source = call.data.split(':', 2)
        self.expect(call.from_user.id, 'qty', text=sku, order_id=source)
        await self.show_screen(call, 'proxy', texts.px_qty_ask(), kb([('Назад', 'qty:%s:%s' % (sku, source), None, '⬅️')]))

    async def qty_input(self, message, ctx):
        """The number typed after «Свой объём»; a wrong one is asked for again."""
        text = (message.text or '').strip()
        if not (text.isascii() and text.isdigit()) or not 1 <= int(text) <= store.MAX_QTY:
            return await message.answer('Пришли число от 1 до %d.' % store.MAX_QTY)
        self.context.pop(message.from_user.id, None)
        await self.register_user(message.from_user)
        await self.show_qty_sum(message, ctx['text'], int(text), ctx['order'])

    # ----- reminders -----
    async def remind_proxies(self):
        """One message per buyer for everything that is due (a single proxy gets its own card), each proxy marked with its own stage."""
        now = self.now()
        by_buyer = {}
        for row, stage in await asyncio.to_thread(store.due_proxy_reminders, self.conn, now):
            if not store.isp_paused(self.conn, row['user_id']):
                by_buyer.setdefault(row['user_id'], []).append((row, stage))
        for user_id, items in by_buyer.items():
            priced = []
            for row, stage in items:
                item = store.product(self.conn, row['sku'])
                if item is not None and item['active']:
                    quote = await self.db(store.quote, user_id, row['sku'], 1, now, [row], False)
                    priced.append((row, stage, quote['price'], quote['total']))
            if len(priced) == 1:
                row, stage, price, total = priced[0]
                await self.tell(user_id, texts.px_reminder(row, stage, row['ends_at'], price, total), kb([('Продлить', 'px:%d' % row['id'], 'success', '🔒')]),
                                key='pxr:%d:%d:%d' % (row['id'], row['ends_at'], stage))
            elif priced:
                stage = min(item[1] for item in priced)
                await self.tell(user_id, texts.px_reminder_many([(item[0], item[2]) for item in priced], stage, sum(item[2] for item in priced),
                                                                sum(item[3] for item in priced)),
                                kb([('Мои прокси', 'pxs', 'success', '🔒')]),
                                key='pxr:%d:%d:%d' % (user_id, stage, min(item[0]['ends_at'] for item in priced)))
            for row, stage in items:
                await self.db(store.mark_proxy_reminded, row['id'], row['ends_at'], stage)
        for row in await asyncio.to_thread(store.stalled_renewals, self.conn, now):
            if store.isp_paused(self.conn, row['user_id']) or youproxy.access(self.conn, row['id']):
                continue
            key = 'pxadm:%d:%d' % (row['id'], row['ends_at'])
            if tickets.kv_get(self.conn, key):
                continue
            try:
                await self.to_buyer(row['user_id'], texts.px_admin_stalled(row, now) + ' ' + self.team_mentions(), subject='Прокси №%d' % row['id'])
                tickets.kv_set(self.conn, key, now)
            except Exception:
                log.exception('stalled renewal %s', row['id'])

    # ----- commands of the team -----
    def find_user(self, token):
        if token.isdigit():
            return self.conn.execute('SELECT id FROM users WHERE id=?', (int(token),)).fetchone()
        if token.startswith('@'):
            return self.conn.execute('SELECT id FROM users WHERE username=? COLLATE NOCASE', (token[1:],)).fetchone()
        return None

    def line_of(self, row, now):
        who = self.buyer_line(row['user_id']) if self.conn.execute('SELECT 1 FROM users WHERE id=?', (row['user_id'],)).fetchone() else str(row['user_id'])
        return '№%d %s, %s, до %s, %s' % (row['id'], texts.PX_KIND.get(row['sku'], row['sku']) + (' «%s»' % esc(row['label']) if row['label'] else ''), who,
                                           texts.date_time(row['ends_at']), texts.PX_STATE[store.proxy_state(row, now)][1])

    async def on_proxy_command(self, message, command):
        if message.from_user is None or not self.is_admin(message.from_user.id):
            return
        now, args, name = self.now(), (command.args or '').split(), command.command
        if name == 'extra':
            item = store.product(self.conn, args[0]) if args else None
            kop = int(args[1]) * 100 if len(args) == 2 and args[1].isdigit() and 0 < int(args[1]) < 10_000_000 else 0
            if item is None or item['sku'] not in seed.PROXY_KINDS or not kop:
                return await message.answer('Формат: /extra sku рубли, например /extra proxy 300. Прокси: %s.' % ', '.join(seed.PROXY_KINDS))
            await self.db(store.run, 'UPDATE products SET extra_price_kop=?, updated_at=? WHERE sku=?', (kop, now, item['sku']))
            return await message.answer('Дополнительный IP, %s: %s.' % (esc(item['title']), rub(kop)))
        document = getattr(message.reply_to_message, 'document', None) if message.reply_to_message else None
        if name == 'pxlist':
            if args:
                user = self.find_user(args[0])
                rows = store.user_proxies(self.conn, user['id']) if user else []
            else:
                rows = self.conn.execute("SELECT * FROM proxies WHERE status<>'closed' ORDER BY ends_at").fetchall()
            text = ''
            for row in rows:
                if len(text) + len(self.line_of(row, now)) > 3800:
                    text += '\n...'
                    break
                text += '\n' + self.line_of(row, now)
            return await message.answer(text.strip() or 'Подключений нет.')
        if name == 'pxadd':
            ticket = tickets.by_topic(self.conn, message.message_thread_id) if message.message_thread_id else None
            user = self.find_user(args[0]) if args else None
            if user is not None:
                args = args[1:]
            elif ticket is not None:
                user = {'id': ticket['user_id']}
            if user is None or len(args) < 2 or args[0].lower() not in KINDS:
                return await message.answer('Формат:\n' + esc(PX_HELP.split('\n')[0]) + '\nПокупатель должен уже писать боту.')
            ends = parse_when(args[1], args[2] if len(args) > 2 and CLOCK.match(args[2]) else None)
            if ends is None:
                return await message.answer('Не понял дату. Нужно дд.мм.гггг и при желании чч:мм.')
            label = ' '.join(args[3:] if len(args) > 2 and CLOCK.match(args[2]) else args[2:])
            row = await self.db(store.add_proxy, user['id'], KINDS[args[0].lower()], ends, now, label, document.file_id if document else '',
                                document.file_name or '' if document else '')
            return await message.answer('✅ Добавлено. ' + self.line_of(row, now) + ('' if document else '\nФайла нет: ответом на файл команда /pxfile %d.' % row['id']))
        row = store.proxy(self.conn, int(args[0])) if args and args[0].isdigit() else None
        if row is None:
            return await message.answer('Нужен номер подключения из /pxlist.')
        if name == 'pxfile':
            if document is None:
                return await message.answer('Ответь этой командой на сообщение с файлом.')
            await self.db(store.set_proxy_file, row['id'], document.file_id, document.file_name or '', now)
            return await message.answer('✅ Файл заменён для №%d.' % row['id'])
        if name == 'pxclose':
            await self.db(store.close_proxy, row['id'], now)
            return await message.answer('Подключение №%d убрано из кабинета покупателя.' % row['id'])
        if name == 'pxend':
            ends = parse_when(args[1], args[2] if len(args) > 2 else None) if len(args) > 1 else None
            if ends is None:
                return await message.answer('Формат: /pxend номер дд.мм.гггг [чч:мм]')
            was = row['status']
            try:
                updated = await self.db(store.set_proxy_end, row['id'], ends, now)
            except ValueError as error:
                return await message.answer(esc(str(error)))
            if updated is None:
                return await message.answer('Подключение №%d закрыто, срок не меняю.' % row['id'])
            if updated is not None and was == 'renewing':
                await self.tell(updated['user_id'], texts.px_renewed([updated]), kb([('Мои прокси', 'px:%d' % updated['id'], None, '🔒')]),
                                key='pxend:%d:%d' % (updated['id'], ends))
            return await message.answer('✅ ' + self.line_of(updated, now) + ('\nПокупателю написали, что прокси продлён.' if was == 'renewing' else ''))
