"""Owner-facing order summaries and actions over confirmed operations."""
import json

from . import inventory, order_ledger, outbox, seed, store, youproxy
from .db import tx

LABELS = {
    store.PENDING: 'Ожидает оплаты', store.PAID: 'Оплата подтверждена', store.TAKEN: 'В работе',
    store.DELIVERED: 'Выдан', store.REVIEW: 'Проверить оплату', store.DISPUTED: 'Спор по платежу',
    store.REFUNDED: 'Заказ закрыт', store.EXPIRED: 'Срок оплаты истёк', store.FAILED: 'Оплата не прошла',
}
EVENT_LABELS = {
    'created': 'Создан заказ', 'payment-started': 'Начата оплата', 'payment-result': 'Ответ платёжного сервиса',
    'payment-create-failed': 'Счёт не создан', 'expired': 'Срок оплаты истёк', 'manual-issue': 'Подтверждена ручная выдача',
    'office-refund-confirmed': 'Записан денежный возврат', 'refund-requested': 'Требуется оформить возврат',
    'isp-provider-failed': 'Задержка на стороне поставщика', 'proxy-added': 'Привязан профиль прокси',
    'proxy-renewed': 'Профиль продлён', 'office-cost': 'Уточнены расходы', 'answer': 'Получены данные от покупателя',
    'bonus-refund-confirmed': 'Бонусы возвращены', 'supplier-refund-check': 'Требуется сверка закупки',
    'supplier-refund-resolved': 'Сверка закупки завершена',
}


class RefundConflict(ValueError):
    pass


def actor_label(conn, user_id):
    if not user_id:
        return ''
    staff = conn.execute('SELECT name FROM staff WHERE id=?', (user_id,)).fetchone()
    return staff['name'] if staff and staff['name'] else 'Владелец магазина'


def buyer_info(conn, user_id):
    row = conn.execute('SELECT name,username FROM users WHERE id=?', (user_id,)).fetchone()
    username = row['username'] or '' if row else ''
    return {'id': user_id, 'label': (row['name'] if row else '') or username or 'Покупатель', 'username': username}


def _needs_supplier_check(conn, oid):
    item = conn.execute(
        "SELECT kind FROM events WHERE order_id=? AND kind IN ('supplier-refund-check','supplier-refund-resolved') "
        "ORDER BY id DESC LIMIT 1", (oid,)).fetchone()
    return bool(item and item['kind'] == 'supplier-refund-check')


def summary(conn, row, *, payments=None, refunds=None):
    fields = ('id', 'sku', 'title', 'amount_kop', 'bonus_kop', 'discount_kop', 'qty', 'status', 'source',
              'created_at', 'paid_at', 'delivered_at', 'expires_at', 'updated_at')
    payments = order_ledger.refundable(conn, row['id']) if payments is None else payments
    refunds = order_ledger.refunds(conn, row['id']) if refunds is None else refunds
    captured = sum(p['paid_kop'] or 0 for p in payments if p['received_at'] and p['received_currency'] == 'RUB')
    returned = sum(item['amount_kop'] for item in refunds)
    applied = next((p for p in payments if p['applied']), None)
    full = bool(applied and applied['paid_kop'] is not None and applied['refunded_kop'] >= applied['paid_kop'])
    refund_label = 'Возврата нет'
    bonus_only = row['amount_kop'] == 0 and row['bonus_kop'] > 0
    if row['status'] == store.REFUNDED:
        if bonus_only and conn.execute("SELECT 1 FROM ledger WHERE order_id=? AND kind='unspend'", (row['id'],)).fetchone():
            refund_label = 'Бонусы возвращены'
        else:
            refund_label = 'Полный возврат' if full else 'Сумма не подтверждена' if not returned else 'Возврат требует сверки'
    elif returned:
        if any(item['payment_id'] is None for item in refunds):
            refund_label = 'Возврат требует сверки'
        elif applied and any(item['payment_id'] == applied['pid'] for item in refunds):
            refund_label = 'Частичный возврат'
        else:
            refund_label = 'Возврат отдельного платежа'

    blocked = inventory.blocked(conn, row['id'])
    automatic = row['sku'] == seed.WINDOWS_PRO_SKU or row['sku'] in seed.PROXY_KINDS
    waiting = row['status'] in (store.PAID, store.TAKEN) and not row['delivered_at']
    request = conn.execute("SELECT MAX(ts) FROM events WHERE order_id=? AND kind='refund-requested'", (row['id'],)).fetchone()[0]
    pending_refund = request is not None and row['status'] != store.REFUNDED and not any(r['recorded_at'] >= request for r in refunds)
    extra_receipt = applied and any(p['received_at'] and not p['applied'] and p['refundable_kop'] for p in payments)
    vendor_problem = waiting and automatic and conn.execute(
        "SELECT 1 FROM events WHERE order_id=? AND kind='isp-provider-failed'", (row['id'],)).fetchone()
    supplier_check = _needs_supplier_check(conn, row['id'])
    attention = ''
    if supplier_check:
        attention = 'Сверить закупку после возврата'
    elif pending_refund:
        attention = 'Подтвердить возврат'
    elif blocked:
        attention = 'Нет свободного остатка'
    elif extra_receipt:
        attention = 'Дополнительная оплата'
    elif row['status'] == store.DISPUTED:
        attention = 'Спор по платежу'
    elif vendor_problem:
        attention = 'Поставщик задерживает выдачу'
    bucket = 'review' if row['status'] == store.REVIEW and not pending_refund else 'problem' if attention else (
        'issue' if waiting and not automatic else 'none')
    payment_label = 'Оплата подтверждена' if applied or row['status'] in store.BOUGHT else LABELS.get(row['status'], 'Требует сверки')
    if row['delivered_at']:
        delivery_label = 'Выдан'
    elif row['status'] == store.REFUNDED:
        delivery_label = 'Выдача остановлена'
    elif blocked:
        delivery_label = 'Ждёт пополнения'
    elif waiting:
        delivery_label = 'Выдаётся автоматически' if automatic else 'В работе' if row['taken_by'] else 'К выдаче'
    else:
        delivery_label = 'Ожидает подтверждения'
    return {**{name: row[name] for name in fields}, 'buyer': buyer_info(conn, row['user_id']),
            'stock_blocked': blocked, 'automatic': automatic, 'status_label': LABELS.get(row['status'], 'Требует сверки'),
            'payment_state_label': payment_label, 'delivery_state_label': delivery_label,
            'refund_state_label': 'Нужен возврат' if pending_refund else refund_label,
            'captured_kop': captured, 'refunded_kop': returned, 'net_kop': captured - returned,
            'work_bucket': bucket, 'attention': attention, 'supplier_refund_pending': supplier_check,
            'bonus_refundable': bonus_only and row['status'] in (*store.BOUGHT, store.DISPUTED)}


def issuance(conn, row, buyer):
    issue = conn.execute(
        "SELECT ts,detail FROM events WHERE order_id=? AND kind='manual-issue' ORDER BY id DESC LIMIT 1",
        (row['id'],)).fetchone()
    details = json.loads(issue['detail']) if issue else {}
    profiles = [dict(p) for p in conn.execute(
        """SELECT p.id,p.ends_at,s.country FROM proxies p LEFT JOIN isp_stock s ON s.proxy_id=p.id
           WHERE p.user_id=? AND (p.order_id=? OR p.id IN (SELECT proxy_id FROM order_proxies WHERE order_id=?))
           AND (? IS NOT NULL OR p.order_id=?) ORDER BY p.id""",
        (row['user_id'], row['id'], row['id'], row['delivered_at'], row['id']))]
    for profile in profiles:
        profile['country'] = youproxy.COUNTRIES.get(profile['country'], '')
    supplier = conn.execute('SELECT vendor_order_id FROM isp_purchases WHERE order_id=?', (row['id'],)).fetchone()
    stage = ('Профили выданы' if row['delivered_at'] else 'Получен номер поставщика' if supplier and supplier['vendor_order_id']
             else 'Оформляется у поставщика' if supplier else
             'Ждёт закупки' if row['status'] in store.BOUGHT else 'Ждёт оплаты')
    return {'recipient': buyer, 'mode_label': 'Автоматически' if row['sku'] in (*seed.PROXY_KINDS, seed.WINDOWS_PRO_SKU) else 'Вручную',
            'quantity': details.get('qty', row['qty'] if row['delivered_at'] else 0),
            'occurred_at': issue['ts'] if issue else row['delivered_at'],
            'actor_label': actor_label(conn, details.get('actor') or row['taken_by']) if row['delivered_at'] else '',
            'note': details.get('note') or '', 'profiles': profiles,
            'supplier_stage': stage if row['sku'] == youproxy.SKU else '',
            'supplier_reference': supplier['vendor_order_id'] or '' if supplier else ''}


def _close_refunded_order(conn, row, owner, now):
    oid = row['id']
    updated = store._move_locked(conn, oid, (*store.BOUGHT, store.DISPUTED), store.REFUNDED, now)
    if updated is None:
        raise RefundConflict('Статус заказа изменился. Проверь его перед завершением возврата.')
    if row['sku'] == youproxy.SKU and not row['delivered_at'] and store.isp_purchase(conn, oid):
        store.event(conn, oid, 'supplier-refund-check', {'actor': owner}, now)
    outbox.enqueue(conn, 'refund-confirmed:' + oid, 'text',
                   {'chat': row['user_id'], 'text': '↩️ Возврат по заказу %s подтверждён.' % oid}, now)
    return updated


def refund_bonus(conn, oid, owner, now):
    with tx(conn):
        row = store.order(conn, oid)
        if row['amount_kop'] != 0 or row['bonus_kop'] <= 0:
            raise ValueError('Используй возврат по соответствующему платежу.')
        if row['status'] == store.REFUNDED and conn.execute(
                "SELECT 1 FROM ledger WHERE order_id=? AND kind='unspend'", (oid,)).fetchone():
            return row
        updated = _close_refunded_order(conn, row, owner, now)
        store.event(conn, oid, 'bonus-refund-confirmed', {'actor': owner, 'bonus_kop': row['bonus_kop']}, now)
        return updated


def resolve_supplier_refund(conn, oid, owner, now, note):
    with tx(conn):
        if not _needs_supplier_check(conn, oid):
            raise RefundConflict('Сверка уже закрыта.')
        store.event(conn, oid, 'supplier-refund-resolved', {'actor': owner, 'note': note}, now)
        return store.order(conn, oid)


def refund(conn, oid, pid, amount, occurred, reference, reason, owner, now):
    with tx(conn):
        row = store.order(conn, oid)
        existing = conn.execute('SELECT * FROM shop_refunds WHERE order_id=? AND reference=?', (oid, reference)).fetchone()
        if existing:
            if existing['amount_kop'] != amount or pid is not None and existing['payment_id'] != pid:
                raise RefundConflict('Возврат с этим номером уже записан с другими данными.')
            return row
        receipts = [p for p in order_ledger.refundable(conn, oid) if p['received_at'] and p['received_currency'] == 'RUB']
        if pid is None and len(receipts) == 1:
            pid = receipts[0]['pid']
        payment = next((p for p in receipts if p['pid'] == pid), None)
        if not payment:
            raise ValueError('Выбери подтверждённый рублёвый платёж этого заказа.')
        if (payment['provider'] != 'manual' and occurred // 60 < payment['received_at'] // 60) or amount > payment['refundable_kop']:
            raise ValueError('Проверь дату и доступную сумму возврата по этому платежу.')
        conn.execute('INSERT INTO shop_refunds(order_id,payment_id,amount_kop,occurred_at,recorded_at,reference,reason,actor) '
                     'VALUES (?,?,?,?,?,?,?,?)', (oid, pid, amount, occurred, now, reference, reason, owner))
        store.event(conn, oid, 'office-refund-confirmed', {'amount_kop': amount, 'actor': owner}, now)
        full = payment['refunded_kop'] + amount == payment['paid_kop']
        if full and payment['applied'] and row['status'] != store.REFUNDED:
            return _close_refunded_order(conn, row, owner, now)
        return row


def history(conn, oid):
    events = conn.execute('SELECT id,ts,kind FROM events WHERE order_id=? ORDER BY id DESC LIMIT 150', (oid,))
    result = []
    for item in events:
        kind = item['kind']
        label = LABELS.get(kind.removeprefix('status-')) if kind.startswith('status-') else EVENT_LABELS.get(kind)
        result.append({**dict(item), 'label': label or 'Служебное событие'})
    return result
