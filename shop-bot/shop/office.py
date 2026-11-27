"""Owner-only HTTP interface over the shop's catalog, orders and storefront."""
import asyncio
import hashlib
import json
import re
import time
from pathlib import Path

from aiohttp import web

from . import emoji, flows, inventory, metrics, news, office_auth, office_news, office_orders, order_ledger, outbox, seed, store, texts, youproxy, youproxy_api
from .db import tx
from .ui import kb

PREFIX = office_auth.PREFIX
STOCK_MODES = ('unlimited', 'tracked', 'supplier')
PRODUCT_FIELDS = {name: limit for name, (_, limit) in store.EDITABLE.items() if name not in ('section', 'bulk_prices')}
PRODUCT_FIELDS.update(details=1200, includes=1200, needs=1200, ask=600, emoji=16, icon=40)
IMAGE = re.compile(r'[a-f0-9]{64}\.(?:png|jpg|webp)\Z')
BANNER = re.compile(r'[a-zA-Z0-9_-]{1,50}\.(?:png|jpg|jpeg|webp)\Z')
ID = re.compile(r'[a-zA-Z0-9_:-]{1,64}\Z')
IMAGE_MAX = 2 * 1024 * 1024


class Conflict(ValueError):
    pass


def _revision(row, *extra):
    raw = json.dumps([dict(row), *extra], ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(raw).hexdigest()[:24]


def _integer(value, title, lo=0, hi=10**8):
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError('Проверь поле «%s».' % title)
    return value


def _text(value, title, size, empty=True):
    if not isinstance(value, str) or len(value.strip()) > size or not empty and not value.strip():
        raise ValueError('Проверь поле «%s».' % title)
    return value.strip()


def _active(value):
    if type(value) not in (bool, int) or value not in (0, 1):
        raise ValueError('Укажи видимость.')
    return int(value)


def _logo(value):
    value = _text(value, 'Иконка', 24)
    if value and (not value.isascii() or not value.isdecimal()):
        raise ValueError('Некорректный код премиум-эмодзи.')
    return value


def product_obj(conn, row, now):
    stock = inventory.info(conn, row['sku'], now)
    version_data = {key: value for key, value in stock.items() if key not in ('available', 'reserved')}
    return {**dict(row), **stock, 'id': row['sku'], 'category': row['section'],
            'revision': _revision(row, version_data),
            'image_url': '/pocket-shop/v1/media/' + stock['image_id'] if stock['image_id'] else '',
            'low': stock['mode'] == 'tracked' and stock['available'] <= stock['low_threshold']}


def _product(conn, sku, now):
    row = store.product(conn, sku)
    if not row:
        raise web.HTTPNotFound()
    return product_obj(conn, row, now)


def _section(row):
    if not row:
        raise web.HTTPNotFound()
    return dict(row, id=row['key'], revision=_revision(row))


def _match(data, item):
    if data.get('revision') != item['revision']:
        raise Conflict('Запись уже изменилась. Обнови данные и повтори правку.')


def _save_product(conn, data, sku, owner, now, uploads):
    with tx(conn):
        if sku:
            old = _product(conn, sku, now)
            _match(data, old)
        else:
            source = data.get('copy_from')
            old = _product(conn, source, now) if source else {}
        title = _text(data.get('title', old.get('title', '')), 'Название', 60, False)
        price = _integer(data.get('price_kop', old.get('price_kop')), 'Цена', 100)
        section = _text(data.get('section', data.get('category', old.get('section', ''))), 'Раздел', 32)
        if section and section != store.HIDDEN and not conn.execute('SELECT 1 FROM sections WHERE key=?', (section,)).fetchone():
            raise ValueError('Раздел не найден.')
        logo = _logo(data.get('logo', old.get('logo', '')))
        image_id = _text(data.get('image_id', old.get('image_id', '')), 'Изображение', 70)
        if image_id and (not IMAGE.fullmatch(image_id) or not uploads or not (uploads / image_id).is_file()):
            raise ValueError('Изображение не найдено в библиотеке.')
        fields = {name: _text(data.get(name, old.get(name, '')), name, limit) for name, limit in PRODUCT_FIELDS.items()}
        sort = _integer(data.get('sort', old.get('sort', 100)), 'Порядок', -10000, 100000)
        period_days = _integer(data.get('period_days', old.get('period_days', 0)), 'Период', 0, 3650)
        active = _active(data.get('active', old.get('active', 1) if sku else 1))
        site_visible = _active(data.get('site_visible', old.get('site_visible', 0) if sku else 0))
        raw_bulk = _text(data.get('bulk_prices', old.get('bulk_prices', '')), 'Оптовые цены', 100)
        fields.update(title=title, price_kop=price, section=section, category=section, logo=logo, sort=sort,
                      active=active, site_visible=site_visible, bulk_prices='', period_days=period_days, updated_at=now)
        new = sku is None
        if new:
            sku = data.get('sku') or store.make_sku(conn, title)
            if not isinstance(sku, str) or not store.SKU.fullmatch(sku):
                raise ValueError('Используй от 2 до 32 латинских букв, цифр и дефисов в коде товара.')
            if store.product(conn, sku):
                raise Conflict('Этот код уже занят.')
            names = ('sku', *fields)
            conn.execute('INSERT INTO products(%s) VALUES (%s)' % (','.join(names), ','.join('?' for _ in names)),
                         (sku, *fields.values()))
        else:
            conn.execute('UPDATE products SET %s WHERE sku=?' % ','.join(k + '=?' for k in fields), (*fields.values(), sku))
        if raw_bulk:
            tier = store._check(conn, {'op': 'set', 'sku': sku, 'field': 'bulk_prices', 'value': raw_bulk})
            conn.execute('UPDATE products SET bulk_prices=? WHERE sku=?', (tier['value'], sku))
        mode = data.get('mode', old.get('mode', 'unlimited') if not new else 'unlimited')
        mode = 'supplier' if mode == 'on_demand' else mode
        if mode not in STOCK_MODES:
            raise ValueError('Некорректный режим наличия.')
        quantity = data.get('quantity', old.get('quantity') if not new else None)
        threshold = data.get('low_threshold', old.get('low_threshold', 0))
        cost = data.get('cost_kop', old.get('cost_kop'))
        inventory.configure(conn, sku, mode, quantity, threshold, cost, owner, now, 'Изменение карточки', image_id)
        store.event(conn, None, 'office-product', {'sku': sku, 'owner': owner, 'new': new}, now)
        item = _product(conn, sku, now)
        added = (item['quantity'] or 0) - (old.get('quantity') or 0) if old.get('mode') == 'tracked' and mode == 'tracked' else 0
        created = new or not old.get('active', True) and not conn.execute(
            "SELECT 1 FROM shop_news WHERE sku=? AND kind='new'", (sku,)).fetchone()
        announcement = office_news.automatic(conn, item, owner, now, new=created, added=added)
        return {**item, 'announcement': announcement}


def _save_section(conn, data, key, owner, now):
    with tx(conn):
        old = _section(conn.execute('SELECT * FROM sections WHERE key=?', (key,)).fetchone()) if key else {}
        if key:
            _match(data, old)
        title = _text(data.get('title', old.get('title', '')), 'Название', 40, False)
        emoji_text = _text(data.get('emoji', old.get('emoji', '')), 'Эмодзи', 16)
        blurb = _text(data.get('blurb', old.get('blurb', '')), 'Описание', 200)
        logo = _logo(data.get('logo', old.get('logo', '')))
        active = _active(data.get('active', old.get('active', 1)))
        sort = _integer(data.get('sort', old.get('sort', 100)), 'Порядок', -10000, 100000)
        if key is None:
            key = data.get('key') or store.make_sku(conn, title)
            if not isinstance(key, str) or key == store.HIDDEN or not store.SKU.fullmatch(key):
                raise ValueError('Укажи короткий код раздела латинскими буквами.')
            if conn.execute('SELECT 1 FROM sections WHERE key=?', (key,)).fetchone():
                raise Conflict('Этот раздел уже существует.')
            conn.execute('INSERT INTO sections(title,emoji,blurb,logo,active,sort,key) VALUES (?,?,?,?,?,?,?)',
                         (title, emoji_text, blurb, logo, active, sort, key))
        else:
            conn.execute('UPDATE sections SET title=?,emoji=?,blurb=?,logo=?,active=?,sort=? WHERE key=?',
                         (title, emoji_text, blurb, logo, active, sort, key))
        store.event(conn, None, 'office-section', {'key': key, 'owner': owner}, now)
        return _section(conn.execute('SELECT * FROM sections WHERE key=?', (key,)).fetchone())


def _refund(conn, row, data, owner, now):
    amount = _integer(data.get('amount_kop'), 'Сумма возврата', 1)
    reference = _text(data.get('reference'), 'Номер операции', 64, False)
    if any(ord(char) < 32 for char in reference):
        raise ValueError('Проверь номер операции.')
    reason = _text(data.get('reason', ''), 'Причина', 240)
    first_minute = row['created_at'] - row['created_at'] % 60
    occurred = _integer(data.get('occurred_at', now), 'Дата возврата', first_minute, now + 60)
    return office_orders.refund(conn, row['id'], data.get('payment_id'), amount, occurred, reference, reason, owner, now)


def _markup(rows):
    return kb(*rows).model_dump_json(exclude_none=True)


def _order_notice(conn, action, row, now):
    oid, text, markup = row['id'], None, None
    if action == 'take':
        key, text = 'take:' + oid, '🛠 Начали оформлять заказ %s. Напишем, когда он будет готов.' % oid
    elif action == 'deliver':
        key, text = 'done:' + oid, texts.delivered(row)
    elif action == 'reject_review':
        key, text = 'no:%s:%d' % (oid, now), texts.not_found(row)
        markup = _markup(([('Реквизиты для оплаты', 'pay:%s:sbp' % oid)],))
    elif action == 'accept_review' and (row['sku'] not in seed.PROXY_KINDS and row['sku'] != seed.WINDOWS_PRO_SKU):
        if inventory.blocked(conn, oid):
            key, text = 'stock-wait:' + oid, 'Оплата получена. Для выдачи требуется пополнение. Сообщим, когда заказ будет готов.'
        else:
            product = store.product(conn, row['sku'])
            ask = product['ask'] if product else ''
            key, text = 'paid:' + oid, texts.paid(row, product['delivery'] if product else '', ask)
            markup = _markup(([('Отправить данные', 'ans:' + oid, 'primary')],)) if ask else None
    if text:
        outbox.enqueue(conn, key, 'text', {'chat': row['user_id'], 'text': text, 'markup': markup}, now)


def add_routes(app, conn, cfg, *, pictures=None, uploads=None, banners=None, on_order=None, youproxy_key=''):
    office_auth.add_routes(app, conn, cfg)

    def private(method, path, handler):
        async def call(request):
            now = int(time.time())
            if not cfg:
                return web.json_response({'error': 'Админка ещё не включена.'}, status=503)
            token = request.cookies.get(office_auth.SESSION_COOKIE)
            owner = office_auth.current(conn, cfg, token, now)
            if owner is None:
                return web.json_response({'error': 'Войди как владелец.'}, status=401,
                                         headers={'Cache-Control': 'no-store'})
            if method not in ('GET', 'HEAD') and (request.headers.get('Origin') != cfg.origin or not office_auth._same(
                    request.headers.get('X-CSRF-Token'), office_auth.csrf(cfg, token))):
                return web.json_response({'error': 'Проверка запроса не пройдена.'}, status=403)
            try:
                response = await handler(request, owner, now)
            except (ValueError, TypeError, KeyError, web.HTTPNotFound) as error:
                status = 409 if isinstance(error, (Conflict, office_orders.RefundConflict)) else 404 if isinstance(error, web.HTTPNotFound) else 400
                message = str(error) if isinstance(error, ValueError) else 'Запись не найдена.' if status == 404 else 'Проверь данные формы.'
                issue = {'error': message}
                if isinstance(error, flows.ValidationError) and error.node:
                    issue['node'] = error.node
                response = web.json_response(issue, status=status)
            response.headers['Cache-Control'] = 'no-store'
            return response
        app.router.add_route(method, PREFIX + path, call)

    async def body(request):
        if request.content_type != 'application/json':
            raise ValueError('Отправь данные формы.')
        result = await request.json()
        if not isinstance(result, dict):
            raise ValueError('Проверь данные формы.')
        return result

    async def session(request, owner, now):
        return web.json_response({'owner': owner, 'csrf': office_auth.csrf(cfg, request.cookies[office_auth.SESSION_COOKIE])})

    async def products(request, owner, now):
        sku = request.match_info.get('sku')
        if request.method == 'GET':
            if sku:
                return web.json_response(_product(conn, sku, now))
            rows = conn.execute('SELECT * FROM products ORDER BY sort,title').fetchall()
            return web.json_response([product_obj(conn, row, now) for row in rows])
        value = _save_product(conn, await body(request), sku, owner, now, uploads)
        return web.json_response(value, status=201 if request.method == 'POST' else 200)

    async def sections(request, owner, now):
        if request.method == 'GET':
            return web.json_response([_section(row) for row in store.sections(conn, everything=True)])
        return web.json_response(_save_section(conn, await body(request), request.match_info.get('key'), owner, now),
                                 status=201 if request.method == 'POST' else 200)

    async def stock(request, owner, now):
        sku = request.match_info.get('sku')
        if not sku:
            rows = conn.execute('SELECT * FROM products ORDER BY sort,title').fetchall()
            return web.json_response([value for row in rows if (value := product_obj(conn, row, now))['mode'] != 'unlimited'])
        announcement = None
        if request.method == 'POST':
            data = await body(request)
            with tx(conn):
                item = _product(conn, sku, now)
                _match(data, item)
                if item['mode'] != 'tracked':
                    raise ValueError('У товара нет числового остатка.')
                inventory.configure(conn, sku, item['mode'], data.get('quantity'), item['low_threshold'],
                                    item['cost_kop'], owner, now, _text(data.get('reason'), 'Причина', 240, False))
                updated = _product(conn, sku, now)
                announcement = office_news.automatic(conn, updated, owner, now, added=updated['quantity'] - item['quantity'])
        item = _product(conn, sku, now)
        movements = [dict(move) for move in conn.execute(
            'SELECT * FROM shop_stock_moves WHERE sku=? ORDER BY id DESC LIMIT 100', (sku,))]
        return web.json_response({'item': item, 'movements': movements, 'announcement': announcement})

    async def supplier(request, owner, now):
        params = request.query
        country, days = params.get('country'), params.get('days')
        if country is None and days is None:
            return web.json_response({'countries': [{'code': code, 'name': name} for code, name in youproxy.COUNTRIES.items()]})
        if country not in youproxy.COUNTRIES or days not in ('7', '30'):
            raise ValueError('Выбери страну и срок.')
        try:
            price = await asyncio.to_thread(youproxy_api.quote, youproxy_key, country, int(days), 1)
        except youproxy.SupplierError:
            return web.json_response({'status': 'unknown', 'currency': 'USD', 'price': None})
        return web.json_response({'status': 'available', 'currency': 'USD', 'price': str(price)})

    async def orders(request, owner, now):
        oid = request.match_info.get('oid')
        if not oid:
            sku, bucket = (request.query.get(key, '') for key in ('sku', 'work_bucket'))
            if bucket not in ('', 'review', 'issue', 'problem', 'none'):
                raise ValueError('Неизвестный фильтр заказов.')
            orders = [office_orders.summary(conn, row) for row in conn.execute(
                "SELECT * FROM orders WHERE (?='' OR sku=?) ORDER BY created_at DESC LIMIT 1000", (sku, sku))]
            return web.json_response([row for row in orders if not bucket or row['work_bucket'] == bucket])
        row = store.order(conn, oid)
        if row is None:
            raise web.HTTPNotFound()
        if request.method == 'POST':
            data = await body(request)
            action = data.get('action')
            if action in ('take', 'deliver') and office_orders.summary(conn, row)['automatic']:
                raise ValueError('У этого товара отдельный порядок выдачи в Telegram.')
            if action == 'refund_record':
                row = _refund(conn, row, data, owner, now)
            elif action == 'refund_bonus':
                row = office_orders.refund_bonus(conn, oid, owner, now)
            elif action == 'resolve_supplier_refund':
                row = office_orders.resolve_supplier_refund(conn, oid, owner, now,
                                                            _text(data.get('note'), 'Результат сверки', 240, False))
            elif action == 'cost':
                cost, fee = (data.get(name) for name in ('cost_kop', 'fee_kop'))
                usd, rate = (data.get(name) for name in ('vendor_minor', 'usd_rate_kop'))
                if usd is not None or rate is not None:
                    usd = _integer(usd, 'Себестоимость, центы USD')
                    rate = _integer(rate, 'Курс, копейки за USD', 1, 10**6)
                    cost = (usd * rate + 50) // 100
                for amount in (cost, fee):
                    if amount is not None:
                        _integer(amount, 'Расходы', 0)
                with tx(conn):
                    if usd is not None:
                        conn.execute('INSERT INTO shop_office_vendor_cost VALUES (?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET '
                                     'vendor_minor=excluded.vendor_minor,usd_rate_kop=excluded.usd_rate_kop,updated_at=excluded.updated_at',
                                     (oid, usd, rate, now))
                    else:
                        conn.execute('DELETE FROM shop_office_vendor_cost WHERE order_id=?', (oid,))
                    metrics.set_cost(conn, oid, cost, fee, now)
                    store.event(conn, oid, 'office-cost', {'actor': owner}, now)
            else:
                def changed(updated):
                    _order_notice(conn, action, updated, now)

                def confirm():
                    payment_id = data.get('payment_id')
                    if payment_id is not None:
                        payment_id = _text(payment_id, 'Платёж', 64, False)
                    amount = data.get('amount_kop')
                    if amount is not None:
                        amount = _integer(amount, 'Подтверждённая сумма', 1)
                    return store.accept_review(conn, oid, now, changed=changed, payment_id=payment_id, amount=amount)

                operations = {'take': lambda: store.take(conn, oid, owner, now, changed=changed),
                              'deliver': lambda: store.deliver(conn, oid, now, changed=changed, actor=owner,
                                                               note=_text(data.get('note', ''), 'Заметка', 240)),
                              'accept_review': confirm,
                              'reject_review': lambda: store.reject_review(conn, oid, now, changed=changed)}
                if action not in operations:
                    raise ValueError('Действие неизвестно.')
                row = operations[action]()
                if row is None:
                    raise Conflict('Заказ уже изменился или для выдачи нужен остаток.')
                if on_order:
                    await on_order(action, row)
        pays = order_ledger.refundable(conn, oid)
        refunds = order_ledger.refunds(conn, oid)
        costs = conn.execute("SELECT cost_kop,fee_kop FROM metric_events WHERE order_id=? AND kind IN ('paid','cost_update') "
                             "ORDER BY kind='cost_update' DESC,ts DESC,rowid DESC LIMIT 1", (oid,)).fetchone()
        vendor = conn.execute('SELECT vendor_minor,usd_rate_kop FROM shop_office_vendor_cost WHERE order_id=?', (oid,)).fetchone()
        summary = office_orders.summary(conn, row, payments=pays, refunds=refunds)
        return web.json_response({'order': summary, 'buyer': summary['buyer'], 'payments': pays,
                                  'history': office_orders.history(conn, oid),
                                  'issuance': office_orders.issuance(conn, row, summary['buyer']),
                                  'refunds': [{**refund, 'actor_label': office_orders.actor_label(conn, refund['actor'])} for refund in refunds],
                                  'costs': {**(dict(costs) if costs else {}), **(dict(vendor) if vendor else {})}})

    async def media(request, owner, now):
        if request.method == 'GET':
            icons = [{'id': iid, 'label': char, 'emoji': symbol, 'url': '/pocket-shop/v1/emoji/%s.png' % iid
                      if pictures and (pictures / (iid + '.png')).is_file() else ''}
                     for symbol, (iid, char) in emoji.UI_ICONS.items()]
            seen_icons = {item['id'] for item in icons}
            for brand in emoji.BRAND_ICONS:
                iid = brand['id']
                if iid not in seen_icons:
                    seen_icons.add(iid)
                    icons.append({'id': iid, 'label': brand.get('label', ''), 'emoji': brand.get('emoji', ''),
                                  'url': '/pocket-shop/v1/emoji/%s.png' % iid
                                  if pictures and (pictures / (iid + '.png')).is_file() else ''})
            banners_list = [{'id': path.name, 'url': '/pocket-shop/v1/banner/' + path.name, 'label': path.stem}
                            for path in sorted(banners.iterdir()) if path.is_file() and BANNER.fullmatch(path.name)] \
                if banners and banners.is_dir() else []
            uploads_list = [{'id': path.name, 'url': '/pocket-shop/v1/media/' + path.name, 'label': path.name[:12]}
                            for path in sorted(uploads.iterdir()) if path.is_file() and IMAGE.fullmatch(path.name)] \
                if uploads and uploads.is_dir() else []
            return web.json_response({'icons': icons, 'banners': banners_list, 'uploads': uploads_list})
        types = {'image/png': ('png', b'\x89PNG\r\n\x1a\n'), 'image/jpeg': ('jpg', b'\xff\xd8\xff'),
                 'image/webp': ('webp', b'RIFF')}
        if not uploads or request.content_type not in types:
            raise ValueError('Выбери PNG, JPEG или WebP.')
        content = bytearray()
        async for chunk in request.content.iter_chunked(65536):
            content.extend(chunk)
            if len(content) > IMAGE_MAX:
                return web.json_response({'error': 'Размер изображения до 2 МБ.'}, status=413)
        suffix, magic = types[request.content_type]
        if not content.startswith(magic) or len(content) < 24 or suffix == 'webp' and content[8:12] != b'WEBP':
            raise ValueError('Формат изображения не соответствует файлу.')
        name = hashlib.sha256(content).hexdigest() + '.' + suffix
        def upload():
            import os
            import tempfile
            uploads.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=uploads, delete=False) as pending:
                pending.write(content)
            os.replace(pending.name, uploads / name)
        await asyncio.to_thread(upload)
        return web.json_response({'id': name, 'url': '/pocket-shop/v1/media/' + name, 'label': name[:12]}, status=201)

    async def announcements(request, owner, now):
        nid = request.match_info.get('nid')
        if request.method == 'GET':
            return web.json_response([office_news.status(conn, row) for row in conn.execute(
                'SELECT * FROM shop_news WHERE owner_id=? ORDER BY created_at DESC LIMIT 100', (owner,))])
        data = await body(request)
        if nid:
            if data.get('approved') is not True:
                raise ValueError('Сначала подтверди отправку.')
            count = news.queue(conn, nid, owner, True, now, _markup, check_stock=True)
            return web.json_response({'id': nid, 'recipients': count, 'queued': count})
        sku = data.get('sku')
        if not isinstance(sku, str):
            raise ValueError('Выбери товар.')
        item = _product(conn, sku, now)
        kind = data.get('kind')
        if kind not in ('new', 'restock') or kind == 'restock' and item['mode'] != 'tracked':
            raise ValueError('Пополнение доступно для складского товара.')
        nid = news.draft(conn, owner, kind, sku, data.get('added'), item['available'], now, allow_unlimited=True)
        return web.json_response(office_news.draft_info(conn, nid), status=201)

    async def graph(request, owner, now):
        part = request.match_info.get('part')
        if request.method == 'GET':
            return web.json_response(flows.state(conn))
        data = await body(request)
        if part == 'publish':
            return web.json_response(flows.publish(conn, data.get('revision'), owner, now))
        if part == 'rollback':
            value = flows.rollback(conn, data.get('version'), owner, now)
            store.log(conn, None, 'office-flow-restore', {'actor': owner, 'version': value['published']}, now)
            return web.json_response(value)
        if part == 'preview':
            return web.json_response(flows.preview(conn, data.get('graph'), data.get('channel'), data.get('node')))
        return web.json_response(flows.save(conn, data.get('graph'), data.get('revision'), owner, now))

    async def report(request, owner, now):
        query = request.query
        payload = await asyncio.to_thread(metrics.report, conn, now, int(query.get('days', '30')),
                                          query.get('sku', ''), query.get('channel', ''), query.get('source', ''),
                                          country=query.get('country', ''), term=query.get('term', ''))
        return web.json_response(payload)

    for method, path, handler in [
        ('GET', '/session', session),
        ('GET', '/products', products), ('GET', '/products/{sku}', products), ('POST', '/products', products), ('PUT', '/products/{sku}', products),
        ('GET', '/sections', sections), ('POST', '/sections', sections), ('PUT', '/sections/{key}', sections),
        ('GET', '/stock', stock), ('GET', '/stock/{sku}', stock), ('POST', '/stock/{sku}', stock), ('GET', '/supplier', supplier),
        ('GET', '/orders', orders), ('GET', '/orders/{oid}', orders), ('POST', '/orders/{oid}', orders),
        ('GET', '/media', media), ('POST', '/media', media),
        ('GET', '/news', announcements), ('POST', '/news', announcements), ('POST', '/news/{nid}', announcements),
        ('GET', '/flows', graph), ('PUT', '/flows', graph), ('POST', '/flows/{part:publish|rollback|preview}', graph),
        ('GET', '/metrics', report),
    ]:
        private(method, path, handler)

    async def asset(request):
        name, kind = request.match_info['name'], request.match_info['kind']
        pattern, folder = (IMAGE, uploads) if kind == 'media' else (BANNER, banners)
        path = Path(folder) / name if folder and pattern.fullmatch(name) else None
        if path is None or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={'Cache-Control': 'public, max-age=86400', 'X-Content-Type-Options': 'nosniff'})

    app.router.add_get('/pocket-shop/v1/{kind:media|banner}/{name}', asset)
