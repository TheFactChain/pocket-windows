"""Glue between providers and the store: a notification or a periodic check ends in store.apply_result."""
import hashlib
import hmac

from . import fiscal, store, youproxy
from .providers import BadNotification, ProviderError

FRESH = 3600


def link_key(token):
    """Key of the payment links, derived from the bot token so that there is no second secret to keep."""
    return hashlib.sha256(b'pay-link:' + token.encode()).digest()


def pay_sig(key, sku, user_id, source='', qty=1):
    payload = '%s:%d' % (sku, user_id)
    if sku == 'claude-pro':
        payload += ':20261113'  # older buttons do not show the current terms and price
    if sku == youproxy.SKU and (youproxy.country_of(source) or store.is_renewal(source)):
        payload += ':%s:%d' % (source, qty)
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()[:24]


def checkout(conn, provider, user_id, sku, source, now, urls, qty=1, *, renewal_quote=None, acceptance=None, receipt_context=None):
    """A buyer pressed the buy button: the order and the payment are made now and the payment page address is returned.
    None when the product or the buyer is unknown. ProviderError when the gateway refused (the attempt is closed)."""
    if conn.execute('SELECT 1 FROM users WHERE id=?', (user_id,)).fetchone() is None:
        return None
    order = store.create_order(conn, user_id, sku, source, now, qty=qty, renewal_quote=renewal_quote,
                               acceptance=acceptance, receipt_context=receipt_context)
    if order is None or (sku == 'test-rub' and order['amount_kop'] != 100):
        return None
    reuse = sku in (youproxy.SKU, 'test-rub') or acceptance is not None
    attempt = store.new_payment(conn, order['id'], provider.name, now, reuse=reuse, receipt_context=receipt_context)
    if attempt is None:
        return None
    pid, old_url = attempt if reuse else (attempt, None)
    if pid is None:
        return provider.form_methods(old_url) if provider.name == 'payanyway' else old_url
    buyer = dict(conn.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone())
    try:
        ext_id, url = provider.create(pid, fiscal.order_receipt_title(conn, order), order['amount_kop'], buyer, urls)
    except ProviderError as error:
        store.fail_payment(conn, pid, str(error), now)
        raise
    store.attach_payment(conn, pid, ext_id, url)
    return url


def settle(conn, provider, payment, now):
    """Ask the provider what happened to this payment and record it."""
    state = provider.check(payment)
    return store.apply_result(conn, payment['pid'], state.status, state.amount_kop, state.currency, now)


def notification(conn, providers, name, headers, body, now):
    """Outcome for a verified notification, None when it names a payment we do not know.

    BadNotification (wrong signature or key) is raised so that the web layer answers 403.
    ProviderError means the provider could not be asked; the web layer answers 503 so that it sends the notice again.
    """
    provider = providers[name]
    notice = provider.parse(headers, body)
    payment = store.find_payment(conn, name, pid=notice.pid, ext_id=notice.ext_id)
    if payment is None:
        store.log(conn, None, 'notice-unknown', {'provider': name, 'pid': notice.pid, 'ext_id': notice.ext_id}, now)
        return None
    if notice.state is not None:
        state = notice.state
        return store.apply_result(conn, payment['pid'], state.status, state.amount_kop, state.currency, now,
                                  operation_id=notice.operation_id)
    return settle(conn, provider, payment, now)


def reconcile(conn, providers, now, deep=False):
    """Check unsettled payments; the notice may have been lost. Old ones are checked only on a deep pass."""
    outcomes = []
    for payment in store.open_payments(conn, now):
        provider = providers.get(payment['provider'])
        if provider is None or (not deep and now - payment['created_at'] > FRESH):
            continue
        try:
            outcomes.append(settle(conn, provider, payment, now))
        except Exception as error:  # one bad answer must not stop the checks of the other payments
            store.log(conn, payment['order_id'], 'check-failed', {'pid': payment['pid'], 'error': str(error)[:200]}, now)
    return [item for item in outcomes if item.kind not in ('pending', 'already', 'unknown')]


__all__ = ['settle', 'notification', 'reconcile', 'BadNotification', 'ProviderError']
