"""Signed, short-lived acceptance for the online checkout."""
import hashlib
import hmac
import json
import re
import secrets
from pathlib import Path
from urllib.parse import urlencode

from . import seed, store
from .texts import docs_line

SITE = Path(__file__).resolve().parents[1] / 'site'
DOCUMENTS = ('offer', 'refund', 'terms', 'privacy')
FIELDS = ('sku', 'title', 'price_kop', 'period', 'description', 'steps', 'notes', 'delivery', 'bulk_prices')
TTL = 900


def card_hash(item):
    return hashlib.sha256(json.dumps([item[field] for field in FIELDS], ensure_ascii=False).encode()).hexdigest()


def versions():
    return {slug + '_version': hashlib.sha256((SITE / slug / 'index.html').read_bytes()).hexdigest()
            for slug in DOCUMENTS}


def revision():
    """One digest of the four published documents, with their versions as JSON; None if the site files are missing."""
    try:
        docs = versions()
    except OSError:
        return None
    encoded = json.dumps(docs, sort_keys=True)
    return hashlib.sha256(encoded.encode()).hexdigest(), encoded


def _signature(key, user, item, source, quantity, docs, timestamp, nonce, amount, receipt_context=None):
    payload = ['checkout-terms', user, card_hash(item), source, quantity, docs, timestamp, nonce, amount]
    if receipt_context is not None:
        payload.extend(('telegram', receipt_context))
    encoded = json.dumps(payload).encode()
    return hmac.new(key, encoded, hashlib.sha256).hexdigest()


def issue(key, user, item, source, quantity, docs, now, amount, receipt_context=None):
    nonce = secrets.token_hex(16)
    return '%d.%s.%s' % (now, nonce, _signature(key, user, item, source, quantity, docs, now, nonce, amount, receipt_context))


def verify(key, user, item, source, quantity, docs, token, now, amount, receipt_context=None):
    if not isinstance(token, str) or not re.fullmatch(r'[0-9]{1,12}\.[a-f0-9]{32}\.[a-f0-9]{64}', token):
        return None
    timestamp, nonce, signature = token.split('.')
    timestamp = int(timestamp)
    if not 0 <= now - timestamp <= TTL or not hmac.compare_digest(
        signature, _signature(key, user, item, source, quantity, docs, timestamp, nonce, amount, receipt_context)
    ):
        return None
    return {**docs, 'telegram_id': user, 'accepted_at': now, 'card_text_hash': card_hash(item), 'nonce': nonce,
            'channel': 'telegram-pay-button' if receipt_context is not None else 'signed-checkout-link',
            'amount_kop': amount}


def quote(conn, item, user_id, source, qty, now):
    sku = item['sku']
    if sku not in seed.PROXY_KINDS and not store.bulk_prices(item):
        qty = 1
    targets = None
    if sku in seed.PROXY_KINDS and store.is_renewal(source):
        targets = store.renewal_targets(conn, user_id, sku, source)
        if not targets:
            return None
        qty = len(targets)
    return qty, store.quote(conn, user_id, sku, qty, now, targets, source=source, reuse_pending=True)['to_pay']


def telegram_link(conn, key, item, user_id, source, qty, now):
    from .service import pay_sig

    details = quote(conn, item, user_id, source, qty, now)
    if details is None:
        return None
    qty, amount = details
    sku = item['sku']
    try:
        docs = versions()
    except OSError:
        return None
    pending_id, email = store.checkout_receipt(conn, user_id, sku, source, now, qty)
    token = issue(key, user_id, item, source, qty, docs, now, amount, (pending_id, email))
    query = urlencode({'s': source, 'q': qty, 'a': token, 'n': '0' if pending_id else '1'})
    return '%s/pocket-shop/v1/pay/%s/%d/%s?%s' % (seed.SITE, sku, user_id, pay_sig(key, sku, user_id, source, qty), query)


def disclosure():
    short = (('Оферта', seed.DOCS[0][1]), ('Соглашение', seed.DOCS[1][1]),
             ('Данные', seed.DOCS[2][1]), ('Возврат', seed.DOCS[3][1]))
    return 'Условия заказа: ' + ' | '.join('<a href="%s">%s</a>' % (url, name) for name, url in short)
