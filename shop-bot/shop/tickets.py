"""Support tickets: one forum topic per ticket, one admin in charge of it, closed topics removed after a while.

A buyer has at most one open ticket. A message after the ticket was closed reopens it for REOPEN_DAYS, later it starts a new one,
so a topic list stays short and every conversation has a clear end.
"""
from .db import tx
from .store import run

REOPEN_DAYS = 3


def by_id(conn, ticket_id):
    return conn.execute('SELECT * FROM tickets WHERE id=?', (ticket_id,)).fetchone()


def by_topic(conn, topic_id):
    return conn.execute('SELECT * FROM tickets WHERE topic_id=? AND topic_deleted=0 ORDER BY id DESC', (topic_id,)).fetchone()


def current(conn, user_id):
    return conn.execute("SELECT * FROM tickets WHERE user_id=? AND status='open' ORDER BY id DESC", (user_id,)).fetchone()


def for_message(conn, user_id, subject, now):
    """The ticket a buyer's message belongs to and what happened: existing, reopened or new."""
    with tx(conn):
        row = current(conn, user_id)
        if row is not None:
            return row, 'existing'
        row = conn.execute("SELECT * FROM tickets WHERE user_id=? AND status='closed' AND topic_deleted=0 AND closed_at>? ORDER BY id DESC",
                           (user_id, now - REOPEN_DAYS * 86400)).fetchone()
        if row is not None:
            conn.execute("UPDATE tickets SET status='open', closed_at=NULL, nudged=0, assistant_mode='auto' WHERE id=?", (row['id'],))
            conn.execute('UPDATE support_jobs SET processed_revision=revision, lease_until=0, attempts=0 WHERE ticket_id=?', (row['id'],))
            return by_id(conn, row['id']), 'reopened'
        cursor = conn.execute("INSERT INTO tickets(user_id, status, created_at, subject) VALUES (?, 'open', ?, ?)", (user_id, now, subject[:200]))
        return by_id(conn, cursor.lastrowid), 'new'


def set_topic(conn, ticket_id, topic_id):
    run(conn, 'UPDATE tickets SET topic_id=? WHERE id=?', (topic_id, ticket_id))


def set_card(conn, ticket_id, message_id):
    run(conn, 'UPDATE tickets SET card_msg=? WHERE id=?', (message_id, ticket_id))


def note_in(conn, ticket_id, now):
    run(conn, 'UPDATE tickets SET nudged=CASE WHEN last_in>last_out THEN nudged ELSE 0 END, last_in=MAX(?, last_out+1) WHERE id=?', (now, ticket_id))  # strictly after the last answer; follow-ups during the same wait do not re-arm nudges


def note_out(conn, ticket_id, now):
    run(conn, 'UPDATE tickets SET last_out=MAX(?, last_in+1) WHERE id=?', (now, ticket_id))  # strictly after the last question


def assign(conn, ticket_id, admin_id, now):
    """(ticket, previous assignee) once the admin is in charge; None for a closed ticket."""
    with tx(conn):
        row = by_id(conn, ticket_id)
        if row is None or row['status'] != 'open':
            return None
        conn.execute('UPDATE tickets SET assignee=? WHERE id=?', (admin_id, ticket_id))
        return by_id(conn, ticket_id), row['assignee']


def close(conn, ticket_id, now):
    with tx(conn):
        row = by_id(conn, ticket_id)
        if row is None or row['status'] != 'open':
            return None
        conn.execute("UPDATE tickets SET status='closed', closed_at=? WHERE id=?", (now, ticket_id))
        return by_id(conn, ticket_id)


def reopen(conn, ticket_id, now):
    with tx(conn):
        row = by_id(conn, ticket_id)
        if row is None or row['status'] != 'closed' or row['topic_deleted']:
            return None
        conn.execute("UPDATE tickets SET status='open', closed_at=NULL, nudged=0, assistant_mode='auto' WHERE id=?", (ticket_id,))
        conn.execute('UPDATE support_jobs SET processed_revision=revision, lease_until=0, attempts=0 WHERE ticket_id=?', (ticket_id,))
        return by_id(conn, ticket_id)


def open_list(conn):
    return conn.execute("SELECT * FROM tickets WHERE status='open' ORDER BY assignee IS NOT NULL, created_at").fetchall()


def waiting(conn, now, minutes):
    """Open tickets where the buyer wrote last and nobody answered for `minutes`; each is reported once per wait."""
    return conn.execute("SELECT * FROM tickets WHERE status='open' AND topic_id IS NOT NULL AND last_in>last_out AND last_in<=? AND nudged=0",
                        (now - minutes * 60,)).fetchall()


def mark_nudged(conn, ticket_id):
    run(conn, 'UPDATE tickets SET nudged=1 WHERE id=?', (ticket_id,))


def expired_topics(conn, now, keep_days):
    return conn.execute("SELECT * FROM tickets WHERE status='closed' AND topic_id IS NOT NULL AND topic_deleted=0 AND closed_at<=?",
                        (now - keep_days * 86400,)).fetchall()


def mark_topic_deleted(conn, ticket_id):
    run(conn, 'UPDATE tickets SET topic_deleted=1 WHERE id=?', (ticket_id,))


def touch_staff(conn, user_id, name, username, now):
    run(conn, 'INSERT INTO staff(id, name, username, seen_at) VALUES (?,?,?,?) '
              'ON CONFLICT(id) DO UPDATE SET name=excluded.name, username=excluded.username, seen_at=excluded.seen_at',
        (user_id, name, username, now))


def staff_name(conn, user_id):
    if user_id is None:
        return ''
    row = conn.execute('SELECT name FROM staff WHERE id=?', (user_id,)).fetchone()
    return row['name'] if row else str(user_id)


def kv_get(conn, key):
    row = conn.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
    return row['value'] if row else None


def kv_set(conn, key, value):
    run(conn, 'INSERT INTO kv(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))


def kv_delete(conn, key):
    run(conn, 'DELETE FROM kv WHERE key=?', (key,))


def live_topics(conn):
    return conn.execute('SELECT COUNT(*) FROM tickets WHERE topic_id IS NOT NULL AND topic_deleted=0').fetchone()[0]


def surplus_topics(conn, now, limit, min_age_days=2):
    """When the group has more live topics than `limit`, the oldest closed ones go first, however fresh the rule of keep_days."""
    excess = live_topics(conn) - limit
    if excess <= 0:
        return []
    return conn.execute("SELECT * FROM tickets WHERE status='closed' AND topic_id IS NOT NULL AND topic_deleted=0 AND closed_at<=? "
                        "ORDER BY closed_at LIMIT ?", (now - min_age_days * 86400, excess)).fetchall()
