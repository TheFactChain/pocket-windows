"""Messages that must not be lost. Anything the bot has to deliver (to a buyer, or a buyer's message to the team) is written here
first and sent after; if Telegram fails, the row stays and the background pass sends it again with growing pauses.
A key makes a message unique, so a repeated notice or a retried handler never sends it twice."""
import json
import time

from . import metrics

from .db import tx
from .store import run

PAUSES = (30, 60, 120, 300, 600, 1800, 3600)  # seconds before the 2nd, 3rd... attempt; the last one repeats
MAX_TRIES = 30  # about a day of attempts


def add(conn, key, kind, payload, now):
    """The row for this key; it is created only once. (row, created)."""
    with tx(conn):
        created = enqueue(conn, key, kind, payload, now)
        return conn.execute('SELECT * FROM outbox WHERE key=?', (key,)).fetchone(), created


def enqueue(conn, key, kind, payload, now):
    """Insert in the caller's transaction when a sale or campaign must commit together with its notification."""
    cursor = conn.execute('INSERT OR IGNORE INTO outbox(key, kind, payload, next_at, created_at) VALUES (?,?,?,?,?)',
                          (key, kind, json.dumps(payload, ensure_ascii=False), now, now))
    return cursor.rowcount == 1


def due(conn, now, limit=20):
    return conn.execute("SELECT * FROM outbox WHERE status='pending' AND next_at<=? ORDER BY kind='broadcast', id LIMIT ?",
                        (now, limit)).fetchall()


def _broadcast_result(conn, row_id, result, now):
    row = conn.execute("SELECT key FROM outbox WHERE id=? AND kind='broadcast'", (row_id,)).fetchone()
    if row and row['key'].startswith('news:'):
        campaign = row['key'].split(':', 2)[1]
        metrics.capture(conn, 'broadcast:%s:%d' % (campaign, row_id), result, now, channel='telegram', source='news_' + campaign)


def done(conn, row_id):
    with tx(conn):
        conn.execute("UPDATE outbox SET status='done', error=NULL WHERE id=?", (row_id,))
        _broadcast_result(conn, row_id, 'campaign_sent', int(time.time()))


def retry(conn, row_id, now, error, keep_trying=False):
    """Another attempt later; paid deliveries keep trying temporary errors. True when given up."""
    with tx(conn):
        row = conn.execute('SELECT tries FROM outbox WHERE id=?', (row_id,)).fetchone()
        tries = row['tries'] + 1
        if tries >= MAX_TRIES and not keep_trying:
            conn.execute("UPDATE outbox SET status='failed', tries=?, error=? WHERE id=?", (tries, error[:200], row_id))
            _broadcast_result(conn, row_id, 'campaign_failed', now)
            return True
        conn.execute('UPDATE outbox SET tries=?, next_at=?, error=? WHERE id=?',
                     (tries, now + PAUSES[min(tries - 1, len(PAUSES) - 1)], error[:200], row_id))
        return False


def fail(conn, row_id, error):
    with tx(conn):
        conn.execute("UPDATE outbox SET status='failed', error=? WHERE id=?", (error[:200], row_id))
        _broadcast_result(conn, row_id, 'campaign_failed', int(time.time()))


def update_payload(conn, row_id, payload):
    run(conn, 'UPDATE outbox SET payload=? WHERE id=?', (json.dumps(payload, ensure_ascii=False), row_id))


def counts(conn):
    return {row['status']: row['n'] for row in conn.execute('SELECT status, COUNT(*) AS n FROM outbox GROUP BY status')}


def purge(conn, now, keep_days=7):
    run(conn, "DELETE FROM outbox WHERE status IN ('done','failed') AND created_at<?", (now - keep_days * 86400,))
