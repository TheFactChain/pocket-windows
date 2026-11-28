"""SQLite storage of the shop: one file, WAL, integer kopecks, explicit transactions."""
import contextlib
import sqlite3
import threading
import time
from pathlib import Path

_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    username TEXT, name TEXT, email TEXT,
    topic_id INTEGER,
    banned INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE products (
    sku TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    price_kop INTEGER NOT NULL CHECK (price_kop > 0),
    delivery TEXT NOT NULL DEFAULT '',
    needs TEXT NOT NULL DEFAULT '',
    icon TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    sort INTEGER NOT NULL DEFAULT 100,
    updated_at INTEGER NOT NULL
);
CREATE TABLE orders (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    sku TEXT NOT NULL,
    title TEXT NOT NULL,
    amount_kop INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'RUB',
    status TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    late INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    paid_at INTEGER,
    taken_by INTEGER,
    delivered_at INTEGER,
    updated_at INTEGER NOT NULL,
    card_msg INTEGER
);
CREATE INDEX orders_user ON orders(user_id, created_at);
CREATE INDEX orders_status ON orders(status);
CREATE TABLE payments (
    pid TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    provider TEXT NOT NULL,
    ext_id TEXT,
    url TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    paid_kop INTEGER,
    created_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX payments_ext ON payments(provider, ext_id) WHERE ext_id IS NOT NULL;
CREATE INDEX payments_open ON payments(status, created_at);
CREATE TABLE events (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    order_id TEXT,
    kind TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX events_order ON events(order_id);
CREATE TABLE tickets (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    order_id TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    created_at INTEGER NOT NULL,
    closed_at INTEGER
);
"""

VERSION = 28

# Each step runs once, in a transaction, on a database that is one version behind.
MIGRATIONS = {
    28: ["UPDATE products SET active=0, site_visible=0, description='Предложение снято с продажи.' WHERE sku='claude-kyc'",
         "UPDATE products SET active=0, site_visible=0 WHERE sku='claude-pro'",
         "UPDATE sections SET active=0 WHERE key='claude'"],
    27: ["ALTER TABLE products ADD COLUMN receipt_title TEXT NOT NULL DEFAULT ''",
         "ALTER TABLE products ADD COLUMN site_visible INTEGER NOT NULL DEFAULT 0",
         "ALTER TABLE orders ADD COLUMN receipt_title TEXT NOT NULL DEFAULT ''",
         "UPDATE products SET site_visible=1 WHERE sku='proxy-isp'",
         "UPDATE products SET description='Архивная позиция.', notes='', steps='' WHERE sku='proxy-mobile' AND active=0"],
    26: ['CREATE TABLE IF NOT EXISTS stock_waitlist ('
         'sku TEXT NOT NULL, user_id INTEGER NOT NULL, created_at INTEGER NOT NULL, '
         'PRIMARY KEY(sku, user_id))',
         'CREATE INDEX IF NOT EXISTS stock_waitlist_sku ON stock_waitlist(sku)'],
    # who accepted which revision of the four documents, and when: evidence for disputes and chargebacks
    25: ['CREATE TABLE IF NOT EXISTS terms_acceptance (user_id INTEGER NOT NULL, docs TEXT NOT NULL, versions TEXT NOT NULL, '
         'accepted_at INTEGER NOT NULL, PRIMARY KEY(user_id, docs))'],
    24: ['ALTER TABLE users ADD COLUMN receipt_email TEXT',
         'ALTER TABLE orders ADD COLUMN receipt_email TEXT'],
    21: ['ALTER TABLE orders ADD COLUMN cost_snapshot_kop INTEGER',
         'CREATE TABLE shop_office_sessions (digest TEXT PRIMARY KEY, owner INTEGER NOT NULL, expires INTEGER NOT NULL)',
         'CREATE TABLE shop_office_pairs (id TEXT PRIMARY KEY,digest TEXT NOT NULL,code TEXT NOT NULL,owner INTEGER NOT NULL,'
         'expires INTEGER NOT NULL,approved INTEGER NOT NULL DEFAULT 0)',
         'CREATE TABLE shop_office_vendor_cost (order_id TEXT PRIMARY KEY REFERENCES orders(id) ON DELETE CASCADE,'
         'vendor_minor INTEGER NOT NULL, usd_rate_kop INTEGER NOT NULL, updated_at INTEGER NOT NULL)'],
    2: ["ALTER TABLE products ADD COLUMN details TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE products ADD COLUMN includes TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE products ADD COLUMN period TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE products ADD COLUMN category TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE products ADD COLUMN emoji TEXT NOT NULL DEFAULT ''"],
    3: ["ALTER TABLE products ADD COLUMN ask TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE products ADD COLUMN period_days INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE orders ADD COLUMN answer TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE orders ADD COLUMN renew_sent INTEGER NOT NULL DEFAULT 0"],
    4: ["ALTER TABLE tickets ADD COLUMN topic_id INTEGER",
        "ALTER TABLE tickets ADD COLUMN assignee INTEGER",
        "ALTER TABLE tickets ADD COLUMN subject TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE tickets ADD COLUMN last_in INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE tickets ADD COLUMN last_out INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE tickets ADD COLUMN nudged INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE tickets ADD COLUMN topic_deleted INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE tickets ADD COLUMN card_msg INTEGER",
        "CREATE INDEX tickets_user ON tickets(user_id, status)",
        "CREATE INDEX tickets_topic ON tickets(topic_id)",
        "CREATE TABLE staff (id INTEGER PRIMARY KEY, name TEXT NOT NULL, username TEXT, seen_at INTEGER NOT NULL)",
        "CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)"],
    # catalog sections; Claude Pro costs exactly 2000 now (the owner never changed the first price by hand)
    5: ["ALTER TABLE products ADD COLUMN section TEXT NOT NULL DEFAULT ''",
        "UPDATE products SET price_kop=200000 WHERE sku='claude-pro' AND price_kop=210000"],
    # messages that must be delivered even if Telegram fails at the moment (see outbox.py)
    6: ["CREATE TABLE outbox (id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, payload TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'pending', tries INTEGER NOT NULL DEFAULT 0, next_at INTEGER NOT NULL, created_at INTEGER NOT NULL, error TEXT)",
        "CREATE INDEX outbox_due ON outbox(status, next_at)"],
    7: ["ALTER TABLE tickets ADD COLUMN assistant_mode TEXT NOT NULL DEFAULT 'auto'",
        "CREATE TABLE support_reports (report_id TEXT PRIMARY KEY, claim_token TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL, "
        "expires_at INTEGER NOT NULL, user_id INTEGER REFERENCES users(id), ticket_id INTEGER REFERENCES tickets(id), data TEXT NOT NULL)",
        "CREATE INDEX support_reports_ticket ON support_reports(ticket_id, created_at)",
        "CREATE TABLE support_messages (id INTEGER PRIMARY KEY, ticket_id INTEGER NOT NULL REFERENCES tickets(id), role TEXT NOT NULL, "
        "source_key TEXT NOT NULL UNIQUE, text TEXT NOT NULL, image_id TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL)",
        "CREATE INDEX support_messages_ticket ON support_messages(ticket_id, id)",
        "CREATE TABLE support_jobs (ticket_id INTEGER PRIMARY KEY REFERENCES tickets(id), revision INTEGER NOT NULL DEFAULT 0, "
        "processed_revision INTEGER NOT NULL DEFAULT 0, due_at INTEGER NOT NULL, lease_until INTEGER NOT NULL DEFAULT 0, "
        "claimed_revision INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0)"],
    # the catalog lives in the database and is edited from Telegram; sections become rows
    8: ["CREATE TABLE sections (key TEXT PRIMARY KEY, title TEXT NOT NULL, emoji TEXT NOT NULL DEFAULT '', logo TEXT NOT NULL DEFAULT '', "
        "blurb TEXT NOT NULL DEFAULT '', sort INTEGER NOT NULL DEFAULT 100, active INTEGER NOT NULL DEFAULT 1)",
        "ALTER TABLE products ADD COLUMN steps TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE products ADD COLUMN notes TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE products ADD COLUMN logo TEXT NOT NULL DEFAULT ''"],
    # referral program: who invited whom, the part of an order paid with bonuses, the bonus account
    9: ["ALTER TABLE users ADD COLUMN referrer_id INTEGER",
        "ALTER TABLE orders ADD COLUMN bonus_kop INTEGER NOT NULL DEFAULT 0",
        "CREATE TABLE ledger (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, delta_kop INTEGER NOT NULL, kind TEXT NOT NULL, "
        "order_id TEXT NOT NULL, ts INTEGER NOT NULL, notified INTEGER NOT NULL DEFAULT 0, UNIQUE(kind, order_id, user_id))",
        "CREATE INDEX ledger_user ON ledger(user_id)",
        "CREATE INDEX users_referrer ON users(referrer_id)"],
    # promo codes: a discount for a limited number of buyers; the first one is the owner's PocketAndroid
    10: ["CREATE TABLE promos (code TEXT PRIMARY KEY COLLATE NOCASE, percent INTEGER NOT NULL, max_uses INTEGER NOT NULL, "
         "active INTEGER NOT NULL DEFAULT 1)",
         "ALTER TABLE users ADD COLUMN promo TEXT",
         "ALTER TABLE orders ADD COLUMN promo TEXT",
         "ALTER TABLE orders ADD COLUMN discount_kop INTEGER NOT NULL DEFAULT 0",
         "INSERT INTO promos(code, percent, max_uses) VALUES ('PocketAndroid', 30, 5)"],
    # a buyer's proxy connections: the end date, the profile file to give back, the reminder stage already sent
    11: ["CREATE TABLE proxies (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, sku TEXT NOT NULL, label TEXT NOT NULL DEFAULT '', "
         "ends_at INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'active', file_id TEXT NOT NULL DEFAULT '', file_name TEXT NOT NULL DEFAULT '', "
         "reminded_for INTEGER NOT NULL DEFAULT 0, reminded INTEGER NOT NULL DEFAULT 0, order_id TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)",
         "CREATE INDEX proxies_user ON proxies(user_id)",
         "CREATE INDEX proxies_ends ON proxies(status, ends_at)"],
    # several proxies in one order, a cheaper additional IP, renewal of many at once; ISP and mobile go on sale
    12: ["ALTER TABLE products ADD COLUMN extra_price_kop INTEGER NOT NULL DEFAULT 0",
         "ALTER TABLE orders ADD COLUMN qty INTEGER NOT NULL DEFAULT 1",
         "ALTER TABLE proxies ADD COLUMN extra INTEGER NOT NULL DEFAULT 0",
         "CREATE TABLE order_proxies (order_id TEXT NOT NULL, proxy_id INTEGER NOT NULL, PRIMARY KEY(order_id, proxy_id))",
         "CREATE INDEX order_proxies_proxy ON order_proxies(proxy_id)",
         "UPDATE products SET active=1 WHERE sku IN ('proxy-isp','proxy-mobile')",
         # renewals still open at the update keep what they renew
         "INSERT OR IGNORE INTO order_proxies(order_id, proxy_id) SELECT o.id, p.id FROM orders o JOIN proxies p "
         "ON p.id=CAST(substr(o.source, 7) AS INTEGER) WHERE o.source LIKE 'renew:%' AND o.user_id=p.user_id"],
    13: ["CREATE TABLE isp_stock (vendor_id TEXT PRIMARY KEY, country TEXT NOT NULL, ends_at INTEGER NOT NULL, "
         "host TEXT NOT NULL UNIQUE, http_port INTEGER NOT NULL, socks_port INTEGER NOT NULL, login TEXT NOT NULL, password TEXT NOT NULL, "
         "order_id TEXT, proxy_id INTEGER UNIQUE)",
         "CREATE INDEX isp_stock_country ON isp_stock(country, ends_at)",
         "CREATE INDEX isp_stock_order ON isp_stock(order_id)",
         "CREATE TABLE shop_news (id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, kind TEXT NOT NULL, sku TEXT, "
         "added INTEGER, available INTEGER, created_at INTEGER NOT NULL, queued_at INTEGER)",
         "ALTER TABLE products ADD COLUMN bulk_prices TEXT NOT NULL DEFAULT ''",
         "UPDATE products SET active=0 WHERE sku IN ('proxy','proxy-mobile')",
         "UPDATE products SET price_kop=99000, extra_price_kop=0, active=1, "
         "title='Резидентский ISP-прокси', description='Статический IP для Pocket Windows и Pocket Android.', "
         "period='30 дней', period_days=30, delivery='автоматически после оплаты', "
         "steps='Выбери страну и количество\nПосле оплаты открой профиль в разделе «Мои прокси»', "
         "notes='США рекомендуем, если страна не принципиальна.' WHERE sku='proxy-isp'",
         "UPDATE sections SET title='Прокси', sort=0, blurb='Резидентские ISP с выбором страны.' WHERE key='proxy'"],
    14: ["CREATE TABLE isp_bonus_checkout (user_id INTEGER NOT NULL, token TEXT NOT NULL, PRIMARY KEY(user_id, token))",
         "ALTER TABLE shop_news ADD COLUMN preview_text TEXT NOT NULL DEFAULT ''"],
    15: ["CREATE TABLE isp_purchases (order_id TEXT PRIMARY KEY REFERENCES orders(id), "
         "attempted_at INTEGER NOT NULL, vendor_order_id TEXT UNIQUE)",
         "UPDATE products SET description='Статический IP для приложений, браузеров и устройств с поддержкой HTTP или SOCKS5.' "
         "WHERE sku='proxy-isp' AND description='Статический IP для Pocket Windows и Pocket Android.'",
         "UPDATE products SET steps='Выбери страну, срок и количество\n"
         "После оплаты открой настройки подключения и файлы в разделе «Мои прокси»' "
         "WHERE sku='proxy-isp' AND steps='Выбери страну и количество\nПосле оплаты открой профиль в разделе «Мои прокси»'"],
    23: ["CREATE TABLE IF NOT EXISTS isp_requests (order_id TEXT PRIMARY KEY REFERENCES orders(id), "
         "started_at INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'started', "
         "balance_before TEXT NOT NULL, price TEXT NOT NULL, snapshot TEXT NOT NULL, "
         "targets TEXT NOT NULL, order_number TEXT, exact_order_id TEXT, "
         "needs_review INTEGER NOT NULL DEFAULT 0)",
         "CREATE UNIQUE INDEX IF NOT EXISTS isp_one_request ON isp_requests(state) WHERE state='started'"],
    # Retire the old subscription without touching its order/payment snapshots.
    16: ["UPDATE products SET active=0, ask='', needs='', details='', includes='', "
         "description='Предложение снято с продажи. По старому заказу напиши в поддержку.', "
         "steps='По старому заказу напиши в поддержку в этом чате', "
         "notes='Не присылай данные для входа, токены, cookies или документы' WHERE sku='claude-pro'",
         "UPDATE sections SET blurb='Помощь с официальной проверкой личности Claude (KYC).' WHERE key='claude'",
         "UPDATE orders SET title=replace(title, ' ' || char(183) || ' ', ', ') WHERE sku='proxy-isp'",
         "UPDATE proxies SET label=replace(label, ' ' || char(183) || ' ', ', ') WHERE sku='proxy-isp'"],
    17: ["UPDATE products SET title='Резидентские прокси' WHERE sku='proxy-isp' AND title='Резидентский ISP-прокси'",
         "UPDATE products SET description='Премиум-прокси с постоянным IP для браузеров, приложений и устройств с HTTP или SOCKS5.' "
         "WHERE sku='proxy-isp' AND description='Статический IP для приложений, браузеров и устройств с поддержкой HTTP или SOCKS5.'",
         "UPDATE products SET notes='При заказе от двух адресов цена за каждый ниже.\nСША рекомендуем, если страна не принципиальна.' "
         "WHERE sku='proxy-isp' AND notes='США рекомендуем, если страна не принципиальна.'",
         "UPDATE sections SET title='Резидентские прокси', blurb='Премиум-прокси с постоянным IP и выбором страны.' "
         "WHERE key='proxy' AND blurb='Резидентские ISP с выбором страны.'",
         "UPDATE sections SET blurb='Официальная проверка личности в Claude (KYC).' WHERE key='claude' AND blurb='Помощь с официальной проверкой личности Claude (KYC).'",
         "UPDATE orders SET title=replace(title, 'Резидентский ISP-прокси', 'Резидентские прокси') "
         "WHERE sku='proxy-isp' AND instr(title, 'Резидентский ISP-прокси')>0"],
}


def connect(path):
    conn = sqlite3.connect(path, isolation_level=None, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=30000')
    version = conn.execute('PRAGMA user_version').fetchone()[0]
    if version > VERSION:
        conn.close()
        raise RuntimeError('Database schema %d is newer than this build (%d).' % (version, VERSION))
    if version == 0:
        with tx(conn):
            for statement in SCHEMA.split(';\n'):
                if statement.strip():
                    conn.execute(statement)
            conn.execute('PRAGMA user_version=1')
        version = 1
    from . import flows, inventory, metrics, order_ledger
    migrations = {**MIGRATIONS, 18: inventory.MIGRATIONS, 19: flows.MIGRATIONS, 20: metrics.MIGRATIONS,
                  22: [*order_ledger.MIGRATIONS,
                       "ALTER TABLE shop_news ADD COLUMN recipient_count INTEGER",
                       "ALTER TABLE metric_events ADD COLUMN details TEXT NOT NULL DEFAULT '{}'",
                       "CREATE INDEX metric_events_kind_time ON metric_events(kind,ts)",
                       "CREATE TABLE metric_settings(key TEXT PRIMARY KEY,value INTEGER NOT NULL)",
                       "CREATE TABLE metric_session_origins(session TEXT PRIMARY KEY,origin TEXT NOT NULL)",
                       "INSERT INTO metric_settings VALUES ('schema_v2_started_at',unixepoch())"]}
    for target in range(version + 1, VERSION + 1):
        with tx(conn):
            for statement in migrations[target]:
                conn.execute(statement)
            if target == 22:
                order_ledger.migrate(conn)
            conn.execute('PRAGMA user_version=%d' % target)
    return conn


def backup(conn, folder, now, keep=14):
    """A consistent copy of the database next to it (SQLite's own online backup); older copies beyond `keep` are removed."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / ('shop-%s.sqlite' % time.strftime('%Y%m%d-%H%M%S', time.gmtime(now)))
    copy = sqlite3.connect(str(target))
    try:
        with _LOCK:
            conn.backup(copy)
    finally:
        copy.close()
    target.chmod(0o600)
    for old in sorted(folder.glob('shop-*.sqlite'))[:-keep]:
        old.unlink()
    return target


@contextlib.contextmanager
def tx(conn):
    """One write transaction. The lock keeps threads (web, checks, bot) from interleaving on the one connection."""
    with _LOCK:
        conn.execute('BEGIN IMMEDIATE')
        try:
            yield conn
            conn.execute('COMMIT')
        except BaseException:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise
