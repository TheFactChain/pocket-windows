"""Read ISP addresses for a supplier purchase. Each IP can be sold once."""
import datetime
import ipaddress
import json
import re
from urllib.error import URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .db import tx

SKU = 'proxy-isp'
DAYS = 30
WEEK_PRICE_KOP = 39000
PRICE_TIERS = ((1, WEEK_PRICE_KOP, 99000), (2, 35000, 89000), (3, 34000, 87000), (5, 33000, 84000), (10, 31000, 80000))
API_HEADERS = {'Accept': 'application/json', 'User-Agent': 'FactChainStore/1.0 (+https://shop.polove.ru)'}
SOURCE = re.compile(r'isp:([A-Z]{3})(?::(7|30))?\Z')
ORDER_ID = re.compile(r'[A-Za-z0-9_-]{1,80}\Z')
COUNTRIES = {
    'USA': '🇺🇸 США', 'DEU': '🇩🇪 Германия', 'AUT': '🇦🇹 Австрия', 'GBR': '🇬🇧 Великобритания',
    'BRA': '🇧🇷 Бразилия', 'HKG': '🇭🇰 Гонконг', 'ISR': '🇮🇱 Израиль', 'IND': '🇮🇳 Индия',
    'ESP': '🇪🇸 Испания', 'ITA': '🇮🇹 Италия', 'CAN': '🇨🇦 Канада', 'KOR': '🇰🇷 Южная Корея',
    'LVA': '🇱🇻 Латвия', 'NLD': '🇳🇱 Нидерланды', 'POL': '🇵🇱 Польша', 'ROU': '🇷🇴 Румыния',
    'SGP': '🇸🇬 Сингапур', 'THA': '🇹🇭 Таиланд', 'TWN': '🇹🇼 Тайвань', 'TUR': '🇹🇷 Турция',
    'UKR': '🇺🇦 Украина', 'FRA': '🇫🇷 Франция', 'CZE': '🇨🇿 Чехия', 'JPN': '🇯🇵 Япония',
}


class SupplierError(ValueError):
    """Safe for admin output. Never include upstream exception text (the URL has the key)."""


SALE_COUNTRIES = {code: label for code, label in COUNTRIES.items() if code != 'THA'}


def country_of(source):
    match = SOURCE.fullmatch(source or '')
    return match[1] if match and match[1] in COUNTRIES else None


def plan_of(source):
    match = SOURCE.fullmatch(source or '')
    return (match[1], int(match[2])) if match and match[1] in COUNTRIES and match[2] else None


def plan_price(item, days, quantity=1):
    _, week, month = next(tier for tier in reversed(PRICE_TIERS) if max(1, quantity) >= tier[0])
    return week if days == 7 else item['price_kop'] * month // PRICE_TIERS[0][2]


def savings_percent(item, days, quantity, total=None):
    regular = plan_price(item, days) * quantity
    discounted = plan_price(item, days, quantity) * quantity if total is None else total
    return max(0, (regular - discounted) * 100 // regular) if regular else 0


def _open_api_get(url, *, timeout):
    return urlopen(Request(url, headers=API_HEADERS), timeout=timeout)


def _groups(key, request):
    if not key:
        raise SupplierError('Сначала подключи ключ YouProxy на сервере.')
    query = urlencode({'proxyType': 'ISP'})
    url = 'https://youproxy.io/client/api/v1/%s/ipAddress?%s' % (quote(key, safe=''), query)
    try:
        with request(url, timeout=15) as response:
            result = json.load(response)
        if result['success'] is not True:
            raise SupplierError('YouProxy отклонил запрос. Проверь ключ и доступ API с VPS.')
        groups = result['data']['ISP']
        if not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups):
            raise ValueError('invalid order list')
        return groups
    except SupplierError:
        raise
    except (URLError, TimeoutError, OSError, ValueError, TypeError, KeyError):
        raise SupplierError('Не удалось прочитать список ISP-адресов YouProxy.') from None


def order_summary(key, request=_open_api_get):
    """A staff preview with identifiers and quantities, without addresses or credentials."""
    return [(group['orderId'], len(group['ipAddresses'])) for group in _groups(key, request)
            if isinstance(group.get('orderId'), str) and ORDER_ID.fullmatch(group['orderId'])
            and isinstance(group.get('ipAddresses'), list) and group['ipAddresses']]


def parse_group(group):
    """Validate an ISP group and return its usable connection records."""
    try:
        if (not isinstance(group, dict) or not isinstance(group.get('orderId'), str)
                or not ORDER_ID.fullmatch(group['orderId']) or not isinstance(group.get('ipAddresses'), list)):
            raise ValueError('invalid group')
        rows = []
        for item in group['ipAddresses']:
            if item['orderId'] != group['orderId']:
                raise SupplierError('Ответ YouProxy содержит IP из другого заказа.')
            code = item['country']
            stamp = datetime.datetime.fromisoformat(item['dateEnd'])
            auth = item['authInfo']
            login, password, vendor_id = auth['login'], auth['password'], item['ipAddressId']
            ports = (int(item['httpsPort']), int(item['socks5Port']))
            if (code not in COUNTRIES or stamp.tzinfo is None or not isinstance(vendor_id, str) or len(vendor_id) > 80 or not vendor_id
                    or not all(isinstance(v, str) and 0 < len(v) <= 256 for v in (login, password))
                    or not all(1 <= port <= 65535 for port in ports)):
                raise SupplierError('Страна, срок или данные подключения в ответе YouProxy не поддерживаются.')
            rows.append((vendor_id, code, int(stamp.timestamp()), str(ipaddress.IPv4Address(item['ipAddressIp'])),
                         *ports, login, password))
    except SupplierError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError):
        raise SupplierError('Не удалось прочитать список ISP-адресов YouProxy.') from None
    if not rows or len({row[0] for row in rows}) != len(rows):
        raise SupplierError('В списке ISP не найден однозначный заказ с таким orderId.')
    return rows


def address_dates(group):
    """Read both provider timestamps for every IP, retaining subsecond start times."""
    try:
        rows = parse_group(group)
        dates = {}
        for item in group['ipAddresses']:
            start = datetime.datetime.fromisoformat(item['dateStart'])
            end = datetime.datetime.fromisoformat(item['dateEnd'])
            if start.tzinfo is None or end.tzinfo is None or end <= start:
                raise ValueError('invalid rental dates')
            dates[item['ipAddressId']] = (start.timestamp(), int(end.timestamp()))
        if len(dates) != len(rows):
            raise ValueError('duplicate address')
        return dates
    except SupplierError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError):
        raise SupplierError('Не удалось проверить сроки ISP в ответе YouProxy.') from None


def read_groups(key, request=_open_api_get):
    """Read a complete, unambiguous snapshot for serialised supplier orders."""
    groups = _groups(key, request)
    seen_groups, seen_addresses = set(), set()
    for group in groups:
        group_id = group.get('orderId')
        if (not isinstance(group_id, str) or not ORDER_ID.fullmatch(group_id)
                or group_id in seen_groups or not isinstance(group.get('ipAddresses'), list)):
            raise SupplierError('Не удалось однозначно прочитать список заказов YouProxy.')
        seen_groups.add(group_id)
        if group['ipAddresses']:
            ids = set(address_dates(group))
            if ids & seen_addresses:
                raise SupplierError('YouProxy вернул повторяющиеся адреса в разных заказах.')
            seen_addresses.update(ids)
    return groups


def fetch_order(key, order_id, request=_open_api_get):
    """Read one exact supplier order and never return addresses from an ambiguous response."""
    if not isinstance(order_id, str) or not ORDER_ID.fullmatch(order_id):
        raise SupplierError('Укажи orderId из списка IP в YouProxy.')
    groups = _groups(key, request)
    matches = [group for group in groups if order_id in (group.get('orderId'), group.get('orderNumber'))]
    if len(matches) != 1:
        raise SupplierError('В списке ISP не найден однозначный заказ с таким orderId.')
    return parse_group(matches[0])


def import_order(conn, rows, now):
    """Only new IPs go on sale. Re-import never reassigns a sold or reserved address."""
    with tx(conn):
        added = 0
        for vendor_id, country, ends, host, http, socks, login, password in rows:
            current = conn.execute('SELECT vendor_id, country, host FROM isp_stock WHERE vendor_id=? OR host=?',
                                   (vendor_id, host)).fetchall()
            if current:
                if len(current) != 1 or tuple(current[0]) != (vendor_id, country, host):
                    raise SupplierError('Один из IP уже числится на складе с другими данными. Проверь заказ в YouProxy.')
                conn.execute('UPDATE isp_stock SET ends_at=?, http_port=?, socks_port=?, login=?, password=? WHERE vendor_id=?',
                             (ends, http, socks, login, password, vendor_id))
            else:
                if ends < now + (DAYS + 1) * 86400:
                    raise SupplierError('Для нового IP нужно минимум 31 день до конца аренды.')
                conn.execute('INSERT INTO isp_stock(vendor_id,country,ends_at,host,http_port,socks_port,login,password) '
                             'VALUES (?,?,?,?,?,?,?,?)', (vendor_id, country, ends, host, http, socks, login, password))
                added += 1
        return added


FREE = """s.proxy_id IS NULL AND (
    s.order_id IS NULL OR NOT EXISTS (
        SELECT 1 FROM orders o WHERE o.id=s.order_id
        AND (o.status IN ('paid','taken','review','disputed') OR (o.status='pending' AND o.expires_at>?))
    )
)"""


def inventory(conn, now):
    """Sell stock that can cover 30 days plus the 24-hour payment window."""
    return {row['country']: row['qty'] for row in conn.execute(
        'SELECT s.country, COUNT(*) AS qty FROM isp_stock s WHERE s.ends_at>=? AND ' + FREE + ' GROUP BY s.country',
        (now + (DAYS + 1) * 86400, now))}


def reserve(conn, order_id, country, qty, now, min_end):
    """Called inside the order transaction. Existing assignments always win."""
    conn.execute('UPDATE isp_stock SET order_id=NULL WHERE order_id=? AND proxy_id IS NULL AND ends_at<?', (order_id, min_end))
    rows = conn.execute('SELECT vendor_id FROM isp_stock WHERE order_id=? AND proxy_id IS NULL', (order_id,)).fetchall()
    if len(rows) >= qty:
        return True
    need = qty - len(rows)
    free = conn.execute('SELECT s.vendor_id FROM isp_stock s WHERE s.country=? AND s.ends_at>=? AND ' + FREE
                        + ' AND s.order_id IS NOT ? ORDER BY s.ends_at, s.vendor_id LIMIT ?',
                        (country, min_end, now, order_id, need)).fetchall()
    if len(free) != need:
        return False
    conn.executemany('UPDATE isp_stock SET order_id=? WHERE vendor_id=?', [(order_id, row['vendor_id']) for row in free])
    return True


def access(conn, proxy_id):
    return conn.execute('SELECT * FROM isp_stock WHERE proxy_id=?', (proxy_id,)).fetchone()


def profile(address, protocol):
    return (json.dumps({
        'schema': 1, 'name': 'Резидентский прокси, %s' % COUNTRIES[address['country']], 'protocol': protocol,
        'host': address['host'], 'port': address['http_port' if protocol == 'http' else 'socks_port'],
        'credentials': {'username': address['login'], 'password': address['password']},
    }, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
