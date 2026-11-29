"""Private durable media work. Callers fetch Telegram bytes; this module never opens URLs."""
import base64
import binascii
import hashlib
import json
import math

from .db import tx

PREFIX = 'support-media-job:'
MAX_BYTES = 8 * 1024 * 1024
MAX_IMAGE_BYTES = 180 * 1024
IMAGE_MIMES = {'image/jpeg', 'image/png', 'image/webp'}
ZIP_MIMES = {'application/zip', 'application/x-zip-compressed', 'application/octet-stream'}
AUDIO_MIMES = {'audio/ogg', 'application/ogg', 'audio/opus', 'audio/mpeg', 'audio/mp3',
               'audio/mp4', 'audio/m4a', 'audio/x-m4a', 'audio/wav', 'audio/x-wav', 'audio/webm'}
PENDING_SQL = "EXISTS (SELECT 1 FROM kv media_job WHERE media_job.key LIKE 'support-media-job:%' AND json_extract(media_job.value,'$.ticket_id')=t.id AND json_extract(media_job.value,'$.status') IN ('pending','ready'))"


class MediaLimit(ValueError):
    pass


def job_key(source_key):
    return PREFIX + hashlib.sha256(source_key.encode('utf-8')).hexdigest()


def _read(conn, key):
    row = conn.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
    return json.loads(row['value']) if row else None


def _write(conn, key, value):
    conn.execute('INSERT INTO kv(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                 (key, json.dumps(value, ensure_ascii=False)))


def _descriptor(value):
    if not isinstance(value, dict) or set(value) - {'kind', 'file_id', 'mime', 'size', 'duration'}:
        raise ValueError('invalid media descriptor')
    kind = value.get('kind')
    allowed = IMAGE_MIMES if kind == 'image' else AUDIO_MIMES if kind == 'audio' else ZIP_MIMES if kind == 'zip' else ()
    if not isinstance(value.get('mime'), str) or value['mime'] not in allowed or not isinstance(value.get('file_id'), str) or not 1 <= len(value['file_id']) <= 300:
        raise ValueError('unsupported media descriptor')
    size, duration = value.get('size', 0), value.get('duration', 0)
    if type(size) is not int or not 0 <= size <= MAX_BYTES or type(duration) not in (int, float) or not math.isfinite(duration) or not 0 <= duration <= 180:
        raise ValueError('oversized media descriptor')
    return dict(value, size=size, duration=duration)


def queue(conn, source_key, ticket_id, user_id, descriptor, caption, now, owner_request=None):
    with tx(conn):
        return enqueue(conn, source_key, ticket_id, user_id, descriptor, caption, now, owner_request)


def enqueue(conn, source_key, ticket_id, user_id, descriptor, caption, now, owner_request=None):
    """The caller holds db.tx so its original message and this work commit together."""
    from .assistant import redact
    if (not isinstance(source_key, str) or not 1 <= len(source_key) <= 300 or not isinstance(caption, str)
            or type(ticket_id) is not int or type(user_id) is not int or user_id <= 0):
        raise ValueError('invalid media message')
    manager_chat = (isinstance(owner_request, dict) and set(owner_request) == {'manager_chat', 'owner'}
                    and owner_request['manager_chat'] is True and type(owner_request['owner']) is int
                    and owner_request['owner'] == user_id and ticket_id == 0)
    if ticket_id <= 0 and not manager_chat:
        raise ValueError('invalid media message')
    descriptor = _descriptor(descriptor)
    key = job_key(source_key)
    old = _read(conn, key)
    if old:
        if old['ticket_id'] != ticket_id or old['user_id'] != user_id or old['descriptor'] != descriptor or old['owner_request'] != owner_request:
            raise ValueError('media source already belongs to another message')
        return dict(old, key=key, created=False)
    if manager_chat:
        message = None
    else:
        ticket = conn.execute('SELECT * FROM tickets WHERE id=?', (ticket_id,)).fetchone()
        if ticket is None or ticket['status'] != 'open':
            raise ValueError('unknown or closed media ticket')
        if owner_request is None:
            message = conn.execute("SELECT id FROM support_messages WHERE ticket_id=? AND role='user' AND source_key=?", (ticket_id, source_key)).fetchone()
            if ticket['user_id'] != user_id or message is None:
                raise ValueError('media is not bound to this customer message')
        else:
            state = _read(conn, 'assistant-consultation:%d' % ticket_id) or {}
            if (not isinstance(owner_request, dict) or set(owner_request) != {'ticket_id', 'request', 'owner'}
                    or any(type(value) is not int or value <= 0 for value in owner_request.values())
                    or owner_request['ticket_id'] != ticket_id or owner_request['owner'] != user_id
                    or state.get('owner') != user_id or state.get('request') != owner_request['request']
                    or state.get('status') != 'waiting' or ticket['assistant_mode'] != 'consult'):
                raise ValueError('media is not bound to a current owner request')
            message = None
    changes = []
    budgets = [('support-media-budget:all', 100, 300)]
    if owner_request is None:
        budgets.append(('support-media-budget:%d' % user_id, 10, 30))
    for budget_key, hourly, daily in budgets:
        state = _read(conn, budget_key) or {}
        hour = state.get('hour_used', 0) if state.get('hour') == now // 3600 else 0
        day = state.get('day_used', 0) if state.get('day') == now // 86400 else 0
        if hour >= hourly or day >= daily:
            raise MediaLimit('media processing temporarily limited')
        changes.append((budget_key, {'hour': now // 3600, 'hour_used': hour + 1, 'day': now // 86400, 'day_used': day + 1}))
    for budget_key, value in changes:
        _write(conn, budget_key, value)
    job = {'source_key': source_key, 'ticket_id': ticket_id, 'user_id': user_id, 'descriptor': descriptor,
           'caption': redact(caption)[:6000], 'owner_request': owner_request, 'message_id': message['id'] if message else None,
           'status': 'pending', 'created_at': now, 'next_at': now, 'lease_until': 0, 'attempts': 0}
    _write(conn, key, job)
    return dict(job, key=key, created=True)


def claim(conn, now):
    with tx(conn):
        row = conn.execute("SELECT key,value FROM kv WHERE key LIKE 'support-media-job:%' "
                           "AND json_extract(value,'$.status') IN ('pending','ready') "
                           "AND json_extract(value,'$.next_at')<=? AND json_extract(value,'$.lease_until')<=? "
                           "ORDER BY json_extract(value,'$.created_at'),key LIMIT 1", (now, now)).fetchone()
        if row is None:
            return None
        job = json.loads(row['value'])
        job['lease_until'] = now + 180
        _write(conn, row['key'], job)
        return dict(job, key=row['key'])


def has_pending(conn, ticket_id):
    return bool(conn.execute("SELECT 1 FROM kv WHERE key LIKE 'support-media-job:%' AND json_extract(value,'$.ticket_id')=? "
                             "AND json_extract(value,'$.status') IN ('pending','ready') LIMIT 1", (ticket_id,)).fetchone())


def validate_result(result):
    from .assistant import redact
    if not isinstance(result, dict):
        raise ValueError('invalid media result')
    if result.get('kind') == 'image' and set(result) == {'kind', 'image_url', 'text'} and result['text'] == '':
        url = result['image_url']
        if not isinstance(url, str) or not url.startswith('data:image/jpeg;base64,') or len(url) > ((MAX_IMAGE_BYTES + 2) // 3) * 4 + 23:
            raise ValueError('invalid image result')
        try:
            data = base64.b64decode(url.split(',', 1)[1], validate=True)
        except (ValueError, binascii.Error):
            raise ValueError('invalid image encoding') from None
        if not data.startswith(b'\xff\xd8\xff') or len(data) > MAX_IMAGE_BYTES:
            raise ValueError('invalid image result')
        result = dict(result)
    elif result.get('kind') == 'audio' and set(result) == {'kind', 'text'} and isinstance(result['text'], str) and 1 <= len(result['text'].strip()) <= 6000:
        result = {'kind': 'audio', 'text': redact(result['text']).strip()}
        if not 1 <= len(result['text']) <= 6000:
            raise ValueError('invalid audio result')
    elif result.get('kind') == 'zip' and set(result) == {'kind', 'text'} and isinstance(result['text'], str) and 1 <= len(result['text'].strip()) <= 6000:
        result = {'kind': 'zip', 'text': redact(result['text']).strip()}
    else:
        raise ValueError('invalid media result')
    return result


def save_result(conn, key, result, now):
    result = validate_result(result)
    with tx(conn):
        job = _read(conn, key)
        if job is None or job['status'] not in ('pending', 'ready') or job['descriptor']['kind'] != result['kind']:
            raise ValueError('stale media result')
        job.update(status='ready', result=result, next_at=now, lease_until=0)
        _write(conn, key, job)


def _update_customer(conn, job, text, now):
    changed = conn.execute("UPDATE support_messages SET text=? WHERE ticket_id=? AND role='user' AND source_key=?",
                           (text, job['ticket_id'], job['source_key'])).rowcount
    if changed:
        conn.execute('INSERT INTO support_jobs(ticket_id,revision,due_at) VALUES (?,1,?) '
                     'ON CONFLICT(ticket_id) DO UPDATE SET revision=revision+1,due_at=excluded.due_at,lease_until=0,attempts=0',
                     (job['ticket_id'], now + 3))


def finish(conn, key, now):
    with tx(conn):
        job = _read(conn, key)
        if job is None or job['status'] != 'ready':
            return False
        if job['owner_request'] is None:
            if job['result']['kind'] == 'audio':
                body = 'Голосовое сообщение: ' + job['result']['text']
            elif job['result']['kind'] == 'zip':
                body = 'ZIP-отчёт загружен: ' + job['result']['text']
            else:
                body = 'Изображение покупателя приложено к обращению.'
            _update_customer(conn, job, job['caption'] + ('\n' if job['caption'] else '') + body, now)
        job.update(status='done', lease_until=0)
        _write(conn, key, job)
        rows = conn.execute("SELECT key,value FROM kv WHERE key LIKE 'support-media-job:%' AND json_extract(value,'$.ticket_id')=? "
                            "AND json_extract(value,'$.status')='done' AND json_extract(value,'$.result.image_url') IS NOT NULL "
                            "ORDER BY json_extract(value,'$.message_id') DESC,json_extract(value,'$.created_at') DESC,key DESC", (job['ticket_id'],)).fetchall()
        for old in rows[2:]:
            value = json.loads(old['value'])
            del value['result']['image_url']
            _write(conn, old['key'], value)
        return True


def failed(conn, key, now):
    with tx(conn):
        job = _read(conn, key)
        if job is None or job['status'] not in ('pending', 'ready'):
            return False
        job['attempts'] += 1
        job.update(lease_until=0, next_at=now + 30 * job['attempts'])
        if job['attempts'] >= 3:
            job['status'] = 'error'
            if job['owner_request'] is None:
                _update_customer(conn, job, job['caption'] + ('\n' if job['caption'] else '') + 'Вложение не удалось обработать. Нужен текст ошибки или повторная отправка.', now)
        _write(conn, key, job)
        return job['status'] == 'error'


def attachments(conn, ticket_id, through_message_id=None):
    if through_message_id:
        row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM support_messages WHERE ticket_id=? AND id<? "
            "AND role IN ('assistant','human') AND source_key NOT LIKE 'assistant:consultation:%'",
            (ticket_id, through_message_id)).fetchone()
        after_id = row[0] if row else 0
        rows = conn.execute(
            "SELECT value FROM kv WHERE key LIKE 'support-media-job:%' AND json_extract(value,'$.ticket_id')=? "
            "AND json_extract(value,'$.status')='done' AND json_extract(value,'$.owner_request') IS NULL "
            "AND json_extract(value,'$.result.image_url') IS NOT NULL "
            "AND COALESCE(json_extract(value,'$.message_id'), 0)>? "
            "AND COALESCE(json_extract(value,'$.message_id'), 0)<=? "
            "ORDER BY json_extract(value,'$.message_id') DESC LIMIT 2",
            (ticket_id, after_id, through_message_id)).fetchall()
    else:
        row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM support_messages WHERE ticket_id=? "
            "AND role IN ('assistant','human') AND source_key NOT LIKE 'assistant:consultation:%'",
            (ticket_id,)).fetchone()
        after_id = row[0] if row else 0
        rows = conn.execute(
            "SELECT value FROM kv WHERE key LIKE 'support-media-job:%' AND json_extract(value,'$.ticket_id')=? "
            "AND json_extract(value,'$.status')='done' AND json_extract(value,'$.owner_request') IS NULL "
            "AND json_extract(value,'$.result.image_url') IS NOT NULL "
            "AND COALESCE(json_extract(value,'$.message_id'), 0)>? "
            "ORDER BY json_extract(value,'$.message_id') DESC LIMIT 2",
            (ticket_id, after_id)).fetchall()
    return [{'message_id': job['message_id'], 'source_key': job['source_key'], 'kind': 'image', 'image_url': job['result']['image_url']}
            for job in (json.loads(row['value']) for row in reversed(rows))]
