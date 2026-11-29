"""Orders and payments: the one place where an order changes state.

Every payment result, from a webhook or from the periodic check, goes through apply_result. It is idempotent
and safe against repeats, late payments, wrong amounts and two payments for one order.
"""
import json
import re
import secrets
import time
from dataclasses import dataclass

from . import inventory, metrics, order_ledger, seed, youproxy
from .db import tx
from .receipt_email import normalize_receipt_email

PENDING, PAID, TAKEN, DELIVERED = 'pending', 'paid', 'taken', 'delivered'
REVIEW, DISPUTED, REFUNDED, EXPIRED, FAILED = 'review', 'disputed', 'refunded', 'expired', 'failed'
SETTLED = (PAID, TAKEN, DELIVERED, REVIEW, DISPUTED, REFUNDED)
HIDDEN = 'hidden'  # section of products that only a signed link can buy, for example the test payment
GOOGLE_AI_PLUS_SKU = 'google-ai-plus-6m'
ORDER_TTL = 24 * 3600  # a transfer by hand may be paid in the evening and checked in the morning
LATE_WINDOW = 24 * 3600


@dataclass
class Outcome:
    kind: str  # paid, review, duplicate, already, failed, disputed, pending, unknown
    order: object = None
    payment: object = None
    late: bool = False
    receipt_amount_kop: int = None


def event(conn, order_id, kind, detail=None, now=0):
    conn.execute('INSERT INTO events(ts, order_id, kind, detail) VALUES (?,?,?,?)',
                 (now, order_id, kind, None if detail is None else json.dumps(detail, ensure_ascii=False)))


def run(conn, sql, params=()):
    """One write statement inside the shared lock, for the small updates that need no logic."""
    with tx(conn):
        conn.execute(sql, params)


def log(conn, order_id, kind, detail=None, now=0):
    with tx(conn):
        event(conn, order_id, kind, detail, now)


def user_banned(conn, user_id):
    row = conn.execute('SELECT banned FROM users WHERE id=?', (user_id,)).fetchone()
    return bool(row and row['banned'])


def terms_accepted(conn, user_id, docs):
    return conn.execute('SELECT 1 FROM terms_acceptance WHERE user_id=? AND docs=?', (user_id, docs)).fetchone() is not None


def accept_terms(conn, user_id, docs, versions, now):
    """The first acceptance of a revision is kept: a repeated tap does not move its time."""
    run(conn, 'INSERT OR IGNORE INTO terms_acceptance(user_id, docs, versions, accepted_at) VALUES (?,?,?,?)',
        (user_id, docs, versions, now))


def upsert_user(conn, user_id, username, name, now):
    run(conn, 'INSERT INTO users(id, username, name, created_at) VALUES (?,?,?,?) '
              'ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name',
        (user_id, username, name, now))
    return conn.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()


def receipt_email(conn, user_id):
    row = conn.execute('SELECT receipt_email FROM users WHERE id=?', (user_id,)).fetchone()
    return normalize_receipt_email(row['receipt_email']) if row else None


def receipt_email_locked(conn, order_id):
    return conn.execute("SELECT 1 FROM payments WHERE order_id=? AND provider='payanyway' AND status='pending' LIMIT 1",
                        (order_id,)).fetchone() is not None


def set_receipt_email(conn, user_id, email, *, order_id=None):
    normalized = normalize_receipt_email(email) if email is not None else None
    if email is not None and normalized is None:
        raise ValueError('Invalid receipt email')
    with tx(conn):
        if conn.execute('SELECT 1 FROM users WHERE id=?', (user_id,)).fetchone() is None:
            return False
        if order_id is not None:
            if receipt_email_locked(conn, order_id):
                return False
            changed = conn.execute('UPDATE orders SET receipt_email=? WHERE id=? AND user_id=? AND status=?',
                                   (normalized, order_id, user_id, PENDING)).rowcount
            if not changed:
                return False
        conn.execute('UPDATE users SET receipt_email=? WHERE id=?', (normalized, user_id))
        return True


def active_products(conn):
    return conn.execute('SELECT * FROM products WHERE active=1 ORDER BY sort, title').fetchall()


def product(conn, sku):
    return conn.execute('SELECT * FROM products WHERE sku=?', (sku,)).fetchone()


def save_product(conn, sku, title, price_kop, now, description='', delivery='', needs='', icon='', sort=100, active=1,
                 details='', includes='', period='', category='', emoji='', ask='', period_days=0, section=''):
    run(conn,
        'INSERT INTO products(sku, title, description, price_kop, delivery, needs, icon, active, sort, updated_at, '
        'details, includes, period, category, emoji, ask, period_days, section) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) '
        'ON CONFLICT(sku) DO UPDATE SET title=excluded.title, '
        'description=excluded.description, price_kop=excluded.price_kop, delivery=excluded.delivery, '
        'needs=excluded.needs, icon=excluded.icon, active=excluded.active, sort=excluded.sort, updated_at=excluded.updated_at, '
        'details=excluded.details, includes=excluded.includes, period=excluded.period, category=excluded.category, emoji=excluded.emoji, '
        'ask=excluded.ask, period_days=excluded.period_days, section=excluded.section',
        (sku, title, description, price_kop, delivery, needs, icon, active, sort, now, details, includes, period, category, emoji,
         ask, period_days, section))


def _seed_text(item):
    return {'title': item['title'], 'description': item['tagline'], 'delivery': item['delivery'], 'icon': item.get('icon', ''),
            'sort': item['sort'], 'period': item['period'], 'category': item['category'], 'emoji': item['emoji'], 'ask': item['ask'],
            'period_days': item['period_days'], 'section': item['section'], 'extra_price_kop': item.get('extra_price_kop', 0), 'steps': '\n'.join(item['steps']),
            'notes': '\n'.join(item['notes']), 'logo': item.get('logo', '')}


def seed_catalog(conn, sections, items, now, version=None):
    """The repository gives the first catalog. After that the owner edits it from Telegram and a restart changes nothing;
    only a higher seed.TEXTS_VERSION overwrites texts and prices once (visibility always stays the owner's)."""
    version = seed.TEXTS_VERSION if version is None else version
    with tx(conn):
        done = conn.execute("SELECT value FROM kv WHERE key='seed-texts'").fetchone()
        upgrade = int(done['value']) < version if done else True
        for section in sections:
            fields = (section['title'], section['emoji'], section['logo'], section['blurb'], section['sort'], int(section.get('active', 1)), section['key'])
            if upgrade:
                conn.execute('INSERT INTO sections(title,emoji,logo,blurb,sort,active,key) VALUES (?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET '
                             'title=excluded.title,emoji=excluded.emoji,logo=excluded.logo,blurb=excluded.blurb,sort=excluded.sort', fields)
            else:
                conn.execute('INSERT OR IGNORE INTO sections(title,emoji,logo,blurb,sort,active,key) VALUES (?,?,?,?,?,?,?)', fields)
        for item in items:
            text = _seed_text(item)
            exists = conn.execute('SELECT 1 FROM products WHERE sku=?', (item['sku'],)).fetchone()
            if exists and not upgrade:
                continue
            if not exists and conn.execute("SELECT 1 FROM events WHERE kind='catalog' AND json_extract(detail, '$.action.op')='delete' "
                                           "AND json_extract(detail, '$.action.sku')=?", (item['sku'],)).fetchone():
                continue  # the owner deleted it in the bot: it stays deleted
            if exists:
                names = list(text) + ['price_kop']
                conn.execute('UPDATE products SET %s, updated_at=? WHERE sku=?' % ', '.join('%s=?' % name for name in names),
                             [text[name] for name in names[:-1]] + [item['price_kop'], now, item['sku']])
            else:
                names = list(text) + ['sku', 'price_kop', 'active', 'site_visible', 'updated_at']
                visible = int(item.get('site_visible', item['sku'] == youproxy.SKU))
                conn.execute('INSERT INTO products(%s) VALUES (%s)' % (','.join(names), ','.join('?' * len(names))),
                             [text[name] for name in text] + [item['sku'], item['price_kop'], int(item.get('active', True)), visible, now])
        conn.execute("INSERT INTO kv(key,value) VALUES ('seed-texts',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(version),))


def seed_products(conn, items, now):
    """Older callers and tests: the catalog with the repository's sections."""
    seed_catalog(conn, seed.SECTIONS, items, now)


def sections(conn, everything=False):
    return conn.execute('SELECT * FROM sections %s ORDER BY sort, title' % ('' if everything else 'WHERE active=1')).fetchall()


def grouped(conn):
    """Active products by catalog section in the owner's order; products of an unknown section go to «Другое»."""
    rows = active_products(conn)
    known = sections(conn)
    out = [dict(section, items=[row for row in rows if row['section'] == section['key']]) for section in known]
    keys = {section['key'] for section in sections(conn, everything=True)}
    rest = [row for row in rows if row['section'] not in keys and row['section'] != HIDDEN]
    if rest:
        out.append({'key': 'other', 'emoji': '🛍', 'logo': '', 'title': 'Другое', 'blurb': '', 'sort': 999, 'items': rest})
    return [section for section in out if section['items']]


def lines_of(value):
    return [line.strip() for line in (value or '').split('\n') if line.strip()]


def catalog(conn, now, base='', *, public_only=False):
    """The JSON the Launcher and the site show. Version 2 adds sections, steps, notes and logo images; the fields of
    version 1 stay, so older Launchers keep working. Prices in whole rubles when they are whole, otherwise with kopecks."""
    items = []
    shown_sections = []
    for section in grouped(conn):
        section_items = [row for row in section['items'] if not public_only or row['site_visible']]
        if not section_items:
            continue
        shown_sections.append(section)
        for row in section_items:
            price = row['price_kop'] / 100
            steps, notes = lines_of(row['steps']), lines_of(row['notes'])
            stock = inventory.info(conn, row['sku'], now)
            image = '%s/emoji/%s.png' % (base, row['logo']) if base and row['logo'] else ''
            items.append({'id': row['sku'], 'title': row['title'], 'description': row['description'],
                          'price_rub': int(price) if price == int(price) else price,
                          'delivery': row['delivery'], 'icon': row['icon'], 'period': row['period'], 'category': section['title'],
                          **({'extra_price_rub': row['extra_price_kop'] // 100} if row['extra_price_kop'] % 100 == 0 and row['extra_price_kop'] else {}),
                          'section': section['key'], 'steps': steps, 'notes': notes,
                          **({'starting_price_rub': youproxy.plan_price(row, 7) // 100} if row['sku'] == youproxy.SKU else {}),
                          'details': row['details'], 'includes': steps or lines_of(row['includes']), 'needs': notes or lines_of(row['needs']),
                          'in_stock': stock['available'] != 0, 'stock_mode': stock['mode'],
                          'available': None if row['sku'] == GOOGLE_AI_PLUS_SKU else stock['available'],
                          'bulk_prices': bulk_prices(row),
                          'image_url': '%s/media/%s' % (base, stock['image_id']) if base and stock['image_id'] else image})
    shown = [{'key': s['key'], 'title': s['title'], 'blurb': s['blurb'],
              'image_url': '%s/emoji/%s.png' % (base, s['logo']) if base and s['logo'] else ''}
             for s in shown_sections]
    return {'version': 2, 'updated': now, 'sections': shown, 'products': items}


# ----- editing the catalog from Telegram -----
EDITABLE = {'title': ('Название', 60), 'receipt_title': ('Название для чека', 128), 'description': ('Коротко о товаре', 200),
            'steps': ('Как это работает', 1200), 'notes': ('Важно', 1200), 'period': ('Срок', 40), 'delivery': ('Выдача', 60),
            'section': ('Раздел', 32), 'bulk_prices': ('Оптовые цены', 100)}
SKU = re.compile(r'[a-z0-9][a-z0-9-]{1,31}\Z')
TRANSLIT = dict(zip('абвгдеёжзийклмнопрстуфхцчшщъыьэюя', ['a', 'b', 'v', 'g', 'd', 'e', 'e', 'zh', 'z', 'i', 'y', 'k', 'l', 'm', 'n', 'o', 'p',
                'r', 's', 't', 'u', 'f', 'h', 'c', 'ch', 'sh', 'sch', '', 'y', '', 'e', 'yu', 'ya']))


def make_sku(conn, title):
    """A free sku from a title: «Claude Max» -> claude-max, then claude-max-2 and so on."""
    base = re.sub(r'[^a-z0-9]+', '-', ''.join(TRANSLIT.get(char, char) for char in title.lower())).strip('-')[:28] or 'item'
    sku, number = base, 1
    while product(conn, sku) is not None or not SKU.fullmatch(sku):
        number += 1
        sku = ('%s-%d' % (base, number))[:32] if len(base) > 1 else 'item-%d' % number
    return sku


def _check(conn, action):
    """One change asked by the owner, made safe: known product and field, sane price and length. ValueError says what is wrong."""
    if not isinstance(action, dict):
        raise ValueError('непонятное действие')
    op, sku = action.get('op'), str(action.get('sku', ''))
    if op == 'add':
        title = ' '.join(str(action.get('title', '')).split())
        if not 2 <= len(title) <= 60:
            raise ValueError('у нового товара нужно название до 60 символов')
        sku = sku if SKU.fullmatch(sku) and product(conn, sku) is None else make_sku(conn, title)
        rub = action.get('rub')
        if type(rub) is not int or not 1 <= rub <= 1000000:
            raise ValueError('у «%s» нужна цена в рублях' % title)
        section = str(action.get('section', ''))
        if section and not conn.execute('SELECT 1 FROM sections WHERE key=?', (section,)).fetchone():
            raise ValueError('раздела «%s» нет' % section)
        return {'op': 'add', 'sku': sku, 'title': title, 'rub': rub, 'section': section}
    row = product(conn, sku)
    if row is None:
        raise ValueError('товара %s нет' % (sku or 'без кода'))
    if op in ('hide', 'show', 'delete'):
        return {'op': op, 'sku': sku}
    if op == 'price':
        rub = action.get('rub')
        if type(rub) is not int or not 1 <= rub <= 1000000:
            raise ValueError('цена должна быть целым числом рублей')
        return {'op': 'price', 'sku': sku, 'rub': rub}
    if op == 'set':
        field = {'tagline': 'description'}.get(action.get('field'), action.get('field'))
        if field not in EDITABLE:
            raise ValueError('поле %s менять нельзя' % action.get('field'))
        value = str(action.get('value', '')).strip()
        value = '\n'.join(line.strip() for line in value.split('\n') if line.strip())
        if field == 'bulk_prices':
            if sku in seed.PROXY_KINDS or sku == seed.WINDOWS_PRO_SKU:
                raise ValueError('для этого товара действуют отдельные правила количества')
            if value:
                entries = lines_of(value)
                if any(not re.fullmatch(r'[0-9]{1,2}\s+[0-9]{1,7}', entry) for entry in entries):
                    raise ValueError('нужны количество и цена за штуку, например «10 2100»')
                tiers = sorted(tuple(map(int, entry.split())) for entry in entries)
                if not 1 <= len(tiers) <= 5 or any(not 2 <= n <= MAX_QTY or not 0 < rub <= 1000000 for n, rub in tiers):
                    raise ValueError('до пяти ступеней от 2 до 50 штук, цена больше нуля')
                previous = (1, row['price_kop'])
                for n, rub in tiers:
                    if n <= previous[0] or rub * 100 >= previous[1]:
                        raise ValueError('с количеством цена за штуку должна уменьшаться')
                    previous = n, rub * 100
                value = '\n'.join('%d %d' % tier for tier in tiers)
        if len(value) > EDITABLE[field][1] or (field in ('title', 'section') and not value):
            raise ValueError('«%s» слишком длинное или пустое' % EDITABLE[field][0])
        if field == 'section' and not conn.execute('SELECT 1 FROM sections WHERE key=?', (value,)).fetchone():
            raise ValueError('раздела «%s» нет' % value)
        return {'op': 'set', 'sku': sku, 'field': field, 'value': value}
    raise ValueError('действие %s неизвестно' % op)


def check_actions(conn, actions):
    """Valid actions and the reasons the others were dropped."""
    good, bad = [], []
    for action in actions[:20]:
        try:
            good.append(_check(conn, action))
        except ValueError as error:
            bad.append(str(error))
    return good, bad


def apply_action(conn, action, now, who):
    """Apply one checked action; the event keeps the old row so the change can be undone. Returns the event id."""
    with tx(conn):
        action = _check(conn, action)
        sku = action['sku']
        old = conn.execute('SELECT * FROM products WHERE sku=?', (sku,)).fetchone()
        if action['op'] == 'add':
            conn.execute('INSERT INTO products(sku,title,price_kop,section,emoji,active,sort,updated_at) VALUES (?,?,?,?,?,1,?,?)',
                         (sku, action['title'], action['rub'] * 100, action['section'], '🛍',
                          (conn.execute('SELECT COALESCE(MAX(sort),0)+1 FROM products').fetchone()[0]), now))
        elif action['op'] == 'delete':
            tracked = inventory.info(conn, sku, now)['mode'] == 'tracked'
            if tracked:
                raise ValueError('Складской товар можно скрыть, его учёт сохраняется.')
            conn.execute('DELETE FROM products WHERE sku=?', (sku,))
        elif action['op'] in ('hide', 'show'):
            conn.execute('UPDATE products SET active=?, updated_at=? WHERE sku=?', (int(action['op'] == 'show'), now, sku))
        elif action['op'] == 'price':
            conn.execute('UPDATE products SET price_kop=?, updated_at=? WHERE sku=?', (action['rub'] * 100, now, sku))
        else:
            conn.execute('UPDATE products SET %s=?, updated_at=? WHERE sku=?' % action['field'], (action['value'], now, sku))
        cursor = conn.execute('INSERT INTO events(ts, order_id, kind, detail) VALUES (?,?,?,?)',
                              (now, None, 'catalog', json.dumps({'by': who, 'action': action, 'old': dict(old) if old else None}, ensure_ascii=False)))
        return cursor.lastrowid


def undo_action(conn, event_id, now):
    """Put the product back the way it was before the change; the undo is itself recorded."""
    with tx(conn):
        row = conn.execute("SELECT detail FROM events WHERE id=? AND kind='catalog'", (event_id,)).fetchone()
        if row is None:
            return None
        detail = json.loads(row['detail'])
        sku, old = detail['action']['sku'], detail['old']
        undone = "SELECT json_extract(detail, '$.event') FROM events WHERE kind='catalog-undo'"
        if (inventory.info(conn, sku, now)['mode'] == 'tracked' or conn.execute(
                "SELECT 1 FROM events WHERE kind='office-product' AND id>? AND json_extract(detail,'$.sku')=?",
                (event_id, sku)).fetchone()):
            raise ValueError('После этой правки товар изменили в веб-админке или включили склад.')
        if conn.execute(undone + " AND json_extract(detail, '$.event')=?", (event_id,)).fetchone():
            raise ValueError('Это изменение уже отменено.')
        if conn.execute("SELECT 1 FROM events WHERE kind='catalog' AND id>? AND json_extract(detail, '$.action.sku')=? AND id NOT IN (%s)" % undone,
                        (event_id, sku)).fetchone():
            raise ValueError('«%s» меняли позже. Сначала верни более новое изменение.' % (old or detail['action'])['title'])
        conn.execute('DELETE FROM products WHERE sku=?', (sku,))
        if old is not None:
            names = list(old)
            conn.execute('INSERT INTO products(%s) VALUES (%s)' % (','.join(names), ','.join('?' * len(names))), [old[name] for name in names])
        conn.execute('INSERT INTO events(ts, order_id, kind, detail) VALUES (?,?,?,?)',
                     (now, None, 'catalog-undo', json.dumps({'event': event_id}, ensure_ascii=False)))
        return sku


def describe(conn, action):
    """One line of the preview: what changes, in words the owner reads at a glance."""
    row = product(conn, action['sku'])
    name = row['title'] if row else action.get('title', action['sku'])
    if action['op'] == 'add':
        return '➕ Новый товар «%s» за %d ₽%s' % (action['title'], action['rub'], ' в разделе %s' % action['section'] if action['section'] else '')
    if action['op'] == 'delete':
        return '🗑 Удалить «%s»' % name
    if action['op'] == 'hide':
        return '❌ Скрыть «%s»' % name
    if action['op'] == 'show':
        return '👁 Показать «%s»' % name
    if action['op'] == 'price':
        return '💰 «%s»: %d ₽ → %d ₽' % (name, row['price_kop'] // 100, action['rub'])
    label = EDITABLE[action['field']][0]
    return '✍️ «%s», %s:\n%s' % (name, label.lower(), action['value'] or '(пусто)')


def add_section(conn, title, emoji, now):
    key = make_sku(conn, title)
    while conn.execute('SELECT 1 FROM sections WHERE key=?', (key,)).fetchone():
        key = make_sku(conn, title + ' ' + key)
    with tx(conn):
        conn.execute('INSERT INTO sections(key,title,emoji,sort) VALUES (?,?,?,(SELECT COALESCE(MAX(sort),0)+10 FROM sections))',
                     (key, title[:40], emoji[:8]))
    return key


def toggle_section(conn, key):
    with tx(conn):
        conn.execute('UPDATE sections SET active=1-active WHERE key=?', (key,))


def rename_section(conn, key, title):
    with tx(conn):
        conn.execute('UPDATE sections SET title=? WHERE key=?', (title[:40], key))

# ----- referral program and the bonus balance -----
# A referrer earns a percent of the money each invited buyer pays. The percent grows with the number of invited people who bought.
LEVELS = ((15, 7), (7, 5), (0, 3))  # (buyers needed, percent), highest first
CASHBACK_PERCENT = 5
CASHBACK_MIN_KOP = 10000  # 100 RUB; test payments and free bonus orders earn no cashback
MIN_TO_PAY = 1000  # kopecks: the smallest sum a payment page takes; a bonus never leaves less than this to pay
BOUGHT = (PAID, TAKEN, DELIVERED)
RENEW = re.compile(r'renew:(\d+)$')
RENEW_ALL = 'renewall'
MAX_QTY = 50
LOYALTY = ((6, 7), (4, 5))  # (paid proxy orders, percent), highest first; only proxies count and only proxies get it
STAGES = (7 * 86400, 3 * 86400, 2 * 86400, 86400, 3600, 0)  # reminders: time left; 0 is "ended"


def set_referrer(conn, user_id, referrer_id, now):
    """Only a person who has just come and bought nothing, by someone else's link, gets a referrer, and only once."""
    with tx(conn):
        cursor = conn.execute(
            'UPDATE users SET referrer_id=? WHERE id=? AND referrer_id IS NULL AND id!=? AND created_at>=? '
            'AND NOT EXISTS (SELECT 1 FROM orders WHERE user_id=users.id) AND EXISTS (SELECT 1 FROM users r WHERE r.id=?)',
            (referrer_id, user_id, referrer_id, now - 600, referrer_id))
        return cursor.rowcount == 1


def balance(conn, user_id):
    """Bonuses that can be spent now: the account minus what open orders hold."""
    total = conn.execute('SELECT COALESCE(SUM(delta_kop),0) FROM ledger WHERE user_id=?', (user_id,)).fetchone()[0]
    held = conn.execute('SELECT COALESCE(SUM(bonus_kop),0) FROM orders WHERE user_id=? AND status IN (?,?)', (user_id, PENDING, REVIEW)).fetchone()[0]
    return max(0, total - held)


def bonus_plan(conn, user_id, price_kop, allow_free=False):
    """(bonus, to pay) for a purchase. All of it by bonus only when the bot asked for that; otherwise MIN_TO_PAY stays to pay."""
    bonus = min(balance(conn, user_id), price_kop)
    if bonus == price_kop and allow_free:
        return bonus, 0
    bonus = max(0, min(bonus, price_kop - MIN_TO_PAY))
    return bonus, price_kop - bonus


def buyers(conn, referrer_id, but_order=None):
    return conn.execute(
        'SELECT COUNT(DISTINCT u.id) FROM users u JOIN orders o ON o.user_id=u.id WHERE u.referrer_id=? AND o.id IS NOT ? '
        'AND o.amount_kop>0 AND o.status IN (?,?,?)', (referrer_id, but_order) + BOUGHT).fetchone()[0]


def percent(count):
    return next(pct for need, pct in LEVELS if count >= need)


def ref_stats(conn, user_id):
    count = buyers(conn, user_id)
    pct = percent(count)
    nxt = next((need for need, p in reversed(LEVELS) if need > count), None)
    return {'invited': conn.execute('SELECT COUNT(*) FROM users WHERE referrer_id=?', (user_id,)).fetchone()[0], 'bought': count,
            'earned': conn.execute("SELECT COALESCE(SUM(delta_kop),0) FROM ledger WHERE user_id=? AND kind IN ('bonus','cancel')",
                                   (user_id,)).fetchone()[0],
            'percent': pct, 'left': nxt - count if nxt else 0}


def profile(conn, user_id, now=0):
    row = conn.execute('SELECT COUNT(*), COALESCE(SUM(amount_kop + bonus_kop),0) FROM orders WHERE user_id=? AND status IN (?,?,?)',
                       (user_id,) + BOUGHT).fetchone()
    code = user_promo(conn, user_id)
    return {'count': row[0], 'sum': row[1], 'balance': balance(conn, user_id), 'loyalty': loyalty(conn, user_id),
            'proxies': conn.execute("SELECT COUNT(*) FROM proxies WHERE user_id=? AND status<>'closed'", (user_id,)).fetchone()[0],
            'promo': (code['code'], code['percent'], promo_problem(conn, user_id, code, now)) if code else None}


def _book(conn, user_id, delta, kind, order_id, now):
    conn.execute('INSERT OR IGNORE INTO ledger(user_id, delta_kop, kind, order_id, ts) VALUES (?,?,?,?,?)', (user_id, delta, kind, order_id, now))


def cashback_kop(amount_kop, sku=''):
    if sku == 'test-rub' or sku in seed.PROXY_KINDS or amount_kop < CASHBACK_MIN_KOP:
        return 0
    return amount_kop * CASHBACK_PERCENT // 100


def _credit_cashback(conn, row, now):
    if row is None:
        return 0
    earned = cashback_kop(row['amount_kop'], row['sku'])
    if earned > 0:
        _book(conn, row['user_id'], earned, 'cashback', row['id'], now)
    return earned


def ledger_recent(conn, user_id, limit=5):
    return conn.execute('SELECT delta_kop, kind, order_id, ts FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT ?',
                        (user_id, limit)).fetchall()


def monthly_sales(conn, sku, now):
    return conn.execute('SELECT COUNT(*) FROM orders WHERE sku=? AND status IN (?,?,?) AND created_at>=?',
                        (sku,) + BOUGHT + (now - 30 * 86400,)).fetchone()[0]


def waitlist_add(conn, sku, user_id, now):
    with tx(conn):
        cur = conn.execute('INSERT OR IGNORE INTO stock_waitlist(sku, user_id, created_at) VALUES (?,?,?)', (sku, user_id, now))
        return cur.rowcount == 1


def waitlist_has(conn, sku, user_id):
    return conn.execute('SELECT 1 FROM stock_waitlist WHERE sku=? AND user_id=?', (sku, user_id)).fetchone() is not None


def waitlist_skus(conn):
    return [row[0] for row in conn.execute('SELECT DISTINCT sku FROM stock_waitlist').fetchall()]


def waitlist_pop(conn, sku):
    assert conn.in_transaction, 'waitlist_pop must run inside a transaction'
    rows = conn.execute(
        'SELECT w.user_id FROM stock_waitlist w JOIN users u ON u.id=w.user_id '
        'WHERE w.sku=? AND u.banned=0 ORDER BY w.created_at', (sku,)).fetchall()
    conn.execute('DELETE FROM stock_waitlist WHERE sku=?', (sku,))
    return [row['user_id'] for row in rows]


def abandoned_pending(conn, now, min_age=7200, max_age=14400):
    """At most one unpaid non-renewal order per active buyer aged 2-4 hours."""
    rows = conn.execute(
        "SELECT o.* FROM orders o "
        "JOIN users u ON u.id=o.user_id "
        "JOIN products p ON p.sku=o.sku "
        "LEFT JOIN sections s ON s.key=p.section "
        "WHERE o.status=? AND o.amount_kop>0 AND o.sku<>'test-rub' AND o.source NOT LIKE 'renew%' "
        "AND u.banned=0 AND p.active=1 AND p.section<>'hidden' AND (s.key IS NULL OR s.active=1) "
        "AND o.expires_at>? AND o.created_at<=? AND o.created_at>=? "
        "AND NOT EXISTS (SELECT 1 FROM orders p2 WHERE p2.user_id=o.user_id AND p2.sku=o.sku "
        "AND p2.status IN (?,?,?,?) AND COALESCE(p2.paid_at, p2.created_at)>=o.created_at) "
        "ORDER BY o.created_at DESC",
        (PENDING, now, now - min_age, now - max_age) + BOUGHT + (REVIEW,)).fetchall()
    seen, out = set(), []
    for row in rows:
        if row['user_id'] not in seen:
            seen.add(row['user_id'])
            out.append(row)
    return out


def _settle(conn, order_id, now, received=None):
    """Inside the transaction that made the order paid: the bonus part is spent and the referrer earns. Repeats change nothing."""
    row = order(conn, order_id)
    metrics.capture(conn, 'paid:' + order_id, 'paid', now, order_id=order_id,
                    amount_kop=row['amount_kop'] if received is None else received,
                    cost_kop=row['cost_snapshot_kop'])
    if row['bonus_kop'] > 0 and not conn.execute("SELECT 1 FROM ledger WHERE kind='spend' AND order_id=?", (order_id,)).fetchone():
        # A late payment of an expired order: its bonus may be spent already. The spend stays as a debt that later bonuses repay.
        total = conn.execute('SELECT COALESCE(SUM(delta_kop),0) FROM ledger WHERE user_id=?', (row['user_id'],)).fetchone()[0]
        held = conn.execute('SELECT COALESCE(SUM(bonus_kop),0) FROM orders WHERE user_id=? AND id<>? AND status IN (?,?)',
                            (row['user_id'], order_id, PENDING, REVIEW)).fetchone()[0]
        short = row['bonus_kop'] - max(0, total - held)
        if short > 0:
            note = ('%s\n' % row['note'] if row['note'] else '') + 'Бонусы уже потрачены, не покрыто %.2f ₽. Долг спишется из будущих бонусов.' % (short / 100)
            conn.execute('UPDATE orders SET note=? WHERE id=?', (note, order_id))
        _book(conn, row['user_id'], -row['bonus_kop'], 'spend', order_id, now)
    if row['promo']:
        conn.execute('UPDATE users SET promo=NULL WHERE id=? AND promo=?', (row['user_id'], row['promo']))
        limit = promo(conn, row['promo'])
        paid = conn.execute('SELECT COUNT(DISTINCT user_id) FROM orders WHERE promo=? AND user_id<>? AND status IN (?,?,?)',
                            (row['promo'], row['user_id']) + BOUGHT).fetchone()[0]
        if limit is not None and paid >= limit['max_uses']:  # a late payment after the places ran out: the owner decides
            note = order(conn, order_id)['note']
            conn.execute('UPDATE orders SET note=? WHERE id=?', (('%s\n' % note if note else '') + 'Промокод %s сверх лимита, скидка %.2f ₽.'
                                                                  % (row['promo'], row['discount_kop'] / 100), order_id))
    for target in order_targets(conn, order_id):
        if target['status'] == 'active':
            conn.execute("UPDATE proxies SET status='renewing', updated_at=? WHERE id=?", (now, target['id']))
    referrer = conn.execute('SELECT referrer_id FROM users WHERE id=?', (row['user_id'],)).fetchone()
    if referrer and referrer[0] and row['amount_kop'] > 0:
        earned = row['amount_kop'] * percent(buyers(conn, referrer[0], order_id)) // 100  # the level before this order
        if earned > 0:
            _book(conn, referrer[0], earned, 'bonus', order_id, now)


def _unsettle(conn, order_id, now, give_back):
    """A refund or a chargeback takes the referrer's bonus back; a refund also returns the buyer's spent bonus."""
    for row in conn.execute("SELECT user_id, delta_kop FROM ledger WHERE order_id=? AND kind='bonus'", (order_id,)).fetchall():
        _book(conn, row['user_id'], -row['delta_kop'], 'cancel', order_id, now)
    for row in conn.execute("SELECT user_id, delta_kop FROM ledger WHERE order_id=? AND kind='cashback'", (order_id,)).fetchall():
        _book(conn, row['user_id'], -row['delta_kop'], 'cashback-cancel', order_id, now)
    conn.execute("UPDATE ledger SET notified=1 WHERE order_id=? AND kind IN ('bonus','cashback')", (order_id,))
    if give_back:
        for row in conn.execute("SELECT user_id, delta_kop FROM ledger WHERE order_id=? AND kind='spend'", (order_id,)).fetchall():
            _book(conn, row['user_id'], -row['delta_kop'], 'unspend', order_id, now)
    for target in order_targets(conn, order_id):  # no other paid renewal waits: the proxy is just active again (an extension already made stays, /pxend fixes it)
        if target['status'] == 'renewing' and not conn.execute(
                'SELECT 1 FROM order_proxies op JOIN orders o ON o.id=op.order_id WHERE op.proxy_id=? AND o.id<>? AND o.status IN (?,?)',
                (target['id'], order_id, PAID, TAKEN)).fetchone():
            conn.execute("UPDATE proxies SET status='active', updated_at=? WHERE id=?", (now, target['id']))


def unnotified_bonuses(conn):
    return conn.execute("SELECT * FROM ledger WHERE kind IN ('bonus','cashback') AND notified=0 ORDER BY id").fetchall()


def mark_notified(conn, ledger_id):
    run(conn, 'UPDATE ledger SET notified=1 WHERE id=?', (ledger_id,))


PROMO_HOLD = 1800  # an order waiting for payment keeps its promo use this long, then the place is free for others


def promo(conn, code):
    return conn.execute('SELECT * FROM promos WHERE code=?', (code.strip(),)).fetchone()


def promo_taken(conn, code, now, but_user=None):
    """How many buyers have used the code: paid orders, and orders made with it in the last PROMO_HOLD that wait for payment."""
    return conn.execute('SELECT COUNT(DISTINCT user_id) FROM orders WHERE promo=? AND user_id IS NOT ? AND '
                        '(status IN (?,?,?) OR (status=? AND created_at>?))', (code, but_user) + BOUGHT + (PENDING, now - PROMO_HOLD)).fetchone()[0]


def promo_problem(conn, user_id, row, now):
    """Why the buyer cannot get this promo's discount now, or None."""
    if row is None or not row['active']:
        return 'Такого промокода нет.'
    if conn.execute('SELECT 1 FROM orders WHERE user_id=? AND promo=? AND status IN (?,?,?)', (user_id, row['code']) + BOUGHT).fetchone():
        return 'Ты уже использовал этот промокод.'
    if conn.execute('SELECT 1 FROM orders WHERE user_id=? AND promo=? AND status=? AND expires_at>?', (user_id, row['code'], PENDING, now)).fetchone():
        return 'Промокод уже в заказе, который ждёт оплаты.'
    if promo_taken(conn, row['code'], now, user_id) >= row['max_uses']:
        return 'Промокод закончился.'
    return None


def apply_promo(conn, user_id, code, now):
    """The buyer's promo for the next purchase: (the promo, None) or (None, why not). Applying takes no place, buying does."""
    with tx(conn):
        row = promo(conn, code)
        problem = promo_problem(conn, user_id, row, now)
        if problem:
            return None, problem
        conn.execute('UPDATE users SET promo=? WHERE id=?', (row['code'], user_id))
        return row, None


def user_promo(conn, user_id):
    code = conn.execute('SELECT promo FROM users WHERE id=?', (user_id,)).fetchone()
    return promo(conn, code[0]) if code and code[0] else None


def price_plan(conn, user_id, price_kop, now, allow_free=False, sku=None):
    """(promo code, discount, bonus, to pay): the bigger of the promo and, for a proxy, the regular-customer discount; then bonuses on what is left.
    A discount without a code is the regular-customer one; a promo that lost to it is not spent."""
    row = user_promo(conn, user_id)
    code, discount, percent_off = None, 0, 0
    if row is not None and promo_problem(conn, user_id, row, now) is None:
        code, percent_off = row['code'], row['percent']
    loyal = loyalty(conn, user_id)['percent'] if sku in seed.PROXY_KINDS else 0
    if loyal > percent_off:
        code, percent_off = None, loyal
    if percent_off:
        discount = min(price_kop * percent_off // 100, max(0, price_kop - MIN_TO_PAY))
    bonus, to_pay = bonus_plan(conn, user_id, price_kop - discount, allow_free)
    return code, discount, bonus, to_pay


def promo_list(conn, now):
    return [(row, promo_taken(conn, row['code'], now)) for row in conn.execute('SELECT * FROM promos ORDER BY code').fetchall()]


def save_promo(conn, code, percent, max_uses, active=1):
    run(conn, 'INSERT INTO promos(code, percent, max_uses, active) VALUES (?,?,?,?) ON CONFLICT(code) DO UPDATE SET '
              'percent=excluded.percent, max_uses=excluded.max_uses, active=excluded.active', (code, percent, max_uses, active))


def is_renewal(source):
    return (source or '').startswith('renew')


def renewal_targets(conn, user_id, sku, source):
    """The proxies a renewal source names, if they are this buyer's, of this product and not closed: "renew:<id>" one,
    "renewall" every active one of the product."""
    match = RENEW.match(source or '')
    if match:
        rows = [proxy(conn, int(match.group(1)))]
    elif source == RENEW_ALL:
        rows = conn.execute("SELECT * FROM proxies WHERE user_id=? AND sku=? AND status='active' ORDER BY ends_at", (user_id, sku)).fetchall()
    else:
        return []
    return [row for row in rows if row is not None and row['user_id'] == user_id and row['sku'] == sku and row['status'] == 'active']


def order_targets(conn, order_id):
    """The proxies a renewal order was made for (fixed when it was created); closed ones are skipped."""
    return conn.execute("SELECT p.* FROM order_proxies op JOIN proxies p ON p.id=op.proxy_id WHERE op.order_id=? AND p.status<>'closed' "
                        "ORDER BY p.ends_at", (order_id,)).fetchall()


def has_paid_overlapping_renewal(conn, order_id):
    return conn.execute(
        'SELECT 1 FROM order_proxies requested JOIN order_proxies other ON other.proxy_id=requested.proxy_id '
        'JOIN orders o ON o.id=other.order_id WHERE requested.order_id=? AND o.id<>? AND o.status IN (?,?) LIMIT 1',
        (order_id, order_id, PAID, TAKEN)).fetchone() is not None


def owns(conn, user_id, sku):
    return conn.execute("SELECT 1 FROM proxies WHERE user_id=? AND sku=? AND status<>'closed'", (user_id, sku)).fetchone() is not None


def unit_prices(item):
    """(first IP, additional IP) in kopecks; without an additional price every IP costs the same."""
    return item['price_kop'], item['extra_price_kop'] or item['price_kop']


def bulk_prices(item):
    return [(count, rubles * 100) for count, rubles in (map(int, item.split()) for item in lines_of(item['bulk_prices']))
            if rubles * 100 < item['price_kop']]


def order_total(conn, user_id, sku, qty=1, targets=None, *, source=''):
    """The price of an order before discounts. A purchase: the first IP at the base price, the others at the additional one, and all of
    them at the additional price when the buyer already has a proxy of this kind. A renewal: each proxy at its own price."""
    item = product(conn, sku)
    plan = youproxy.plan_of(source) if sku == youproxy.SKU else None
    if plan:
        return qty * youproxy.plan_price(item, plan[1], qty)
    base, extra = unit_prices(item)
    if targets is not None:
        return sum(extra if target['extra'] else base for target in targets)
    if sku not in seed.PROXY_KINDS:
        tiers = bulk_prices(item)
        return qty * min([base] + [price for count, price in tiers if qty >= count]) if tiers else base
    return (extra if owns(conn, user_id, sku) else base) + extra * (qty - 1)


def _pending_purchase(conn, user_id, sku, qty, now, source):
    return conn.execute(
        "SELECT * FROM orders WHERE user_id=? AND sku=? AND status=? AND expires_at>? AND source NOT LIKE 'renew%' AND qty=? "
        "AND (? IS NULL OR source=?) ORDER BY created_at DESC",
        (user_id, sku, PENDING, now, qty, source, source)).fetchone()


def _promo_hold_expired(conn, order, now):
    if not order or not order['promo'] or order['created_at'] > now - PROMO_HOLD:
        return False
    code = promo(conn, order['promo'])
    return code is None or not code['active'] or promo_taken(conn, order['promo'], now, order['user_id']) >= code['max_uses']


def _checkout_pending(conn, user_id, sku, qty, source, now, targets):
    if is_renewal(source):
        ids = sorted(target['id'] for target in targets)
        return next((candidate for candidate in conn.execute(
            'SELECT * FROM orders WHERE user_id=? AND sku=? AND status=? AND expires_at>? AND source=? ORDER BY created_at DESC',
            (user_id, sku, PENDING, now, source[:64])).fetchall()
            if sorted(held[0] for held in conn.execute('SELECT proxy_id FROM order_proxies WHERE order_id=?', (candidate['id'],))) == ids), None)
    country = youproxy.country_of(source) if sku == youproxy.SKU else None
    return _pending_purchase(conn, user_id, sku, qty, now, source if country else None)


def checkout_receipt(conn, user_id, sku, source, now, qty=1):
    item = product(conn, sku)
    if item is None:
        return None, receipt_email(conn, user_id)
    qty = qty if sku in seed.PROXY_KINDS or bulk_prices(item) else 1
    targets = renewal_targets(conn, user_id, sku, source) if is_renewal(source) and sku in seed.PROXY_KINDS else []
    row = _checkout_pending(conn, user_id, sku, qty, source, now, targets)
    if row is None or _promo_hold_expired(conn, row, now):
        return None, receipt_email(conn, user_id)
    return row['id'], normalize_receipt_email(row['receipt_email'])


def quote(conn, user_id, sku, qty, now, targets=None, allow_free=False, *, source='', reuse_pending=False):
    """What an order would cost now: the total, the discount, the bonuses and what is left to pay."""
    total = order_total(conn, user_id, sku, qty, targets, source=source)
    if reuse_pending or (sku == youproxy.SKU and youproxy.plan_of(source)):
        pending = _checkout_pending(conn, user_id, sku, qty, source, now, targets or [])
        if pending and not _promo_hold_expired(conn, pending, now):
            subtotal = pending['amount_kop'] + pending['bonus_kop'] + pending['discount_kop']
            return {'total': subtotal, 'code': pending['promo'], 'discount': pending['discount_kop'],
                    'bonus': pending['bonus_kop'], 'to_pay': pending['amount_kop'], 'price': subtotal - pending['discount_kop'],
                    'invoice': subtotal != total}
    code, discount, bonus, to_pay = price_plan(conn, user_id, total, now, allow_free, sku)
    return {'total': total, 'code': code, 'discount': discount, 'bonus': bonus, 'to_pay': to_pay, 'price': total - discount}


def create_order(conn, user_id, sku, source, now, allow_free=False, qty=1, *, bonus_token=None, renewal_quote=None, acceptance=None, receipt_context=None):
    """A new order, or the open one for the same product so that a double tap does not make two. The buyer's bonuses pay
    what they can; an order paid by bonuses entirely (allow_free) is paid at once. A proxy order may hold up to MAX_QTY proxies;
    a renewal (source renew:<id> or renewall) holds the proxies it renews."""
    with tx(conn):
        if user_banned(conn, user_id):
            return None
        item = product(conn, sku)
        if acceptance:
            from . import checkout_terms
            if item is None or acceptance['telegram_id'] != user_id or acceptance['card_text_hash'] != checkout_terms.card_hash(item):
                return None
            try:
                if any(acceptance.get(key) != value for key, value in checkout_terms.versions().items()):
                    return None
            except OSError:
                return None
            accepted = conn.execute("SELECT order_id FROM events WHERE kind='checkout-accepted' AND json_extract(detail,'$.nonce')=?",
                                    (acceptance['nonce'],)).fetchone()
            if accepted:
                previous = order(conn, accepted['order_id'])
                if receipt_context is not None and previous:
                    expected_id, expected_email = receipt_context
                    if (expected_id is not None and previous['id'] != expected_id or
                            normalize_receipt_email(previous['receipt_email']) != expected_email):
                        return None
                return previous if previous and previous['user_id'] == user_id and previous['status'] == PENDING and previous['amount_kop'] == acceptance['amount_kop'] else None
        proxy_sku = sku in seed.PROXY_KINDS
        retired_proxy = proxy_sku and sku != youproxy.SKU
        if item is None or (not item['active'] and not retired_proxy):
            return None
        qty = qty if proxy_sku or bulk_prices(item) else 1
        if not 1 <= qty <= MAX_QTY:
            return None
        renewal, targets = is_renewal(source), None
        country = youproxy.country_of(source) if sku == youproxy.SKU and not renewal else None
        plan = youproxy.plan_of(source) if country else None
        if sku == youproxy.SKU and (isp_paused(conn, user_id) or not renewal and country not in youproxy.SALE_COUNTRIES):
            return None
        req = active_isp_request(conn) if sku == youproxy.SKU and (plan or renewal) else None
        if req and (req['needs_review'] or req['started_at'] <= now - 60):
            return None
        if bonus_token and conn.execute('SELECT 1 FROM isp_bonus_checkout WHERE user_id=? AND token=?',
                                        (user_id, bonus_token)).fetchone():
            return None
        if renewal:
            targets = renewal_targets(conn, user_id, sku, source) if proxy_sku else []
            if not targets:
                return None  # not this buyer's proxies of this product, or closed
            qty = len(targets)
            if renewal_quote is not None:
                current = (tuple(sorted(t['id'] for t in targets)),
                           tuple(sorted(a['vendor_id'] for a in isp_renewal_addresses(conn, targets))))
                if renewal_quote != current:
                    return None
        ids = sorted(target['id'] for target in targets or [])
        row = _checkout_pending(conn, user_id, sku, qty, source, now, targets or [])
        if _promo_hold_expired(conn, row, now):
            conn.execute('UPDATE orders SET status=?, updated_at=? WHERE id=?', (EXPIRED, now, row['id']))
            inventory.release(conn, row['id'])
            event(conn, row['id'], 'expired', {'why': 'promo ended'}, now)
            row = None
        if receipt_context is not None:
            expected_id, expected_email = receipt_context
            actual_email = normalize_receipt_email(row['receipt_email']) if row else receipt_email(conn, user_id)
            if (expected_id is not None and (row is None or row['id'] != expected_id)) or actual_email != expected_email:
                return None
        if row is not None:
            if acceptance and row['amount_kop'] != acceptance['amount_kop']:
                return None
            if acceptance and not bonus_token:
                event(conn, row['id'], 'checkout-accepted', acceptance, now)
            return None if bonus_token else row
        section = conn.execute('SELECT active FROM sections WHERE key=?', (item['section'],)).fetchone()
        if not item['active'] or section is not None and not section['active']:
            return None
        if not renewal and not inventory.can_buy(conn, sku, qty, now):
            return None
        if ids:
            placeholders = ','.join('?' for _ in ids)
            if conn.execute(
                'SELECT 1 FROM order_proxies op JOIN orders o ON o.id=op.order_id '
                f'WHERE op.proxy_id IN ({placeholders}) AND '
                '(o.status IN (?,?,?) OR (o.status=? AND o.expires_at>?)) LIMIT 1',
                (*ids, PAID, TAKEN, REVIEW, PENDING, now)).fetchone():
                return None
        total = order_total(conn, user_id, sku, qty, targets, source=source)
        code, discount, bonus, to_pay = price_plan(conn, user_id, total, now, allow_free, sku)
        if acceptance and to_pay != acceptance['amount_kop']:
            return None
        if bonus_token and to_pay:
            return None
        order_id = secrets.token_hex(4)
        if country and not plan and not youproxy.reserve(conn, order_id, country, qty, now, now + youproxy.DAYS * 86400 + ORDER_TTL):
            return None
        title = item['title'] + (' (%d шт.)' % qty if qty > 1 else '')
        if country:
            title += ', ' + youproxy.COUNTRIES[country].split(' ', 1)[1]
        if plan:
            title += ', %d дней' % plan[1]
        from . import fiscal
        receipt_title = fiscal.resolve_receipt_title(item, qty=qty, source=source)
        unit = inventory.info(conn, sku, now)['cost_kop']
        cost = unit * qty if unit is not None else None
        conn.execute(
            'INSERT INTO orders(id, user_id, sku, title, receipt_title, amount_kop, bonus_kop, promo, discount_kop, qty, status, source, created_at, expires_at, updated_at, cost_snapshot_kop, receipt_email) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (order_id, user_id, sku, title, receipt_title, to_pay, bonus, code, discount, qty, PENDING, source[:64], now, now + ORDER_TTL, now, cost, receipt_email(conn, user_id)))
        inventory.reserve(conn, order(conn, order_id), now)
        for target_id in ids:
            conn.execute('INSERT INTO order_proxies(order_id, proxy_id) VALUES (?,?)', (order_id, target_id))
        event(conn, order_id, 'created', {'sku': sku, 'qty': qty, 'amount_kop': to_pay, 'bonus_kop': bonus, 'promo': code, 'discount_kop': discount,
                                          'source': source[:64]}, now)
        if acceptance:
            event(conn, order_id, 'checkout-accepted', dict(acceptance, receipt_title=receipt_title), now)
        metrics.checkout(conn, order(conn, order_id), now)
        if to_pay == 0:
            inventory.consume(conn, order(conn, order_id), now)
            conn.execute('UPDATE orders SET status=?, paid_at=?, note=? WHERE id=?', (PAID, now, 'Оплачен бонусами.', order_id))
            event(conn, order_id, 'status-paid', {'by': 'bonus'}, now)
            _settle(conn, order_id, now)
            if bonus_token:
                conn.execute('INSERT INTO isp_bonus_checkout(user_id, token) VALUES (?,?)', (user_id, bonus_token))
        return conn.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()


def order(conn, order_id):
    return conn.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()


def user_orders(conn, user_id, limit=10):
    return conn.execute('SELECT * FROM orders WHERE user_id=? ORDER BY created_at DESC LIMIT ?', (user_id, limit)).fetchall()


def new_payment(conn, order_id, provider, now, reuse=False, *, receipt_context=None):
    """A payment attempt of a pending order. The id is ours and unique: providers use it as the order id."""
    with tx(conn):
        row = order(conn, order_id)
        if row is None or row['status'] != PENDING or row['expires_at'] <= now:
            return None
        if receipt_context is not None and normalize_receipt_email(row['receipt_email']) != receipt_context[1]:
            return None
        if not inventory.reserve(conn, row, now):
            return None
        if reuse:
            pending = conn.execute("SELECT url FROM payments WHERE order_id=? AND provider=? AND status='pending' "
                                   "AND (url IS NOT NULL OR created_at>?) ORDER BY created_at DESC LIMIT 1",
                                   (order_id, provider, now - 60)).fetchone()
            if pending is not None:
                return None, pending['url']
        number = conn.execute('SELECT COUNT(*) FROM payments WHERE order_id=?', (order_id,)).fetchone()[0] + 1
        pid = '%s-%d' % (order_id, number)
        conn.execute('INSERT INTO payments(pid, order_id, provider, created_at) VALUES (?,?,?,?)',
                     (pid, order_id, provider, now))
        event(conn, order_id, 'payment-started', {'pid': pid, 'provider': provider}, now)
        return (pid, None) if reuse else pid


def attach_payment(conn, pid, ext_id, url, now=None):
    with tx(conn):
        conn.execute('UPDATE payments SET ext_id=?, url=? WHERE pid=?', (ext_id, url, pid))
        row = conn.execute('SELECT order_id,created_at FROM payments WHERE pid=?', (pid,)).fetchone()
        if row and url:
            metrics.capture(conn, 'invoice:' + pid, 'invoice_created', now or row['created_at'],
                            order_id=row['order_id'])


def fail_payment(conn, pid, reason, now):
    """The provider refused to create the payment: the attempt is closed so it is not checked again."""
    with tx(conn):
        conn.execute("UPDATE payments SET status='failed' WHERE pid=? AND status='pending'", (pid,))
        row = conn.execute('SELECT order_id FROM payments WHERE pid=?', (pid,)).fetchone()
        event(conn, row['order_id'] if row else None, 'payment-create-failed', {'pid': pid, 'reason': reason[:200]}, now)
        if row:
            metrics.capture(conn, 'payment_failed:' + pid, 'payment_failed', now, order_id=row['order_id'])


def find_payment(conn, provider, pid=None, ext_id=None):
    if pid is not None:
        return conn.execute('SELECT * FROM payments WHERE provider=? AND pid=?', (provider, pid)).fetchone()
    if ext_id is not None:
        return conn.execute('SELECT * FROM payments WHERE provider=? AND ext_id=?', (provider, ext_id)).fetchone()
    return None


def apply_result(conn, pid, status, amount_kop, currency, now, *, operation_id=None):
    """status is success, failed, disputed or pending as the provider reported it and we verified it."""
    with tx(conn):
        pay = conn.execute('SELECT * FROM payments WHERE pid=?', (pid,)).fetchone()
        if pay is None:
            return Outcome('unknown')
        row = order(conn, pay['order_id'])
        operation_id = operation_id if pay['provider'] == 'payanyway' else None
        if status == 'pending':
            return Outcome('pending', row, pay)
        event(conn, row['id'], 'payment-result',
              {'pid': pid, 'status': status, 'amount_kop': amount_kop, 'currency': currency}, now)
        if status == 'success':
            receipt_amount = amount_kop if operation_id and currency == 'RUB' and amount_kop > 0 else None
            if pay['status'] == 'success' or pay['received_at'] is not None:
                same_receipt = (operation_id == pay['ext_id'] and pay['status'] == 'success'
                                and currency == pay['received_currency'] and amount_kop == pay['paid_kop'])
                return Outcome('already', row, pay, receipt_amount_kop=receipt_amount if same_receipt else None)
            if operation_id and find_payment(conn, 'payanyway', ext_id=operation_id) is not None:
                event(conn, row['id'], 'payment-operation-conflict', {'pid': pid, 'operation_id': operation_id}, now)
                return Outcome('already', row, pay)
            order_ledger.receive(conn, pid, amount_kop, currency, now)
            if receipt_amount is not None:
                conn.execute('UPDATE payments SET ext_id=? WHERE pid=?', (operation_id, pid))
            metrics.capture(conn, 'payment_succeeded:' + pid, 'payment_succeeded', now, order_id=row['id'])
            if currency == 'RUB' and type(amount_kop) is int and amount_kop >= 0:
                metrics.capture(conn, 'cash:' + pid, 'cash_received', now, order_id=row['id'], amount_kop=amount_kop)
            if row['status'] in SETTLED:
                note = 'Вторая оплата заказа %s: %s. Нужен возврат.' % (row['id'], pid)
                conn.execute('UPDATE orders SET note=?, updated_at=? WHERE id=?', (note, now, row['id']))
                return Outcome('duplicate', order(conn, row['id']), pay, receipt_amount_kop=receipt_amount)
            note = None
            if amount_kop != row['amount_kop'] or currency != row['currency']:
                note = 'Оплачено %s %.2f, ждали %.2f.' % (currency, amount_kop / 100, row['amount_kop'] / 100)
            elif is_renewal(row['source']) and has_paid_overlapping_renewal(conn, row['id']):
                note = 'В заказе есть прокси, которые уже продлеваются по другому оплаченному заказу.'
            if note:
                conn.execute('UPDATE orders SET status=?, note=?, paid_at=?, updated_at=? WHERE id=?',
                             (REVIEW, note, now, now, row['id']))
                return Outcome('review', order(conn, row['id']), pay, receipt_amount_kop=receipt_amount)
            late = row['status'] in (EXPIRED, FAILED)
            order_ledger.apply(conn, row['id'], pid)
            inventory.consume(conn, row, now)
            conn.execute('UPDATE orders SET status=?, late=?, paid_at=?, updated_at=? WHERE id=?',
                         (PAID, int(late), now, now, row['id']))
            _settle(conn, row['id'], now, amount_kop if currency == 'RUB' else 0)
            return Outcome('paid', order(conn, row['id']), pay, late, receipt_amount_kop=receipt_amount)
        if status == 'failed':
            if pay['status'] == 'failed':
                return Outcome('already', row, pay)
            if pay['status'] != 'success':
                conn.execute("UPDATE payments SET status='failed' WHERE pid=?", (pid,))
                metrics.capture(conn, 'payment_failed:' + pid, 'payment_failed', now, order_id=row['id'])
            return Outcome('failed', row, pay)
        if status == 'disputed':
            if pay['status'] == 'disputed':
                return Outcome('already', row, pay)
            conn.execute("UPDATE payments SET status='disputed' WHERE pid=?", (pid,))
            if pay['applied'] and row['status'] in (PAID, TAKEN, DELIVERED):
                conn.execute('UPDATE orders SET status=?, updated_at=? WHERE id=?', (DISPUTED, now, row['id']))
                _unsettle(conn, row['id'], now, give_back=False)
            return Outcome('disputed', order(conn, row['id']), pay)
        raise ValueError('Unknown payment status: %r' % status)


def expire_orders(conn, now):
    """Close unpaid orders whose time is up. Their payments stay checkable for LATE_WINDOW."""
    with tx(conn):
        rows = conn.execute('SELECT id, user_id FROM orders WHERE status=? AND expires_at<=?', (PENDING, now)).fetchall()
        for row in rows:
            conn.execute('UPDATE orders SET status=?, updated_at=? WHERE id=?', (EXPIRED, now, row['id']))
            inventory.release(conn, row['id'])
            event(conn, row['id'], 'expired', None, now)
    return rows


def purge_unpaid(conn, now, keep_days=3):
    """Unpaid orders are not kept: an expired or failed order disappears with its payment attempts after the late-payment
    window has passed. An order that ever received money stays."""
    with tx(conn):
        ids = [row['id'] for row in conn.execute(
            "SELECT id FROM orders WHERE status IN (?,?) AND expires_at<? AND NOT EXISTS "
            "(SELECT 1 FROM payments WHERE order_id=orders.id AND status IN ('success','disputed'))",
            (EXPIRED, FAILED, now - keep_days * 86400))]
        for order_id in ids:
            conn.execute('DELETE FROM events WHERE order_id=?', (order_id,))
            conn.execute('DELETE FROM payments WHERE order_id=?', (order_id,))
            conn.execute('DELETE FROM orders WHERE id=?', (order_id,))
    return len(ids)


def open_payments(conn, now):
    """Payments worth asking the provider about: started recently and not settled."""
    return conn.execute(
        "SELECT * FROM payments WHERE status='pending' AND created_at>? ORDER BY created_at", (now - LATE_WINDOW,)).fetchall()


def _move(conn, order_id, allowed, status, now, *, changed=None, receipt=None, **fields):
    with tx(conn):
        return _move_locked(conn, order_id, allowed, status, now, changed=changed, receipt=receipt, **fields)


def _move_locked(conn, order_id, allowed, status, now, *, changed=None, receipt=None, **fields):
    row = order(conn, order_id)
    if row is None or row['status'] not in allowed:
        return None
    if status == PAID and is_renewal(row['source']) and has_paid_overlapping_renewal(conn, order_id):
        return None
    if status == PAID:
        inventory.consume(conn, row, now)
    if status in (TAKEN, DELIVERED) and inventory.blocked(conn, order_id) and not inventory.consume(conn, row, now):
        return None
    if status in (PENDING, REVIEW):
        inventory.reserve(conn, row, now)
    if status == REFUNDED:
        inventory.release(conn, order_id)
    sets = ', '.join('%s=?' % name for name in fields)
    conn.execute('UPDATE orders SET status=?, updated_at=?%s WHERE id=?' % (', ' + sets if sets else ''),
                 (status, now) + tuple(fields.values()) + (order_id,))
    event(conn, order_id, 'status-' + status, fields or None, now)
    if status == PAID:
        pay = order_ledger.accept(conn, row, now, **(receipt or {}))
        if pay:
            metrics.capture(conn, 'payment_succeeded:' + pay['pid'], 'payment_succeeded', now, order_id=order_id)
        _settle(conn, order_id, now, (pay['paid_kop'] if pay['received_currency'] == 'RUB' else 0) if pay else None)
    elif status == DELIVERED:
        metrics.capture(conn, 'delivered:' + order_id, 'delivered', now, order_id=order_id)
        _credit_cashback(conn, row, now)
    elif status == REFUNDED:
        _unsettle(conn, order_id, now, give_back=True)
    updated = order(conn, order_id)
    if changed:
        changed(updated)
    return updated


def delivery_ready(conn, order_id, now):
    with tx(conn):
        row = order(conn, order_id)
        return row is not None and row['status'] in (PAID, TAKEN) and (
            not inventory.blocked(conn, order_id) or inventory.consume(conn, row, now))


def take(conn, order_id, admin_id, now, *, changed=None):
    return _move(conn, order_id, (PAID,), TAKEN, now, changed=changed, taken_by=admin_id)


def deliver(conn, order_id, now, *, changed=None, actor=None, note=''):
    def save_issue(row):
        if actor:
            event(conn, order_id, 'manual-issue', {'actor': actor, 'user_id': row['user_id'],
                  'qty': row['qty'], 'note': note}, now)
        if changed:
            changed(row)
    return _move(conn, order_id, (PAID, TAKEN), DELIVERED, now, changed=save_issue, delivered_at=now)


def refund(conn, order_id, now):
    return _move(conn, order_id, (PAID, TAKEN, DELIVERED, REVIEW, DISPUTED), REFUNDED, now)


def request_refund(conn, order_id, actor, now):
    with tx(conn):
        row = order(conn, order_id)
        if row is None or row['status'] not in SETTLED:
            return None
        if not conn.execute('SELECT 1 FROM events WHERE order_id=? AND kind=?', (order_id, 'refund-requested')).fetchone():
            event(conn, order_id, 'refund-requested', {'actor': actor}, now)
        return row


def accept_review(conn, order_id, now, *, changed=None, payment_id=None, amount=None):
    """The owner accepts a verified payment or confirms a transfer by hand."""
    receipt = {'payment_id': payment_id, 'amount': amount}
    return _move(conn, order_id, (REVIEW,), PAID, now, changed=changed, receipt=receipt, paid_at=now)


def report_paid(conn, order_id, now, note):
    """The buyer says they paid by transfer: the order waits for the owner to find the money. A late tap works for a day."""
    row = order(conn, order_id)
    if row is None or row['expires_at'] <= now - LATE_WINDOW:
        return None
    return _move(conn, order_id, (PENDING, EXPIRED), REVIEW, now, note=note, paid_at=now, card_msg=None)


def reject_review(conn, order_id, now, *, changed=None):
    """The owner did not find the transfer: the order is open for payment again."""
    return _move(conn, order_id, (REVIEW,), PENDING, now, changed=changed, note='', paid_at=None, expires_at=now + ORDER_TTL)


def set_card(conn, order_id, message_id):
    run(conn, 'UPDATE orders SET card_msg=? WHERE id=?', (message_id, order_id))


def set_answer(conn, order_id, text, now):
    """What the buyer sent for a paid order (for example the e-mail of the account); only an unfinished order takes it."""
    with tx(conn):
        row = order(conn, order_id)
        if row is None or row['status'] not in (PAID, TAKEN):
            return None
        conn.execute('UPDATE orders SET answer=?, updated_at=? WHERE id=?', (text[:500], now, order_id))
        event(conn, order_id, 'answer', {'length': len(text)}, now)
        return order(conn, order_id)


def due_renewals(conn, now, lead_days=3, grace_days=7):
    """Delivered orders of a limited product whose time ends within lead_days. A reminder is sent once and not for old orders."""
    return conn.execute(
        'SELECT o.*, p.period_days FROM orders o JOIN products p ON p.sku=o.sku '
        'WHERE o.status=? AND o.renew_sent=0 AND p.period_days>0 AND o.sku NOT IN (SELECT value FROM json_each(?)) '
        'AND o.delivered_at + (p.period_days - ?)*86400 <= ? AND o.delivered_at + (p.period_days + ?)*86400 > ?',
        (DELIVERED, json.dumps(list(seed.PROXY_KINDS)), lead_days, now, grace_days, now)).fetchall()


def mark_renew_sent(conn, order_id):
    run(conn, 'UPDATE orders SET renew_sent=1 WHERE id=?', (order_id,))


def unannounced(conn):
    """Orders the owner has no card for yet: the card could not be sent when the payment arrived."""
    return conn.execute("SELECT * FROM orders WHERE card_msg IS NULL AND (status IN (?,?) "
                        "OR (status=? AND (sku IN (?,'antigravity-app','antigravity-key') OR (sku=? AND source LIKE 'isp:%'))))",
                        (PAID, REVIEW, DELIVERED, seed.WINDOWS_PRO_SKU, youproxy.SKU)).fetchall()


def pending_activations(conn):
    """A paid key still needs delivery if the process stopped before it reached the outbox."""
    return conn.execute("SELECT * FROM orders WHERE sku IN (?,'antigravity-app','antigravity-key') AND status IN (?,?) ORDER BY created_at",
                        (seed.WINDOWS_PRO_SKU, PAID, TAKEN)).fetchall()


def pending_isp(conn):
    rows = conn.execute("SELECT * FROM orders WHERE sku=? AND status IN (?,?) ORDER BY paid_at,rowid",
                        (youproxy.SKU, PAID, TAKEN)).fetchall()
    return [row for row in rows if not isp_paused(conn, row['user_id'])
            and (youproxy.country_of(row['source']) or isp_manages_order(conn, row))]


def isp_paused(conn, user_id):
    return conn.execute(
        "SELECT 1 FROM kv JOIN tickets t ON t.id=CAST(kv.value AS INTEGER) "
        "WHERE kv.key='isp_hold_ticket' AND t.user_id=?", (user_id,)).fetchone() is not None


def isp_renewal_addresses(conn, targets):
    """Supplier IDs remain attached to the original, delivered purchase."""
    rows = []
    for target in targets:
        row = conn.execute(
            "SELECT s.* FROM isp_stock s JOIN orders o ON o.id=s.order_id "
            "WHERE s.proxy_id=? AND s.order_id=? AND o.user_id=? AND o.status=?",
            (target['id'], target['order_id'], target['user_id'], DELIVERED)).fetchone()
        if row is not None:
            rows.append(row)
    return rows


def isp_manages_order(conn, row):
    if row['sku'] != youproxy.SKU:
        return False
    if youproxy.plan_of(row['source']):
        return True
    return is_renewal(row['source']) and conn.execute(
        'SELECT 1 FROM order_proxies op JOIN isp_stock s ON s.proxy_id=op.proxy_id WHERE op.order_id=? LIMIT 1',
        (row['id'],)).fetchone() is not None


def isp_exclusive_account(conn):
    return conn.execute("SELECT 1 FROM kv WHERE key='isp_account_exclusive' AND value='1'").fetchone() is not None


def isp_checkout_targets(conn, user_id, source):
    targets = renewal_targets(conn, user_id, youproxy.SKU, source)
    if not targets or isp_paused(conn, user_id):
        raise youproxy.SupplierError('Продление сейчас недоступно. Открой «Мои прокси» заново.')
    rows = isp_renewal_addresses(conn, targets)
    if len(rows) != len(targets) and any(youproxy.access(conn, target['id']) for target in targets):
        raise youproxy.SupplierError('Выбери отдельный прокси, доступный для продления.')
    return tuple(sorted(p['id'] for p in targets)), tuple(sorted(row['vendor_id'] for row in rows))


def isp_request(conn, order_id):
    return conn.execute('SELECT * FROM isp_requests WHERE order_id=?', (order_id,)).fetchone()


def active_isp_request(conn):
    return conn.execute("SELECT * FROM isp_requests WHERE state='started'").fetchone()


def start_isp_request(conn, order_id, now, offer, snapshot, targets):
    """A claim survives a crash both before and after sending the only paid request."""
    with tx(conn):
        row = order(conn, order_id)
        if (row is None or row['status'] not in (PAID, TAKEN) or isp_paused(conn, row['user_id'])
                or not isp_manages_order(conn, row) or inventory.blocked(conn, order_id)
                or isp_request(conn, order_id) or active_isp_request(conn)):
            return None
        if targets:
            owned = order_targets(conn, order_id)
            addresses = isp_renewal_addresses(conn, owned)
            if (len(owned) != row['qty'] or any(p['status'] != 'renewing' or p['user_id'] != row['user_id'] for p in owned)
                    or {addr['vendor_id']: addr['ends_at'] for addr in addresses} != targets):
                return None
        elif not youproxy.plan_of(row['source']) or not conn.execute(
                'INSERT OR IGNORE INTO isp_purchases(order_id, attempted_at) VALUES (?,?)',
                (order_id, now)).rowcount:
            return None
        conn.execute('INSERT INTO isp_requests(order_id,started_at,balance_before,price,snapshot,targets) VALUES (?,?,?,?,?,?)',
                     (order_id, now, str(offer.balance), str(offer.price), json.dumps(sorted(snapshot)), json.dumps(targets)))
        return isp_request(conn, order_id)


def record_isp_receipt(conn, order_id, receipt):
    run(conn, "UPDATE isp_requests SET order_number=?, exact_order_id=? WHERE order_id=? AND state='started'",
        (receipt.order_number, receipt.order_id, order_id))


def record_isp_fetch(conn, order_id, now, success):
    """Persist the streak so a restart cannot hide repeated supplier failures."""
    with tx(conn):
        recent = conn.execute(
            "SELECT kind FROM events WHERE order_id=? AND kind IN ('isp-fetch-error','isp-fetch-recovered') ORDER BY id DESC LIMIT 3",
            (order_id,)).fetchall()
        count = 0
        for row in recent:
            if row['kind'] != 'isp-fetch-error':
                break
            count += 1
        if success:
            if count:
                event(conn, order_id, 'isp-fetch-recovered', None, now)
            return 0
        if count < 3:
            event(conn, order_id, 'isp-fetch-error', None, now)
            count += 1
        return count


def flag_isp_request(conn, order_id):
    run(conn, "UPDATE isp_requests SET needs_review=1 WHERE order_id=? AND state='started'", (order_id,))


def reject_isp_request(conn, order_id, now):
    with tx(conn):
        conn.execute("UPDATE isp_requests SET state='rejected' WHERE order_id=? AND state='started'", (order_id,))
        event(conn, order_id, 'isp-provider-rejected', None, now)


def finish_cancelled_isp_request(conn, order_id, now, supplier_id=None):
    """The supplier charge is accounted for even if the buyer refund won the race."""
    with tx(conn):
        row = order(conn, order_id)
        if row is None or row['status'] in (PAID, TAKEN, DELIVERED) or isp_paused(conn, row['user_id']):
            return
        if supplier_id is not None:
            conn.execute('UPDATE OR IGNORE isp_purchases SET vendor_order_id=? WHERE order_id=? AND vendor_order_id IS NULL',
                         (supplier_id, order_id))
        conn.execute("UPDATE isp_requests SET state='done' WHERE order_id=? AND state='started'", (order_id,))
        event(conn, order_id, 'supplier-refund-check', {'supplier_order': supplier_id}, now)


def finish_isp_renewal(conn, order_id, now, rows):
    """Apply the confirmed end dates and queue the buyer notice together."""
    with tx(conn):
        row = order(conn, order_id)
        req = isp_request(conn, order_id)
        if (row is None or row['status'] not in (PAID, TAKEN, REFUNDED, DISPUTED)
                or not req or req['state'] != 'started' or isp_paused(conn, row['user_id'])):
            return None
        cancelled = row['status'] in (REFUNDED, DISPUTED)
        before = json.loads(req['targets'])
        targets = order_targets(conn, order_id)
        addresses = isp_renewal_addresses(conn, targets)
        updated = {a[0]: a for a in rows}
        if (not before or set(before) != set(updated) or len(targets) != row['qty']
                or {a['vendor_id'] for a in addresses} != set(before)
                or any(p['user_id'] != row['user_id'] or not cancelled and p['status'] != 'renewing'
                       for p in targets)):
            return None
        for addr in addresses:
            supplier = updated[addr['vendor_id']]
            if (supplier[1] != addr['country'] or supplier[3] != addr['host']
                    or supplier[2] <= max(before[addr['vendor_id']], now)):
                return None
        for addr in addresses:
            vendor_id, _, ends_at, _, http_port, socks_port, login, password = updated[addr['vendor_id']]
            conn.execute("UPDATE isp_stock SET ends_at=?,http_port=?,socks_port=?,login=?,password=? WHERE vendor_id=?",
                         (ends_at, http_port, socks_port, login, password, vendor_id))
            if cancelled:
                continue
            conn.execute("UPDATE proxies SET ends_at=?, status='active', updated_at=? WHERE id=?",
                         (ends_at, now, addr['proxy_id']))
            target = next(p for p in targets if p['id'] == addr['proxy_id'])
            metrics.proxy_term(conn, target['id'], row['sku'], ends_at, now, previous=target['ends_at'])
            event(conn, order_id, 'proxy-renewed', {'proxy': target['id'], 'ends_at': ends_at}, now)
        conn.execute("UPDATE isp_requests SET state='done' WHERE order_id=?", (order_id,))
        if cancelled:
            event(conn, order_id, 'supplier-refund-check', {'renewed': list(before)}, now)
            return row
        conn.execute('UPDATE orders SET status=?, delivered_at=?, updated_at=? WHERE id=?',
                     (DELIVERED, now, now, order_id))
        metrics.capture(conn, 'delivered:' + order_id, 'delivered', now, order_id=order_id)
        event(conn, order_id, 'status-' + DELIVERED, {'by': 'youproxy-renewal'}, now)
        from . import outbox
        outbox.enqueue(conn, 'isp:renew:' + order_id, 'isp_renewed', {'chat': row['user_id'], 'order': order_id}, now)
        return order(conn, order_id)


def isp_purchase(conn, order_id):
    return conn.execute('SELECT * FROM isp_purchases WHERE order_id=?', (order_id,)).fetchone()


def claim_isp_purchase(conn, order_id, now):
    """Persist the only allowed supplier POST before sending it."""
    with tx(conn):
        row = order(conn, order_id)
        if not row or row['sku'] != youproxy.SKU or row['status'] not in (PAID, TAKEN) or not youproxy.plan_of(row['source']):
            return False
        return bool(conn.execute('INSERT OR IGNORE INTO isp_purchases(order_id, attempted_at) VALUES (?,?)',
                                 (order_id, now)).rowcount)


def bind_isp_purchase(conn, order_id, vendor_order_id):
    if not youproxy.ORDER_ID.fullmatch(vendor_order_id):
        return False
    with tx(conn):
        if conn.execute('SELECT 1 FROM isp_purchases WHERE vendor_order_id=? AND order_id<>?',
                        (vendor_order_id, order_id)).fetchone():
            return False
        previous = isp_purchase(conn, order_id)
        changed = conn.execute('UPDATE isp_purchases SET vendor_order_id=? WHERE order_id=? '
                               'AND (vendor_order_id IS NULL OR vendor_order_id=?)',
                               (vendor_order_id, order_id, vendor_order_id)).rowcount
        if changed and previous['vendor_order_id'] is None and order(conn, order_id)['status'] == REFUNDED:
            event(conn, order_id, 'supplier-refund-check', None, int(time.time()))
        return bool(changed)


def deliver_isp(conn, order_id, now, addresses=(), *, reconciled_id=None, supplier_id=None):
    """Register the purchased addresses atomically before notification."""
    with tx(conn):
        row = order(conn, order_id)
        if (row is None or row['sku'] != youproxy.SKU or row['status'] not in (PAID, TAKEN)
                or isp_paused(conn, row['user_id'])):
            return None
        country = youproxy.country_of(row['source'])
        if not country:
            return None
        plan = youproxy.plan_of(row['source'])
        if plan:
            purchase = isp_purchase(conn, order_id)
            if not purchase or len(addresses) != row['qty']:
                return None
            if supplier_id is None and reconciled_id is None and purchase['vendor_order_id'] is None:
                return None
            duration = plan[1] * 86400
            min_end = max(now + 1, purchase['attempted_at'] + duration - 300)
            if (len({a[0] for a in addresses}) != row['qty'] or len({a[3] for a in addresses}) != row['qty']
                    or any(a[1] != country or a[2] < min_end for a in addresses)
                    or any(conn.execute('SELECT 1 FROM isp_stock WHERE vendor_id=? OR host=?', (a[0], a[3])).fetchone()
                           for a in addresses)):
                return None
            matched_id = supplier_id or reconciled_id
            if matched_id is not None:
                req = isp_request(conn, order_id)
                if (supplier_id and (not req or req['state'] != 'started')
                        or reconciled_id and now < purchase['attempted_at'] + 60
                        or not youproxy.ORDER_ID.fullmatch(matched_id)
                        or conn.execute('SELECT 1 FROM isp_purchases WHERE vendor_order_id=? AND order_id<>?',
                                        (matched_id, order_id)).fetchone()):
                    return None
                conn.execute('UPDATE isp_purchases SET vendor_order_id=? WHERE order_id=?', (matched_id, order_id))
                conn.execute("UPDATE isp_requests SET state='done' WHERE order_id=?", (order_id,))
                event(conn, order_id, 'isp-reconciled', {'previous': purchase['vendor_order_id'], 'vendor_order': matched_id}, now)
            for address in addresses:
                label = '%s, %s' % (youproxy.COUNTRIES[country], address[3])
                pr = _add_proxy(conn, row['user_id'], row['sku'], address[2], now, label=label, order_id=order_id)
                conn.execute('INSERT INTO isp_stock(vendor_id,country,ends_at,host,http_port,socks_port,login,password,order_id,proxy_id) '
                             'VALUES (?,?,?,?,?,?,?,?,?,?)', (*address, order_id, pr['id']))
        else:
            end = now + youproxy.DAYS * 86400
            if not youproxy.reserve(conn, order_id, country, row['qty'], now, end):
                return None
            stock = conn.execute('SELECT vendor_id, host FROM isp_stock WHERE order_id=? AND proxy_id IS NULL ORDER BY vendor_id', (order_id,)).fetchall()
            if len(stock) != row['qty']:
                return None
            for address in stock:
                label = '%s, %s' % (youproxy.COUNTRIES[country], address['host'])
                pr = _add_proxy(conn, row['user_id'], row['sku'], end, now, label=label, order_id=order_id)
                conn.execute('UPDATE isp_stock SET proxy_id=? WHERE vendor_id=?', (pr['id'], address['vendor_id']))
        conn.execute('UPDATE orders SET status=?, updated_at=?, delivered_at=? WHERE id=?', (DELIVERED, now, now, order_id))
        metrics.capture(conn, 'delivered:' + order_id, 'delivered', now, order_id=order_id)
        event(conn, order_id, 'status-' + DELIVERED, {'by': 'youproxy'}, now)
        from . import outbox
        outbox.enqueue(conn, 'isp:' + order_id, 'isp_ready', {'chat': row['user_id'], 'order': order_id}, now)
        return order(conn, order_id)


def overdue(conn, now, minutes):
    """Paid orders nobody delivered within the time promised to the buyer."""
    return conn.execute('SELECT * FROM orders WHERE status IN (?,?) AND paid_at<=? ORDER BY paid_at',
                        (PAID, TAKEN, now - minutes * 60)).fetchall()


def force_paid(conn, order_id, now, note='Оплата принята вручную.'):
    """The owner found the money himself (a notice that never came, a transfer): the order is paid."""
    return _move(conn, order_id, (PENDING, EXPIRED, REVIEW, FAILED), PAID, now, note=note, paid_at=now)


def unpaid_recent(conn, now, hours=48):
    """Orders that were started but not paid, with the number of payment attempts; for finding a payment whose notice was lost."""
    return conn.execute(
        "SELECT o.*, (SELECT COUNT(*) FROM payments p WHERE p.order_id=o.id) AS attempts FROM orders o "
        "WHERE o.status IN (?,?) AND o.created_at>? ORDER BY o.created_at DESC", (PENDING, EXPIRED, now - hours * 3600)).fetchall()




# ----- regular-customer discount and the buyer's proxies -----
def loyalty(conn, user_id):
    """The discount on proxies for the number of paid proxy orders (a renewal is an order too): percent, count, orders to the next level."""
    count = conn.execute('SELECT COUNT(*) FROM orders WHERE user_id=? AND sku IN (SELECT value FROM json_each(?)) AND amount_kop+bonus_kop>0 '
                         'AND status IN (?,?,?)', (user_id, json.dumps(list(seed.PROXY_KINDS))) + BOUGHT).fetchone()[0]
    pct = next((p for need, p in LOYALTY if count >= need), 0)
    nxt = next(((need, p) for need, p in reversed(LOYALTY) if need > count), None)
    return {'percent': pct, 'count': count, 'left': nxt[0] - count if nxt else 0, 'next': nxt[1] if nxt else 0}


def proxy(conn, proxy_id):
    return conn.execute('SELECT * FROM proxies WHERE id=?', (proxy_id,)).fetchone()


def user_proxies(conn, user_id):
    return conn.execute("SELECT * FROM proxies WHERE user_id=? AND status<>'closed' ORDER BY ends_at, id", (user_id,)).fetchall()


_ISP_ACCESS = ("SELECT s.* FROM isp_stock s JOIN proxies p ON p.id=s.proxy_id AND p.order_id=s.order_id "
               "JOIN orders o ON o.id=p.order_id WHERE p.user_id=? AND o.user_id=p.user_id "
               "AND p.status<>'closed' AND o.status=? AND p.ends_at>? AND s.ends_at>?")


def isp_profile(conn, proxy_id, user_id, now):
    return conn.execute(_ISP_ACCESS + ' AND p.id=?', (user_id, DELIVERED, now, now, proxy_id)).fetchone()


def isp_profiles_for_order(conn, order_id, user_id, now):
    return conn.execute(_ISP_ACCESS + ' AND o.id=? ORDER BY p.id', (user_id, DELIVERED, now, now, order_id)).fetchall()


def isp_profiles_for_user(conn, user_id, now):
    return conn.execute(_ISP_ACCESS + ' ORDER BY p.id', (user_id, DELIVERED, now, now)).fetchall()


def proxy_state(row, now):
    """closed, renewing (paid, the owner has not extended it yet), expired, soon (under 7 days) or active."""
    if row['status'] != 'active':
        return row['status']
    return 'expired' if row['ends_at'] <= now else 'soon' if row['ends_at'] - now < STAGES[0] else 'active'


def add_proxy(conn, user_id, sku, ends_at, now, label='', file_id='', file_name='', order_id=None):
    """A connection of the buyer. The owner adds the old ones by hand; a delivered order adds its own."""
    with tx(conn):
        return _add_proxy(conn, user_id, sku, ends_at, now, label, file_id, file_name, order_id)


def _add_proxy(conn, user_id, sku, ends_at, now, label='', file_id='', file_name='', order_id=None):
    if sku not in seed.PROXY_KINDS:
        raise ValueError('not a proxy product: %r' % sku)
    cursor = conn.execute('INSERT INTO proxies(user_id, sku, label, ends_at, file_id, file_name, order_id, extra, created_at, updated_at) '
                          'VALUES (?,?,?,?,?,?,?,?,?,?)', (user_id, sku, label[:40], ends_at, file_id, file_name[:100], order_id,
                                                           int(owns(conn, user_id, sku)), now, now))  # one more of this kind is an additional IP
    metrics.proxy_term(conn, cursor.lastrowid, sku, ends_at, now)
    event(conn, order_id, 'proxy-added', {'proxy': cursor.lastrowid, 'ends_at': ends_at}, now)
    return proxy(conn, cursor.lastrowid)


def set_proxy_end(conn, proxy_id, ends_at, now):
    """A new end date; the reminders start again for it. A renewal waiting for the owner is done by this."""
    with tx(conn):
        before = proxy(conn, proxy_id)
        if conn.execute("SELECT 1 FROM isp_requests ir JOIN order_proxies op ON op.order_id=ir.order_id "
                        "WHERE op.proxy_id=? AND ir.state='started'", (proxy_id,)).fetchone():
            raise ValueError('YouProxy ещё подтверждает платное продление этого адреса.')
        cursor = conn.execute("UPDATE proxies SET ends_at=?, status=CASE WHEN status='renewing' THEN 'active' ELSE status END, updated_at=? "
                              "WHERE id=? AND status<>'closed'", (ends_at, now, proxy_id))
        if not cursor.rowcount:
            return None
        check_isp_end(conn, proxy_id, ends_at)
        previous = before['ends_at'] if before['status'] == 'renewing' and ends_at > before['ends_at'] else None
        if previous is None and ends_at != before['ends_at']:
            conn.execute('DELETE FROM metric_proxy_terms WHERE proxy_id=? AND ends_at=? AND renewed_at IS NULL',
                         (proxy_id, before['ends_at']))
        metrics.proxy_term(conn, proxy_id, before['sku'], ends_at, now, previous=previous)
        for row in conn.execute('SELECT DISTINCT o.id FROM orders o JOIN order_proxies op ON op.order_id=o.id WHERE op.proxy_id=? AND o.status IN (?,?)',
                                (proxy_id, PAID, TAKEN)).fetchall():
            if not conn.execute("SELECT 1 FROM order_proxies op JOIN proxies p ON p.id=op.proxy_id WHERE op.order_id=? AND p.status='renewing'",
                                (row['id'],)).fetchone():  # every proxy of the order is extended: the order is done
                conn.execute('UPDATE orders SET status=?, delivered_at=?, updated_at=? WHERE id=?', (DELIVERED, now, now, row['id']))
                metrics.capture(conn, 'delivered:' + row['id'], 'delivered', now, order_id=row['id'])
                event(conn, row['id'], 'status-' + DELIVERED, {'by': 'pxend'}, now)
        return proxy(conn, proxy_id)


def set_proxy_file(conn, proxy_id, file_id, file_name, now):
    run(conn, 'UPDATE proxies SET file_id=?, file_name=?, updated_at=? WHERE id=?', (file_id, file_name[:100], now, proxy_id))


def close_proxy(conn, proxy_id, now):
    run(conn, "UPDATE proxies SET status='closed', updated_at=? WHERE id=?", (now, proxy_id))


def check_isp_end(conn, proxy_id, ends_at):
    isp = youproxy.access(conn, proxy_id)
    if isp is not None and isp['ends_at'] < ends_at:
        raise ValueError('Сначала продли адрес в YouProxy и обнови срок через /ispimport.')


def deliver_proxy(conn, order_id, now, files=()):
    """Delivery of a proxy order in one step: a purchase adds its proxies (the files go to them in order), a renewal moves the end date of
    each proxy it renews. Returns (order, [proxies]) or None when the order cannot be delivered."""
    with tx(conn):
        row = order(conn, order_id)
        if row is None or row['status'] not in (PAID, TAKEN) or row['sku'] not in seed.PROXY_KINDS:
            return None
        if row['sku'] == youproxy.SKU and youproxy.country_of(row['source']):
            return None  # these orders can only be delivered after assigning real ISP addresses
        renewal = is_renewal(row['source'])
        targets = [p for p in order_targets(conn, order_id) if p['status'] == 'renewing'] if renewal else []
        if renewal and (not targets or conn.execute(
                "SELECT 1 FROM isp_requests WHERE order_id=? AND state='started'", (order_id,)).fetchone()):
            return None
        item = product(conn, row['sku'])
        days = (item['period_days'] if item else 0) or 30
        conn.execute('UPDATE orders SET status=?, updated_at=?, delivered_at=? WHERE id=?', (DELIVERED, now, now, order_id))
        metrics.capture(conn, 'delivered:' + order_id, 'delivered', now, order_id=order_id)
        event(conn, order_id, 'status-' + DELIVERED, {'delivered_at': now}, now)
        out = []
        if renewal:
            for target in targets:
                end = max(target['ends_at'], now) + days * 86400
                check_isp_end(conn, target['id'], end)
                conn.execute("UPDATE proxies SET ends_at=?, status='active', updated_at=? WHERE id=?", (end, now, target['id']))
                metrics.proxy_term(conn, target['id'], target['sku'], end, now, previous=target['ends_at'])
                event(conn, order_id, 'proxy-renewed', {'proxy': target['id'], 'ends_at': end}, now)
                out.append(proxy(conn, target['id']))
            return order(conn, order_id), out
        for number in range(row['qty']):
            file_id, name = files[number] if number < len(files) else ('', '')
            out.append(_add_proxy(conn, row['user_id'], row['sku'], now + days * 86400, now, file_id=file_id, file_name=name, order_id=order_id))
        return order(conn, order_id), out


def due_proxy_reminders(conn, now):
    """(proxy, stage) pairs to send: for each active proxy the latest stage reached that was not sent for its current end date.
    Nothing is sent for a proxy that ended more than a day ago (an old record the owner has just added)."""
    out = []
    for row in conn.execute("SELECT * FROM proxies WHERE status='active' ORDER BY ends_at").fetchall():
        left = row['ends_at'] - now
        if left <= -86400:
            continue
        stages = STAGES[1:] if row['sku'] == youproxy.SKU and row['ends_at'] - row['created_at'] <= 8 * 86400 else STAGES
        reached = [stage for stage in stages if left <= stage]
        if not reached:
            continue
        stage = reached[-1]
        if row['reminded_for'] != row['ends_at'] or stage < row['reminded']:
            out.append((row, stage))
    return out


def mark_proxy_reminded(conn, proxy_id, ends_at, stage):
    run(conn, 'UPDATE proxies SET reminded_for=?, reminded=? WHERE id=? AND ends_at=?', (ends_at, stage, proxy_id, ends_at))


def stalled_renewals(conn, now, within=86400):
    """Paid renewals the owner has not made while the proxy is about to end (or has ended)."""
    return conn.execute("SELECT * FROM proxies WHERE status='renewing' AND ends_at-?<?", (now, within)).fetchall()
