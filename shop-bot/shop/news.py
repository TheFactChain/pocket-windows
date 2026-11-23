"""Shop announcements. Preview first, then enqueue one delivery per buyer."""
import asyncio
import secrets

from . import inventory, outbox, store, texts, youproxy
from .db import tx

def proxy_announcement(item):
    rub = texts.rub
    week, month = (rub(youproxy.plan_price(item, days)) for days in (7, 30))
    week_pair, month_pair = (rub(youproxy.plan_price(item, days, 2) * 2) for days in (7, 30))
    pair = min(youproxy.savings_percent(item, days, 2) for days in (7, 30))
    best = youproxy.savings_percent(item, 7, youproxy.PRICE_TIERS[-1][0])
    return (
        '🌐 <b>Резидентские прокси стали доступнее</b>\n\n'
        'Премиум-прокси с постоянным IP для браузеров и приложений с HTTP или SOCKS5.\n\n'
        f'💎 <b>Один адрес</b>\n7 дней за <b>{week}</b>\n30 дней за <b>{month}</b>\n\n'
        f'🎁 <b>Два адреса со скидкой {pair}%</b>\n7 дней за <b>{week_pair}</b>\n30 дней за <b>{month_pair}</b>\n'
        f'На большой заказ на неделю скидка до <b>{best}%</b>.\n\n'
        '🇺🇸 <b>Рекомендуем США.</b> Другие страны увидишь при выборе.\n'
        '🇩🇪 С обычного прокси в Германии можно перейти на резидентский в той же стране, когда она есть в списке.\n'
        '🇰🇿 Для перехода с прокси в Казахстане выбери другую страну. Поддержка поможет.\n\n'
        'Обычные IPv4 уходят из продажи. Действующий профиль доступен до конца оплаченного срока.\n\n'
        'Открой «Резидентские прокси» в FactChain Store. После оплаты я пришлю настройки в «Моих прокси» '
        'и напомню о продлении перед окончанием срока.'
    )


def draft(conn, owner, kind, sku, added, available, now, *, allow_unlimited=False):
    with tx(conn):
        return draft_locked(conn, owner, kind, sku, added, available, now, allow_unlimited=allow_unlimited)


def draft_locked(conn, owner, kind, sku, added, available, now, *, allow_unlimited=False, allow_empty=False):
    quantity_required = kind != 'isp' and not (kind == 'new' and available is None and allow_unlimited)
    minimum = 0 if allow_empty else 1
    if kind not in ('new', 'restock', 'isp') or quantity_required and (type(available) is not int or available < minimum):
        raise ValueError('Укажи доступное количество товара.')
    if kind == 'restock' and (type(added) is not int or added < 1):
        raise ValueError('Укажи количество добавленного товара.')
    preview, _ = content(conn, {'kind': kind, 'sku': sku, 'added': added, 'available': available})
    nid = secrets.token_hex(6)
    conn.execute('INSERT INTO shop_news(id,owner_id,kind,sku,added,available,created_at,preview_text) VALUES (?,?,?,?,?,?,?,?)',
              (nid, owner, kind, sku, added, available, now, preview))
    return nid


def content(conn, row):
    if row['kind'] == 'isp':
        item = store.product(conn, youproxy.SKU)
        if not item or not item['active']:
            raise ValueError('Резидентские прокси сейчас недоступны.')
        return proxy_announcement(item), []
    item = store.product(conn, row['sku'])
    section = conn.execute('SELECT active FROM sections WHERE key=?', (item['section'],)).fetchone() if item else None
    if not item or not item['active'] or item['section'] == store.HIDDEN or (section is not None and not section['active']):
        raise ValueError('Товар недоступен. Открой каталог и создай новое объявление.')
    title = '📦 <b>Пополнение товара!</b>' if row['kind'] == 'restock' else '🆕 <b>Новый товар в магазине</b>'
    lines = [title, '', '<b>%s</b>' % texts.esc(item['title'])]
    if row['kind'] == 'restock':
        lines.append('➕ Добавлено <b>%d шт.</b>' % row['added'])
    lines.append('📦 Доступно к заказу' if row['available'] is None else '📦 Доступно сейчас <b>%d шт.</b>' % row['available'])
    lines.append('🏷 Цена <b>%s</b>' % texts.rub(item['price_kop']))
    nid = dict(row).get('id')
    source = 'news_' + nid if nid else ''
    return '\n'.join(lines), ([('Открыть товар', 'p:%s:%s' % (row['sku'], source), 'primary', '🛍')],)


def queue(conn, nid, owner, approved, now, serialize_markup, isp_countries=None, *, check_stock=False):
    with tx(conn):
        row = conn.execute('SELECT * FROM shop_news WHERE id=? AND owner_id=? AND queued_at IS NULL', (nid, owner)).fetchone()
        if not row:
            raise ValueError('Объявление уже отправлено в очередь или отменено.')
        if approved:
            if check_stock and row['kind'] != 'isp' and inventory.info(conn, row['sku'], now)['available'] != row['available']:
                raise ValueError('Остаток изменился. Создай новый предпросмотр.')
            text, markup = content(conn, row)
            if text != row['preview_text']:
                raise ValueError('Товар или текст изменился. Открой новый предпросмотр перед отправкой.')
            if row['kind'] == 'isp':
                if conn.execute("SELECT 1 FROM shop_news WHERE kind='isp' AND queued_at IS NOT NULL").fetchone():
                    raise ValueError('Новость о резидентских прокси уже поставлена в очередь.')
                item = store.product(conn, youproxy.SKU)
                if not item or not item['active'] or item['price_kop'] != 99000 or not {'USA', 'DEU'}.issubset(isp_countries or ()):
                    raise ValueError('Проверь цену 990 ₽ за 30 дней и доступность резидентских прокси в США и Германии у YouProxy перед рассылкой.')
            markup = serialize_markup(markup) if markup else None
            users = conn.execute('SELECT id FROM users WHERE banned=0 AND id>0').fetchall()
            for user in users:
                outbox.enqueue(conn, 'news:%s:%d' % (nid, user['id']), 'broadcast',
                               {'chat': user['id'], 'text': text, 'markup': markup}, now)
            conn.execute('UPDATE shop_news SET queued_at=?,recipient_count=? WHERE id=?', (now, len(users), nid))
            return len(users)
        conn.execute('DELETE FROM shop_news WHERE id=?', (nid,))
        return 0


class NewsDesk:
    async def on_isp_launch(self, message):
        if self.is_admin(message.from_user.id):
            await self.news_preview(message, 'isp')

    async def news_preview(self, message, kind, sku=None, added=None, available=None):
        from .ui import kb

        nid = await self.db(draft, message.from_user.id, kind, sku, added, available, self.now())
        row = self.conn.execute('SELECT * FROM shop_news WHERE id=?', (nid,)).fetchone()
        _, rows = content(self.conn, row)
        buttons = ', '.join(button[0] for menu_row in rows for button in menu_row)
        footer = '\n\nКнопки\n' + buttons if buttons else ''
        await message.answer('👁 <b>Предпросмотр рассылки</b>\n\n' + row['preview_text'] + footer, reply_markup=kb(
            [('Разослать пользователям', 'news:yes:' + nid, 'primary', '📣')],
            [('Отмена', 'news:no:' + nid, None, '⬅️')]))

    async def on_news_confirm(self, call):
        from .ui import kb

        if not self.is_admin(call.from_user.id) or call.message is None or call.message.chat.type != 'private':
            return await call.answer('Недоступно.', show_alert=True)
        _, choice, nid = call.data.split(':', 2)
        approved = choice == 'yes'
        try:
            countries = None
            row = self.conn.execute('SELECT kind FROM shop_news WHERE id=? AND owner_id=? AND queued_at IS NULL',
                                    (nid, call.from_user.id)).fetchone()
            if approved and row and row['kind'] == 'isp':
                from . import youproxy_api

                try:
                    countries = await asyncio.to_thread(youproxy_api.available_countries, self.cfg.get('youproxy_api_key', ''))
                except youproxy.SupplierError:
                    return await call.answer('Не удалось проверить страны YouProxy. Попробуй позже.', show_alert=True)
            count = await self.db(queue, nid, call.from_user.id, approved, self.now(),
                                  lambda rows: kb(*rows).model_dump_json(exclude_none=True), countries)
        except ValueError as error:
            return await call.answer(str(error), show_alert=True)
        await self.show(call, '✅ В очереди на отправку: <b>%d</b>.' % count if approved else 'Рассылка отменена.')
