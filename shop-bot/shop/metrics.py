"""Privacy-limited store events and reports based on confirmed orders."""
import hashlib
import json
import re
import secrets
import statistics
from datetime import datetime, timedelta, timezone
from collections import Counter, defaultdict

from .db import tx

MIGRATIONS = [
    "CREATE TABLE IF NOT EXISTS metric_sessions (id TEXT PRIMARY KEY, channel TEXT NOT NULL, subject TEXT NOT NULL, started_at INTEGER NOT NULL, last_at INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS metric_sessions_subject ON metric_sessions(channel, subject, last_at)",
    "CREATE TABLE IF NOT EXISTS metric_links (token TEXT PRIMARY KEY, session TEXT NOT NULL REFERENCES metric_sessions(id), source TEXT NOT NULL, expires_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS metric_buyers (subject TEXT PRIMARY KEY, session TEXT NOT NULL REFERENCES metric_sessions(id), source TEXT NOT NULL, expires_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS metric_events (id TEXT PRIMARY KEY, kind TEXT NOT NULL, ts INTEGER NOT NULL, session TEXT NOT NULL DEFAULT '', channel TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '', sku TEXT NOT NULL DEFAULT '', node TEXT NOT NULL DEFAULT '', revision TEXT NOT NULL DEFAULT '', order_id TEXT NOT NULL DEFAULT '', amount_kop INTEGER, cost_kop INTEGER, fee_kop INTEGER)",
    "CREATE INDEX IF NOT EXISTS metric_events_period ON metric_events(ts, kind)",
    "CREATE INDEX IF NOT EXISTS metric_events_order ON metric_events(order_id, kind)",
    "CREATE INDEX IF NOT EXISTS metric_events_session ON metric_events(session, ts)",
    "CREATE TABLE IF NOT EXISTS metric_proxy_terms (proxy_id INTEGER NOT NULL, sku TEXT NOT NULL, ends_at INTEGER NOT NULL,"
    " renewed_at INTEGER, PRIMARY KEY(proxy_id,ends_at))",
    "INSERT OR IGNORE INTO metric_proxy_terms(proxy_id,sku,ends_at) SELECT id,sku,ends_at FROM proxies WHERE ends_at>unixepoch()"
    " AND status IN ('active','renewing')",
    "CREATE INDEX IF NOT EXISTS metric_proxy_terms_due ON metric_proxy_terms(ends_at,sku)",
]

LOCAL_TZ = timezone(timedelta(hours=5), "Asia/Yekaterinburg")
NAVIGATION_KINDS = {'visit', 'start', 'catalog', 'product', 'quantity', 'node', 'empty_view',
                    'screen_view', 'button_click', 'choice'}
KINDS = NAVIGATION_KINDS | {'checkout', 'paid', 'delivered', 'refund_confirmed', 'cost_update',
                            'cash_received', 'campaign_sent', 'campaign_failed', 'invoice_created',
                            'payment_failed', 'payment_succeeded'}
DIMENSION = re.compile(r'[a-zA-Z0-9_:\-]{0,96}\Z')
SUBJECT = re.compile(r'[a-f0-9]{64}\Z')


def _dimension(value):
    if not isinstance(value, str) or not DIMENSION.fullmatch(value):
        raise ValueError('Некорректный идентификатор события.')
    return value


def session(conn, channel, subject_hash, now):
    if channel not in ('web', 'telegram') or not isinstance(subject_hash, str) or not SUBJECT.fullmatch(subject_hash):
        raise ValueError('Некорректный идентификатор сессии.')
    row = conn.execute('SELECT id, last_at FROM metric_sessions WHERE channel=? AND subject=? ORDER BY last_at DESC LIMIT 1',
                       (channel, subject_hash)).fetchone()
    if row and 0 <= now - row['last_at'] <= 1800:
        conn.execute('UPDATE metric_sessions SET last_at=? WHERE id=?', (now, row['id']))
        return row['id']
    session_id = secrets.token_hex(12)
    conn.execute('INSERT INTO metric_sessions(id,channel,subject,started_at,last_at) VALUES (?,?,?,?,?)',
                 (session_id, channel, subject_hash, now, now))
    return session_id


def create_link(conn, session, source, now):
    _dimension(session)
    _dimension(source)
    if conn.execute('SELECT 1 FROM metric_sessions WHERE id=?', (session,)).fetchone() is None:
        raise ValueError('Сессия не найдена.')
    token = secrets.token_urlsafe(8)
    conn.execute('INSERT INTO metric_links(token,session,source,expires_at) VALUES (?,?,?,?)',
                 (token, session, source, now + 7 * 86400))
    return token


def resolve_link(conn, token, now):
    _dimension(token)
    row = conn.execute('SELECT session, source FROM metric_links WHERE token=? AND expires_at>?', (token, now)).fetchone()
    return dict(row) if row else None


def _buyer_hash(user_id):
    if type(user_id) is not int or user_id <= 0:
        raise ValueError('Некорректный покупатель.')
    return hashlib.sha256(('telegram:%d' % user_id).encode()).hexdigest()


def bind_session(conn, user_id, session_id, source, now, *, lifetime=1800):
    _dimension(session_id)
    _dimension(source)
    if conn.execute('SELECT 1 FROM metric_sessions WHERE id=?', (session_id,)).fetchone() is None:
        raise ValueError('Сессия не найдена.')
    conn.execute('INSERT INTO metric_buyers(subject,session,source,expires_at) VALUES (?,?,?,?) '
                 'ON CONFLICT(subject) DO UPDATE SET session=excluded.session,source=excluded.source,expires_at=excluded.expires_at',
                 (_buyer_hash(user_id), session_id, source, now + lifetime))
    return {'session': session_id, 'source': source}


def bind_user(conn, user_id, token, now):
    linked = resolve_link(conn, token, now)
    if not linked:
        return None
    conn.execute('INSERT OR IGNORE INTO metric_session_origins(session,origin) VALUES (?,?)',
                 (linked['session'], linked['session']))
    return bind_session(conn, user_id, linked['session'], linked['source'], now, lifetime=7 * 86400)


def buyer_session(conn, user_id, now):
    row = conn.execute('SELECT session, source FROM metric_buyers WHERE subject=? AND expires_at>?',
                       (_buyer_hash(user_id), now)).fetchone()
    return dict(row) if row else None


def telegram_visit(conn, user_id, now, source=''):
    linked = buyer_session(conn, user_id, now)
    if linked:
        row = conn.execute('SELECT last_at FROM metric_sessions WHERE id=?', (linked['session'],)).fetchone()
        if row and 0 <= now - row['last_at'] <= 1800:
            conn.execute('UPDATE metric_sessions SET last_at=? WHERE id=?', (now, linked['session']))
            return linked
        previous = conn.execute('SELECT origin FROM metric_session_origins WHERE session=?', (linked['session'],)).fetchone()
        expiry = conn.execute('SELECT expires_at FROM metric_buyers WHERE subject=?', (_buyer_hash(user_id),)).fetchone()
        current = session(conn, 'telegram', _buyer_hash(user_id), now)
        if previous:
            conn.execute('INSERT OR REPLACE INTO metric_session_origins(session,origin) VALUES (?,?)',
                         (current, previous['origin']))
        return bind_session(conn, user_id, current, linked['source'], now,
                            lifetime=max(1, expiry['expires_at'] - now) if expiry else 1800)
    if not isinstance(source, str) or not DIMENSION.fullmatch(source):
        source = ''
    session_id = session(conn, 'telegram', _buyer_hash(user_id), now)
    return bind_session(conn, user_id, session_id, source, now)


def campaign_visit(conn, user_id, source, sku, now):
    with tx(conn):
        subject = hashlib.sha256((_buyer_hash(user_id) + ':' + source).encode()).hexdigest()
        visit = session(conn, 'telegram', subject, now)
        bind_session(conn, user_id, visit, source, now)
        capture(conn, 'campaign-visit:' + visit, 'start', now, session=visit, channel='telegram', source=source, sku=sku)


def proxy_term(conn, proxy_id, sku, ends, now, *, previous=None):
    if previous is not None:
        conn.execute("UPDATE metric_proxy_terms SET renewed_at=? WHERE proxy_id=? AND ends_at=? AND renewed_at IS NULL",
                     (now, proxy_id, previous))
    conn.execute("INSERT OR IGNORE INTO metric_proxy_terms(proxy_id,sku,ends_at) VALUES (?,?,?)",
                 (proxy_id, sku, ends))


def checkout(conn, order_row, now):
    linked = buyer_session(conn, order_row['user_id'], now)
    if not linked:
        return False
    sku = order_row['sku'] if DIMENSION.fullmatch(order_row['sku']) else ''
    return capture(conn, 'checkout:' + order_row['id'], 'checkout', now, session=linked['session'],
                   channel='telegram', source=linked['source'], sku=sku, order_id=order_row['id'])


def set_cost(conn, order_id, cost_kop, fee_kop, now):
    if conn.execute('SELECT 1 FROM orders WHERE id=?', (order_id,)).fetchone() is None:
        raise ValueError('Заказ не найден.')
    return capture(conn, 'cost:' + secrets.token_hex(12), 'cost_update', now, order_id=order_id,
                   cost_kop=cost_kop, fee_kop=fee_kop)


def capture(conn, event_id, kind, ts, *, session='', channel='', source='', sku='', node='', revision='', order_id='',
            amount_kop=None, cost_kop=None, fee_kop=None, button='', buttons=(), country='', term='', direction=''):
    if kind not in KINDS or channel not in ('', 'web', 'telegram') or type(ts) is not int:
        raise ValueError('Некорректный тип события.')
    dimensions = [_dimension(str(value) if name == 'revision' else value) for name, value in
                  (('id', event_id), ('session', session), ('source', source), ('sku', sku), ('node', node),
                   ('revision', revision), ('order_id', order_id))]
    if not dimensions[0] or any(value is not None and (type(value) is not int or value < 0)
                                for value in (amount_kop, cost_kop, fee_kop)):
        raise ValueError('Некорректные данные события.')
    if kind in ('paid', 'delivered', 'refund_confirmed', 'cost_update', 'cash_received') and not order_id:
        raise ValueError('Нужен идентификатор заказа.')
    if kind in ('refund_confirmed', 'cash_received') and amount_kop is None:
        raise ValueError('Нужна подтверждённая сумма.')
    _dimension(button)
    if (not isinstance(country, str) or country and not re.fullmatch(r'[A-Z]{3}', country)
            or not isinstance(term, str) or term and term not in ('7', '30')
            or direction not in ('', 'back', 'forward')):
        raise ValueError('Некорректный выбор.')
    if not isinstance(buttons, (tuple, list)) or len(buttons) > 100:
        raise ValueError('Некорректный список кнопок.')
    parsed_buttons = []
    for item in buttons:
        if not isinstance(item, dict) or set(item) != {'id', 'label'}:
            raise ValueError('Некорректная кнопка.')
        identifier = _dimension(item['id'])
        label = item['label']
        if not identifier or not isinstance(label, str) or not 1 <= len(label) <= 80:
            raise ValueError('Некорректная кнопка.')
        parsed_buttons.append({'id': identifier, 'label': label})
    details = json.dumps({'button': button, 'buttons': parsed_buttons, 'country': country,
                          'term': term, 'direction': direction}, ensure_ascii=False)
    cursor = conn.execute('INSERT OR IGNORE INTO metric_events(id,kind,ts,session,channel,source,sku,node,revision,order_id,amount_kop,cost_kop,fee_kop) '
                          'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                          (event_id, kind, ts, session, channel, source, sku, node, str(revision), order_id,
                           amount_kop, cost_kop, fee_kop))
    if cursor.rowcount and kind in ('screen_view', 'button_click', 'choice'):
        conn.execute('UPDATE metric_events SET details=? WHERE id=?', (details, event_id))
    if cursor.rowcount and session:
        conn.execute('UPDATE metric_sessions SET last_at=MAX(last_at,?) WHERE id=?', (ts, session))
    return cursor.rowcount == 1


def purge_navigation(conn, now):
    """Retain financial events while removing detailed navigation after 90 days."""
    marks = ','.join('?' for _ in NAVIGATION_KINDS)
    cursor = conn.execute('DELETE FROM metric_events WHERE ts<? AND kind IN (%s)' % marks,
                          (now - 90 * 86400, *sorted(NAVIGATION_KINDS)))
    conn.execute('DELETE FROM metric_links WHERE expires_at<=?', (now,))
    conn.execute('DELETE FROM metric_buyers WHERE expires_at<=?', (now,))
    conn.execute("DELETE FROM metric_session_origins WHERE session NOT IN (SELECT session FROM metric_events WHERE session<>'') "
                 "AND session NOT IN (SELECT session FROM metric_links) AND session NOT IN (SELECT session FROM metric_buyers)")
    conn.execute("DELETE FROM metric_sessions WHERE id NOT IN (SELECT session FROM metric_events WHERE session<>'') "
                 "AND id NOT IN (SELECT session FROM metric_links) AND id NOT IN (SELECT session FROM metric_buyers) "
                 "AND id NOT IN (SELECT origin FROM metric_session_origins) "
                 "AND id NOT IN (SELECT session FROM metric_session_origins)")
    return cursor.rowcount


def report(conn, now, days=30, sku='', channel='', source='', country='', term=''):
    if days not in (7, 30, 90) or channel not in ('', 'web', 'telegram'):
        raise ValueError('Некорректный период или канал.')
    _dimension(sku)
    _dimension(source)
    if country and not re.fullmatch(r'[A-Z]{3}', country) or term and term not in ('7', '30'):
        raise ValueError('Некорректная страна или срок.')
    today = datetime.fromtimestamp(now, LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    start = int((today - timedelta(days=days - 1)).timestamp())
    recorded = conn.execute(
        """WITH relevant_orders(oid) AS (
               SELECT id FROM orders WHERE paid_at>=? OR status IN ('paid','taken')
               UNION SELECT order_id FROM metric_events WHERE ts>=? AND order_id<>''
           ), relevant_sessions(sid) AS (
               SELECT DISTINCT session FROM metric_events WHERE session<>'' AND order_id IN (SELECT oid FROM relevant_orders)
           )
           SELECT * FROM metric_events WHERE ts<=? AND (ts>=? OR order_id IN (SELECT oid FROM relevant_orders)
               OR session IN (SELECT sid FROM relevant_sessions)) ORDER BY ts,rowid""",
        (start, start, now, start - 7 * 86400)).fetchall()
    by_order = defaultdict(list)
    by_session = defaultdict(list)
    for event in recorded:
        if event['order_id']:
            by_order[event['order_id']].append(event)
        if event['session']:
            by_session[event['session']].append(event)

    def attribution(order):
        starts = [e for e in by_order[order['id']] if e['kind'] == 'checkout' and e['session']]
        if not starts:
            return '', order['source'] or '', None
        entry = starts[0]
        origin = conn.execute('SELECT origin FROM metric_session_origins WHERE session=?', (entry['session'],)).fetchone()
        origin_session = origin['origin'] if origin else entry['session']
        events = by_session[origin_session] or by_session[entry['session']]
        first_source = next((e['source'] for e in events if e['source']), '')
        first_channel = next((e['channel'] for e in events if e['channel']), entry['channel'])
        return first_channel, first_source, origin_session

    def matches_choice(session_id, order_source=''):
        if not country and not term:
            return True
        proxy = re.fullmatch(r'isp:([A-Z]{3})(?::(7|30))?', order_source)
        choices = [json.loads(e['details'] or '{}') for e in by_session[session_id] if e['kind'] == 'choice']
        selected_country = proxy.group(1) if proxy else next((item['country'] for item in reversed(choices) if item.get('country')), '')
        selected_term = (proxy.group(2) or '30') if proxy else next((item['term'] for item in reversed(choices) if item.get('term')), '')
        return (not country or country == selected_country) and (not term or term == selected_term)

    has_refunds = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shop_refunds'").fetchone()
    refund_events = defaultdict(list)
    if has_refunds:
        for refund in conn.execute('SELECT * FROM shop_refunds WHERE occurred_at<=?', (now,)):
            refund_events[refund['order_id']].append(refund)
    receipts_by_order = defaultdict(list)
    for payment in conn.execute("SELECT order_id,paid_kop,received_at FROM payments WHERE received_at<=? "
                                "AND received_currency='RUB' AND status IN ('success','disputed') "
                                "AND paid_kop IS NOT NULL", (now,)):
        receipts_by_order[payment['order_id']].append(payment)
    orders = conn.execute(
        "SELECT * FROM orders WHERE created_at<=? AND (paid_at>=? OR status IN ('paid','taken') "
        "OR (status='refunded' AND updated_at>=?) OR id IN (SELECT order_id FROM metric_events WHERE ts>=? AND order_id<>'') "
        "OR id IN (SELECT order_id FROM payments WHERE received_at>=?) "
        "OR id IN (SELECT order_id FROM shop_refunds WHERE occurred_at>=?))",
        (now, start, start, start, start, start)).fetchall()
    confirmed, eligible, matched = [], [], []
    for order in orders:
        if sku and order['sku'] != sku:
            continue
        order_channel, order_source, visit = attribution(order)
        if (channel and channel != order_channel or source and source != order_source
                or not matches_choice(visit, order['source'])):
            continue
        matched.append(order)
        paid_record = next((event for event in by_order[order['id']] if event['kind'] == 'paid'), None)
        historical = order['status'] in ('paid', 'taken', 'delivered') or order['delivered_at'] is not None
        if order['status'] == 'review' or not paid_record and not historical:
            continue
        paid_time = paid_record['ts'] if paid_record else order['paid_at']
        if paid_time is None or paid_time > now:
            continue
        entry = (order, paid_record, order_source, visit, paid_time)
        eligible.append(entry)
        if paid_time >= start:
            confirmed.append(entry)

    totals = {'paid_orders': len(confirmed), 'cash_kop': 0, 'bonus_kop': 0, 'confirmed_refunds_kop': 0,
              'unknown_refunds': 0, 'unknown_cost_orders': 0, 'known_cost_kop': 0, 'known_fees_kop': 0,
              'unknown_fee_orders': 0, 'waiting_orders': 0, 'unknown_receipt_orders': 0}
    products = {}
    sources = Counter()
    delivery_times = []
    terms, quantities, discounts = Counter(), Counter(), Counter()
    delivery = {'median_seconds': None, 'p95_seconds': None}
    totals.update({'units': 0, 'multiple_order_percent': None, 'average_order_kop': None, 'known_margin_kop': None,
                   'known_margin_orders': 0})
    gross = multi = 0
    for order, paid, order_source, visit, paid_time in confirmed:
        totals['bonus_kop'] += order['bonus_kop']
        totals['units'] += order['qty']
        gross += order['amount_kop'] + order['bonus_kop']
        multi += order['qty'] >= 2
        quantities[order['qty']] += 1
        discounts['promo' if order['discount_kop'] else 'regular'] += 1
        proxy = re.fullmatch(r'isp:([A-Z]{3})(?::(7|30))?', order['source'])
        if proxy:
            terms[proxy.group(1), int(proxy.group(2) or 30)] += 1
        corrections = [e for e in by_order[order['id']] if e['kind'] == 'cost_update']
        costs = corrections[-1] if corrections else paid
        if costs is None or costs['cost_kop'] is None:
            totals['unknown_cost_orders'] += 1
        else:
            totals['known_cost_kop'] += costs['cost_kop']
        if costs is None or costs['fee_kop'] is None:
            totals['unknown_fee_orders'] += 1
        else:
            totals['known_fees_kop'] += costs['fee_kop']
        if order['delivered_at'] is not None and order['delivered_at'] >= paid_time:
            delivery_times.append(order['delivered_at'] - paid_time)
        item = products.setdefault(order['sku'], {'sku': order['sku'], 'title': order['title'], 'orders': 0, 'qty': 0, 'cash_kop': 0})
        item['orders'] += 1
        item['qty'] += order['qty']
        receipts = receipts_by_order[order['id']]
        item['cash_kop'] += sum(e['paid_kop'] for e in receipts if start <= e['received_at'] <= now)
        unknown_cash = order['amount_kop'] > 0 and not receipts
        totals['unknown_receipt_orders'] += unknown_cash
        if not unknown_cash and costs is not None and costs['cost_kop'] is not None and costs['fee_kop'] is not None:
            cash = sum(e['paid_kop'] for e in receipts)
            refunded = (sum(e['amount_kop'] for e in refund_events[order['id']]) if has_refunds else
                        sum(e['amount_kop'] for e in by_order[order['id']] if e['kind'] == 'refund_confirmed'))
            totals['known_margin_kop'] = (totals['known_margin_kop'] or 0) + cash - refunded - costs['cost_kop'] - costs['fee_kop']
            totals['known_margin_orders'] += 1
        sources[order_source] += 1
    if confirmed:
        totals['multiple_order_percent'] = round(multi * 100 / len(confirmed), 1)
        totals['average_order_kop'] = gross // len(confirmed)
    totals['waiting_orders'] = sum(o['status'] in ('paid', 'taken') for o, *_ in eligible)
    for order in matched:
        refunds = refund_events[order['id']]
        totals['confirmed_refunds_kop'] += sum(e['amount_kop'] for e in refunds if start <= e['occurred_at'] <= now)
        totals['unknown_refunds'] += order['status'] == 'refunded' and start <= order['updated_at'] <= now and not refunds
        totals['cash_kop'] += sum(p['paid_kop'] for p in receipts_by_order[order['id']] if start <= p['received_at'] <= now)
    totals['net_kop'] = totals['cash_kop'] - totals['confirmed_refunds_kop']

    def matches_session(event):
        events = by_session[event['session']]
        first_source = next((e['source'] for e in events if e['source']), '')
        first_channel = next((e['channel'] for e in events if e['channel']), '')
        return (not channel or first_channel == channel) and (not source or first_source == source)

    qualifying = [e for e in recorded if start <= e['ts'] <= now and e['session'] and
                  (not sku or not e['sku'] or e['sku'] == sku) and
                  matches_session(e) and matches_choice(e['session'])]
    visited = {e['session'] for e in qualifying if e['kind'] in ('visit', 'start', 'screen_view')}
    steps = [{'kind': 'visit', 'sessions': len(visited)}]
    steps.extend({'kind': kind, 'sessions': len({e['session'] for e in qualifying if e['kind'] == kind})}
                 for kind in ('catalog', 'product', 'quantity', 'checkout'))
    paid_sessions = set()
    for order, paid, order_source, visit, paid_time in eligible:
        if visit in visited:
            entered = min(e['ts'] for e in by_session[visit] if e['kind'] in ('visit', 'start', 'screen_view'))
            if 0 <= paid_time - entered <= 7 * 86400:
                paid_sessions.add(visit)
    steps.append({'kind': 'paid', 'sessions': len(paid_sessions)})
    delivery_times.sort()
    p95 = delivery_times[max(0, (95 * len(delivery_times) + 99) // 100 - 1)] if delivery_times else None
    # Only explicit views are used as denominators. Earlier "node" events were clicks.
    node_data = {}
    navigation = [event for event in recorded if start <= event['ts'] <= now and event['session']
                  and (not sku or not event['sku'] or event['sku'] == sku)
                  and (not channel or event['channel'] == channel)
                  and (not source or next((e['source'] for e in by_session[event['session']] if e['source']), '') == source)
                  and matches_choice(event['session'])]
    visible_ids = {entry['id'] for entry in navigation if entry['kind'] == 'screen_view'}
    for sid in {entry['session'] for entry in navigation}:
        entries = [event for event in by_session[sid] if event['kind'] in ('screen_view', 'button_click', 'choice')]
        views = [event for event in entries if event['id'] in visible_ids]
        if not views:
            continue
        last_activity = max(event['ts'] for event in by_session[sid] if event['ts'] <= now)
        for index, event in enumerate(entries):
            if event['id'] not in visible_ids:
                continue
            key = (event['node'], event['revision'], event['channel'])
            if not key[0]:
                continue
            data = node_data.setdefault(key, {'sessions': set(), 'continued': set(), 'back': set(),
                                              'exits': set(), 'active': set(), 'buttons': {}})
            data['sessions'].add(sid)
            detail = json.loads(event['details'] or '{}')
            for button in detail.get('buttons', []):
                item = data['buttons'].setdefault(button['id'], {'label': button['label'], 'shown': set(), 'clicks': set()})
                item['label'] = button['label']
                item['shown'].add(sid)
            subsequent = entries[index + 1:]
            if any(later['kind'] == 'screen_view' and later['node'] != event['node']
                   or later['kind'] == 'button_click' and later['node'] == event['node']
                   and json.loads(later['details'] or '{}').get('direction') != 'back'
                   for later in subsequent):
                data['continued'].add(sid)
            if any(later['kind'] == 'button_click' and later['node'] == event['node']
                   and json.loads(later['details'] or '{}').get('direction') == 'back' for later in subsequent):
                data['back'].add(sid)
        for event in entries:
            if event['kind'] != 'button_click' or not start <= event['ts'] <= now:
                continue
            key = (event['node'], event['revision'], event['channel'])
            detail = json.loads(event['details'] or '{}')
            button = detail.get('button', '')
            data = node_data.get(key)
            if data and button in data['buttons'] and sid in data['buttons'][button]['shown']:
                data['buttons'][button]['clicks'].add(sid)
        all_views = [event for event in entries if event['kind'] == 'screen_view']
        last = all_views[-1]
        if last['id'] not in visible_ids:
            continue
        key = (last['node'], last['revision'], last['channel'])
        if key in node_data:
            node_data[key]['active' if now - last_activity < 1800 else 'exits'].add(sid)
    nodes = []
    from . import flows
    graphs = {}
    for (node, revision, event_channel), data in node_data.items():
        total = len(data['sessions'])
        if revision not in graphs:
            row = conn.execute('SELECT graph FROM shop_flow_versions WHERE id=?', (revision,)).fetchone() if revision.isdigit() else None
            graphs[revision] = json.loads(row['graph']) if row else flows.default_graph()
        graph = graphs[revision].get(event_channel, {})
        title = next((n['data'].get('title') for n in graph.get('nodes', []) if n['id'] == node), None)
        nodes.append({'node': node, 'title': title or 'Экран магазина', 'revision': revision,
                      'channel': event_channel, 'sessions': total,
                      'continued': len(data['continued']), 'back_sessions': len(data['back']),
                      'active_sessions': len(data['active']), 'exits': len(data['exits']),
                      'exits_percent': round(100 * len(data['exits']) / total, 1) if total else None,
                      'buttons': [{'button': button, 'label': item['label'], 'shown': len(item['shown']),
                                   'clicks': len(item['clicks']), 'percent': round(100 * len(item['clicks']) / len(item['shown']), 1)
                                   if item['shown'] else None} for button, item in data['buttons'].items()]})
    campaigns = []
    for message in conn.execute('SELECT id,sku,queued_at FROM shop_news WHERE queued_at>=? AND queued_at<=? ORDER BY queued_at DESC',
                                (start, now)):
        tag = 'news_' + message['id']
        if sku and sku != message['sku'] or source and source != tag or channel == 'web':
            continue
        delivered = Counter(event['kind'] for event in recorded if event['source'] == tag)
        campaigns.append({'id': message['id'], 'sku': message['sku'], 'sent': delivered['campaign_sent'],
                          'failed': delivered['campaign_failed'], 'clicks': len({e['session'] for e in recorded
                          if e['source'] == tag and e['kind'] == 'start' and e['ts'] >= start}), 'orders': sources[tag]})
    term_rows = [] if channel or source else conn.execute(
        "SELECT renewed_at,ends_at FROM metric_proxy_terms WHERE ends_at BETWEEN ? AND ? AND (?='' OR sku=?)",
        (start, now, sku, sku)).fetchall()
    renewed = sum(row['renewed_at'] is not None and row['renewed_at'] <= row['ends_at'] for row in term_rows)
    supplier_errors = conn.execute("SELECT count(*) FROM events WHERE kind='isp-provider-failed' AND ts BETWEEN ? AND ?",
                                   (start, now)).fetchone()[0] if not source and (not sku or sku == 'proxy-isp') and not channel else None
    settings = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metric_settings'").fetchone()
    began = conn.execute("SELECT value FROM metric_settings WHERE key='schema_v2_started_at'").fetchone() if settings else None
    eligible_ids = set()
    for order in conn.execute('SELECT id,sku,source FROM orders WHERE created_at<=? '
                              "AND (created_at>=? OR id IN (SELECT order_id FROM metric_events WHERE ts>=? AND order_id<>''))",
                              (now, start, start)):
        event_channel, event_source, event_session = attribution(order)
        if ((not sku or order['sku'] == sku) and (not channel or channel == event_channel)
                and (not source or source == event_source) and matches_choice(event_session, order['source'])):
            eligible_ids.add(order['id'])
    financial_events = Counter(event['kind'] for event in recorded
                               if start <= event['ts'] <= now and event['order_id'] in eligible_ids)
    from . import youproxy
    country_titles = {code: label.split(' ', 1)[-1] for code, label in youproxy.COUNTRIES.items()}
    return {'totals': totals, 'cohort': {'visitors': len(visited), 'paid_sessions': len(paid_sessions),
                                        'conversion_percent': round(100 * len(paid_sessions) / len(visited), 1) if visited else None},
            'steps': steps, 'products': list(products.values()),
            'sources': [{'source': name, 'orders': count} for name, count in sources.most_common()],
            'nodes': nodes,
            'delivery': {'median_seconds': statistics.median(delivery_times) if delivery_times else None, 'p95_seconds': p95},
            'provider_errors': supplier_errors,
            'empty_sessions': len({e['session'] for e in qualifying if e['kind'] == 'empty_view'}),
            'navigation_started_at': int(began['value']) if began else None,
            'payment_events': {'invoices': financial_events['invoice_created'],
                               'failed': financial_events['payment_failed'],
                               'successful': financial_events['payment_succeeded']},
            'country_options': [{'code': code, 'title': title} for code, title in country_titles.items()],
            'renewals': {'due': len(term_rows), 'renewed': renewed, 'percent': round(renewed * 100 / len(term_rows), 1) if term_rows else None},
            'countries': [{'country': country, 'country_title': country_titles.get(country, country), 'days': length, 'orders': count}
                          for (country, length), count in terms.most_common()],
            'quantities': [{'qty': quantity, 'orders': count} for quantity, count in sorted(quantities.items())],
            'campaigns': campaigns, 'discounts': dict(discounts),
            'order_ids': [order['id'] for order, *_ in confirmed[:100]]}
