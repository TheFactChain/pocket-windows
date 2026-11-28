import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import isp_probe

ROW = ('sample', 'USA', 1, '8.8.8.8', 8080, 1080, 'user', 'password')


class Response:
    status = 200

    def __init__(self, value):
        self.content = self
        self.value = value

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def read(self, limit):
        return self.value[:limit]


class Session:
    def __init__(self, response, **kwargs):
        assert kwargs['trust_env'] is False
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def get(self, url, **kwargs):
        assert url == 'https://ipinfo.io/json'
        assert kwargs['allow_redirects'] is False
        assert kwargs['proxy_auth'].login == 'user'
        return Response(self.response)


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def run_probe(self, value, row=ROW):
        with patch.object(isp_probe.aiohttp, 'ClientSession', side_effect=lambda **kw: Session(value, **kw)):
            return await isp_probe.check([row])

    async def test_verified_exit_address_and_country(self):
        self.assertEqual('ok', await self.run_probe(json.dumps({'ip': '8.8.8.8', 'country': 'US'}).encode()))

    async def test_ipinfo_rate_limit_429_does_not_block_delivery(self):
        class RateLimited(Response):
            status = 429
        class RateSession(Session):
            def get(self, url, **kwargs):
                return RateLimited(b'rate limit')
        with patch.object(isp_probe.aiohttp, 'ClientSession', side_effect=lambda **kw: RateSession(b'', **kw)):
            self.assertEqual('ok', await isp_probe.check([ROW]))

    async def test_mismatch_and_invalid_data_do_not_pass(self):
        self.assertEqual('mismatch', await self.run_probe(b'{"ip":"8.8.8.8","country":"DE"}'))
        self.assertEqual('mismatch', await self.run_probe(b'{"ip":"1.1.1.1","country":"US"}'))
        self.assertEqual('unavailable', await self.run_probe(b'{}'))
        self.assertEqual('unavailable', await self.run_probe(b'x' * 8193))
        self.assertEqual('unavailable', await self.run_probe(b'{}', ROW[:3] + ('127.0.0.1',) + ROW[4:]))

    def test_every_supported_country_has_a_mapping(self):
        self.assertEqual(set(isp_probe.youproxy.COUNTRIES), set(isp_probe.COUNTRY_CODES))
