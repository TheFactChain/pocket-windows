"""Orders and payments: the one place where an order changes state.

Every payment result, from a webhook or from the periodic check, goes through apply_result. It is idempotent
and safe against repeats, late payments, wrong amounts and two payments for one order.
"""
import json
import secrets
from dataclasses import dataclass

from . import seed
from .db import tx

PENDING, PAID, TAKEN, DELIVERED = 'pending', 'paid', 'taken', 'delivered'
REVIEW, DISPUTED, REFUNDED, EXPIRED, FAILED = 'review', 'disputed', 'refunded', 'expired', 'failed'
SETTLED = (PAID, TAKEN, DELIVERED, REVIEW, DISPUTED, REFUNDED)
HIDDEN = 'hidden'  # section of products that only a signed link can buy, for example the test payment
ORDER_TTL = 24 * 3600  # a transfer by hand may be paid in the evening and checked in the morning
LATE_WINDOW = 24 * 3600


@dataclass
class Outcome:
    kind: str  # paid, review, duplicate, already, failed, disputed, pending, unknown
    order: object = None
    payment: object = None
    late: bool = False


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


def upsert_user(conn, user_id, username, name, now):
    run(conn, 'INSERT INTO users(id, username, name, created_at) VALUES (?,?,?,?) '
              'ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name',
        (user_id, username, name, now))
    return conn.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()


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


def seed_products(conn, items, now):
    """Texts come from the repository; prices and visibility belong to the owner once a product exists."""
    for item in items:
        row = product(conn, item['sku'])
        if row is None:
            save_product(conn, item['sku'], item['title'], item['price_kop'], now, description=item['tagline'], delivery=item['delivery'],
                         needs='\n'.join(item['needs']), icon=item.get('icon', ''), sort=item['sort'], details=item['details'],
                         includes='\n'.join(item['includes']), period=item['period'], category=item['category'], emoji=item['emoji'],
                         ask=item['ask'], period_days=item['period_days'], section=item['section'])
        else:
            run(conn, 'UPDATE products SET title=?, description=?, delivery=?, needs=?, icon=?, sort=?, details=?, includes=?, period=?, '
                      'category=?, emoji=?, ask=?, period_days=?, section=?, updated_at=? WHERE sku=?',
                (item['title'], item['tagline'], item['delivery'], '\n'.join(item['needs']), item.get('icon', ''), item['sort'], item['details'],
                 '\n'.join(item['includes']), item['period'], item['category'], item['emoji'], item['ask'], item['period_days'], item['section'], now, item['sku']))


def grouped(conn):
    """Active products by catalog section, in the order of seed.SECTIONS; products of an unknown section go to the last one."""
    rows = active_products(conn)
    known = {section['key'] for section in seed.SECTIONS}
    out = [dict(section, items=[row for row in rows if row['section'] == section['key']]) for section in seed.SECTIONS]
    rest = [row for row in rows if row['section'] not in known and row['section'] != HIDDEN]
    if rest:
        out.append({'key': 'other', 'emoji': '🛍', 'title': 'Другое', 'blurb': '', 'items': rest})
    return [section for section in out if section['items']]


def catalog(conn, now):
    """The JSON the Launcher shows: prices in whole rubles when they are whole, otherwise with kopecks."""
    items = []
    for row in active_products(conn):
        if row['section'] == HIDDEN:
            continue
        price = row['price_kop'] / 100
        items.append({'id': row['sku'], 'title': row['title'], 'description': row['description'],
                      'price_rub': int(price) if price == int(price) else price,
                      'delivery': row['delivery'], 'icon': row['icon'], 'period': row['period'], 'category': row['category'],
                      'details': row['details'], 'includes': [line for line in row['includes'].split('\n') if line],
                      'needs': [line for line in row['needs'].split('\n') if line]})
    return {'version': 1, 'updated': now, 'products': items}


def create_order(conn, user_id, sku, source, now):
    """A new order, or the open one for the same product so that a double tap does not make two."""
    with tx(conn):
        item = product(conn, sku)
        if item is None or not item['active']:
            return None
        row = conn.execute(
            "SELECT * FROM orders WHERE user_id=? AND sku=? AND status=? AND expires_at>? ORDER BY created_at DESC",
            (user_id, sku, PENDING, now)).fetchone()
        if row is not None:
            return row
        order_id = secrets.token_hex(4)
        conn.execute(
            'INSERT INTO orders(id, user_id, sku, title, amount_kop, status, source, created_at, expires_at, updated_at) '
            'VALUES (?,?,?,?,?,?,?,?,?,?)',
            (order_id, user_id, sku, item['title'], item['price_kop'], PENDING, source[:64], now, now + ORDER_TTL, now))
        event(conn, order_id, 'created', {'sku': sku, 'amount_kop': item['price_kop'], 'source': source[:64]}, now)
        return conn.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()


def order(conn, order_id):
    return conn.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()


def user_orders(conn, user_id, limit=10):
    return conn.execute('SELECT * FROM orders WHERE user_id=? ORDER BY created_at DESC LIMIT ?', (user_id, limit)).fetchall()


def new_payment(conn, order_id, provider, now):
    """A payment attempt of a pending order. The id is ours and unique: providers use it as the order id."""
    with tx(conn):
        row = order(conn, order_id)
        if row is None or row['status'] != PENDING or row['expires_at'] <= now:
            return None
        number = conn.execute('SELECT COUNT(*) FROM payments WHERE order_id=?', (order_id,)).fetchone()[0] + 1
        pid = '%s-%d' % (order_id, number)
        conn.execute('INSERT INTO payments(pid, order_id, provider, created_at) VALUES (?,?,?,?)',
                     (pid, order_id, provider, now))
        event(conn, order_id, 'payment-started', {'pid': pid, 'provider': provider}, now)
        return pid


def attach_payment(conn, pid, ext_id, url):
    run(conn, 'UPDATE payments SET ext_id=?, url=? WHERE pid=?', (ext_id, url, pid))


def fail_payment(conn, pid, reason, now):
    """The provider refused to create the payment: the attempt is closed so it is not checked again."""
    with tx(conn):
        conn.execute("UPDATE payments SET status='failed' WHERE pid=? AND status='pending'", (pid,))
        row = conn.execute('SELECT order_id FROM payments WHERE pid=?', (pid,)).fetchone()
        event(conn, row['order_id'] if row else None, 'payment-create-failed', {'pid': pid, 'reason': reason[:200]}, now)


def find_payment(conn, provider, pid=None, ext_id=None):
    if pid is not None:
        return conn.execute('SELECT * FROM payments WHERE provider=? AND pid=?', (provider, pid)).fetchone()
    if ext_id is not None:
        return conn.execute('SELECT * FROM payments WHERE provider=? AND ext_id=?', (provider, ext_id)).fetchone()
    return None


def apply_result(conn, pid, status, amount_kop, currency, now):
    """status is success, failed, disputed or pending as the provider reported it and we verified it."""
    with tx(conn):
        pay = conn.execute('SELECT * FROM payments WHERE pid=?', (pid,)).fetchone()
        if pay is None:
            return Outcome('unknown')
        row = order(conn, pay['order_id'])
        if status == 'pending':
            return Outcome('pending', row, pay)
        event(conn, row['id'], 'payment-result',
              {'pid': pid, 'status': status, 'amount_kop': amount_kop, 'currency': currency}, now)
        if status == 'success':
            if pay['status'] == 'success':
                return Outcome('already', row, pay)
            conn.execute("UPDATE payments SET status='success', paid_kop=? WHERE pid=?", (amount_kop, pid))
            if row['status'] in SETTLED:
                note = 'Вторая оплата заказа %s: %s. Нужен возврат.' % (row['id'], pid)
                conn.execute('UPDATE orders SET note=?, updated_at=? WHERE id=?', (note, now, row['id']))
                return Outcome('duplicate', order(conn, row['id']), pay)
            if amount_kop != row['amount_kop'] or currency != row['currency']:
                note = 'Оплачено %s %.2f, ждали %.2f.' % (currency, amount_kop / 100, row['amount_kop'] / 100)
                conn.execute('UPDATE orders SET status=?, note=?, paid_at=?, updated_at=? WHERE id=?',
                             (REVIEW, note, now, now, row['id']))
                return Outcome('review', order(conn, row['id']), pay)
            late = row['status'] in (EXPIRED, FAILED)
            conn.execute('UPDATE orders SET status=?, late=?, paid_at=?, updated_at=? WHERE id=?',
                         (PAID, int(late), now, now, row['id']))
            return Outcome('paid', order(conn, row['id']), pay, late)
        if status == 'failed':
            if pay['status'] == 'failed':
                return Outcome('already', row, pay)
            if pay['status'] != 'success':
                conn.execute("UPDATE payments SET status='failed' WHERE pid=?", (pid,))
            return Outcome('failed', row, pay)
        if status == 'disputed':
            if pay['status'] == 'disputed':
                return Outcome('already', row, pay)
            conn.execute("UPDATE payments SET status='disputed' WHERE pid=?", (pid,))
            if row['status'] in (PAID, TAKEN, DELIVERED):
                conn.execute('UPDATE orders SET status=?, updated_at=? WHERE id=?', (DISPUTED, now, row['id']))
            return Outcome('disputed', order(conn, row['id']), pay)
        raise ValueError('Unknown payment status: %r' % status)


def expire_orders(conn, now):
    """Close unpaid orders whose time is up. Their payments stay checkable for LATE_WINDOW."""
    with tx(conn):
        rows = conn.execute('SELECT id, user_id FROM orders WHERE status=? AND expires_at<=?', (PENDING, now)).fetchall()
        for row in rows:
            conn.execute('UPDATE orders SET status=?, updated_at=? WHERE id=?', (EXPIRED, now, row['id']))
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


def _move(conn, order_id, allowed, status, now, **fields):
    with tx(conn):
        row = order(conn, order_id)
        if row is None or row['status'] not in allowed:
            return None
        sets = ', '.join('%s=?' % name for name in fields)
        conn.execute('UPDATE orders SET status=?, updated_at=?%s WHERE id=?' % (', ' + sets if sets else ''),
                     (status, now) + tuple(fields.values()) + (order_id,))
        event(conn, order_id, 'status-' + status, fields or None, now)
        return order(conn, order_id)


def take(conn, order_id, admin_id, now):
    return _move(conn, order_id, (PAID,), TAKEN, now, taken_by=admin_id)


def deliver(conn, order_id, now):
    return _move(conn, order_id, (PAID, TAKEN), DELIVERED, now, delivered_at=now)


def refund(conn, order_id, now):
    return _move(conn, order_id, (PAID, TAKEN, DELIVERED, REVIEW, DISPUTED), REFUNDED, now)


def accept_review(conn, order_id, now):
    """The owner checked the payment (a transfer by hand, or a wrong amount) and accepts it."""
    return _move(conn, order_id, (REVIEW,), PAID, now)


def report_paid(conn, order_id, now, note):
    """The buyer says they paid by transfer: the order waits for the owner to find the money. A late tap works for a day."""
    row = order(conn, order_id)
    if row is None or row['expires_at'] <= now - LATE_WINDOW:
        return None
    return _move(conn, order_id, (PENDING, EXPIRED), REVIEW, now, note=note, paid_at=now, card_msg=None)


def reject_review(conn, order_id, now):
    """The owner did not find the transfer: the order is open for payment again."""
    return _move(conn, order_id, (REVIEW,), PENDING, now, note='', paid_at=None, expires_at=now + ORDER_TTL)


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
        'WHERE o.status=? AND o.renew_sent=0 AND p.period_days>0 '
        'AND o.delivered_at + (p.period_days - ?)*86400 <= ? AND o.delivered_at + (p.period_days + ?)*86400 > ?',
        (DELIVERED, lead_days, now, grace_days, now)).fetchall()


def mark_renew_sent(conn, order_id):
    run(conn, 'UPDATE orders SET renew_sent=1 WHERE id=?', (order_id,))


def unannounced(conn):
    """Orders the owner has no card for yet: the card could not be sent when the payment arrived."""
    return conn.execute('SELECT * FROM orders WHERE card_msg IS NULL AND (status IN (?,?) OR (sku=? AND status=?))',
                        (PAID, REVIEW, seed.WINDOWS_PRO_SKU, DELIVERED)).fetchall()


def pending_activations(conn):
    """A paid key still needs delivery if the process stopped before it reached the outbox."""
    return conn.execute('SELECT * FROM orders WHERE sku=? AND status IN (?,?) ORDER BY created_at',
                        (seed.WINDOWS_PRO_SKU, PAID, TAKEN)).fetchall()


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


