"""Payment providers. A notification only says which payment to look at; the truth is always asked from the provider.

Antilopay: RSA-SHA256 over the exact JSON bytes, schema taken from the public SDK (github.com/phyziyx/antilopay-node).
Lava: X-Api-Key, schema taken from developers.lava.top; marked below where it was not confirmed with a real key.
PayAnyWay: MD5 with the account's integrity code, schema from docs.moneta.ru.
"""
import base64
import hashlib
import hmac
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from xml.etree import ElementTree


class ProviderError(Exception):
    """The provider did not do what was asked (network, refusal, unexpected answer)."""


class BadNotification(Exception):
    """A notification that is not from the provider: wrong signature or key."""


@dataclass
class PayState:
    status: str  # success, failed, disputed, pending
    amount_kop: int = 0
    currency: str = 'RUB'


@dataclass
class Notice:
    pid: str = None
    ext_id: str = None
    operation_id: str = None
    state: PayState = None


def kopecks(value):
    try:
        return int((Decimal(str(value)) * 100).to_integral_value())
    except (ArithmeticError, ValueError):
        raise ProviderError('Некорректная сумма: %r' % (value,)) from None


def rubles(amount_kop):
    return float(Decimal(amount_kop) / 100)


def http_json(method, url, headers, body=None, timeout=15):
    """(status, parsed JSON or None). Network failure is a ProviderError, an HTTP error status is returned."""
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read(1024 * 1024)
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read(1024 * 1024)
    except (urllib.error.URLError, OSError) as error:
        raise ProviderError('Нет связи с провайдером: %s' % error) from None
    try:
        return status, json.loads(raw.decode('utf-8')) if raw else None
    except ValueError:
        return status, None


def rsa_signer(private_pem):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key = serialization.load_pem_private_key(private_pem.encode(), password=None)
    return lambda data: base64.b64encode(key.sign(data, padding.PKCS1v15(), hashes.SHA256())).decode()


def rsa_verifier(public_pem):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key = serialization.load_pem_public_key(public_pem.encode())

    def verify(data, signature):
        try:
            key.verify(base64.b64decode(signature, validate=True), data, padding.PKCS1v15(), hashes.SHA256())
            return True
        except (InvalidSignature, ValueError):
            return False
    return verify


class Antilopay:
    name, label = 'antilopay', 'СБП и карта'
    BASE = 'https://lk.antilopay.com/api/v1'
    # Antilopay answers with the same status words in webhooks and in /payment/check.
    STATUS = {'SUCCESS': 'success', 'PENDING': 'pending', 'FAIL': 'failed', 'CANCEL': 'failed', 'EXPIRED': 'failed',
              'CHARGEBACK': 'disputed', 'REVERSED': 'disputed'}

    def __init__(self, project_id, secret_id, sign, verify, http=http_json, methods=('SBP', 'CARD_RU')):
        self.project_id, self.secret_id, self.sign, self.verify = project_id, secret_id, sign, verify
        self.http, self.methods = http, list(methods)

    def _post(self, path, payload):
        body = json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json', 'X-Apay-Secret-Id': self.secret_id,
                   'X-Apay-Sign-Version': '1', 'X-Apay-Sign': self.sign(body)}
        status, data = self.http('POST', self.BASE + path, headers, body)
        if status != 200 or not isinstance(data, dict) or data.get('code') != 0:
            raise ProviderError('Antilopay %s: HTTP %s, code %s' % (path, status, data.get('code') if isinstance(data, dict) else '-'))
        return data

    def create(self, pid, title, amount_kop, buyer, urls):
        data = self._post('/payment/create', {
            'project_identificator': self.project_id, 'amount': rubles(amount_kop), 'order_id': pid, 'currency': 'RUB',
            'product_name': title, 'product_type': 'services', 'product_quantity': 1, 'description': title,
            'success_url': urls['success'], 'fail_url': urls['fail'], 'customer': {},
            'prefer_methods': self.methods})
        if not str(data.get('payment_url')).startswith('https://'):
            raise ProviderError('Antilopay не вернул ссылку на оплату.')
        return str(data.get('payment_id') or '') or None, data['payment_url']

    def check(self, payment):
        data = self._post('/payment/check', {'project_identificator': self.project_id, 'order_id': payment['pid']})
        status = self.STATUS.get(str(data.get('status')).upper())
        if status is None:
            raise ProviderError('Antilopay: неизвестный статус %r' % data.get('status'))
        # unverified: original_amount is what we asked for, amount may already be net of the fee. Check on the first real payment.
        amount = data.get('original_amount', data.get('amount', 0))
        return PayState(status, kopecks(amount), str(data.get('currency') or 'RUB'))

    def parse(self, headers, body):
        signature = headers.get('X-Apay-Callback', '')
        if not signature or not self.verify(body, signature):
            raise BadNotification('bad signature')
        try:
            data = json.loads(body.decode('utf-8'))
            return Notice(pid=str(data['order_id']))
        except (ValueError, KeyError, TypeError):
            raise BadNotification('bad body') from None


class Lava:
    name, label = 'lava', 'Карта, Lava'
    BASE = 'https://gate.lava.top'
    STATUS = {'completed': 'success', 'success': 'success', 'paid': 'success', 'new': 'pending', 'in-progress': 'pending',
              'pending': 'pending', 'failed': 'failed', 'cancelled': 'failed', 'canceled': 'failed', 'expired': 'failed',
              'refunded': 'disputed', 'chargeback': 'disputed'}

    def __init__(self, api_key, offer_id, webhook_key, http=http_json):
        if not (api_key and offer_id and webhook_key):
            raise ValueError('Lava needs api key, offer id and webhook key.')
        self.api_key, self.offer_id, self.webhook_key, self.http = api_key, offer_id, webhook_key, http

    def _call(self, method, path, payload=None):
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = {'X-Api-Key': self.api_key, 'Accept': 'application/json'}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        status, data = self.http(method, self.BASE + path, headers, body)
        if status not in (200, 201) or not isinstance(data, dict):
            raise ProviderError('Lava %s: HTTP %s' % (path, status))
        return data

    def create(self, pid, title, amount_kop, buyer, urls):
        email = buyer.get('email')
        if not email:
            raise ProviderError('Для оплаты через Lava нужен email.')
        # unverified: field names follow developers.lava.top (offerId, currency, amount, periodicity, return urls); no real key yet.
        data = self._call('POST', '/api/v3/invoice', {
            'email': email, 'offerId': self.offer_id, 'currency': 'RUB', 'amount': rubles(amount_kop),
            'periodicity': 'ONE_TIME', 'successful_return_url': urls['success'], 'failure_return_url': urls['fail'],
            'cancel_return_url': urls['fail']})
        url = data.get('paymentUrl')
        if not data.get('id') or not str(url).startswith('https://'):
            raise ProviderError('Lava не вернул ссылку на оплату.')
        return str(data['id']), url

    def check(self, payment):
        if not payment['ext_id']:
            return PayState('pending')
        data = self._call('GET', '/api/v2/invoices/' + payment['ext_id'])
        status = self.STATUS.get(str(data.get('status')).lower())
        if status is None:
            raise ProviderError('Lava: неизвестный статус %r' % data.get('status'))
        total = data.get('amountTotal')
        if not isinstance(total, dict):
            total = {}
        return PayState(status, kopecks(total.get('amount', 0)), str(total.get('currency') or 'RUB'))

    def parse(self, headers, body):
        if not hmac.compare_digest(headers.get('X-Api-Key', '').encode(), self.webhook_key.encode()):
            raise BadNotification('bad key')
        try:
            data = json.loads(body.decode('utf-8'))
            ext_id = next(str(data[key]) for key in ('contractId', 'invoiceId', 'id') if data.get(key))
        except (ValueError, StopIteration, TypeError, AttributeError):
            raise BadNotification('bad body') from None
        return Notice(ext_id=ext_id)


class PayAnyWay:
    """PayAnyWay (MONETA.RU), the payment form assistant.htm. Schema from docs.moneta.ru (payment-request, pay-notification).

    The form is a link with an MD5 signature that includes the secret integrity code, so the code itself never leaves the server.
    The Pay URL notification is signed with the same code, so a valid signature is the proof of payment: there is no status
    request without the account's web service password, and a signed notice is verified before it is believed.
    """
    name, label = 'payanyway', 'Карта или СБП'
    FORM = 'https://www.payanyway.ru/assistant.htm'
    ack = 'SUCCESS'  # the text MONETA.RU waits for; anything else makes it repeat the notice for a day

    def __init__(self, account, code, methods='card,sbpc2b'):
        if not (account and code):
            raise ValueError('PayAnyWay needs the account number and the integrity code.')
        self.account, self.code, self.methods = str(account), code, methods

    def _sign(self, *parts):
        return hashlib.md5((''.join(parts) + self.code).encode('utf-8')).hexdigest()

    def create(self, pid, title, amount_kop, buyer, urls):
        amount = '%d.%02d' % divmod(amount_kop, 100)
        query = {'MNT_ID': self.account, 'MNT_TRANSACTION_ID': pid, 'MNT_AMOUNT': amount, 'MNT_CURRENCY_CODE': 'RUB',
                 'MNT_TEST_MODE': '0', 'MNT_DESCRIPTION': title[:150],
                 'MNT_SIGNATURE': self._sign(self.account, pid, amount, 'RUB', '', '0')}
        self._set_form_methods(query)
        return None, self.FORM + '?' + urllib.parse.urlencode(query)

    def _set_form_methods(self, query):
        query.pop('paymentSystem.unitId', None)
        query.pop('paymentSystem.limitIds', None)
        if self.methods:
            query['paymentSystem.limitIds'] = self.methods
            if ',' not in self.methods:
                query['paymentSystem.unitId'] = self.methods

    def form_methods(self, url):
        if not url or not url.startswith(self.FORM + '?'):
            return url
        query = dict(urllib.parse.parse_qsl(url.split('?', 1)[1], keep_blank_values=True))
        self._set_form_methods(query)
        return self.FORM + '?' + urllib.parse.urlencode(query)

    def parse(self, headers, body):
        """body is the form body of a POST or the query string of a GET."""
        try:
            fields = {key: values[0] for key, values in urllib.parse.parse_qs(body.decode('utf-8'), keep_blank_values=True).items()}
            account, pid, operation, amount, currency, test = (fields[key] for key in (
                'MNT_ID', 'MNT_TRANSACTION_ID', 'MNT_OPERATION_ID', 'MNT_AMOUNT', 'MNT_CURRENCY_CODE', 'MNT_TEST_MODE'))
            signature = fields['MNT_SIGNATURE'].lower()
        except (KeyError, ValueError):
            raise BadNotification('bad body') from None
        expected = self._sign(account, pid, operation, amount, currency, fields.get('MNT_SUBSCRIBER_ID', ''), test)
        if account != self.account or not hmac.compare_digest(signature.encode(), expected.encode()):
            raise BadNotification('bad signature')
        # A signed test notification must not record money or request a receipt.
        state = PayState('pending' if test != '0' else 'success', kopecks(amount), currency)
        if not operation.strip():
            raise BadNotification('missing operation number')
        return Notice(pid=pid, operation_id=operation, state=state)

    def check(self, payment):
        return PayState('pending')

    def receipt_response(self, pid, title, amount_kop, quantity, *, customer_email=None):
        from .receipt_email import normalize_receipt_email

        name = ' '.join(re.sub(r"""["'«»&$#\\/<>\x00-\x1f\x7f-\x9f]""", ' ', title).split())[:128].rstrip()
        name = name or 'Заказ FactChainStore'
        # Split a discounted total between two unit prices, preserving every kopeck.
        quantity = min(max(1, quantity), amount_kop)
        unit_price, extra = divmod(amount_kop, quantity)
        inventory = [
            {'name': name, 'price': price / 100, 'quantity': units, 'measure': 'unit',
             'pm': 'full_payment', 'po': 'service', 'vatTag': '1105'}
            for price, units in ((unit_price, quantity - extra), (unit_price + 1, extra)) if units
        ]
        root = ElementTree.Element('MNT_RESPONSE')
        fields = {
            'MNT_ID': self.account,
            'MNT_TRANSACTION_ID': pid,
            'MNT_RESULT_CODE': '200',
            'MNT_SIGNATURE': self._sign('200', self.account, pid),
        }
        for key, value in fields.items():
            ElementTree.SubElement(root, key).text = value
        attributes = ElementTree.SubElement(root, 'MNT_ATTRIBUTES')
        attribute = ElementTree.SubElement(attributes, 'ATTRIBUTE')
        ElementTree.SubElement(attribute, 'KEY').text = 'INVENTORY'
        ElementTree.SubElement(attribute, 'VALUE').text = json.dumps(inventory, ensure_ascii=False)
        email = normalize_receipt_email(customer_email)
        if email is not None:
            attribute = ElementTree.SubElement(attributes, 'ATTRIBUTE')
            ElementTree.SubElement(attribute, 'KEY').text = 'CUSTOMER'
            ElementTree.SubElement(attribute, 'VALUE').text = email
        return ElementTree.tostring(root, encoding='utf-8', xml_declaration=True)
