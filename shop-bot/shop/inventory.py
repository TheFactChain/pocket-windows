"""Numeric stock for goods fulfilled by the store, with money and stock transitions in the same transaction."""
import time

from .youproxy import SKU as PROXY_SKU

MIGRATIONS = [
    """CREATE TABLE shop_inventory (
        sku TEXT PRIMARY KEY, mode TEXT NOT NULL CHECK(mode IN ('unlimited','tracked')),
        quantity INTEGER NOT NULL CHECK(quantity>=0), low_threshold INTEGER NOT NULL CHECK(low_threshold>=0),
        cost_kop INTEGER CHECK(cost_kop>=0), image_id TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE shop_stock_holds (
        order_id TEXT PRIMARY KEY REFERENCES orders(id) ON DELETE CASCADE, sku TEXT NOT NULL,
        qty INTEGER NOT NULL CHECK(qty>0), state TEXT NOT NULL CHECK(state IN ('reserved','consumed','shortage'))
    )""",
    "CREATE INDEX shop_stock_holds_sku ON shop_stock_holds(sku,state)",
    """CREATE TABLE shop_stock_moves (
        id INTEGER PRIMARY KEY, sku TEXT NOT NULL, order_id TEXT, delta INTEGER NOT NULL,
        kind TEXT NOT NULL, reason TEXT NOT NULL, actor INTEGER, ts INTEGER NOT NULL
    )""",
    "CREATE INDEX shop_stock_moves_sku ON shop_stock_moves(sku,id DESC)",
]

_ACTIVE = "(o.status='review' OR (o.status='pending' AND o.expires_at>?))"


def info(conn, sku, now=None):
    now = int(time.time()) if now is None else now
    row = conn.execute('SELECT * FROM shop_inventory WHERE sku=?', (sku,)).fetchone()
    mode = 'supplier' if sku == PROXY_SKU else row['mode'] if row else 'unlimited'
    quantity = row['quantity'] if mode == 'tracked' else None
    reserved = conn.execute(
        'SELECT COALESCE(SUM(h.qty),0) FROM shop_stock_holds h JOIN orders o ON o.id=h.order_id '
        f"WHERE h.sku=? AND h.state='reserved' AND {_ACTIVE}", (sku, now)
    ).fetchone()[0] if mode == 'tracked' else 0
    return {'mode': mode, 'quantity': quantity, 'reserved': reserved,
            'available': quantity - reserved if quantity is not None else None,
            'low_threshold': row['low_threshold'] if row else 0, 'cost_kop': row['cost_kop'] if row else None,
            'image_id': row['image_id'] if row else ''}


def can_buy(conn, sku, qty, now):
    available = info(conn, sku, now)['available']
    return available is None or available >= qty


def reserve(conn, order, now):
    """Run inside the order transaction, including for old orders moved back into checkout."""
    state = info(conn, order['sku'], now)
    if state['mode'] != 'tracked':
        return True
    own = _active_hold(conn, order['id'], now)
    if state['available'] + own < order['qty']:
        return False
    conn.execute("INSERT INTO shop_stock_holds VALUES (?,?,?,'reserved') "
                 "ON CONFLICT(order_id) DO UPDATE SET state='reserved' WHERE state='reserved'",
                 (order['id'], order['sku'], order['qty']))
    return True


def _active_hold(conn, order_id, now):
    row = conn.execute(
        'SELECT h.qty FROM shop_stock_holds h JOIN orders o ON o.id=h.order_id '
        f"WHERE h.order_id=? AND h.state='reserved' AND {_ACTIVE}", (order_id, now)).fetchone()
    return row['qty'] if row else 0


def release(conn, order_id):
    conn.execute("DELETE FROM shop_stock_holds WHERE order_id=? AND state IN ('reserved','shortage')", (order_id,))


def _move(conn, sku, order_id, delta, kind, reason, actor, now):
    conn.execute('INSERT INTO shop_stock_moves(sku,order_id,delta,kind,reason,actor,ts) VALUES (?,?,?,?,?,?,?)',
                 (sku, order_id, delta, kind, reason, actor, now))


def consume(conn, order, now):
    """Confirm real cash even after expiry. A shortage blocks delivery and can be resolved by adding stock."""
    state = info(conn, order['sku'], now)
    if state['mode'] != 'tracked':
        return True
    oid, sku, qty = order['id'], order['sku'], order['qty']
    hold = conn.execute('SELECT state FROM shop_stock_holds WHERE order_id=?', (oid,)).fetchone()
    if hold and hold['state'] == 'consumed':
        return True
    available = state['available'] + _active_hold(conn, oid, now)
    result = 'consumed' if available >= qty else 'shortage'
    conn.execute('INSERT INTO shop_stock_holds VALUES (?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET state=excluded.state',
                 (oid, sku, qty, result))
    if result == 'shortage':
        if not hold or hold['state'] != 'shortage':
            _move(conn, sku, oid, 0, 'shortage', 'Оплачено, требуется пополнение или возврат', None, now)
        return False
    conn.execute('UPDATE shop_inventory SET quantity=quantity-? WHERE sku=?', (qty, sku))
    _move(conn, sku, oid, -qty, 'sale', 'Подтверждённая оплата', None, now)
    return True


def blocked(conn, order_id):
    return conn.execute("SELECT 1 FROM shop_stock_holds WHERE order_id=? AND state='shortage'", (order_id,)).fetchone() is not None


def configure(conn, sku, mode, quantity, low_threshold, cost_kop, owner, now, reason, image_id=None):
    """Set stock policy and physical count. Switching to tracked reserves every open order atomically."""
    old = info(conn, sku, now)
    if sku == PROXY_SKU:
        if mode != 'supplier':
            raise ValueError('Резидентские прокси выдаёт поставщик.')
        stored_mode = 'unlimited'
    elif mode in ('tracked', 'unlimited'):
        stored_mode = mode
    else:
        raise ValueError('Выбери режим наличия.')
    for label, number, maximum in (('остаток', quantity, 10**8), ('порог', low_threshold, 10**8),
                                   ('себестоимость', cost_kop, 10**10)):
        if number is not None and (type(number) is not int or not 0 <= number <= maximum):
            raise ValueError('Проверь поле «%s».' % label)
    if mode == 'tracked' and quantity is None:
        raise ValueError('Введи фактический остаток.')
    if old['mode'] == 'tracked' and mode != 'tracked' and (old['reserved'] or conn.execute(
            "SELECT 1 FROM shop_stock_holds WHERE sku=? AND state='shortage'", (sku,)).fetchone()):
        raise ValueError('Сначала обработай заказы с резервом или нехваткой.')
    opened, paid = [], []
    if mode == 'tracked' and old['mode'] != 'tracked':
        rows = conn.execute(
            f"SELECT o.* FROM orders o WHERE o.sku=? AND ({_ACTIVE} OR o.status IN ('paid','taken')) "
            "AND NOT EXISTS (SELECT 1 FROM shop_stock_holds h WHERE h.order_id=o.id AND h.state='consumed')",
            (sku, now)).fetchall()
        opened = [row for row in rows if row['status'] in ('pending', 'review')]
        paid = [row for row in rows if row['status'] in ('paid', 'taken')]
    needed = sum(row['qty'] for row in opened + paid) if opened or paid else old['reserved']
    if mode == 'tracked' and quantity < needed:
        raise ValueError('Для открытых заказов нужно %d шт.' % needed)
    conn.execute('INSERT INTO shop_inventory(sku,mode,quantity,low_threshold,cost_kop,image_id) VALUES (?,?,?,?,?,?) '
                 'ON CONFLICT(sku) DO UPDATE SET mode=excluded.mode,quantity=excluded.quantity,'
                 'low_threshold=excluded.low_threshold,cost_kop=excluded.cost_kop,image_id=excluded.image_id',
                 (sku, stored_mode, quantity if mode == 'tracked' else 0, low_threshold or 0, cost_kop,
                  old['image_id'] if image_id is None else image_id))
    if old['mode'] == 'tracked' and mode != 'tracked':
        conn.execute("DELETE FROM shop_stock_holds WHERE sku=? AND state='reserved'", (sku,))
    delta = (quantity if mode == 'tracked' else 0) - (old['quantity'] or 0)
    if delta or old['mode'] != mode:
        _move(conn, sku, None, delta, 'adjustment', reason, owner, now)
    for row in opened:
        reserve(conn, row, now)
    for row in paid:
        consume(conn, row, now)
    notify_waitlist(conn, sku, now)
    return info(conn, sku, now)


def notify_waitlist(conn, sku, now):
    """Inside an active transaction, notify waiting buyers if the product is publicly buyable and has free stock."""
    from . import outbox, store, texts
    from .ui import kb

    item = store.product(conn, sku)
    if not item or not item['active'] or item['section'] == store.HIDDEN:
        return 0
    sec = conn.execute('SELECT active FROM sections WHERE key=?', (item['section'],)).fetchone()
    if sec is not None and not sec['active']:
        return 0
    state = info(conn, sku, now)
    shortage = conn.execute(
        "SELECT COALESCE(SUM(h.qty),0) FROM shop_stock_holds h JOIN orders o ON o.id=h.order_id "
        "WHERE h.sku=? AND h.state='shortage' AND o.status IN ('paid','taken')", (sku,)).fetchone()[0]
    if state['available'] is not None and state['available'] <= shortage:
        return 0
    waiters = store.waitlist_pop(conn, sku)
    if not waiters:
        return 0
    markup = kb([('Открыть товар', 'p:%s:' % sku, 'primary', '🛍')]).model_dump_json(exclude_none=True)
    msg = texts.restock_notice(item)
    for uid in waiters:
        outbox.enqueue(conn, 'restock:%s:%d:%d' % (sku, uid, now), 'broadcast',
                       {'chat': uid, 'text': msg, 'markup': markup}, now)
    return len(waiters)
