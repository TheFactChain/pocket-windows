"""YouProxy ISP ordering. The caller must confirm payment before create_order."""
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from urllib.error import URLError
from urllib.parse import quote as urlquote
from urllib.request import Request, urlopen

from .youproxy import API_HEADERS, COUNTRIES, ORDER_ID, SupplierError


class Rejected(SupplierError):
    """The provider explicitly rejected the operation without carrying it out."""


@dataclass(frozen=True)
class Offer:
    price: Decimal
    balance: Decimal


@dataclass(frozen=True)
class PurchaseReceipt:
    order_number: str | None
    order_id: str | None


def _body(country, days, quantity):
    if (not isinstance(country, str) or country not in COUNTRIES
            or type(days) is not int or days not in (7, 30)
            or type(quantity) is not int or not 1 <= quantity <= 50):
        raise SupplierError('Укажи поддерживаемую страну ISP, срок 7 или 30 дней и количество от 1 до 50.')
    return {'proxyType': 'ISP', 'country': country, 'quantity': quantity,
            'rentPeriodDays': days, 'goal': 'other'}


def _call(key, endpoint, body, request, failure):
    if not isinstance(key, str) or not key.strip():
        raise SupplierError('Сначала подключи ключ YouProxy на сервере.')
    url = 'https://youproxy.io/client/api/v1/%s/%s' % (urlquote(key, safe=''), endpoint)
    req = Request(url, data=None if body is None else json.dumps(body).encode('utf-8'),
                  headers={**API_HEADERS, 'Content-Type': 'application/json'})
    try:
        # An order may already exist after a timeout: never retry this request here.
        with request(req, timeout=15) as response:
            result = json.load(response, parse_float=Decimal)
        if isinstance(result, dict) and result.get('success') is False:
            error = result.get('error')
            code = error.get('code') if isinstance(error, dict) else None
            if type(code) is int and code in (1, 2, 4, 5, 6, 7, 9, 10, 11, 13, 14, 16, 19, 23, 24, 28, 29):
                raise Rejected(failure)
        if (not isinstance(result, dict) or result.get('success') is not True
                or result.get('error') is not None or result.get('warnings') not in (None, [])
                or result.get('proxyType', 'ISP') != 'ISP'):
            raise ValueError('invalid response')
        return result
    except Rejected:
        raise
    except (URLError, TimeoutError, OSError, HTTPException, ValueError, TypeError, KeyError):
        raise SupplierError(failure) from None


def available_countries(key, request=urlopen) -> set[str]:
    failure = 'Не удалось проверить доступные страны ISP в YouProxy.'
    result = _call(key, 'country?proxyType=ISP', None, request, failure)
    countries = result.get('countries')
    if (not isinstance(countries, list)
            or any(not isinstance(row, dict) or not isinstance(row.get('alpha3code'), str)
                   or len(row['alpha3code']) != 3 or not row['alpha3code'].isascii()
                   or not row['alpha3code'].isalpha() or not row['alpha3code'].isupper()
                   for row in countries)):
        raise SupplierError(failure)
    return {row['alpha3code'] for row in countries if row['alpha3code'] in COUNTRIES}


def quote(key, country, days, quantity, request=urlopen) -> Decimal:
    failure = 'YouProxy не подтвердил стоимость ISP в USD без предупреждений.'
    result = _call(key, 'calculate/order', _body(country, days, quantity), request, failure)
    price = result.get('price')
    if result.get('currency') != 'USD' or type(price) not in (int, Decimal):
        raise SupplierError(failure)
    try:
        amount = Decimal(price)
        if not amount.is_finite() or amount <= 0:
            raise ValueError('invalid price')
    except (InvalidOperation, ValueError):
        raise SupplierError(failure) from None
    return amount


def _amount(value, failure, *, positive=False):
    if type(value) not in (int, Decimal):
        raise SupplierError(failure)
    amount = Decimal(value)
    if not amount.is_finite() or amount < 0 or (positive and amount == 0):
        raise SupplierError(failure)
    return amount


def _offer(result, failure):
    if result.get('currency') != 'USD':
        raise SupplierError(failure)
    return Offer(_amount(result.get('price'), failure, positive=True),
                 _amount(result.get('balance'), failure))


def purchase_quote(key, country, days, quantity, request=urlopen):
    failure = 'YouProxy не подтвердил стоимость и баланс в USD.'
    return _offer(_call(key, 'calculate/order', _body(country, days, quantity), request, failure), failure)


def balance(key, request=urlopen):
    failure = 'YouProxy не подтвердил баланс в USD.'
    result = _call(key, 'balance', None, request, failure)
    if result.get('currencyCode') != 'USD':
        raise SupplierError(failure)
    return _amount(result.get('balance'), failure)


def _extend_body(ip_ids, days):
    if (not isinstance(ip_ids, (list, tuple)) or not 1 <= len(ip_ids) <= 50
            or any(not isinstance(item, str) or not ORDER_ID.fullmatch(item) for item in ip_ids)
            or len(set(ip_ids)) != len(ip_ids) or type(days) is not int or days not in (7, 30)):
        raise SupplierError('Укажи адреса и срок продления прокси.')
    return {'proxyType': 'ISP', 'ipAddressIds': list(ip_ids), 'rentPeriodDays': days}


def extend_quote(key, ip_ids, days, request=urlopen):
    failure = 'YouProxy не подтвердил стоимость продления в USD.'
    result = _call(key, 'calculate/extend', _extend_body(ip_ids, days), request, failure)
    return _offer(result, failure)


def extend(key, ip_ids, days, request=urlopen):
    failure = 'Результат продления YouProxy не подтверждён. Не повторяй запрос автоматически.'
    body = _extend_body(ip_ids, days)
    result = _call(key, 'extend', body, request, failure)
    if (result.get('ipAddressIds') != body['ipAddressIds']
            or result.get('rentPeriodDays') != days or result.get('proxyType') != 'ISP'):
        raise SupplierError(failure)


def place_order(key, country, days, quantity, request=urlopen):
    failure = ('Результат заказа ISP в YouProxy не подтверждён. '
               'Не повторяй покупку автоматически: сначала проверь заказ у поставщика.')
    body = _body(country, days, quantity)
    body['authType'] = 'LOGIN'
    result = _call(key, 'order', body, request, failure)
    number, order_id = result.get('orderNumber'), result.get('orderId')
    if (result.get('currency') != 'USD' or not (number or order_id)
            or any(value is not None and (not isinstance(value, str) or not ORDER_ID.fullmatch(value))
                   for value in (number, order_id))):
        raise SupplierError(failure)
    return PurchaseReceipt(number, order_id)


def create_order(key, country, days, quantity, request=urlopen) -> str:
    receipt = place_order(key, country, days, quantity, request)
    return receipt.order_id or receipt.order_number

