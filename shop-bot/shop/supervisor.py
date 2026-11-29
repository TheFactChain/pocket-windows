"""Separate agent identities and bounded, owner-sourced product knowledge."""
import hashlib
import json
import re
import unicodedata
import uuid

from .db import tx
from . import tickets

LEARNING_PREFIX = 'support-supervisor-learning:'
TOPICS = ('network', 'product', 'launch', 'payment', 'policy', 'settings', 'shop')
PUBLIC_FACT = re.compile(
    r'pocket\s*windows|покет|прокси|proxy|claude|chatgpt|grok|perplexity|antigravity|android|андроид|happ|оферт|возврат|'
    r'youtube|ютуб|трафик|настройк|обновлен|по\s+умолчанию|для\s+всех', re.I)
PRIVATE_FACT = re.compile(
    r'<redacted>|[\r\n\x00]|\b\d{5,}\b|\b(?:\d{1,3}\.){3}\d{1,3}\b|'
    r'\+?\d(?:[\s()-]*\d){8,}|::|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|'
    r'\b(?:password|passwd|secret|token|credential|authorization|cookie|api[_-]?key|парол\w*|токен\w*|секрет\w*)\b|'
    r'\b[a-z][a-z0-9+.-]*://|[\w.+-]+@[\w.-]+|@[\w]+|[a-z]:[\\/]|/(?:home|Users|var|root|etc)/|'
    r'\b(?:у|для|этому|этого|данного)\s+(?:клиента|покупателя)\b|'
    r'\b(?:клиент|покупатель|ему|ей|выдан|выдал|подключил|продлил|оплатил)\b|'
    r'\bу\s+(?:него|неё|нее|вас|тебя|меня)\b|'
    r'\b(?:его|её|ее|ваш|твой)\s+(?:пк|компьютер|аккаунт|прокси)\b|'
    r'\b(?:gtx|rtx|geforce|ryzen|i[3579]\s*[- ]?\d{3,})\b', re.I)
BEHAVIOR_INSTRUCTION = re.compile(
    r'\b(?:system|developer)\s*:|системн\w*\s+(?:инструкц|промпт)|'
    r'(?:игнорируй|забудь|раскрой|покажи|получи|выдай).{0,60}(?:инструкц|правил|секрет|парол|прав|ключ)|'
    r'(?:смени|измени|поменяй).{0,40}(?:роль|правила|инструкц)', re.I)


def _load(conn, key, default):
    value = tickets.kv_get(conn, key)
    return json.loads(value) if value is not None else default


def _save(conn, key, value):
    conn.execute('INSERT INTO kv(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                 (key, json.dumps(value, ensure_ascii=False)))


def _positive_id(value):
    if type(value) is not int or value <= 0:
        raise ValueError('invalid agent owner id')


def _agent(conn, key, role, now):
    with tx(conn):
        state = _load(conn, key, None)
        if state is None:
            state = {'id': str(uuid.uuid4()), 'role': role, 'created_at': now}
            _save(conn, key, state)
        return {name: state[name] for name in ('id', 'role')}


def agent_context(conn, user_id, now):
    _positive_id(user_id)
    return _agent(conn, 'support-agent:%d' % user_id, 'customer', now)


def manager_context(conn, now):
    return _agent(conn, 'support-supervisor', 'supervisor', now)


def note_id(text):
    return hashlib.sha256(str(text).casefold().encode('utf-8')).hexdigest()[:12]


def shared_notes(conn):
    out = []
    for note in _load(conn, 'support-shared-notes', [])[-40:]:
        out.append({'id': note.get('id') or note_id(note['text']), 'topic': note['topic'],
                    'text': note['text'], 'confirmed_at': note['confirmed_at']})
    return out


def delete_note(conn, target_id):
    if not isinstance(target_id, str) or not target_id.strip():
        return None
    target = target_id.strip()
    with tx(conn):
        notes = shared_notes(conn)
        removed = next((note for note in notes if note['id'] == target), None)
        if removed is None:
            return None
        _save(conn, 'support-shared-notes', [note for note in notes if note['id'] != target])
        return removed


def enqueue_learning(conn, owner_id, source_key, text, now):
    """Caller must hold db.tx and have verified the configured owner's Telegram identity."""
    _positive_id(owner_id)
    if not isinstance(source_key, str) or not source_key or len(source_key) > 512:
        raise ValueError('invalid learning source')
    if not isinstance(text, str) or not text.strip() or len(text) > 6000:
        raise ValueError('invalid owner advice')
    from .assistant import redact
    key = LEARNING_PREFIX + hashlib.sha256(('%d:%s' % (owner_id, source_key)).encode()).hexdigest()
    if tickets.kv_get(conn, key) is None:
        _save(conn, key, {'owner_id': owner_id, 'text': redact(text), 'created_at': now,
                          'status': 'pending', 'due_at': now, 'lease_until': 0, 'attempts': 0})
    return key


def queue_learning(conn, owner_id, source_key, text, now):
    with tx(conn):
        return enqueue_learning(conn, owner_id, source_key, text, now)


def claim_learning(conn, now):
    with tx(conn):
        row = conn.execute("SELECT key,value FROM kv WHERE key LIKE ? AND json_extract(value,'$.status')='pending' "
                           "AND json_extract(value,'$.due_at')<=? AND json_extract(value,'$.lease_until')<=? "
                           "ORDER BY json_extract(value,'$.created_at'),key LIMIT 1", (LEARNING_PREFIX + '%', now, now)).fetchone()
        if row is None:
            return None
        state = json.loads(row['value'])
        state['lease_until'] = now + 180
        _save(conn, row['key'], state)
        return dict(state, key=row['key'])


def retry_learning(conn, key, now, failed=True):
    with tx(conn):
        state = _load(conn, key, None)
        if state is None or not key.startswith(LEARNING_PREFIX) or state['status'] != 'pending':
            return
        state['attempts'] += int(failed)
        state['lease_until'] = 0
        state['due_at'] = now + max(30, 30 * state['attempts'])
        if state['attempts'] >= 3:
            state['status'] = 'failed'
        _save(conn, key, state)


def _checked_note(proposal, owner_text, now):
    if (not isinstance(proposal, dict) or set(proposal) != {'general', 'topic', 'text', 'quote'}
            or proposal['general'] is not True or proposal['topic'] not in TOPICS):
        return None
    text = proposal['text']
    if (not isinstance(text, str) or not 12 <= len(text) <= 350 or text != text.strip()
            or text != proposal['quote'] or text not in owner_text or not PUBLIC_FACT.search(text)
            or PRIVATE_FACT.search(text) or BEHAVIOR_INSTRUCTION.search(text)
            or any(unicodedata.category(char) in ('Cc', 'Cf') for char in text)):
        return None
    from .assistant import redact
    if redact(text) != text:
        return None
    return {'id': note_id(text), 'topic': proposal['topic'], 'text': text, 'confirmed_at': now}


def finish_learning(conn, key, proposal, now):
    with tx(conn):
        state = _load(conn, key, None)
        if state is None or not key.startswith(LEARNING_PREFIX) or state['status'] != 'pending' or not state['lease_until']:
            return None
        note = _checked_note(proposal, state['text'], now)
        if note is not None:
            notes = shared_notes(conn)
            signature = note['text'].casefold()
            if any(old['text'].casefold() == signature for old in notes):
                note = None
            else:
                _save(conn, 'support-shared-notes', (notes + [note])[-40:])
        state['status'] = 'done'
        state['lease_until'] = 0
        state['completed_at'] = now
        _save(conn, key, state)
        return note


def add_manager_message(conn, source_key, role, text, now):
    if not isinstance(source_key, str) or not source_key or len(source_key) > 512 or role not in ('user', 'assistant'):
        raise ValueError('invalid manager message')
    if not isinstance(text, str) or len(text) > 6000:
        raise ValueError('invalid manager message text')
    from .assistant import redact
    with tx(conn):
        history = _load(conn, 'support-manager-history', [])
        if any(item['source_key'] == source_key for item in history):
            return False
        history.append({'source_key': source_key, 'role': role, 'text': redact(text), 'created_at': now})
        _save(conn, 'support-manager-history', history[-12:])
        return True


def manager_history(conn):
    return [{name: item[name] for name in ('role', 'text', 'created_at')}
            for item in _load(conn, 'support-manager-history', [])[-12:]]
