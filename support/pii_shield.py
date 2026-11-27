"""PII firewall for support AI: strips personal data, images, and stable IDs before upstream LLM calls."""
import re
import uuid

SAFE_IPS = {'127.0.0.1', '0.0.0.0', '192.168.234.4', '8.8.8.8', '1.1.1.1'}
SKIP_KEYS = {'type', 'role', 'name', 'call_id', 'status', 'sku', 'scope', 'purpose', 'model', 'state', 'country', 'source'}

_OS_USER = re.compile(r'(?i)([a-z]:\\Users\\|/(?:home|Users)/)[^\\/\s"\']+')
_HOST = re.compile(r'\b(?:DESKTOP|LAPTOP|WIN)-[A-Z0-9]{4,}\b')
_EMAIL = re.compile(r'[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}')
_TG = re.compile(r'(?:https?://)?t\.me/[A-Za-z0-9_/+?=-]+|(?<![\w.+-])@[A-Za-z][A-Za-z0-9_]{3,}')
_ACCOUNT = re.compile(r'\b(?:408|407|409|423|301|302)\d{17}\b')
_CARD_CANDIDATE = re.compile(r'(?<!\d)(?:\d[ -]?){13,19}(?!\d)')
_PHONE_RU = re.compile(r'(?<![0-9a-zA-Z])(?:\+7|8|7)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}\b')
_PHONE_INTL = re.compile(r'(?<![0-9a-zA-Z])\+\d[\d\s()-]{8,16}\d\b')
_SNILS = re.compile(r'\b\d{3}-\d{3}-\d{3}[\s-]\d{2}\b')
_PASSPORT = re.compile(r'\b\d{2}\s?\d{2}\s+\d{6}\b')
_IPV4 = re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b')
_MAC = re.compile(r'\b(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}\b')


def _luhn_ok(digits):
    if not 13 <= len(digits) <= 19 or not digits.isdigit():
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _mask_card(match):
    raw = match.group(0)
    digits = re.sub(r'\D', '', raw)
    return '[CARD]' if _luhn_ok(digits) else raw


def _mask_ip(match):
    ip = match.group(0)
    if ip in SAFE_IPS:
        return ip
    parts = ip.split('.')
    if any(int(p) > 255 for p in parts):
        return ip
    return '[IP_ADDR]'


def scrub_text(text, known_pii=()):
    if not isinstance(text, str) or not text:
        return text
    out = text
    literals = sorted({str(x).strip() for x in (known_pii or ()) if isinstance(x, str) and len(x.strip()) >= 3},
                      key=len, reverse=True)
    for lit in literals:
        out = re.compile(re.escape(lit), re.I).sub('[USER_DATA]', out)
    out = _OS_USER.sub(r'\1[OS_USER]', out)
    out = _HOST.sub('[HOST]', out)
    out = _EMAIL.sub('[EMAIL]', out)
    out = _TG.sub('[TG_HANDLE]', out)
    out = _ACCOUNT.sub('[ACCOUNT]', out)
    out = _CARD_CANDIDATE.sub(_mask_card, out)
    out = _PHONE_RU.sub('[PHONE]', out)
    out = _PHONE_INTL.sub('[PHONE]', out)
    out = _SNILS.sub('[DOC_ID]', out)
    out = _PASSPORT.sub('[DOC_ID]', out)
    out = _IPV4.sub(_mask_ip, out)
    out = _MAC.sub('[MAC]', out)
    return out


def scrub_json(value, known_pii=()):
    if isinstance(value, str):
        return scrub_text(value, known_pii)
    if isinstance(value, list):
        return [scrub_json(item, known_pii) for item in value]
    if isinstance(value, dict):
        return {k: (v if k in SKIP_KEYS else scrub_json(v, known_pii)) for k, v in value.items()}
    return value


def strip_upstream_images(items):
    """Remove any input_image / image_url content items before calling an external LLM."""
    removed = 0

    def walk(node):
        nonlocal removed
        if isinstance(node, list):
            out = []
            for item in node:
                if isinstance(item, dict) and item.get('type') in ('input_image', 'image_url'):
                    removed += 1
                    out.append({'type': 'input_text',
                                'text': '[изображение скрыто на сервере РФ по 152-ФЗ; передай вопрос человеку]'})
                else:
                    out.append(walk(item))
            return out
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items() if k != 'image_url'}
        return node

    return walk(items), removed


def pseudonymize_context(context, known_pii=()):
    """Replace stable order/report/proxy/agent identifiers with ephemeral tokens and scrub PII."""
    vault = {}
    rev = {}

    def tok(prefix, real):
        if real is None or real == '':
            return real
        key = (prefix, str(real))
        if key not in rev:
            token = '%s-%d' % (prefix, sum(1 for k in rev if k[0] == prefix) + 1)
            rev[key] = token
            vault[token] = str(real)
        return rev[key]

    clean = scrub_json(context, known_pii)
    if isinstance(clean, dict):
        if isinstance(clean.get('agent'), dict) and clean['agent'].get('id'):
            clean['agent'] = dict(clean['agent'], id=str(uuid.uuid4()))
        for order in clean.get('orders') or ():
            if isinstance(order, dict) and order.get('id'):
                order['id'] = tok('ORD', order['id'])
        if isinstance(clean.get('support_order'), dict) and clean['support_order'].get('id'):
            clean['support_order']['id'] = tok('ORD', clean['support_order']['id'])
        if isinstance(clean.get('isp_queue'), dict) and clean['isp_queue'].get('order_id'):
            clean['isp_queue']['order_id'] = tok('ORD', clean['isp_queue']['order_id'])
        for px in clean.get('user_proxies') or ():
            if isinstance(px, dict):
                if px.get('id') is not None:
                    px['id'] = tok('PRX', px['id'])
                px.pop('label', None)
        for rep in clean.get('reports') or ():
            if isinstance(rep, dict) and rep.get('report_id'):
                rep['report_id'] = tok('REP', rep['report_id'])
        if vault:
            # Also replace real order/report IDs that may appear inside messages/history.
            literals = sorted(((real, token) for (_, real), token in rev.items() if len(real) >= 6),
                              key=lambda pair: len(pair[0]), reverse=True)
            if literals:
                def sub_ids(node):
                    if isinstance(node, str):
                        s = node
                        for real, token in literals:
                            s = s.replace(real, token)
                        return s
                    if isinstance(node, list):
                        return [sub_ids(x) for x in node]
                    if isinstance(node, dict):
                        return {k: sub_ids(v) for k, v in node.items()}
                    return node
                clean = sub_ids(clean)
    return clean, vault


def detokenize_text(text, vault):
    if not isinstance(text, str) or not vault:
        return text
    out = text
    for token in sorted(vault, key=len, reverse=True):
        if token.startswith(('ORD-', 'REP-')):
            out = out.replace(token, vault[token])
    return out
