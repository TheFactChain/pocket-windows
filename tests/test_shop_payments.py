import hashlib
import json
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, providers, service, store  # noqa: E402

NOW = 2_000_000


def fake_sign(data):
    return 'sig:' + data.decode('utf-8')[:8]


def fake_verify(data, signature):
    return signature == 'good'


class FakeHttp:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, method, url, headers, body=None, timeout=15):
        self.calls.append((method, url, headers, body))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


class ShopCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        store.save_product(self.conn, 'proxy', 'Proxy', 90000, NOW)
        self.order = store.create_order(self.conn, 7, 'proxy', '', NOW)

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def payment(self, provider, ext_id=None):
        pid = store.new_payment(self.conn, self.order['id'], provider, NOW)
        if ext_id:
            store.attach_payment(self.conn, pid, ext_id, 'https://pay/x')
        return store.find_payment(self.conn, provider, pid=pid)


class AntilopayTests(ShopCase):
    def make(self, *answers):
        self.http = FakeHttp(*answers)
        return providers.Antilopay('proj', 'secret', fake_sign, fake_verify, http=self.http)

    def test_create_signs_the_exact_body_and_returns_the_link(self):
        provider = self.make((200, {'code': 0, 'payment_id': 'A1', 'payment_url': 'https://pay/a1'}))
        ext_id, url = provider.create('abc-1', 'Proxy', 90000, {}, {'success': 's', 'fail': 'f'})
        self.assertEqual((ext_id, url), ('A1', 'https://pay/a1'))
        _method, target, headers, body = self.http.calls[0]
        self.assertTrue(target.endswith('/payment/create'))
        self.assertEqual(headers['X-Apay-Sign'], fake_sign(body))
        payload = json.loads(body)
        self.assertEqual((payload['order_id'], payload['amount'], payload['project_identificator']), ('abc-1', 900.0, 'proj'))

    def test_api_error_code_is_a_provider_error(self):
        provider = self.make((200, {'code': 5, 'message': 'no'}))
        with self.assertRaises(providers.ProviderError):
            provider.create('abc-1', 'Proxy', 90000, {}, {'success': 's', 'fail': 'f'})

    def test_notification_with_wrong_signature_is_rejected_before_anything_happens(self):
        provider = self.make((200, {}))
        pay = self.payment('antilopay')
        with self.assertRaises(providers.BadNotification):
            service.notification(self.conn, {'antilopay': provider}, 'antilopay', {'X-Apay-Callback': 'evil'},
                                 json.dumps({'order_id': pay['pid'], 'status': 'SUCCESS'}).encode(), NOW)
        self.assertEqual(store.order(self.conn, self.order['id'])['status'], store.PENDING)
        self.assertEqual(self.http.calls, [])

    def test_notification_is_not_trusted_for_the_result(self):
        # The notice claims success, the provider says pending: nothing is paid.
        pay = self.payment('antilopay')
        provider = self.make((200, {'code': 0, 'status': 'PENDING', 'original_amount': 900, 'currency': 'RUB'}))
        outcome = service.notification(self.conn, {'antilopay': provider}, 'antilopay', {'X-Apay-Callback': 'good'},
                                       json.dumps({'order_id': pay['pid'], 'status': 'SUCCESS'}).encode(), NOW)
        self.assertEqual(outcome.kind, 'pending')
        self.assertEqual(store.order(self.conn, self.order['id'])['status'], store.PENDING)

    def test_verified_success_pays_the_order_and_a_repeat_is_harmless(self):
        pay = self.payment('antilopay')
        provider = self.make((200, {'code': 0, 'status': 'SUCCESS', 'original_amount': 900.0, 'currency': 'RUB'}))
        body = json.dumps({'order_id': pay['pid']}).encode()
        first = service.notification(self.conn, {'antilopay': provider}, 'antilopay', {'X-Apay-Callback': 'good'}, body, NOW)
        again = service.notification(self.conn, {'antilopay': provider}, 'antilopay', {'X-Apay-Callback': 'good'}, body, NOW + 1)
        self.assertEqual((first.kind, again.kind), ('paid', 'already'))

    def test_unknown_payment_in_a_valid_notice_is_logged_and_ignored(self):
        provider = self.make((200, {}))
        outcome = service.notification(self.conn, {'antilopay': provider}, 'antilopay', {'X-Apay-Callback': 'good'},
                                       json.dumps({'order_id': 'nope-1'}).encode(), NOW)
        self.assertIsNone(outcome)

    def test_unknown_status_is_an_error_not_a_guess(self):
        pay = self.payment('antilopay')
        provider = self.make((200, {'code': 0, 'status': 'WEIRD'}))
        with self.assertRaises(providers.ProviderError):
            provider.check(pay)

    def test_empty_amount_is_a_provider_error_not_a_crash(self):
        pay = self.payment('antilopay')
        provider = self.make((200, {'code': 0, 'status': 'SUCCESS', 'original_amount': None, 'currency': 'RUB'}))
        with self.assertRaises(providers.ProviderError):
            provider.check(pay)

    def test_payment_url_must_be_https(self):
        provider = self.make((200, {'code': 0, 'payment_id': 'A1', 'payment_url': 'http://pay/a1'}))
        with self.assertRaises(providers.ProviderError):
            provider.create('abc-1', 'Proxy', 90000, {}, {'success': 's', 'fail': 'f'})

    def test_missing_provider_payment_id_is_stored_as_null(self):
        provider = self.make((200, {'code': 0, 'payment_url': 'https://pay/a1'}))
        self.assertIsNone(provider.create('abc-1', 'Proxy', 90000, {}, {'success': 's', 'fail': 'f'})[0])

    def test_kopecks_are_exact(self):
        self.assertEqual(providers.kopecks(2100.0), 210000)
        self.assertEqual(providers.kopecks('19.99'), 1999)
        self.assertEqual(providers.kopecks(0.1 + 0.2), 30)


class LavaTests(ShopCase):
    def make(self, *answers):
        self.http = FakeHttp(*answers)
        return providers.Lava('key', 'offer', 'hook', http=self.http)

    def test_create_needs_an_email(self):
        with self.assertRaises(providers.ProviderError):
            self.make((200, {})).create('abc-1', 'Proxy', 90000, {}, {'success': 's', 'fail': 'f'})

    def test_create_sends_key_and_offer(self):
        provider = self.make((201, {'id': 'inv1', 'paymentUrl': 'https://lava/pay'}))
        ext_id, url = provider.create('abc-1', 'Proxy', 90000, {'email': 'a@b.c'}, {'success': 's', 'fail': 'f'})
        self.assertEqual((ext_id, url), ('inv1', 'https://lava/pay'))
        _m, _u, headers, body = self.http.calls[0]
        self.assertEqual(headers['X-Api-Key'], 'key')
        self.assertEqual(json.loads(body)['offerId'], 'offer')

    def test_webhook_key_is_required_and_compared_safely(self):
        provider = self.make((200, {}))
        with self.assertRaises(providers.BadNotification):
            provider.parse({'X-Api-Key': 'wrong'}, b'{"contractId":"inv1"}')
        with self.assertRaises(providers.BadNotification):
            provider.parse({}, b'{"contractId":"inv1"}')
        with self.assertRaises(providers.BadNotification):
            provider.parse({'X-Api-Key': 'пароль'}, b'{"contractId":"inv1"}')
        self.assertEqual(provider.parse({'X-Api-Key': 'hook'}, b'{"contractId":"inv1"}').ext_id, 'inv1')

    def test_empty_keys_are_refused_at_start(self):
        with self.assertRaises(ValueError):
            providers.Lava('key', 'offer', '')

    def test_completed_invoice_pays_the_order(self):
        pay = self.payment('lava', 'inv1')
        provider = self.make((200, {'status': 'completed', 'amountTotal': {'amount': 900, 'currency': 'RUB'}}))
        outcome = service.notification(self.conn, {'lava': provider}, 'lava', {'X-Api-Key': 'hook'}, b'{"contractId":"inv1"}', NOW)
        self.assertEqual(outcome.kind, 'paid')
        self.assertEqual(outcome.payment['pid'], pay['pid'])


class PayAnyWayTests(ShopCase):
    CODE = 'secret-code'

    def make(self):
        return providers.PayAnyWay('42152249', self.CODE)

    def notice(self, pid, amount='900.00', test='0', operation='555', account='42152249', subscriber='', code=None):
        parts = (account, pid, operation, amount, 'RUB', subscriber, test)
        signature = hashlib.md5((''.join(parts) + (code or self.CODE)).encode()).hexdigest()
        return urllib.parse.urlencode({'MNT_ID': account, 'MNT_TRANSACTION_ID': pid, 'MNT_OPERATION_ID': operation, 'MNT_AMOUNT': amount,
                                       'MNT_CURRENCY_CODE': 'RUB', 'MNT_SUBSCRIBER_ID': subscriber, 'MNT_TEST_MODE': test,
                                       'MNT_SIGNATURE': signature}).encode()

    def test_the_form_link_is_signed_and_never_contains_the_code(self):
        ext_id, url = self.make().create('abc-1', 'Proxy', 90000, {}, {})
        parts = urllib.parse.urlparse(url)
        query = {key: values[0] for key, values in urllib.parse.parse_qs(parts.query).items()}
        self.assertEqual((ext_id, parts.scheme, parts.netloc, parts.path), (None, 'https', 'www.payanyway.ru', '/assistant.htm'))
        self.assertEqual((query['MNT_ID'], query['MNT_TRANSACTION_ID'], query['MNT_AMOUNT'], query['MNT_TEST_MODE']), ('42152249', 'abc-1', '900.00', '0'))
        self.assertEqual(query['paymentSystem.limitIds'], 'card,sbpc2b')
        self.assertNotIn('paymentSystem.unitId', query)
        self.assertEqual(query['MNT_SIGNATURE'], hashlib.md5(('42152249abc-1900.00RUB' + '' + '0' + self.CODE).encode()).hexdigest())
        self.assertNotIn(self.CODE, url)

    def test_an_existing_sbp_invoice_keeps_its_signature_and_offers_card(self):
        _, old_url = providers.PayAnyWay('42152249', self.CODE, 'sbpc2b').create('abc-1', 'Proxy', 90000, {}, {})
        old_query = urllib.parse.parse_qs(urllib.parse.urlsplit(old_url).query)
        new_query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.make().form_methods(old_url)).query)
        self.assertEqual(new_query['MNT_SIGNATURE'], old_query['MNT_SIGNATURE'])
        self.assertEqual(new_query['MNT_TRANSACTION_ID'], old_query['MNT_TRANSACTION_ID'])
        self.assertEqual(new_query['paymentSystem.limitIds'], ['card,sbpc2b'])
        self.assertNotIn('paymentSystem.unitId', new_query)

    def test_amounts_keep_two_decimals_for_the_signature(self):
        _, url = self.make().create('abc-1', 'x', 55050, {}, {})
        self.assertIn('MNT_AMOUNT=550.50', url)
        _, url = self.make().create('abc-1', 'x', 55000, {}, {})
        self.assertIn('MNT_AMOUNT=550.00', url)

    def test_a_signed_notice_pays_the_order_and_a_repeat_is_harmless(self):
        pay = self.payment('payanyway')
        provider = self.make()
        body = self.notice(pay['pid'])
        first = service.notification(self.conn, {'payanyway': provider}, 'payanyway', {}, body, NOW)
        again = service.notification(self.conn, {'payanyway': provider}, 'payanyway', {}, body, NOW + 1)
        self.assertEqual((first.kind, again.kind), ('paid', 'already'))
        self.assertEqual(store.order(self.conn, self.order['id'])['status'], store.PAID)

    def test_a_get_query_string_works_like_a_post_body(self):
        pay = self.payment('payanyway')
        outcome = service.notification(self.conn, {'payanyway': self.make()}, 'payanyway', {}, self.notice(pay['pid']), NOW)
        self.assertEqual(outcome.kind, 'paid')

    def test_a_wrong_code_a_wrong_account_or_missing_fields_are_rejected_and_nothing_is_paid(self):
        pay = self.payment('payanyway')
        provider = self.make()
        for body in (self.notice(pay['pid'], code='other'), self.notice(pay['pid'], account='999'), b'MNT_ID=42152249', b'', b'\xff'):
            with self.assertRaises(providers.BadNotification):
                provider.parse({}, body)
        self.assertEqual(store.order(self.conn, self.order['id'])['status'], store.PENDING)

    def test_a_changed_amount_invalidates_the_signature(self):
        pay = self.payment('payanyway')
        body = self.notice(pay['pid']).replace(b'900.00', b'1.00')
        with self.assertRaises(providers.BadNotification):
            self.make().parse({}, body)

    def test_the_wrong_amount_goes_to_review_not_to_paid(self):
        pay = self.payment('payanyway')
        outcome = service.notification(self.conn, {'payanyway': self.make()}, 'payanyway', {}, self.notice(pay['pid'], amount='100.00'), NOW)
        self.assertEqual(outcome.kind, 'review')

    def test_a_test_payment_is_never_money(self):
        pay = self.payment('payanyway')
        outcome = service.notification(self.conn, {'payanyway': self.make()}, 'payanyway', {}, self.notice(pay['pid'], test='1'), NOW)
        self.assertEqual(outcome.kind, 'pending')
        self.assertEqual(store.order(self.conn, self.order['id'])['status'], store.PENDING)

    def test_the_manual_check_without_a_notice_just_says_pending(self):
        pay = self.payment('payanyway')
        self.assertEqual(self.make().check(pay).status, 'pending')

    def test_the_provider_needs_its_account_and_code(self):
        for args in (('', 'code'), ('42152249', '')):
            with self.assertRaises(ValueError):
                providers.PayAnyWay(*args)

    def test_moneta_waits_for_the_word_success(self):
        self.assertEqual(self.make().ack, 'SUCCESS')


class ReconcileTests(ShopCase):
    def test_lost_notice_is_recovered_by_the_periodic_check(self):
        pay = self.payment('lava', 'inv1')
        http = FakeHttp((200, {'status': 'completed', 'amountTotal': {'amount': 900, 'currency': 'RUB'}}))
        lava = providers.Lava('key', 'offer', 'hook', http=http)
        done = service.reconcile(self.conn, {'lava': lava}, NOW + 60)
        self.assertEqual([item.kind for item in done], ['paid'])
        self.assertEqual(store.order(self.conn, self.order['id'])['status'], store.PAID)
        self.assertEqual(pay['pid'], done[0].payment['pid'])

    def test_provider_outage_does_not_stop_the_other_payments(self):
        self.payment('lava', 'inv1')
        down = FakeHttp((503, None))
        lava = providers.Lava('key', 'offer', 'hook', http=down)
        self.assertEqual(service.reconcile(self.conn, {'lava': lava}, NOW + 60), [])
        self.assertEqual(store.order(self.conn, self.order['id'])['status'], store.PENDING)
        kinds = [row['kind'] for row in self.conn.execute('SELECT kind FROM events')]
        self.assertIn('check-failed', kinds)

    def test_old_payment_is_checked_only_on_a_deep_pass(self):
        self.payment('lava', 'inv1')
        http = FakeHttp((200, {'status': 'completed', 'amountTotal': {'amount': 900, 'currency': 'RUB'}}))
        lava = providers.Lava('key', 'offer', 'hook', http=http)
        later = NOW + 2 * service.FRESH
        self.assertEqual(service.reconcile(self.conn, {'lava': lava}, later), [])
        self.assertEqual(http.calls, [])
        self.assertEqual(len(service.reconcile(self.conn, {'lava': lava}, later, deep=True)), 1)

    def test_unexpected_error_in_one_payment_does_not_stop_the_rest(self):
        first = self.payment('lava', 'inv1')
        other = store.create_order(self.conn, 7, 'proxy', 'x', NOW + 1) or self.order
        second_pid = store.new_payment(self.conn, other['id'], 'antilopay', NOW + 1) if other['id'] != self.order['id'] else None

        class Poison:
            name = 'lava'

            def check(self, payment):
                raise ArithmeticError('boom')

        class Good:
            name = 'antilopay'

            def check(self, payment):
                return providers.PayState('success', 90000, 'RUB')

        if second_pid is None:  # the double-tap rule returned the same order: use a second user
            store.upsert_user(self.conn, 8, 'b', 'B', NOW)
            other = store.create_order(self.conn, 8, 'proxy', 'x', NOW + 1)
            second_pid = store.new_payment(self.conn, other['id'], 'antilopay', NOW + 1)
        done = service.reconcile(self.conn, {'lava': Poison(), 'antilopay': Good()}, NOW + 60)
        self.assertEqual([item.kind for item in done], ['paid'])
        self.assertEqual(first['pid'].split('-')[0], self.order['id'])
        self.assertIn('check-failed', [row['kind'] for row in self.conn.execute('SELECT kind FROM events')])

    def test_a_provider_that_is_not_configured_is_skipped(self):
        self.payment('lava', 'inv1')
        self.assertEqual(service.reconcile(self.conn, {}, NOW + 60), [])


if __name__ == '__main__':
    unittest.main()
