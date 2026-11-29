"""Private report claims and durable support work. No model is allowed to choose a buyer or execute an action."""
import hashlib
import io
import json
import re
import secrets
import time
import zipfile
from .db import tx
from . import media, seed, supervisor, texts, tickets, youproxy

REPORT_ID = re.compile(r'[a-f0-9]{32}\Z')
TOKEN = re.compile(r'[A-Za-z0-9_-]{32}\Z')
SECRET_KEY = re.compile(r'token|password|passwd|secret|credential|api[_-]?key|private[_-]?key|session[ _-]?key|authorization|^auth$|cookie', re.I)
STAFF_REQUEST = re.compile(r'\b(?:переда[йт][\w]*|позов[\w]*|зови|соедин[\w]*|приглас[\w]*|хочу\s+поговорить|нужен|нужна)\b.{0,60}\b(?:руководител[\w]*|начальник[\w]*|админ[\w]*|владел[\w]*|сотрудник[\w]*|человек[\w]*|даниил[\w]*)\b', re.I)
ORDER_REFERENCE = re.compile(r'\bзаказ(?:а|у|ом|е)?\s*[№#]?\s*([0-9a-f]{8})(?!\w)', re.I)
REQUEST_INTENT = (r'(?<!не )\b(?:хочу|прошу|требую|оформи(?:те)?|сделай(?:те)?|мне\s+можно|можно\s+мне|нуж(?:ен|на))\b'
                  r'[^.!?]{0,100}\b')
PAYMENT_WORD = r'(?:деньги|оплату|сумму|плат[её]ж|средства)'
REFUND_REQUEST = re.compile(
    rf'(?<!не )\b(?:верни(?:те)?|возврати(?:те)?)\s+(?:(?:мне|мои|все|всю)\s+)?{PAYMENT_WORD}\b'
    rf'|{REQUEST_INTENT}(?:возврат|вернуть\s+{PAYMENT_WORD})\b'
    rf'|\bможно\s+(?:ли\s+)?вернуть\s+{PAYMENT_WORD}\s+за\s+(?:(?:этот|мой)\s+)?заказ\b'
    r'|^возврат[\s,]*(?:пожалуйста\s*)?[.!?]*$', re.I)
REPLACEMENT_REQUEST = re.compile(
    r'(?<!не )\bзамени(?:те)?\s+(?:(?:мне|этот|это)\s+)?(?:прокси|адрес|ip|подключение|заказ)\b'
    rf'|{REQUEST_INTENT}(?:замену|заменить)\b'
    r'|^замен[ау][\s,]*(?:пожалуйста\s*)?[.!?]*$', re.I)

PROXY_COMPLAINT = re.compile(
    r'не\s+(?:работа|подключ|откры|гру|гуз|пуска|гоня)|прокси\s+не\b|не\s+т(?:от|а|у|ой)\b|'
    r'отвал|ошибк[а-яё]*\s+(?:прокси|подключен|сет[иь]|соединен|авторизац|407|502|503|504|socks|http)|'
    r'connection|failed|error|таймаут|timeout|\bстран(?:[аеуы]|ой|ою|ам|ами|ах)\b|гео|локац|хостинг|'
    r'datacenter|резидент|whois|asn\b|ipinfo|ip2location|\bip\b|айпи|скорост|пинг|тормоз|медлен|китай|лага', re.I)
PROXY_CHECK_TTL = 300
UNKNOWN_REPLY = re.compile(
    r'\bне\s+могу\s+(?:подтверд|провер|назва|сказа|ответ)'
    r'|\bнет\s+(?:подтвержд[её]нн|информац)'
    r'|\b(?:мне|нам|точно|пока)\s+не\s+известн', re.I)

HANDOFF_REPLY = re.compile(
    r'\b(?:передал[аи]?|передам|передаю|передадим|переда[её]м|перенаправ[а-яё]+|уточню)\b'
    r'.{0,80}\b(?:админ[а-яё]*|руководител[а-яё]*|владел[а-яё]*|разработчик[а-яё]*|сотрудник[а-яё]*)\b', re.I | re.S)
_FULL_EMAIL = re.compile(r'[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}')
_FULL_PHONE = re.compile(r'\+?\d[\d\s()-]{6,}\d')


def _redact_value(value):
    if isinstance(value, dict):
        return {key: '<redacted>' if SECRET_KEY.search(key) else _redact_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return redact(value) if isinstance(value, str) else value


def redact(text):
    text = str(text)
    try:
        value = json.loads(text)
        # A plain order ID can look like a JSON number in scientific notation.
        if isinstance(value, (dict, list, str)):
            return json.dumps(_redact_value(value), ensure_ascii=False)
    except (ValueError, RecursionError):
        pass
    # Logs and chat often put a timestamp or explanation before their JSON payload.
    decoder, parts, end = json.JSONDecoder(), [], 0
    for match in re.finditer(r'[\[{]', text):
        if match.start() < end:
            continue
        try:
            value, following = decoder.raw_decode(text, match.start())
        except (ValueError, RecursionError):
            continue
        parts.extend((text[end:match.start()], json.dumps(_redact_value(value), ensure_ascii=False)))
        end = following
    text = ''.join(parts) + text[end:]
    text = re.sub(r'(?s)-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----', '<redacted>', text)
    text = re.sub(r'(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s?#"<>]*@', r'\1<redacted>@', text)
    text = re.sub(r'(?i)\bBearer\s+[^\s"\',;]+', 'Bearer <redacted>', text)
    text = re.sub(r'(?im)\b(authorization|proxy-authorization)\s*[:=][^\r\n]*', r'\1: <redacted>', text)
    text = re.sub(r'(?i)\bsk-ant-sid\d+-[A-Za-z0-9._~-]+', '<redacted>', text)
    return re.sub(r'''(?ix)(["']?\b(?:[\w-]*(?:token|password|passwd|secret|credential|api[_-]?key|private[_-]?key|session[ _-]?key|cookie)[\w-]*|auth)\b["']?\s*[:=]\s*)("[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}\r\n]+)''',
                  r'\1"<redacted>"', text)


def register_report(conn, payload, now, bot_username):
    if not isinstance(payload, dict) or not REPORT_ID.fullmatch(str(payload.get('report_id', ''))):
        raise ValueError('invalid report id')
    if not re.fullmatch(r'[A-Za-z0-9_]{5,32}', bot_username):
        raise ValueError('invalid bot username')
    data = {key: str(payload.get(key) or '')[:limit] for key, limit in
            (('report_id', 32), ('what', 20000), ('steps', 20000), ('release_id', 100), ('gateway_version', 100))}
    if not data['what'].strip():
        raise ValueError('empty report')
    raw_logs = payload.get('logs', [])
    if not isinstance(raw_logs, list) or len(raw_logs) > 24:
        raise ValueError('invalid logs')
    logs = []
    for item in raw_logs:
        if not isinstance(item, dict) or not isinstance(item.get('text'), str):
            raise ValueError('invalid log')
        source = str(item.get('source', ''))
        if not source or len(source) > 300 or '\\' in source or source.startswith('/') or '..' in source.split('/'):
            raise ValueError('invalid log source')
        text = redact(item['text'])
        if len(text.encode('utf-8')) > 48 * 1024:
            raise ValueError('log too large')
        logs.append({'source': source, 'text': text})
    if sum(len(item['text'].encode('utf-8')) for item in logs) > 250 * 1024:
        raise ValueError('logs too large')
    data['logs'] = logs
    missing = payload.get('missing_sources', [])
    if not isinstance(missing, list):
        raise ValueError('invalid missing sources')
    data['missing_sources'] = [str(value)[:300] for value in missing[:40]]
    issue = payload.get('issue_number')
    if issue is not None and (type(issue) is not int or issue < 1):
        raise ValueError('invalid issue number')
    data['issue_number'] = issue
    data = _redact_value(data)
    with tx(conn):
        row = conn.execute('SELECT * FROM support_reports WHERE report_id=?', (data['report_id'],)).fetchone()
        if row:
            old = _redact_value(json.loads(row['data']))
            if {k: v for k, v in old.items() if k != 'issue_number'} != {k: v for k, v in data.items() if k != 'issue_number'}:
                raise ValueError('report id already contains another report')
            if issue is None:
                data['issue_number'] = old.get('issue_number')
            conn.execute('UPDATE support_reports SET data=? WHERE report_id=?', (json.dumps(data, ensure_ascii=False), data['report_id']))
            token = row['claim_token']
        else:
            token = secrets.token_urlsafe(24)
            conn.execute('INSERT INTO support_reports(report_id,claim_token,created_at,expires_at,data) VALUES (?,?,?,?,?)',
                         (data['report_id'], token, now, now + 86400, json.dumps(data, ensure_ascii=False)))
    return {'report_id': data['report_id'], 'support_url': 'https://t.me/%s?start=report_%s' % (bot_username, token)}


def claim_report(conn, token, user_id, now):
    if not TOKEN.fullmatch(token):
        return None
    row = conn.execute('SELECT * FROM support_reports WHERE claim_token=?', (token,)).fetchone()
    if row is None or (row['user_id'] is not None and row['user_id'] != user_id) or (row['user_id'] is None and row['expires_at'] < now):
        return None
    if row['user_id'] == user_id:
        return tickets.by_id(conn, row['ticket_id'])
    data = json.loads(row['data'])
    ticket, _ = tickets.for_message(conn, user_id, data['what'], now)
    with tx(conn):
        updated = conn.execute('UPDATE support_reports SET user_id=?,ticket_id=? WHERE claim_token=? AND '
                               '(user_id=? OR (user_id IS NULL AND expires_at>=?))',
                               (user_id, ticket['id'], token, user_id, now))
        if not updated.rowcount:
            return None
    add_message(conn, ticket['id'], 'user', 'report:' + row['report_id'], data['what'], now)
    return tickets.by_id(conn, ticket['id'])


# Legal escalation and abuse skip autonomous replies and go straight to human/draft review.
_HANDOFF_REQUEST = re.compile(
    r'\b(?:суд(?:а|е|ом|ебн\w*)?|роспотреб\w*|прокурат\w*|чарджб[эе]к\w*|chargeback|'
    r'оспор\w*\s+(?:плат[её]ж\w*|оплат\w*|списан\w*|транзакц\w*)|'
    r'бля(?:ть|дь)|сука|пизд\w*|пидор\w*|долбо[её]б\w*|мудак\w*|у[её]б\w*|'
    r'(?:на|по|ни)?ху[йяеи]\w*|ебан\w*)\b', re.I)

MAX_BOT_TURNS_WITHOUT_HUMAN = 6
BOT_TURN_WINDOW_SEC = 6 * 3600
ZIP_MAX_BYTES = 5 * 1024 * 1024
ZIP_MAX_FILES = 60
ZIP_MAX_UNCOMPRESSED = 1024 * 1024
ZIP_ALLOWED_EXT = ('.txt', '.json', '.jsonl', '.log')


def ingest_zip_report(conn, ticket_id, user_id, zip_bytes, now):
    """Safely extract diagnostic text logs from a customer-uploaded ZIP and bind them to the ticket."""
    if not zip_bytes or len(zip_bytes) > ZIP_MAX_BYTES:
        raise ValueError('zip report too large')
    logs, missing = [], []
    total_uncompressed = 0
    release_id = ''
    gateway_version = ''
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        infos = archive.infolist()
        if len(infos) > ZIP_MAX_FILES:
            raise ValueError('too many files in zip')
        for info in infos:
            if info.is_dir():
                continue
            name = info.filename.replace('\\', '/').lstrip('/')
            parts = [p for p in name.split('/') if p]
            if not parts or '..' in parts or len(name) > 260:
                continue
            if not name.lower().endswith(ZIP_ALLOWED_EXT):
                continue
            with archive.open(info) as fp:
                raw = fp.read(128 * 1024 + 1)
            if len(raw) > 128 * 1024 or total_uncompressed + len(raw) > ZIP_MAX_UNCOMPRESSED:
                missing.append(name)
                continue
            total_uncompressed += len(raw)
            text = redact(raw.decode('utf-8', errors='replace'))[:44 * 1024]
            if not text.strip():
                continue
            logs.append({'source': name, 'text': text})
            if name.endswith('diagnostics.json') and not release_id:
                try:
                    parsed = json.loads(text)
                    release_id = str(parsed.get('release_id') or '')[:80]
                    gateway_version = str(parsed.get('gateway_version') or '')[:80]
                except Exception:
                    pass
            if len(logs) >= 24 or sum(len(x['text'].encode('utf-8')) for x in logs) > 220 * 1024:
                break
    if not logs:
        raise ValueError('no readable diagnostic logs in zip')
    report_id = hashlib.sha256(('%d:%d:' % (ticket_id, user_id)).encode('ascii') + zip_bytes).hexdigest()[:32]
    data = _redact_value({
        'report_id': report_id,
        'what': 'ZIP-архив отчёта, присланный покупателем в чат.',
        'steps': '',
        'release_id': release_id,
        'gateway_version': gateway_version,
        'logs': logs,
        'missing_sources': missing[:20],
        'issue_number': None,
    })
    with tx(conn):
        existing = conn.execute('SELECT report_id FROM support_reports WHERE report_id=?', (report_id,)).fetchone()
        if not existing:
            conn.execute(
                'INSERT INTO support_reports(report_id,claim_token,created_at,expires_at,user_id,ticket_id,data) VALUES (?,?,?,?,?,?,?)',
                (report_id, secrets.token_urlsafe(24), now, now + 86400, user_id, ticket_id, json.dumps(data, ensure_ascii=False)),
            )
    return {'report_id': report_id, 'files': len(logs), 'release_id': release_id}


def save_draft(conn, ticket_id, revision, reply, reason, facts, now):
    with tx(conn):
        _save_state(conn, 'assistant-draft:%d:%d' % (ticket_id, revision), {
            'ticket_id': ticket_id, 'revision': revision, 'reply': redact(reply)[:2000],
            'reason': redact(reason)[:400], 'facts': redact(facts)[:600], 'status': 'pending', 'created_at': now,
        })


def take_draft(conn, ticket_id, revision):
    key = 'assistant-draft:%d:%d' % (ticket_id, revision)
    with tx(conn):
        state = _state(conn, key)
        if not state or state.get('status') != 'pending':
            return None
        state['status'] = 'sent'
        _save_state(conn, key, state)
        return state


def drop_draft(conn, ticket_id, revision):
    key = 'assistant-draft:%d:%d' % (ticket_id, revision)
    with tx(conn):
        state = _state(conn, key)
        if state and state.get('status') == 'pending':
            state['status'] = 'dropped'
            _save_state(conn, key, state)


def consecutive_bot_turns(conn, ticket_id):
    rows = conn.execute('SELECT role, created_at FROM support_messages WHERE ticket_id=? ORDER BY id DESC LIMIT 20', (ticket_id,)).fetchall()
    turns, prev_ts = 0, None
    for r in rows:
        if r['role'] == 'human':
            break
        ts = r['created_at'] or 0
        if prev_ts is not None and prev_ts - ts > BOT_TURN_WINDOW_SEC:
            break
        prev_ts = ts
        if r['role'] == 'assistant':
            turns += 1
    return turns


def requires_human(text):
    return bool(_HANDOFF_REQUEST.search(text))


def add_message(conn, ticket_id, role, source_key, text, now, image_id='', media_descriptor=None, handoff=False):
    if role not in ('user', 'human', 'assistant'):
        raise ValueError('invalid message role')
    with tx(conn):
        added = conn.execute('INSERT OR IGNORE INTO support_messages(ticket_id,role,source_key,text,image_id,created_at) VALUES (?,?,?,?,?,?)',
                             (ticket_id, role, source_key, redact(text)[:6000], image_id[:300], now)).rowcount
        if added and role == 'user':
            if handoff:
                conn.execute("UPDATE tickets SET assistant_mode='human' WHERE id=? AND assistant_mode='auto'", (ticket_id,))
            if media_descriptor:
                uid = tickets.by_id(conn, ticket_id)['user_id']
                try:
                    media.enqueue(conn, source_key, ticket_id, uid, media_descriptor, text if text != 'Покупатель прислал вложение.' else '', now)
                except (ValueError, media.MediaLimit):
                    conn.execute('UPDATE support_messages SET text=text||? WHERE source_key=?',
                                 ('\nВложение не принято: допустимы фото до 8 МБ и аудио до 3 минут; частые вложения временно ограничены.', source_key))
            conn.execute('INSERT INTO support_jobs(ticket_id,revision,due_at) VALUES (?,1,?) '
                         'ON CONFLICT(ticket_id) DO UPDATE SET revision=revision+1,due_at=excluded.due_at,attempts=0', (ticket_id, now + 6))
    return bool(added)


def set_mode(conn, ticket_id, mode, now):
    if mode not in ('auto', 'human'):
        raise ValueError('invalid assistant mode')
    with tx(conn):
        conn.execute('UPDATE tickets SET assistant_mode=? WHERE id=?', (mode, ticket_id))
        conn.execute('INSERT INTO support_jobs(ticket_id,revision,due_at) VALUES (?,1,?) '
                     'ON CONFLICT(ticket_id) DO UPDATE SET revision=revision+1,due_at=excluded.due_at', (ticket_id, now))


def claim_job(conn, now):
    with tx(conn):
        row = conn.execute("SELECT j.* FROM support_jobs j JOIN tickets t ON t.id=j.ticket_id "
                           "WHERE t.status='open' AND t.assistant_mode='auto' AND j.revision>j.processed_revision "
                           'AND NOT (' + media.PENDING_SQL + ') AND j.due_at<=? AND j.lease_until<=? ORDER BY j.due_at LIMIT 1', (now, now)).fetchone()
        if row is None:
            return None
        conn.execute('UPDATE support_jobs SET lease_until=?,claimed_revision=revision WHERE ticket_id=?', (now + 180, row['ticket_id']))
        return dict(row)


def pause_for_bug(conn, ticket_id, revision):
    with tx(conn):
        conn.execute("UPDATE tickets SET assistant_mode='bug' WHERE id=? AND assistant_mode='auto' "
                     'AND EXISTS (SELECT 1 FROM support_jobs WHERE ticket_id=? AND revision=?)', (ticket_id, ticket_id, revision))


def can_send(conn, ticket_id, revision, consult=False):
    """consult: the answer that opened an owner consultation may still be delivered while it waits."""
    modes = "('auto','bug','consult')" if consult else "('auto','bug')"
    row = conn.execute("SELECT j.revision FROM support_jobs j JOIN tickets t ON t.id=j.ticket_id "
                       "WHERE j.ticket_id=? AND t.status='open' AND t.assistant_mode IN " + modes, (ticket_id,)).fetchone()
    if row is None or row['revision'] != revision:
        return False
    last_msg = conn.execute('SELECT role FROM support_messages WHERE ticket_id=? ORDER BY id DESC LIMIT 1', (ticket_id,)).fetchone()
    if last_msg is not None and last_msg['role'] == 'human':
        return False
    return True


def finish_job(conn, ticket_id, revision):
    with tx(conn):
        conn.execute('UPDATE support_jobs SET processed_revision=MAX(processed_revision,?),lease_until=0,attempts=0 '
                     'WHERE ticket_id=? AND claimed_revision=?', (revision, ticket_id, revision))


def retry_job(conn, ticket_id, revision, now, failed=True):
    with tx(conn):
        conn.execute('UPDATE support_jobs SET lease_until=0,attempts=attempts+?,due_at=?+MIN(300,30*(attempts+1)) '
                     'WHERE ticket_id=? AND claimed_revision=?', (int(failed), now, ticket_id, revision))


def _state(conn, key):
    return json.loads(tickets.kv_get(conn, key) or '{}')


def _save_state(conn, key, state):
    conn.execute('INSERT INTO kv(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                 (key, json.dumps(state, ensure_ascii=False)))


def _unanswered_messages(messages):
    for item in reversed(messages):
        if item['role'] != 'user':
            break
        yield item


def _order_remedy_reason(scoped, order_id, through):
    for item in _unanswered_messages(scoped['messages']):
        if item.get('id', 0) <= through:
            break
        text = ' '.join(item['text'].split())
        choices = [choice for choice, pattern in (('замену', REPLACEMENT_REQUEST), ('возврат', REFUND_REQUEST))
                   if pattern.search(text)]
        if choices:
            return 'Покупатель просит %s по заказу %s.' % (' или '.join(choices), order_id)
    return None


def consultation_reason(scoped, answer=None):
    users = [item for item in scoped.get('messages', []) if item['role'] == 'user']
    if not users:
        return None
    latest = users[-1]
    through = max((item.get('through_message_id', 0) for item in scoped.get('owner_advice', [])), default=0)
    if latest.get('id', 0) and latest['id'] <= through:
        return None
    intent = latest['text'].strip()
    order = scoped.get('support_order')
    if answer is not None and order:  # the model first explains the rules to the buyer, then the owner decides the money
        reason = _order_remedy_reason(scoped, order['id'], through)
        previous = scoped.get('last_consultation') or {}
        answering = previous.get('reason') == reason and previous.get('answer_pending')
        if reason and not answering:
            return reason
    if re.search(r'\bне\s+(?:передава[\w]*|переда[йт][\w]*|зови|позов[\w]*|соедин[\w]*|приглаша[\w]*)\b', intent, re.I):
        return None
    if STAFF_REQUEST.search(intent):
        return 'Покупатель прямо просит руководителя или сотрудника.'
    unknown = UNKNOWN_REPLY
    if (answer and answer['scope'] == 'support' and unknown.search(answer['reply'])
            and any(item['role'] == 'assistant' and item.get('id', through + 1) > through and unknown.search(item['text'])
                    for item in scoped.get('messages', [])[-6:])):
        return 'Поддержка повторяет отказ из-за неизвестных условий вместо решения вопроса.'
    return None


def suppress_repeated_consultation(scoped, answer):
    proof = (scoped.get('last_consultation') or {}).get('evidence') or {}
    bug = answer['bug']
    repeated_bug = bool(bug and all(bug[key] == proof.get(key) for key in ('report_id', 'source', 'quote')))
    if repeated_bug:
        answer['bug'] = None
    attention = answer['attention']
    through = max((item.get('through_message_id', 0) for item in scoped.get('owner_advice', [])), default=0)
    if not through or not attention or attention['kind'] not in ('consultation', 'unclear'):
        return repeated_bug
    fresh_quote = any(item['role'] == 'user' and item['id'] > through and attention['quote'] in item['text']
                      for item in scoped['messages'])
    if attention.get('same_decision') is True or not fresh_quote:
        answer['attention'] = None
        return True
    return repeated_bug


def consultation(conn, ticket_id, request):
    state = _state(conn, 'assistant-consultation:%d' % ticket_id)
    ticket = tickets.by_id(conn, ticket_id)
    return state if (ticket is not None and ticket['status'] == 'open' and ticket['assistant_mode'] == 'consult'
                     and state.get('request') == request and state.get('status') == 'waiting') else None


def queue_consultation(conn, ticket_id, revision, owner, reason, now, kind='consultation', evidence=None, summary=None):
    if type(owner) is not int or owner <= 0:
        raise ValueError('consultation needs a configured owner')
    if kind not in ('consultation', 'bug', 'unclear', 'security', 'payment', 'failure'):
        raise ValueError('invalid consultation kind')
    with tx(conn):
        ticket = tickets.by_id(conn, ticket_id)
        if ticket is None or ticket['assistant_mode'] != 'auto' or not can_send(conn, ticket_id, revision):
            return None
        latest = conn.execute("SELECT id,text FROM support_messages WHERE ticket_id=? AND role='user' ORDER BY id DESC LIMIT 1", (ticket_id,)).fetchone()
        state = {'request': revision, 'owner': owner, 'status': 'waiting', 'question': latest['text'][:1600] if latest else '',
                 'through_message_id': latest['id'] if latest else 0, 'reason': redact(reason)[:600], 'created_at': now, 'kind': kind,
                 'evidence': _redact_value(evidence or {}), 'summary': _redact_value(summary or {})}
        _save_state(conn, 'assistant-consultation:%d' % ticket_id, state)
        conn.execute("UPDATE tickets SET assistant_mode='consult' WHERE id=?", (ticket_id,))
        key = 'owner-question:%d:%d' % (ticket_id, revision)
        # Pause and enqueue together so a restart cannot strand a waiting customer.
        conn.execute('INSERT OR IGNORE INTO outbox(key,kind,payload,next_at,created_at) VALUES (?,?,?,?,?)',
                     (key, 'owner_question', json.dumps({'ticket': ticket_id, 'request': revision}), now, now))
        return conn.execute('SELECT * FROM outbox WHERE key=?', (key,)).fetchone()


def consultation_delivered(conn, ticket_id, request, chat, message_id, card=None):
    with tx(conn):
        state = consultation(conn, ticket_id, request)
        if state is None:
            return
        _save_state(conn, 'assistant-owner-message:%d:%d' % (chat, message_id),
                    {'ticket_id': ticket_id, 'request': request, 'owner': state['owner']})
        state.update(delivered=True, message_id=message_id, card=_redact_value(card or {}))
        _save_state(conn, 'assistant-consultation:%d' % ticket_id, state)


def consultation_state(conn, ticket_id):
    """The last question of a ticket in any status: the card stays readable after it was answered."""
    return _state(conn, 'assistant-consultation:%d' % ticket_id)


def owner_question(conn, chat, message_id):
    return _state(conn, 'assistant-owner-message:%d:%d' % (chat, message_id))


def waiting_consultations(conn):
    """Questions the owner has not answered yet, oldest first, each with ticket_id."""
    out = []
    for row in conn.execute("SELECT key FROM kv WHERE key LIKE 'assistant-consultation:%'"):
        tail = row['key'].rsplit(':', 1)[1]
        if not tail.isdigit():
            continue
        state = _state(conn, row['key'])
        if consultation(conn, int(tail), state.get('request')) is not None:
            out.append(dict(state, ticket_id=int(tail)))
    return sorted(out, key=lambda item: item.get('created_at', 0))


def mapping_for(conn, ticket_id, request):
    """What a button or a batch answer needs to give advice: only for a question that still waits."""
    state = consultation(conn, ticket_id, request)
    return {'ticket_id': ticket_id, 'request': request, 'owner': state['owner']} if state else None


def await_owner_text(conn, owner, mapping, now):
    """The owner pressed «Свой ответ»: the next private message goes to this question, for 30 minutes."""
    with tx(conn):
        _save_state(conn, 'assistant-owner-awaiting:%d' % owner, dict(mapping, until=now + 1800))


def take_owner_text(conn, owner, now):
    with tx(conn):
        key = 'assistant-owner-awaiting:%d' % owner
        state = _state(conn, key)
        if not state:
            return None
        conn.execute('DELETE FROM kv WHERE key=?', (key,))
    if state.get('until', 0) < now:
        return None
    return {name: state[name] for name in ('ticket_id', 'request', 'owner')}


def checked_card(summary, scoped):
    """The supervisor's card for the owner. Log quotes stay only when they really are in this ticket's logs."""
    logs = [item for report in scoped.get('reports', []) for item in report.get('logs', [])]
    found = []
    for item in summary.get('found') or []:
        if not isinstance(item, dict):
            continue
        quote = str(item.get('quote', '')).strip()
        source = next((log['source'] for log in logs if len(quote) >= 8 and quote in log['text']), None)
        if source:
            found.append({'source': source, 'quote': quote[:300], 'meaning': str(item.get('meaning', ''))[:300]})
    options = [' '.join(str(text).split())[:200] for text in summary.get('options') or [] if str(text).strip()][:3]
    return {'problem': str(summary.get('problem') or summary.get('summary') or '')[:800], 'found': found[:4],
            'cause': str(summary.get('cause') or '')[:800], 'fix': str(summary.get('fix') or '')[:1500],
            'question': str(summary.get('question') or '')[:400], 'options': options}


def accept_owner_advice(conn, mapping, owner, advice, now, image_url=None):
    if not mapping or mapping.get('owner') != owner or not advice.strip() or len(advice) > 6000:
        return False
    tid, request = mapping['ticket_id'], mapping['request']
    with tx(conn):
        state = consultation(conn, tid, request)
        if state is None or state['owner'] != owner:
            return False
        through = state.get('through_message_id')
        if through is None:
            through = conn.execute("SELECT MAX(id) FROM support_messages WHERE ticket_id=? AND role='user' AND created_at<=?",
                                   (tid, state['created_at'])).fetchone()[0] or 0
        previous = _state(conn, 'assistant-advice:%d' % tid).get('items', [])
        previous.append({'question': state['question'], 'advice': redact(advice), 'through_message_id': through,
                         'response_pending': True, 'attempts': 0})
        if image_url is not None:
            checked = media.validate_result({'kind': 'image', 'image_url': image_url, 'text': ''})
            previous[-1]['image_url'] = checked['image_url']
        _save_state(conn, 'assistant-advice:%d' % tid, {'items': previous[-5:]})
        state['status'] = 'advised'
        _save_state(conn, 'assistant-consultation:%d' % tid, state)
        supervisor.enqueue_learning(conn, owner, 'advice:%d:%d' % (tid, request), advice, now)
        conn.execute("UPDATE tickets SET assistant_mode='auto' WHERE id=?", (tid,))
        conn.execute('UPDATE support_jobs SET revision=revision+1,due_at=?,lease_until=0,attempts=0 WHERE ticket_id=?', (now, tid))
        return True


def dismiss_consultation(conn, mapping, owner, now):
    """Owner already handled the buyer outside the bot: close the question silently and keep the bot ready for new messages."""
    if not mapping or mapping.get('owner') != owner:
        return False
    tid, request = mapping['ticket_id'], mapping['request']
    with tx(conn):
        state = consultation(conn, tid, request)
        if state is None or state['owner'] != owner:
            return False
        state['status'] = 'dismissed'
        _save_state(conn, 'assistant-consultation:%d' % tid, state)
        conn.execute("UPDATE tickets SET assistant_mode='auto' WHERE id=?", (tid,))
        conn.execute('UPDATE support_jobs SET processed_revision=revision,lease_until=0,attempts=0 WHERE ticket_id=?', (tid,))
        return True


def pending_owner_advice(conn, ticket_id):
    items = _state(conn, 'assistant-advice:%d' % ticket_id).get('items', [])
    return bool(items and items[-1].get('response_pending'))


def finish_owner_advice(conn, ticket_id, revision):
    with tx(conn):
        if can_send(conn, ticket_id, revision):
            state = _state(conn, 'assistant-advice:%d' % ticket_id)
            if state.get('items'):
                state['items'][-1]['response_pending'] = False
                _save_state(conn, 'assistant-advice:%d' % ticket_id, state)


def quota_notice_sent(conn, user_id, hour):
    return tickets.kv_get(conn, 'assistant-quota-notice:%d' % user_id) == str(hour)


def allow_supervisor_inference(conn, now):
    with tx(conn):
        key = 'assistant-budget:all'
        state = _state(conn, key)
        hour = state.get('hour_used', 0) if state.get('hour') == now // 3600 else 0
        day = state.get('day_used', 0) if state.get('day') == now // 86400 else 0
        if hour >= 200 or day >= 500:
            return False
        state.update(hour=now // 3600, hour_used=hour + 1, day=now // 86400, day_used=day + 1)
        _save_state(conn, key, state)
        return True


def allow_inference(conn, ticket_id, revision, now):
    """Count attempted model calls across tickets and restarts, before spending inference."""
    with tx(conn):
        if not can_send(conn, ticket_id, revision):
            return False
        user_id = tickets.by_id(conn, ticket_id)['user_id']
        advice = _state(conn, 'assistant-advice:%d' % ticket_id)
        items = advice.get('items', [])
        owner_grant = bool(items and items[-1].get('response_pending') and items[-1].get('attempts', 0) < 3)
        changes = []
        for key, hourly, daily in (('assistant-budget:%d' % user_id, 20, 60), ('assistant-budget:all', 200, 500)):
            state = _state(conn, key)
            used_hour = state.get('hour_used', 0) if state.get('hour') == now // 3600 else 0
            used_day = state.get('day_used', 0) if state.get('day') == now // 86400 else 0
            if (not owner_grant or key == 'assistant-budget:all') and (now < state.get('hold_until', 0) or used_hour >= hourly or used_day >= daily):
                return False
            state.update(hour=now // 3600, hour_used=used_hour + 1, day=now // 86400, day_used=used_day + 1)
            changes.append((key, state))
        for key, state in changes:
            _save_state(conn, key, state)
        if owner_grant:
            items[-1]['attempts'] = items[-1].get('attempts', 0) + 1
            _save_state(conn, 'assistant-advice:%d' % ticket_id, advice)
        return True


def record_scope(conn, ticket_id, revision, scope, now):
    with tx(conn):
        if not can_send(conn, ticket_id, revision):
            return
        key = 'assistant-budget:%d' % tickets.by_id(conn, ticket_id)['user_id']
        state = _state(conn, key)
        state['strikes'] = state.get('strikes', 0) + 1 if scope != 'support' else 0
        if state['strikes'] >= 3:
            state['hold_until'] = now + 3600
        _save_state(conn, key, state)


def remember(conn, ticket_id, revision, summary, now):
    if not summary:
        return False
    with tx(conn):
        if not can_send(conn, ticket_id, revision):
            return False
        user_id = tickets.by_id(conn, ticket_id)['user_id']
        _save_state(conn, 'assistant-memory:%d' % user_id, {'summary': redact(summary)[:2500], 'updated_at': now})
        return True


def close_resolved(conn, ticket_id, revision, now):
    with tx(conn):
        if not can_send(conn, ticket_id, revision):
            return None
        ticket = tickets.by_id(conn, ticket_id)
        if ticket['assistant_mode'] != 'auto':
            return None
        order = _support_order(conn, ticket, now)
        if order and order['status'] in ('paid', 'taken', 'review', 'disputed'):
            return None
        conn.execute("UPDATE tickets SET status='closed',closed_at=? WHERE id=?", (now, ticket_id))
        return tickets.by_id(conn, ticket_id)


def _proxy_state(row, now):
    if row['status'] != 'active':
        return row['status']
    return 'expired' if row['ends_at'] <= now else 'soon' if row['ends_at'] - now < 7 * 86400 else 'active'


def _support_order(conn, ticket, now=None):
    now = int(time.time()) if now is None else now
    recent = conn.execute(
        "SELECT role, text FROM support_messages WHERE ticket_id=? AND source_key NOT LIKE 'assistant:consultation:%' "
        'ORDER BY id DESC LIMIT 18', (ticket['id'],)).fetchall()
    candidates = []
    for item in recent:
        if item['role'] == 'user':
            candidates.extend(match[1] for match in ORDER_REFERENCE.finditer(item['text']))
    if ticket['order_id']:
        candidates.append(ticket['order_id'])
    subject = ORDER_REFERENCE.match(ticket['subject'])
    if subject:
        candidates.append(subject[1])
    row = None
    for oid in candidates:
        found = conn.execute(
            'SELECT id,user_id,sku,title,status,source,paid_at,delivered_at,amount_kop,qty FROM orders WHERE id=?',
            (oid.lower(),)).fetchone()
        if found is None:
            continue  # unmatched hex ID: fall back cleanly
        if found['user_id'] != ticket['user_id']:
            return None  # explicit foreign order reference
        row = found
        break
    if row is None:
        # Prefer newest active undelivered order, then one live proxy order, else latest delivery of the month.
        active = conn.execute(
            "SELECT id FROM orders WHERE user_id=? AND status IN ('paid','taken','review') "
            'ORDER BY COALESCE(paid_at, created_at) DESC, created_at DESC LIMIT 1', (ticket['user_id'],)).fetchone()
        order_id = active[0] if active else None
        if not order_id:
            live = [r[0] for r in conn.execute(
                'SELECT DISTINCT o.id FROM orders o JOIN proxies p ON p.user_id=o.user_id AND '
                '(p.order_id=o.id OR p.id IN (SELECT proxy_id FROM order_proxies WHERE order_id=o.id)) '
                "WHERE o.user_id=? AND p.status!='closed' AND p.ends_at>?", (ticket['user_id'], now))]
            latest = conn.execute('SELECT id FROM orders WHERE user_id=? AND delivered_at>? ORDER BY delivered_at DESC LIMIT 1',
                                  (ticket['user_id'], now - 30 * 86400)).fetchone()
            order_id = live[0] if len(live) == 1 else latest[0] if latest else None
        if not order_id:
            return None
        row = conn.execute(
            'SELECT id,user_id,sku,title,status,source,paid_at,delivered_at,amount_kop,qty FROM orders WHERE id=? AND user_id=?',
            (order_id.lower(), ticket['user_id'])).fetchone()
        if row is None:
            return None
    order = dict(row)
    order.pop('user_id', None)
    order['paid_rub'] = order.pop('amount_kop') / 100
    order['refunded_rub'] = (conn.execute('SELECT COALESCE(SUM(amount_kop),0) FROM shop_refunds WHERE order_id=?',
                                          (order['id'],)).fetchone()[0] or 0) / 100
    order['replacements_used'] = conn.execute("SELECT COUNT(*) FROM events WHERE order_id=? AND kind='isp-address-replaced'",
                                              (order['id'],)).fetchone()[0]
    source = order.pop('source')
    if order['sku'] in seed.PROXY_KINDS:
        country = youproxy.country_of(source) if order['sku'] == youproxy.SKU else None
        plan = youproxy.plan_of(source) if country else None
        order['ordered_country'] = youproxy.COUNTRIES[country].split(' ', 1)[1] if country else None
        order['ordered_days'] = plan[1] if plan else youproxy.DAYS if country else None
        order['access_ends_at'] = conn.execute(
            "SELECT MIN(ends_at) FROM proxies WHERE user_id=? AND status!='closed' AND "
            '(order_id=? OR id IN (SELECT proxy_id FROM order_proxies WHERE order_id=?))',
            (ticket['user_id'], order['id'], order['id'])).fetchone()[0]
        if order['access_ends_at']:
            order['days_left'] = max(0, (order['access_ends_at'] - now) // 86400)
    return order


def context(conn, ticket_id):
    ticket = tickets.by_id(conn, ticket_id)
    if ticket is None:
        raise ValueError('unknown ticket')
    now = int(time.time())
    messages = [dict(row) for row in conn.execute(
        "SELECT id,role,text,image_id,created_at FROM support_messages WHERE ticket_id=? AND source_key NOT LIKE 'assistant:consultation:%' "
        'ORDER BY id DESC LIMIT 18', (ticket_id,))][::-1]
    history = [dict(row) for row in conn.execute(
        'SELECT m.role,m.text,m.ticket_id,m.created_at FROM support_messages m JOIN tickets t ON t.id=m.ticket_id '
        "WHERE t.user_id=? AND t.id!=? AND m.source_key NOT LIKE 'assistant:consultation:%' "
        'ORDER BY m.id DESC LIMIT 12', (ticket['user_id'], ticket_id))][::-1]
    saved_advice = _state(conn, 'assistant-advice:%d' % ticket_id).get('items', [])
    previous = consultation_state(conn, ticket_id)
    last_consultation = None
    if previous.get('status') == 'advised':
        last_consultation = {'reason': previous.get('reason', ''), 'question': (previous.get('card') or {}).get('question', '')}
        if saved_advice and saved_advice[-1].get('response_pending'):
            last_consultation['answer_pending'] = True
        if previous.get('kind') == 'bug':
            last_consultation['evidence'] = previous.get('evidence', {})
    memory_state = _state(conn, 'assistant-memory:%d' % ticket['user_id'])
    memory = memory_state.get('summary', '')
    memory_updated_at = memory_state.get('updated_at') if memory else None
    advice = [{key: item[key] for key in ('question', 'advice', 'through_message_id', 'image_url') if key in item} for item in
              saved_advice]
    for item in advice[:-1]:
        item.pop('image_url', None)
    attachments = media.attachments(conn, ticket_id)
    if advice and advice[-1].get('image_url') and len(attachments) == 2:
        if all(item['message_id'] > advice[-1]['through_message_id'] for item in attachments):
            advice[-1].pop('image_url')
        else:
            attachments = attachments[-1:]
    reports = []
    for row in conn.execute('SELECT data,created_at FROM support_reports WHERE ticket_id=? AND user_id=? ORDER BY created_at DESC LIMIT 2', (ticket_id, ticket['user_id'])):
        data = json.loads(row['data'])
        reports.append(dict(data, received_at=row['created_at'], age_hours=round(max(0, now - row['created_at']) / 3600, 1)))
    orders = [dict(row) for row in conn.execute('SELECT id,title,status,created_at,paid_at,delivered_at FROM orders WHERE user_id=? ORDER BY created_at DESC LIMIT 5', (ticket['user_id'],))]
    catalog = [dict(row) for row in conn.execute(
        "SELECT p.sku,p.title,p.price_kop,p.description,p.details,p.includes,p.period,p.delivery,p.steps,p.notes "
        "FROM products p LEFT JOIN sections s ON s.key=p.section "
        "WHERE p.active=1 AND p.section!='hidden' AND (s.key IS NULL OR s.active=1) "
        "ORDER BY p.sort, p.title LIMIT 50")]
    for item in catalog:
        item['delivery'] = texts.delivery_text(item)
        for key in ('description', 'details', 'includes', 'period', 'delivery', 'steps', 'notes'):
            item[key] = item[key][:2000]
    identity = supervisor.agent_context(conn, ticket['user_id'], now)
    terms_row = conn.execute(
        'SELECT accepted_at, versions FROM terms_acceptance WHERE user_id=? ORDER BY accepted_at DESC LIMIT 1',
        (ticket['user_id'],)).fetchone()
    isp_q = conn.execute(
        'SELECT r.order_id, r.state, r.needs_review FROM isp_requests r JOIN orders o ON o.id=r.order_id '
        'WHERE o.user_id=? ORDER BY r.started_at DESC LIMIT 1', (ticket['user_id'],)).fetchone()
    user_proxies = [{
        'id': row['id'], 'sku': row['sku'],
        'label': re.sub(r',?\s*\b(?:\d{1,3}\.){3}\d{1,3}\b', '', row['label'] or '').strip(' ,'),
        'status': row['status'], 'state': _proxy_state(row, now),
        'ends_at': row['ends_at'], 'days_left': max(0, (row['ends_at'] - now) // 86400) if row['ends_at'] else 0,
        'order_id': row['order_id'],
    } for row in conn.execute(
        "SELECT id, sku, label, status, ends_at, order_id FROM proxies WHERE user_id=? AND status!='closed' ORDER BY ends_at DESC LIMIT 10",
        (ticket['user_id'],))]
    user_row = conn.execute('SELECT name, username, email, receipt_email FROM users WHERE id=?', (ticket['user_id'],)).fetchone()
    known_pii = []
    if user_row:
        uname = (user_row['username'] or '').strip().lstrip('@')
        if len(uname) >= 5:
            known_pii.append(uname)
        for field in ('email', 'receipt_email'):
            val = (user_row[field] or '').strip()
            if val and (len(val) >= 5 or _FULL_EMAIL.fullmatch(val) or _FULL_PHONE.fullmatch(val)):
                known_pii.append(val)
                if '@' in val:
                    local = val.split('@', 1)[0]
                    if len(local) >= 5:
                        known_pii.append(local)
        name_val = (user_row['name'] or '').strip()
        if len(name_val) >= 5 or _FULL_PHONE.fullmatch(name_val):
            known_pii.append(name_val)
        known_pii.extend(w for w in name_val.split() if len(w) >= 5)
    pii_patterns = [re.compile(r'(?<!\w)' + re.escape(lit) + r'(?!\w)', re.I)
                    for lit in sorted(set(known_pii), key=len, reverse=True)]
    skip_pii = {'id', 'sku', 'status', 'role', 'type', 'image_url', 'source', 'report_id', 'order_id', 'catalog', 'shared_knowledge'}

    def _scrub_known(value):
        if not pii_patterns:
            return value
        if isinstance(value, str):
            out = value
            for pat in pii_patterns:
                out = pat.sub('[USER_DATA]', out)
            return out
        if isinstance(value, list):
            return [_scrub_known(item) for item in value]
        if isinstance(value, dict):
            return {k: (v if k in skip_pii else _scrub_known(v)) for k, v in value.items()}
        return value

    result = _scrub_known(_redact_value({
        'now': now, 'ticket_id': ticket_id, 'ticket_subject': ticket['subject'],
        'agent': identity, 'shared_knowledge': supervisor.shared_notes(conn),
        'attachments': attachments,
        'messages': messages, 'history': history[-4:],
        'customer_memory': memory, 'customer_memory_updated_at': memory_updated_at,
        'owner_advice': advice,
        'last_consultation': last_consultation, 'reports': reports, 'orders': orders, 'catalog': catalog,
        'support_order': _support_order(conn, ticket, now),
        'terms_accepted': bool(terms_row),
        'terms_accepted_at': terms_row['accepted_at'] if terms_row else None,
        'isp_queue': dict(isp_q) if isp_q else None,
        'user_proxies': user_proxies,
        'bot_turns': consecutive_bot_turns(conn, ticket_id),
    }))
    # Keep the newest question and report within the runtime's request limit; full history remains in SQLite.
    for name, keep in (('history', 0), ('reports', 1), ('messages', 2), ('catalog', 1)):
        while len(result[name]) > keep and len(json.dumps(result, ensure_ascii=False).encode('utf-8')) > 450 * 1024:
            result[name].pop(0 if name in ('history', 'messages') else -1)
    return result


def validate_answer(answer, scoped_context):
    if not isinstance(answer, dict) or not isinstance(answer.get('reply'), str):
        raise ValueError('invalid assistant answer')
    scope = answer.get('scope')
    if scope not in ('support', 'offtopic', 'abuse'):
        raise ValueError('unclassified answer')
    memory = answer.get('memory', '')
    if not isinstance(memory, str) or len(memory) > 2500 or type(answer.get('resolved', False)) is not bool:
        raise ValueError('invalid memory or resolution')
    text = redact(answer['reply'])
    text = re.sub(r'\[([^\]]+)\]\((https?://[^\s)]+)\)', r'\1 (\2)', text)
    text = re.sub(r'\*\*([^*\n]+)\*\*|`([^`\n]+)`', lambda span: span[1] or span[2], text)
    text = text.replace('\u2014', '-').replace('\u2013', '-')
    cleaned = [' '.join(line.split()) for line in text.splitlines()]
    text = re.sub(r'\n{3,}', '\n\n', '\n'.join(cleaned)).strip()
    if not text or len(text) > 2000:  # the prompt asks for 1500; Telegram allows 4096
        raise ValueError('empty or too long assistant answer')
    if '"scope":' in text and '"escalate_reason":' in text:
        raise ValueError('raw json envelope leaked into reply')
    if scope == 'offtopic':
        text = ('Помогаю с товарами магазина, их подключением и заказами: Pocket Windows, прокси, '
                'подключение тарифов и консультации. Опиши вопрос по ним.')
        memory = ''
    elif scope == 'abuse':
        memory = ''
    bug = answer.get('bug')
    validated = None
    if scope == 'support' and isinstance(bug, dict):
        quote, reason = bug.get('quote'), bug.get('reason')
        if isinstance(quote, str) and 24 <= len(quote) <= 800 and isinstance(reason, str) and 10 <= len(reason) <= 800:
            for report in scoped_context.get('reports', []):
                if report['report_id'] != bug.get('report_id'):
                    continue
                for source in report.get('logs', []):
                    if source['source'] == bug.get('source') and quote in source['text']:
                        validated = {'report_id': report['report_id'], 'source': source['source'], 'quote': quote,
                                     'reason': redact(reason), 'release_id': report.get('release_id', '')}
    attention = answer.get('attention')
    checked_attention = None
    if isinstance(attention, dict) and attention.get('kind') in ('security', 'payment', 'unclear', 'consultation'):
        quote, reason = attention.get('quote'), attention.get('reason')
        if (isinstance(quote, str) and 8 <= len(quote) <= 400 and isinstance(reason, str) and 10 <= len(reason) <= 400
                and type(attention.get('same_decision', False)) is bool
                and (scope == 'support' or scope == 'abuse' and attention['kind'] == 'security')
                and any(item['role'] == 'user' and quote in item['text'] for item in scoped_context.get('messages', []))):
            checked_attention = {'kind': attention['kind'], 'quote': redact(quote), 'reason': redact(reason)}
            if attention.get('same_decision') is True:
                checked_attention['same_decision'] = True
    messages = scoped_context.get('messages', [])
    burst = list(_unanswered_messages(messages))[::-1]
    confirmation = '\n'.join(item.get('text', '') for item in burst).strip().lower()
    resolved = bool(scope == 'support' and answer.get('resolved') and not validated and not checked_attention
                    and burst and len(confirmation) <= 300 and '?' not in confirmation
                    and not re.search(
                        r'\b(?:не(?!\s+(?:нужн[оаы]?|надо|требует\w*)\b(?!\s+закрыва))|но|однако|пока|снова|как|почему|где|когда|ещ[её])\b',
                        confirmation)
                    and re.search(
                        r'\b(?:вс[её]\s+работает|заработал[оаи]?|проблема\s+решена|вопрос\s+реш[её]н|'
                        r'можно\s+закрывать|закрывайте|понял[а]?,?\s*спасибо|принял[а]?,?\s*спасибо)\b',
                        confirmation))
    return {'reply': text, 'bug': validated, 'scope': scope, 'attention': checked_attention,
            'resolved': resolved, 'memory': redact(memory)[:2500],
            'escalate': bool(answer.get('escalate', False)), 'escalate_reason': redact(str(answer.get('escalate_reason') or ''))[:400]}


def purge(conn, now, days=30):
    with tx(conn):
        conn.execute('DELETE FROM support_reports WHERE user_id IS NULL AND expires_at<?', (now,))
        # Customer history and its bounded memory survive closed tickets; diagnostic reports expire separately.
        conn.execute("DELETE FROM support_reports WHERE created_at<? AND ticket_id IN (SELECT id FROM tickets WHERE status='closed')", (now - days * 86400,))
