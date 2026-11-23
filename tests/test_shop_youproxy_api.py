import io
import json
import sys
import unittest
from decimal import Decimal
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import youproxy, youproxy_api
from shop.youproxy import SupplierError


class YouProxyApiTests(unittest.TestCase):
    def response(self, result):
        return Mock(return_value=io.BytesIO(json.dumps(result).encode()))

    def price_response(self, **changes):
        return {'success': True, 'proxyType': 'ISP', 'price': 2.37,
                'currency': 'USD', 'error': None, 'warnings': None, **changes}

    def order_response(self, **changes):
        return {'success': True, 'proxyType': 'ISP', 'orderNumber': 'NUMBER-112233',
                'currency': 'USD', 'error': None, **changes}

    def test_offer_and_balance_require_explicit_exact_usd_values(self):
        request = self.response(self.price_response(balance=5.10))
        offer = youproxy_api.purchase_quote('key', 'USA', 7, 2, request)
        self.assertEqual((offer.price, offer.balance), (Decimal('2.37'), Decimal('5.1')))
        with self.assertRaises(SupplierError):
            youproxy_api.purchase_quote('key', 'USA', 7, 2, self.response(self.price_response()))
        self.assertEqual(youproxy_api.balance('key', self.response(
            {'success': True, 'balance': 4.50, 'currencyCode': 'USD', 'error': None})), Decimal('4.5'))
        with self.assertRaises(SupplierError):
            youproxy_api.balance('key', self.response(
                {'success': True, 'balance': 4, 'currencyCode': 'EUR', 'error': None}))

    def test_purchase_receipt_preserves_both_supplier_identifiers(self):
        receipt = youproxy_api.place_order('key', 'USA', 7, 1,
            self.response(self.order_response(orderNumber='PD-123', orderId='group123')))
        self.assertEqual((receipt.order_number, receipt.order_id), ('PD-123', 'group123'))

    def test_extend_quote_and_mutation_use_exact_addresses_once(self):
        response = self.response(self.price_response(balance=5))
        offer = youproxy_api.extend_quote('key', ['ip123'], 30, response)
        self.assertEqual(offer.price, Decimal('2.37'))
        self.assertEqual(json.loads(response.call_args.args[0].data),
                         {'proxyType': 'ISP', 'ipAddressIds': ['ip123'], 'rentPeriodDays': 30})
        sent = self.response({'success': True, 'proxyType': 'ISP', 'error': None,
                              'ipAddressIds': ['ip123'], 'rentPeriodDays': 30})
        self.assertIsNone(youproxy_api.extend('key', ['ip123'], 30, sent))
        self.assertTrue(sent.call_args.args[0].full_url.endswith('/extend'))
        self.assertEqual(sent.call_count, 1)
        for bad in ([], ['ip123', 'ip123'], ['bad/id']):
            req = Mock()
            with self.subTest(bad=bad), self.assertRaises(SupplierError):
                youproxy_api.extend('key', bad, 30, req)
            req.assert_not_called()

    def test_explicit_rejection_is_distinct_from_ambiguous_result(self):
        rejected = self.response({'success': False, 'error': {'code': 16, 'message': 'balance'}})
        with self.assertRaises(youproxy_api.Rejected):
            youproxy_api.extend('key', ['ip123'], 30, rejected)
        for result in ({'success': False}, {'success': True}, {'success': False, 'error': 'bad'}):
            with self.subTest(result=result), self.assertRaises(SupplierError) as caught:
                youproxy_api.extend('key', ['ip123'], 30, self.response(result))
            self.assertNotIsInstance(caught.exception, youproxy_api.Rejected)

    def test_snapshot_detects_bad_groups_and_parses_dates(self):
        group = {'orderId': 'group1', 'ipAddresses': [{'orderId': 'group1', 'ipAddressId': 'ip1',
            'country': 'USA', 'dateStart': '2026-11-22T10:00:00+00:00',
            'dateEnd': '2026-11-29T10:00:00+00:00', 'ipAddressIp': '203.0.113.4',
            'authInfo': {'login': 'login', 'password': 'password'}, 'httpsPort': '80', 'socks5Port': '1080'}]}
        self.assertEqual(youproxy.parse_group(group)[0][:2], ('ip1', 'USA'))
        start, end = youproxy.address_dates(group)['ip1']
        self.assertEqual(end - start, 7 * 86400)
        def get(groups):
            return self.response({'success': True, 'data': {'ISP': groups}})
        self.assertEqual(youproxy.read_groups('key', get([group])), [group])
        for groups in ([group, group], [{'orderId': 'bad', 'ipAddresses': 'bad'}]):
            with self.subTest(groups=groups), self.assertRaises(SupplierError):
                youproxy.read_groups('key', get(groups))

    def test_available_known_countries_and_get_request(self):
        request = self.response({'success': True, 'countries': [
            {'alpha3code': 'USA'}, {'alpha3code': 'DEU'}, {'alpha3code': 'EGY'}, {'alpha3code': 'USA'}]})
        self.assertEqual(youproxy_api.available_countries('test/key', request), {'USA', 'DEU'})
        req = request.call_args.args[0]
        self.assertEqual(req.full_url, 'https://youproxy.io/client/api/v1/test%2Fkey/country?proxyType=ISP')
        self.assertEqual(req.get_method(), 'GET')
        self.assertEqual(req.get_header('User-agent'), 'FactChainStore/1.0 (+https://shop.polove.ru)')
        self.assertIsNone(req.data)
        request.assert_called_once_with(req, timeout=15)

    def test_country_errors_are_safe(self):
        for result in ({'success': False, 'error': 'private-key'}, [],
                       {'success': True}, {'success': True, 'countries': 'USA'},
                       {'success': True, 'countries': [{'alpha3code': None}]},
                       {'success': True, 'countries': [{'alpha3code': 'usa'}]}):
            with self.subTest(result=result), self.assertRaises(SupplierError) as caught:
                youproxy_api.available_countries('private-key', self.response(result))
            self.assertNotIn('private-key', str(caught.exception))

    def test_quote_is_exact_decimal_and_sends_documented_body(self):
        request = self.response(self.price_response())
        self.assertEqual(youproxy_api.quote('test-key', 'USA', 7, 50, request), Decimal('2.37'))
        req = request.call_args.args[0]
        self.assertEqual(req.full_url, 'https://youproxy.io/client/api/v1/test-key/calculate/order')
        self.assertEqual(req.get_method(), 'POST')
        self.assertEqual(req.get_header('Content-type'), 'application/json')
        self.assertEqual(json.loads(req.data), {'proxyType': 'ISP', 'country': 'USA',
                                              'quantity': 50, 'rentPeriodDays': 7, 'goal': 'other'})
        request.assert_called_once_with(req, timeout=15)

    def test_quote_rejects_warnings_currency_failure_and_bad_prices(self):
        changes = [{'warnings': [{'message': 'private-key', 'code': 16}]}, {'currency': 'EUR'},
                   {'success': False}, {'success': 1}, {'error': {'message': 'private-key'}},
                   {'price': None}, {'price': True}, {'price': '2.37'}, {'price': 0},
                   {'price': -1}, {'price': float('nan')}, {'price': float('inf')},
                   {'proxyType': 'IPv4'}]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(SupplierError) as caught:
                youproxy_api.quote('private-key', 'USA', 30, 1, self.response(self.price_response(**change)))
            self.assertNotIn('private-key', str(caught.exception))

    def test_empty_warnings_are_allowed(self):
        self.assertEqual(youproxy_api.quote('key', 'DEU', 30, 1,
                         self.response(self.price_response(price=2, warnings=[]))), Decimal(2))

    def test_invalid_inputs_do_not_reach_http(self):
        for call in (youproxy_api.quote, youproxy_api.create_order):
            for args in [('XXX', 30, 1), ('usa', 30, 1), (None, 30, 1), ([], 30, 1),
                         ('USA', 1, 1), ('USA', 7.0, 1), ('USA', True, 1), ('USA', '30', 1),
                         ('USA', 30, 0), ('USA', 30, 51), ('USA', 30, True), ('USA', 30, 1.0)]:
                request = Mock()
                with self.subTest(call=call.__name__, args=args), self.assertRaises(SupplierError):
                    call('key', *args, request=request)
                request.assert_not_called()
        for key in ('', None, ' ', 17):
            request = Mock()
            with self.subTest(key=key), self.assertRaises(SupplierError):
                youproxy_api.available_countries(key, request)
            request.assert_not_called()

    def test_order_uses_the_exact_address_group_id_when_the_supplier_returns_it(self):
        request = self.response(self.order_response(orderId='internal-group-id'))
        self.assertEqual(youproxy_api.create_order('key', 'SGP', 7, 1, request), 'internal-group-id')
        self.assertEqual(request.call_count, 1)

    def test_order_returns_number_and_requests_login_auth_once(self):
        request = self.response(self.order_response())
        self.assertEqual(youproxy_api.create_order('key', 'DEU', 30, 1, request), 'NUMBER-112233')
        req = request.call_args.args[0]
        self.assertEqual(req.full_url, 'https://youproxy.io/client/api/v1/key/order')
        self.assertEqual(req.get_method(), 'POST')
        self.assertEqual(json.loads(req.data), {'proxyType': 'ISP', 'country': 'DEU',
                         'quantity': 1, 'rentPeriodDays': 30, 'goal': 'other', 'authType': 'LOGIN'})
        request.assert_called_once_with(req, timeout=15)

    def test_uncertain_order_is_never_retried_or_leaked(self):
        failures = [TimeoutError('private-key'), URLError('https://private-key'),
                    HTTPError('https://private-key', 500, 'private-key', {}, None),
                    IncompleteRead(b'private-key')]
        for failure in failures:
            request = Mock(side_effect=failure)
            with self.subTest(failure=type(failure).__name__), self.assertRaises(SupplierError) as caught:
                youproxy_api.create_order('private-key', 'USA', 7, 1, request)
            self.assertIn('Не повторяй', str(caught.exception))
            self.assertNotIn('private-key', str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)
            self.assertEqual(request.call_count, 1)

    def test_ambiguous_or_rejected_order_is_never_retried(self):
        results = [[], {}, self.order_response(success=False), self.order_response(currency='EUR'),
                   self.order_response(orderNumber=None), self.order_response(orderNumber=''),
                   self.order_response(orderNumber='https://private-key'),
                   self.order_response(orderNumber='a' * 81), self.order_response(orderNumber=123),
                   self.order_response(warnings=[{'message': 'private-key'}])]
        for result in results:
            request = self.response(result)
            with self.subTest(result=result), self.assertRaises(SupplierError) as caught:
                youproxy_api.create_order('private-key', 'USA', 30, 1, request)
            self.assertIn('Не повторяй', str(caught.exception))
            self.assertNotIn('private-key', str(caught.exception))
            self.assertEqual(request.call_count, 1)

    def test_malformed_json_and_read_failure_are_safe(self):
        for call in (youproxy_api.available_countries, youproxy_api.quote, youproxy_api.create_order):
            args = () if call is youproxy_api.available_countries else ('USA', 30, 1)
            for raw in (b'private-key', b'\xff'):
                request = Mock(return_value=io.BytesIO(raw))
                with self.subTest(call=call.__name__, raw=raw), self.assertRaises(SupplierError) as caught:
                    call('private-key', *args, request=request)
                self.assertNotIn('private-key', str(caught.exception))
                self.assertEqual(request.call_count, 1)
            response = io.BytesIO()
            response.read = Mock(side_effect=OSError('private-key'))
            request = Mock(return_value=response)
            with self.subTest(call=call.__name__), self.assertRaises(SupplierError) as caught:
                call('private-key', *args, request=request)
            self.assertNotIn('private-key', str(caught.exception))
            self.assertEqual(request.call_count, 1)

if __name__ == '__main__':
    unittest.main()
