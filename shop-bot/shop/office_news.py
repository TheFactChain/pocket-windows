"""Drafting and readable campaign status for the owner."""
from . import news, store


def draft_info(conn, nid):
    row = conn.execute('SELECT preview_text FROM shop_news WHERE id=?', (nid,)).fetchone()
    recipients = conn.execute('SELECT count(*) FROM users WHERE banned=0 AND id>0').fetchone()[0]
    return {'id': nid, 'text': row['preview_text'], 'recipients': recipients}


def automatic(conn, item, owner, now, *, new=False, added=0):
    if not new and added <= 0 or not item['active'] or item['section'] == store.HIDDEN:
        return None
    section = conn.execute('SELECT active FROM sections WHERE key=?', (item['section'],)).fetchone()
    if section and not section['active']:
        return None
    kind = 'new' if new else 'restock'
    nid = news.draft_locked(conn, owner, kind, item['sku'], added if not new else None, item['available'], now,
                            allow_unlimited=True, allow_empty=True)
    return draft_info(conn, nid)


def status(conn, row):
    prefix = 'news:' + row['id'] + ':%'
    product = store.product(conn, row['sku'])
    if row['kind'] == 'isp':
        title = 'Резидентские прокси стали доступнее'
    else:
        label = 'Пополнение товара' if row['kind'] == 'restock' else 'Новый товар в магазине'
        title = (label + ', ' + product['title']) if product else label
    current = {p['status']: p['n'] for p in conn.execute(
        "SELECT status,COUNT(*) AS n FROM outbox WHERE key LIKE ? GROUP BY status", (prefix,))}
    tag = 'news_' + row['id']
    recorded = {p['kind']: p['n'] for p in conn.execute(
        "SELECT kind,COUNT(*) AS n FROM metric_events WHERE source=? AND kind IN ('campaign_sent','campaign_failed') GROUP BY kind", (tag,))}
    sent = max(current.get('done', 0), recorded.get('campaign_sent', 0))
    failed = max(current.get('failed', 0), recorded.get('campaign_failed', 0))
    pending = current.get('pending', 0)
    clicks = conn.execute("SELECT COUNT(DISTINCT session) FROM metric_events WHERE source=? AND kind='start'", (tag,)).fetchone()[0]
    orders = conn.execute(
        "SELECT COUNT(DISTINCT c.order_id) FROM metric_events c WHERE c.source=? AND c.kind='checkout' "
        "AND EXISTS (SELECT 1 FROM metric_events p WHERE p.order_id=c.order_id AND p.kind='paid')", (tag,)).fetchone()[0]
    if not row['queued_at']:
        label = 'Черновик'
    elif pending:
        label = 'Отправляется'
    elif failed:
        label = 'Завершена с ошибками'
    elif sent or row['recipient_count'] == 0:
        label = 'Завершена'
    else:
        label = 'История отправки неполная'
    return {**dict(row), 'title': title, 'status_label': label, 'text': row['preview_text'],
            'sent': sent, 'failed': failed, 'pending': pending, 'clicks': clicks, 'orders': orders}
