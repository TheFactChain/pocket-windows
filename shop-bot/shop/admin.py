"""The shop editor in Telegram: /shop with buttons for the team, and changes the owner asks for in a plain message,
shown as a preview and applied only by a button. Every change is an event that can be undone."""
import json
import re
import secrets

from . import seed, store, texts, tickets
from .texts import esc, rub
from .ui import kb

PROMPTS = {
    'price': 'Пришли новую цену в рублях, только число.',
    'title': 'Пришли новое название (до 60 знаков).',
    'description': 'Пришли одну-две фразы: что это и для кого (до 200 знаков).',
    'steps': 'Пришли шаги «Как это работает», каждый с новой строки. Номера добавятся сами.',
    'notes': 'Пришли пункты «Важно», каждый с новой строки.',
    'period': 'Пришли срок, например «1 месяц». Без срока: «-».',
    'delivery': 'Пришли срок выдачи, например «до 30 минут».',
    'bulk_prices': 'Пришли ступени, по одной на строку: количество и цена за штуку. Например, «10 2100». Чтобы убрать опт, отправь «-».',
}
RUBLES = re.compile(r'^\s*(\d{1,7})(?:[.,]0{1,2})?\s*(?:₽|р\.?|руб\w*\.?)?\s*$', re.I)  # «1900», «1 900 ₽», «1900.00»; kopecks are refused
PRICE = re.compile(r'^\s*(.+?)[\s:,–—-]+(\d{1,7})\s*(?:₽|р\.?|руб\w*)?\s*$', re.S)


class CatalogDesk:
    """Mixed into Shop before SupportDesk: needs bot, conn, cfg, now(), is_admin(), expect(), context, show()."""

    # ----- screens -----
    async def on_shop_command(self, message):
        if self.is_admin(message.from_user.id):
            await self.shop_home(message)

    async def shop_home(self, target, note=''):
        rows, keys = [], set()
        for section in store.sections(self.conn, True):
            keys.add(section['key'])
            count = self.conn.execute('SELECT COUNT(*) FROM products WHERE section=?', (section['key'],)).fetchone()[0]
            rows.append([('%s (%d)%s' % (section['title'], count, '' if section['active'] else ', скрыт'), 'sh:s:' + section['key'],
                          None, section['logo'] or section['emoji'])])
        loose = [row for row in self.conn.execute('SELECT section FROM products') if row['section'] not in keys and row['section'] != store.HIDDEN]
        if loose:
            rows.append([('Другое (%d)' % len(loose), 'sh:s:-', None, '🛍')])
        rows.append([('Раздел', 'sh:ns', None, '➕')])
        text = ('⚙️ <b>Магазин</b>\nВыбери раздел, чтобы поменять товары.\n\n<i>Можно и просто написать мне: «подними Plus до 1900», '
                '«скрой Go», «добавь Claude Max за 9000 в Claude». Я покажу, что поменяется, и применю по кнопке.</i>')
        await self.show(target, (note + '\n\n' if note else '') + text, kb(*rows))

    async def shop_section(self, target, key, note=''):
        if key == '-':
            keys = [row['key'] for row in store.sections(self.conn, True)] + [store.HIDDEN]
            items = self.conn.execute('SELECT * FROM products WHERE section NOT IN (%s) ORDER BY sort' % ','.join('?' * len(keys)), keys).fetchall()
            section = {'key': '-', 'title': 'Другое', 'active': 1}
        else:
            section = self.conn.execute('SELECT * FROM sections WHERE key=?', (key,)).fetchone()
            if section is None:
                return await self.shop_home(target, 'Раздела уже нет.')
            items = self.conn.execute('SELECT * FROM products WHERE section=? ORDER BY sort', (key,)).fetchall()
        rows = [[('%s, %s%s' % (item['title'], rub(item['price_kop']), '' if item['active'] else ', скрыт'), 'sh:p:' + item['sku'],
                  None, item['logo'] or item['emoji'])] for item in items]
        if key != '-':
            rows.append([('Товар', 'sh:np:' + key, None, '➕')])
            rows.append([('Переименовать', 'sh:rs:' + key, None, '✍️'),
                         ('Скрыть раздел' if section['active'] else 'Показать раздел', 'sh:ts:' + key, None, '❌' if section['active'] else '👁')])
        rows.append([('Назад', 'sh:h', None, '⬅️')])
        text = '⚙️ <b>%s</b>%s\n%s' % (esc(section['title']), '' if section['active'] else ', скрыт',
                                        'Товаров нет.' if not items else 'Выбери товар.')
        await self.show(target, (note + '\n\n' if note else '') + text, kb(*rows))

    async def shop_product(self, target, sku, note='', undo=None):
        item = store.product(self.conn, sku)
        if item is None:
            return await self.shop_home(target, note or 'Товара уже нет.')
        section = self.conn.execute('SELECT title FROM sections WHERE key=?', (item['section'],)).fetchone()
        e = 'sh:e:%s:' % sku
        rows = [[('Вернуть как было', 'sh:u:%d' % undo, None, '🔄')]] if undo else []
        rows += [[('Цена', e + 'price', None, '💰'), ('Название', e + 'title', None, '✍️')],
                 [('Коротко', e + 'description', None, '📝'), ('Как работает', e + 'steps', None, '📝')],
                 [('Важно', e + 'notes', None, '❗️'), ('Срок', e + 'period', None, '🗓')],
                 [('Выдача', e + 'delivery', None, '⚡️'), ('Раздел', 'sh:mv:' + sku, None, '📁')],
                 [('Скрыть' if item['active'] else 'Показать', 'sh:t:' + sku, None, '❌' if item['active'] else '👁'),
                  ('Удалить', 'sh:d:' + sku, None, '🗑')],
                 [('Назад', 'sh:s:' + (item['section'] if section else '-'), None, '⬅️')]]
        if item['active'] and item['section'] != store.HIDDEN:
            rows.insert(-2, [('Анонс товара', 'sh:news:' + sku, None, '🆕'), ('Пополнение', 'sh:stock:' + sku, None, '📦')])
        if sku not in seed.PROXY_KINDS and sku != seed.WINDOWS_PRO_SKU:
            rows.insert(-2, [('Оптовые цены', e + 'bulk_prices', None, '🏷')])
        text = texts.admin_product(item, section['title'] if section else '')
        await self.show(target, (note + '\n\n' if note else '') + text, kb(*rows))

    # ----- buttons -----
    async def on_shop_button(self, call):
        if not self.is_admin(call.from_user.id):
            return await call.answer('Недоступно.', show_alert=True)
        try:
            return await self.shop_button(call)
        except ValueError as error:  # the product or section changed meanwhile, or the button is stale
            return await call.answer(str(error)[:190], show_alert=True)

    async def shop_button(self, call):
        parts = call.data.split(':')
        action, arg = parts[1], parts[2] if len(parts) > 2 else ''
        who, now = call.from_user.id, self.now()
        if action == 'h':
            return await self.shop_home(call)
        if action == 's':
            return await self.shop_section(call, arg)
        if action == 'p':
            return await self.shop_product(call, arg)
        if action in ('news', 'stock') and store.product(self.conn, arg):
            self.expect(who, 'shop-' + action, arg)
            await call.answer()
            return await call.message.answer('Сколько штук доступно сейчас? Пришли число.' if action == 'news' else
                                             'Пришли два числа: сколько добавлено и сколько доступно сейчас. Например, <code>20 20</code>.')
        if action == 'e' and len(parts) == 4 and parts[3] in PROMPTS and store.product(self.conn, arg):
            self.expect(who, 'shop-edit', parts[3], arg)
            await call.answer()
            current = store.product(self.conn, arg)
            now_value = rub(current['price_kop']) if parts[3] == 'price' else (current[parts[3]] or 'пусто')
            return await call.message.answer('%s\n\nСейчас:\n<code>%s</code>' % (PROMPTS[parts[3]], esc(now_value)))
        if action in ('t', 'dd', 'm'):
            item = store.product(self.conn, arg)
            if item is None:
                return await self.shop_home(call, 'Товара уже нет.')
            change = ({'op': 'hide' if item['active'] else 'show', 'sku': arg} if action == 't' else {'op': 'delete', 'sku': arg} if action == 'dd'
                      else {'op': 'set', 'sku': arg, 'field': 'section', 'value': self.section_key(parts[3] if len(parts) > 3 else '')})
            event = store.apply_action(self.conn, change, now, who)
            if action == 'dd':
                return await self.show(call, '🗑 «%s» удалён.' % esc(item['title']), kb(
                    [('Вернуть как было', 'sh:u:%d' % event, None, '🔄')], [('К магазину', 'sh:h', None, '⬅️')]))
            return await self.shop_product(call, arg, '✅ Сохранено.', event)
        if action == 'd':
            item = store.product(self.conn, arg)
            if item is None:
                return await self.shop_home(call, 'Товара уже нет.')
            return await self.show(call, '🗑 Удалить «%s»? Заказы по нему останутся в истории.' % esc(item['title']), kb(
                [('Да, удалить', 'sh:dd:' + arg, 'danger'), ('Нет', 'sh:p:' + arg)]))
        if action == 'mv':
            rows = [[(section['title'], 'sh:m:%s:%d' % (arg, number), None, section['logo'] or section['emoji'])]  # an index: sku and key may not fit 64 bytes
                    for number, section in enumerate(store.sections(self.conn, True))]
            return await self.show(call, '📁 В какой раздел перенести?', kb(*rows, [('Назад', 'sh:p:' + arg, None, '⬅️')]))
        if action == 'u':
            sku = store.undo_action(self.conn, int(arg) if arg.isdigit() else 0, now)  # in the loop: a double tap cannot run it twice at once
            return await self.shop_product(call, sku, '🔄 Вернул как было.') if sku else await call.answer('Нечего возвращать.', show_alert=True)
        if action in ('np', 'ns', 'rs'):
            kind = {'np': 'shop-add', 'ns': 'shop-section', 'rs': 'shop-rename'}[action]
            self.expect(who, kind, arg)
            await call.answer()
            return await call.message.answer({'np': 'Пришли название и цену одним сообщением, например: <code>Claude Max 9000</code>',
                                              'ns': 'Пришли название нового раздела, можно с эмодзи в начале: <code>🎵 Spotify</code>',
                                              'rs': 'Пришли новое название раздела.'}[action])
        if action == 'ts':
            await self.db(store.toggle_section, arg)
            return await self.shop_section(call, arg, '✅ Сохранено.')
        if action in ('ok', 'no', 'ua'):
            return await self.on_proposal(call, action, arg)
        await call.answer()

    # ----- typed values -----
    async def on_shop_input(self, message):
        """The next message after an editing button. False when the admin is not editing, so the message goes on as usual."""
        who = message.from_user.id
        ctx = self.context.get(who)
        if not ctx or not ctx['kind'].startswith('shop-'):
            return False
        self.context.pop(who, None)
        if ctx['until'] < self.now():
            return False
        value = (message.text or '').strip()
        if not value:
            self.context[who] = ctx
            await message.answer('Пришли текстом, одним сообщением.')
            return True
        now, kind = self.now(), ctx['kind']
        try:
            if kind in ('shop-news', 'shop-stock'):
                count = 2 if kind == 'shop-stock' else 1
                parts = value.split()
                if len(parts) != count or any(not re.fullmatch(r'[0-9]{1,7}', item) or int(item) <= 0 for item in parts):
                    raise ValueError('нужны положительные числа: %s' % ('добавлено, доступно' if count == 2 else 'доступно'))
                available = int(parts[-1])
                added = int(parts[0]) if count == 2 else None
                await self.news_preview(message, 'restock' if count == 2 else 'new', ctx['text'], added, available)
                return True
            if kind == 'shop-edit':
                field, sku = ctx['text'], ctx['order']
                if field == 'price':
                    found = RUBLES.match(value.replace(' ', '').replace('\xa0', ''))
                    if not found:
                        raise ValueError('цена целым числом рублей, например 1900')
                    change = {'op': 'price', 'sku': sku, 'rub': int(found.group(1))}
                else:
                    change = {'op': 'set', 'sku': sku, 'field': field, 'value': '' if field in ('period', 'bulk_prices') and value == '-' else value}
                event = await self.db(store.apply_action, change, now, who)
                return await self.shop_product(message, sku, '✅ Сохранено.', event) or True
            if kind == 'shop-add':
                found = PRICE.match(value)
                if not found:
                    raise ValueError('нужно название и цена, например «Claude Max 9000»')
                change = {'op': 'add', 'title': found.group(1), 'rub': int(found.group(2)), 'section': ctx['text']}
                event = await self.db(store.apply_action, change, now, who)
                sku = json.loads(self.conn.execute('SELECT detail FROM events WHERE id=?', (event,)).fetchone()['detail'])['action']['sku']
                return await self.shop_product(message, sku, '✅ Товар добавлен. Заполни описание кнопками ниже.', event) or True
            if kind == 'shop-section':
                head, _, rest = value.partition(' ')
                emoji, title = (head, rest.strip()) if rest and not any(ch.isalnum() for ch in head) else ('', value)
                if not 2 <= len(title) <= 40:
                    raise ValueError('название раздела от 2 до 40 знаков')
                key = await self.db(store.add_section, title, emoji, now)
                return await self.shop_section(message, key, '✅ Раздел добавлен.') or True
            if kind == 'shop-rename':
                if not 2 <= len(value) <= 40:
                    raise ValueError('название раздела от 2 до 40 знаков')
                await self.db(store.rename_section, ctx['text'], value)
                return await self.shop_section(message, ctx['text'], '✅ Сохранено.') or True
        except ValueError as error:
            self.context[who] = ctx
            await message.answer('❗️ %s. Пришли ещё раз.' % esc(str(error)))
            return True
        return False

    def section_key(self, number):
        sections = store.sections(self.conn, True)
        if not number.isdigit() or int(number) >= len(sections):
            raise ValueError('Раздела уже нет, открой /shop заново.')
        return sections[int(number)]['key']

    # ----- changes asked in a plain message -----
    def catalog_state(self):
        sections = [{'key': row['key'], 'title': row['title']} for row in store.sections(self.conn, True)]
        products = [{'sku': row['sku'], 'title': row['title'], 'section': row['section'], 'rub': row['price_kop'] // 100,
                     'active': bool(row['active']), 'tagline': row['description'], 'steps': row['steps'], 'notes': row['notes'],
                     'period': row['period'], 'delivery': row['delivery']}
                    for row in self.conn.execute('SELECT * FROM products WHERE section!=? ORDER BY sort', (store.HIDDEN,))]
        return {'sections': sections, 'products': products}

    async def propose_catalog(self, owner, actions, source_key):
        good, bad = await self.db(store.check_actions, actions)
        if not good and not bad:
            return
        lines = ['🛍 <b>Изменения в магазине</b>']
        lines += [esc(store.describe(self.conn, action)) for action in good]
        lines += ['❗️ Не понял: %s' % esc(reason) for reason in bad]
        markup = None
        if good:
            pid = secrets.token_hex(4)
            await self.db(tickets.kv_set, 'catalog-proposal:' + pid, json.dumps({'actions': good, 'by': owner, 'at': self.now()}, ensure_ascii=False))
            lines.append('\nПрименить?')
            markup = kb([('Применить', 'sh:ok:' + pid, 'success'), ('Отмена', 'sh:no:' + pid, 'danger')])
        while len('\n'.join(lines)) > 4000:  # whole lines, so no HTML entity is cut
            lines.pop(-2 if good else -1)
        await self.bot.send_message(owner, '\n'.join(lines), reply_markup=markup)

    async def on_proposal(self, call, action, pid):
        key = ('catalog-applied:' if action == 'ua' else 'catalog-proposal:') + pid
        raw = tickets.kv_get(self.conn, key)
        state = json.loads(raw) if raw else None
        if state is None or state['by'] != call.from_user.id:
            return await call.answer('Это предложение уже обработано.', show_alert=True)
        tickets.kv_delete(self.conn, key)  # read and delete with no await between: a double tap finds nothing
        now = self.now()
        if action == 'no':
            return await self.show(call, '❌ Отменено, магазин не менял.')
        if action == 'ua':
            failed = []
            for event in reversed(state['events']):
                try:
                    store.undo_action(self.conn, event, now)
                except ValueError as error:
                    failed.append('❗️ ' + esc(str(error)))
            return await self.show(call, '\n'.join(['🔄 Вернул всё как было.' if not failed else '🔄 Вернул, кроме:'] + failed))
        events, done = [], []
        for change in state['actions']:
            try:
                line = store.describe(self.conn, change)  # before the change: a price line shows the old price
                events.append(store.apply_action(self.conn, change, now, call.from_user.id))
                done.append('✅ ' + esc(line))
            except ValueError as error:
                done.append('❗️ %s' % esc(str(error)))
        markup = None
        if events:
            await self.db(tickets.kv_set, 'catalog-applied:' + pid, json.dumps({'events': events, 'by': call.from_user.id}))
            markup = kb([('Вернуть всё как было', 'sh:ua:' + pid, None, '🔄')])
        await self.show(call, '🛍 <b>Готово</b>\n' + '\n'.join(done) + '\n\nPocket Windows и сайт подхватят изменения сами, в течение 10 минут.', markup)
