"""Payment receipts and confirmed refunds, separate from fulfillment and marketing events."""
import json

MIGRATIONS = [
    'ALTER TABLE payments ADD COLUMN received_at INTEGER',
    'ALTER TABLE payments ADD COLUMN received_currency TEXT',
    'ALTER TABLE payments ADD COLUMN applied INTEGER NOT NULL DEFAULT 0',
    'CREATE UNIQUE INDEX payments_applied_order ON payments(order_id) WHERE applied=1',
    """CREATE TABLE shop_refunds (
        id INTEGER PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
        payment_id TEXT REFERENCES payments(pid), amount_kop INTEGER NOT NULL CHECK(amount_kop>0),
        occurred_at INTEGER NOT NULL, recorded_at INTEGER NOT NULL,
        reference TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', actor INTEGER,
        UNIQUE(order_id,reference)
    )""",
    'CREATE INDEX shop_refunds_payment ON shop_refunds(payment_id)',
    'CREATE INDEX shop_refunds_date ON shop_refunds(occurred_at)',
]

METHODS = {'manual': 'Перевод вручную', 'lava': 'Платёж через Lava',
           'antilopay': 'Платёж через Antilopay', 'payanyway': 'Оплата онлайн'}
PAYMENT_LABELS = {'pending': 'Ожидает оплаты', 'failed': 'Платёж не прошёл',
                  'disputed': 'Спор по платежу', 'success': 'Оплата получена'}


def receive(conn, pid, amount, currency, now):
    conn.execute("UPDATE payments SET status='success',paid_kop=?,received_currency=?,received_at=? WHERE pid=?",
                 (amount, currency, now, pid))


def apply(conn, order_id, pid):
    conn.execute('UPDATE payments SET applied=1 WHERE pid=? AND order_id=?', (pid, order_id))


def _manual(conn, order_id, now, amount, currency):
    pid = 'manual:' + order_id
    conn.execute(
        "INSERT INTO payments(pid,order_id,provider,status,paid_kop,created_at,received_at,received_currency,applied) "
        "VALUES (?,?,'manual','success',?,?,?,?,1)", (pid, order_id, amount, now, now, currency))
    return conn.execute('SELECT * FROM payments WHERE pid=?', (pid,)).fetchone()


def accept(conn, row, now, *, payment_id=None, amount=None):
    existing = conn.execute('SELECT * FROM payments WHERE order_id=? AND applied=1', (row['id'],)).fetchone()
    if existing:
        return existing
    receipts = conn.execute(
        """SELECT * FROM payments WHERE order_id=? AND received_at IS NOT NULL AND status='success'
           AND NOT EXISTS (SELECT 1 FROM shop_refunds r WHERE r.payment_id=payments.pid)
           ORDER BY received_at,pid""", (row['id'],)).fetchall()
    if payment_id is not None:
        receipts = [p for p in receipts if p['pid'] == payment_id]
        if not receipts:
            raise ValueError('Выбранный платёж не готов к подтверждению.')
    if receipts:
        if len(receipts) > 1:
            raise ValueError('Выбери, какой из платежей зачесть в оплату заказа.')
        pay = receipts[0]
        apply(conn, row['id'], pay['pid'])
        return pay
    if conn.execute('SELECT 1 FROM payments WHERE order_id=? AND received_at IS NOT NULL', (row['id'],)).fetchone():
        raise ValueError('Проверь возврат или спор по этому платежу.')
    amount = row['amount_kop'] if amount is None else amount
    return _manual(conn, row['id'], now, amount, row['currency']) if amount > 0 else None


def migrate(conn):
    """Import only recorded payments and completed refunds. Rows with missing evidence stay distinguishable."""
    for event in conn.execute(
            "SELECT ts,detail FROM events WHERE kind='payment-result' AND json_valid(detail) "
            "AND json_extract(detail,'$.status')='success' ORDER BY ts,id"):
        data = json.loads(event['detail'])
        if type(data.get('amount_kop')) is int and isinstance(data.get('currency'), str) and event['ts'] > 0:
            conn.execute('UPDATE payments SET received_at=?,received_currency=? WHERE pid=? AND received_at IS NULL '
                         "AND status IN ('success','disputed')",
                         (event['ts'], data['currency'], data.get('pid')))
    for row in conn.execute(
            "SELECT o.*, m.ts AS confirmed_time FROM orders o "
            "LEFT JOIN metric_events m ON m.id='paid:'||o.id "
            "WHERE o.paid_at IS NOT NULL AND (m.id IS NOT NULL OR o.status IN ('paid','taken','delivered'))"):
        receipts = conn.execute(
            'SELECT * FROM payments WHERE order_id=? AND received_at IS NOT NULL ORDER BY received_at,pid',
            (row['id'],)).fetchall()
        confirmed = row['confirmed_time'] or row['paid_at']
        candidates = [pay for pay in receipts if pay['received_at'] <= confirmed]
        exact = [pay for pay in candidates if pay['paid_kop'] == row['amount_kop'] and pay['received_currency'] == row['currency']]
        if len(candidates) == 1 or len(exact) == 1:
            apply(conn, row['id'], (exact or candidates)[0]['pid'])

    for row in conn.execute(
            "SELECT m.id,m.order_id,m.ts,m.amount_kop FROM metric_events m JOIN orders o ON o.id=m.order_id "
            "WHERE m.kind='refund_confirmed' AND m.amount_kop>0 ORDER BY m.ts,m.rowid"):
        receipts = refundable(conn, row['order_id'])
        primary = [payment for payment in receipts if payment['received_currency'] == 'RUB' and payment['received_at']]
        pid = primary[0]['pid'] if len(primary) == 1 and primary[0]['refundable_kop'] >= row['amount_kop'] else None
        ref = row['id'].removeprefix('refund:' + row['order_id'] + ':')
        detail = conn.execute(
            "SELECT detail FROM events WHERE order_id=? AND kind='office-refund-confirmed' AND ts=? AND json_valid(detail) "
            "AND json_extract(detail,'$.amount_kop')=? ORDER BY id LIMIT 1",
            (row['order_id'], row['ts'], row['amount_kop'])).fetchone()
        detail = json.loads(detail['detail']) if detail else {}
        conn.execute('INSERT OR IGNORE INTO shop_refunds(order_id,payment_id,amount_kop,occurred_at,recorded_at,reference,reason,actor) '
                     'VALUES (?,?,?,?,?,?,?,?)',
                     (row['order_id'], pid, row['amount_kop'], row['ts'], row['ts'], ref, detail.get('reason') or '', detail.get('actor')))


def refundable(conn, order_id):
    payments = conn.execute(
        """SELECT p.pid,p.provider,p.status,p.paid_kop,p.created_at,p.received_at,p.received_currency,p.applied,
                  COALESCE((SELECT SUM(amount_kop) FROM shop_refunds r WHERE r.payment_id=p.pid),0) AS refunded_kop
           FROM payments p WHERE p.order_id=? ORDER BY p.created_at,p.pid""", (order_id,)).fetchall()
    unallocated = conn.execute('SELECT COALESCE(SUM(amount_kop),0) FROM shop_refunds WHERE order_id=? AND payment_id IS NULL',
                               (order_id,)).fetchone()[0]
    values = []
    for p in payments:
        captured = p['received_currency'] == 'RUB' and p['received_at'] is not None
        remaining = max(0, (p['paid_kop'] or 0) - p['refunded_kop'] - unallocated) if captured else 0
        role = 'Зачтён в заказ' if p['applied'] else 'Требует сверки'
        if not p['applied'] and captured and any(pay['applied'] for pay in payments):
            role = 'Дополнительная оплата'
        values.append({**dict(p), 'label': METHODS.get(p['provider'], 'Платёж онлайн'),
                       'role_label': role if p['received_at'] is not None else '',
                       'status_label': PAYMENT_LABELS.get(p['status'], 'Требует сверки'), 'refundable_kop': remaining})
    return values


def refunds(conn, order_id):
    return [dict(row) for row in conn.execute(
        'SELECT id,payment_id,amount_kop,occurred_at,recorded_at,reference,reason,actor FROM shop_refunds '
        'WHERE order_id=? ORDER BY occurred_at DESC,id DESC', (order_id,))]
