"""Check the purchased HTTP proxy before the address is delivered."""
import asyncio
import ipaddress
import json

import aiohttp

from . import youproxy

COUNTRY_CODES = {
    'USA': 'US', 'DEU': 'DE', 'AUT': 'AT', 'GBR': 'GB', 'BRA': 'BR',
    'HKG': 'HK', 'ISR': 'IL', 'IND': 'IN', 'ESP': 'ES', 'ITA': 'IT',
    'CAN': 'CA', 'KOR': 'KR', 'LVA': 'LV', 'NLD': 'NL', 'POL': 'PL',
    'ROU': 'RO', 'SGP': 'SG', 'THA': 'TH', 'TWN': 'TW', 'TUR': 'TR',
    'UKR': 'UA', 'FRA': 'FR', 'CZE': 'CZ', 'JPN': 'JP',
}


async def check(rows):
    """Return ok, unavailable, or mismatch without exposing connection details."""
    if not rows:
        return 'unavailable'
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            for row in rows:
                _, country, _, host, port, _, login, password = row
                address = ipaddress.IPv4Address(host)
                if not address.is_global or country not in youproxy.COUNTRIES or country not in COUNTRY_CODES:
                    return 'unavailable'
                async with session.get('https://ipinfo.io/json', proxy=f'http://{address}:{port}',
                                       proxy_auth=aiohttp.BasicAuth(login, password),
                                       allow_redirects=False) as response:
                    if response.status == 429:
                        continue  # 429 is ipinfo's own rate limit: the proxy tunnel and credentials worked
                    if response.status != 200:
                        return 'unavailable'
                    raw = await response.content.read(8193)
                    if len(raw) > 8192:
                        return 'unavailable'
                    data = json.loads(raw)
                    if not isinstance(data, dict) or not isinstance(data.get('ip'), str) or not isinstance(data.get('country'), str):
                        return 'unavailable'
                    if data['ip'] != str(address) or data['country'] != COUNTRY_CODES[country]:
                        return 'mismatch'
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, KeyError, IndexError):
        return 'unavailable'
    return 'ok'


async def _small_json(response):
    raw = await response.content.read(8193)
    data = json.loads(raw) if len(raw) <= 8192 else None
    return data if isinstance(data, dict) else {}


async def diagnose(rows):
    """Support check of delivered addresses: reachability and exit country by both reference bases, no connection details.
    status: ok (one of ipinfo or ip2location shows the ordered country, as the offer says), mismatch, unknown or unavailable."""
    timeout = aiohttp.ClientTimeout(total=8)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
        return await asyncio.gather(*(_diagnose_one(session, row) for row in rows[:3]))


async def _diagnose_one(session, row):
    _, country, _, host, port, _, login, password = row
    item = {'ordered': COUNTRY_CODES.get(country, country), 'status': 'unavailable',
            'ipinfo': None, 'ip2location': None, 'ms': None}
    try:
        address = ipaddress.IPv4Address(host)
        if not address.is_global:
            return item
        started = asyncio.get_running_loop().time()
        async with session.get('https://ipinfo.io/json', proxy=f'http://{address}:{port}',
                               proxy_auth=aiohttp.BasicAuth(login, password), allow_redirects=False) as response:
            item['ms'] = int((asyncio.get_running_loop().time() - started) * 1000)
            if response.status == 407:
                item['status'] = 'auth_failed'
                return item
            if response.status not in (200, 429):  # 429 is ipinfo's own limit: the proxy did carry the request
                return item
            data = await _small_json(response) if response.status == 200 else {}
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError):
        return item
    exit_ip = data.get('ip') if isinstance(data.get('ip'), str) else None
    item['ipinfo'] = data.get('country') if isinstance(data.get('country'), str) else None
    item['exit_matches_address'] = exit_ip == str(address) if exit_ip else None
    try:  # straight from the server: the base is about the address, not about who asks; ISP proxies exit from their own address
        async with session.get('https://api.ip2location.io/', params={'ip': exit_ip or str(address)}, allow_redirects=False) as response:
            data = await _small_json(response) if response.status == 200 else {}
        item['ip2location'] = data.get('country_code') if isinstance(data.get('country_code'), str) else None
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError):
        pass
    known = [code for code in (item['ipinfo'], item['ip2location']) if code]
    item['status'] = 'ok' if item['ordered'] in known else 'mismatch' if known else 'unknown'
    return item
