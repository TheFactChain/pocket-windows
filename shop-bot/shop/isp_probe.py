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
