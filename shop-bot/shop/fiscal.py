"""Clean, honest fiscal service titles for PayAnyWay MNT_DESCRIPTION and INVENTORY receipts.
Keeps Telegram product titles unchanged while removing emojis, slang, and risky wording from receipts."""
import re

from . import store, youproxy

_UNSAFE = re.compile(r"""["'«»&$#\\/<>\x00-\x1f\x7f-\x9f]""")
_EMOJI = re.compile(r'[\U00010000-\U0010ffff\u2600-\u27bf\ufe0f]')

DEFAULT_RECEIPT_TITLES = {
    'proxy-isp': 'Настройка и сопровождение статического IPv4',
    'proxy': 'Настройка сетевого профиля IPv4 (30 дн.)',
    'proxy-mobile': 'Настройка мобильного сетевого профиля (30 дн.)',
    'chatgpt-plus': 'Сопровождение подключения тарифа ChatGPT Plus (1 мес.)',
    'chatgpt-go': 'Сопровождение подключения тарифа ChatGPT Go (1 мес.)',
    'perplexity-28d': 'Сопровождение подключения тарифа Perplexity Pro (28 дн.)',
    'perplexity-1m': 'Сопровождение подключения тарифа Perplexity Pro (1 мес.)',
    'grok-premium': 'Сопровождение подключения тарифа Grok Premium (1 мес.)',
    'claude-kyc': 'Консультация по проверке аккаунта Claude',
    'claude-pro': 'Сопровождение подключения тарифа Claude Pro (1 мес.)',
    'antigravity-shared': 'Настройка доступа к рабочей среде Antigravity X20 (1 мес.)',
    'antigravity-solo': 'Индивидуальная настройка доступа Antigravity X20 (1 мес.)',
    'google-ai-plus-6m': 'Сопровождение подключения тарифа Google AI Plus',
    'test-rub': 'Тестовая оплата сервиса',
}


def sanitize_title(value):
    clean = _EMOJI.sub('', str(value or ''))
    clean = _UNSAFE.sub(' ', clean)
    clean = ' '.join(clean.split())[:128].rstrip()
    return clean or 'Услуга FactChain Store'


def resolve_receipt_title(item, *, qty=1, source=''):
    sku = item['sku'] if item else ''
    explicit = (item['receipt_title'] if item and 'receipt_title' in item.keys() else '') or ''
    if explicit.strip():
        base = explicit.strip()
    elif sku == youproxy.SKU:
        plan = youproxy.plan_of(source)
        days = plan[1] if plan else youproxy.DAYS
        prefix = 'Продление статического IPv4' if store.is_renewal(source) else 'Настройка и сопровождение статического IPv4'
        base = '%s (%d дн.)' % (prefix, days)
    elif sku in DEFAULT_RECEIPT_TITLES:
        base = DEFAULT_RECEIPT_TITLES[sku]
    else:
        base = item['title'] if item and 'title' in item.keys() else ''
    return sanitize_title(base)


def order_receipt_title(conn, order):
    saved = (order['receipt_title'] if 'receipt_title' in order.keys() else '') or ''
    if saved.strip():
        return sanitize_title(saved)
    item = store.product(conn, order['sku'])
    if item is not None:
        return resolve_receipt_title(item, qty=order['qty'], source=order['source'])
    return sanitize_title(order['title'])
