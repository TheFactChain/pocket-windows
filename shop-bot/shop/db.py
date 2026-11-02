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

VERSION = 6

# Each step runs once, in a transaction, on a database that is one version behind.
MIGRATIONS = {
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
    for target in range(version + 1, VERSION + 1):
        with tx(conn):
            for statement in MIGRATIONS[target]:
                conn.execute(statement)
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
