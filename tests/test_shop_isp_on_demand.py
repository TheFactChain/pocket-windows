import asyncio
import json
import sys
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, seed, service, store, tickets, youproxy
from test_shop_bot import CFG_SBP, HAVE, FakeBot, FakeGateway, Target, buttons

if HAVE:
    from aiohttp.test_utils import TestClient, TestServer
    from shop import bot as botmod, checkout_terms, web, youproxy_api

NOW = 4_000_000
DAY = 86400


class IspOnDemandTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(':memory:')
        self.addCleanup(self.conn.close)
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.upsert_user(self.conn, 1, None, '', NOW)
        store.upsert_user(self.conn, 2, None, '', NOW)

    def address(self, country='USA', position=1, days=7):
        return ('vendor-' + str(position), country, NOW + days * DAY,
                '203.0.113.' + str(position), 8000, 8001, 'user', 'test')

    def test_a_paid_week_can_be_ordered_without_prior_stock_once(self):
        opt = store.create_order(self.conn, 1, 'proxy-isp', 'isp:USA:7', NOW, qty=2)
        self.assertIsNotNone(opt)
        self.assertEqual((opt['amount_kop'], opt['qty']), (70000, 2))
        self.assertEqual(youproxy.inventory(self.conn, NOW), {})
        self.assertFalse(store.claim_isp_purchase(self.conn, opt['id'], NOW))
        store.force_paid(self.conn, opt['id'], NOW)
        self.assertTrue(store.claim_isp_purchase(self.conn, opt['id'], NOW))
        self.assertFalse(store.claim_isp_purchase(self.conn, opt['id'], NOW + 1))
        self.assertTrue(store.bind_isp_purchase(self.conn, opt['id'], 'ORDER-42'))
        delivered = store.deliver_isp(self.conn, opt['id'], NOW + 5, [self.address(), self.address(position=2)])
        self.assertEqual(delivered['status'], store.DELIVERED)
        self.assertEqual([p['ends_at'] for p in store.user_proxies(self.conn, 1)], [NOW + 7 * DAY] * 2)
        self.assertFalse(store.user_proxies(self.conn, 2))
        self.assertIsNone(store.deliver_isp(self.conn, opt['id'], NOW + 6, [self.address(), self.address(position=2)]))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox WHERE kind='isp_ready'").fetchone()[0], 1)

    def test_volume_price_matches_new_orders_and_preserves_a_pending_invoice(self):
        for term, qty, total in ((7, 1, 39000), (7, 2, 70000), (7, 3, 102000), (7, 5, 165000), (7, 10, 310000),
                                 (30, 1, 99000), (30, 2, 178000), (30, 3, 261000), (30, 5, 420000), (30, 10, 800000)):
            source = 'isp:USA:%d' % term
            quote = store.quote(self.conn, 1, 'proxy-isp', qty, NOW, source=source)
            self.assertEqual(quote['to_pay'], total)
            order = store.create_order(self.conn, 1, 'proxy-isp', source, NOW, qty=qty)
            self.assertEqual(order['amount_kop'], total)
        store.run(self.conn, "UPDATE orders SET amount_kop=117000 WHERE qty=3 AND source='isp:USA:7'")
        pending = store.quote(self.conn, 1, 'proxy-isp', 3, NOW, source='isp:USA:7')
        self.assertEqual(pending['to_pay'], 117000)
        self.assertEqual(store.create_order(self.conn, 1, 'proxy-isp', 'isp:USA:7', NOW, qty=3)['amount_kop'], 117000)

    def test_unbound_or_wrong_country_or_quantity_cannot_be_delivered(self):
        opt = store.create_order(self.conn, 1, 'proxy-isp', 'isp:DEU:7', NOW)
        self.assertIsNotNone(opt)
        store.force_paid(self.conn, opt['id'], NOW)
        store.claim_isp_purchase(self.conn, opt['id'], NOW)
        self.assertIsNone(store.deliver_isp(self.conn, opt['id'], NOW, [self.address('DEU')]))
        self.assertTrue(store.bind_isp_purchase(self.conn, opt['id'], 'ORDER-43'))
        self.assertIsNone(store.deliver_isp(self.conn, opt['id'], NOW, [self.address()]))
        self.assertIsNone(store.deliver_isp(self.conn, opt['id'], NOW, [self.address('DEU'), self.address('DEU', 2)]))
        self.assertEqual(store.order(self.conn, opt['id'])['status'], store.PAID)
        self.assertFalse(store.user_proxies(self.conn, 1))

    def test_thirty_days_and_a_week_are_distinct_paid_offers(self):
        weekly = store.create_order(self.conn, 1, 'proxy-isp', 'isp:USA:7', NOW)
        monthly = store.create_order(self.conn, 1, 'proxy-isp', 'isp:USA:30', NOW)
        self.assertIsNotNone(weekly)
        self.assertIsNotNone(monthly)
        self.assertNotEqual(weekly['id'], monthly['id'])
        self.assertEqual((weekly['amount_kop'], monthly['amount_kop']), (39000, 99000))
        key = service.link_key('mock')
        sig = service.pay_sig(key, 'proxy-isp', 1, 'isp:USA:7')
        self.assertNotEqual(sig, service.pay_sig(key, 'proxy-isp', 1, 'isp:USA:30'))
        self.assertIsNone(store.create_order(self.conn, 1, 'proxy-isp', 'isp:USA:3', NOW))




@unittest.skipUnless(HAVE, 'aiogram is not installed')
class IspCheckoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = db.connect(':memory:')
        self.addCleanup(self.conn.close)
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.upsert_user(self.conn, 7, None, '', NOW)
        self.shop = botmod.Shop(FakeBot(), self.conn, {'fake': object()},
                               dict(CFG_SBP, youproxy_api_key='mock', token='mock'))
        self.shop.now = lambda: NOW
        tickets.kv_set(self.conn, 'isp_account_exclusive', 1)

    async def test_country_and_week_controls_pass_a_signed_quantity_to_payment(self):
        catalog = Target()
        with patch.object(youproxy_api, 'available_countries', return_value={'DEU', 'USA'}):
            await self.shop.show_product(catalog, 'proxy-isp', '')
        self.assertTrue(buttons(catalog)[0][0].startswith('🇺🇸 США'))
        term = Target(data=buttons(catalog)[0][1])
        await self.shop.on_qty_number(term)
        entries = buttons(term)
        self.assertIn('390 ₽', entries[0][0])
        self.assertIn('990 ₽', entries[1][0])
        quantity = Target(data='qn:proxy-isp:2:isp:USA:7')
        await self.shop.on_qty_number(quantity)
        shown = buttons(quantity)
        self.assertEqual([title for title, _ in shown[:3]], ['−', '2 шт.', '+'])
        self.assertIn('700 ₽', shown[3][0])
        query = parse_qs(urlsplit(shown[3][1]).query)
        self.assertEqual((query['s'], query['q']), (['isp:USA:7'], ['2']))
        self.assertIn('Выгода 10%', quantity.shown[-1][0])

    async def test_picker_back_buttons_and_premium_calendar(self):
        from shop import emoji
        home = Target()
        await self.shop.show_home(home)
        menu = {cb for _, cb in buttons(home)}
        self.assertTrue({'prof', 'sup:home'}.issubset(menu))
        catalog = Target()
        await self.shop.show_catalog(catalog)
        self.assertEqual(catalog.shown[-1][1]['reply_markup'].inline_keyboard[0][0].style, 'primary')
        countries = Target(data=buttons(home)[0][1])
        with (patch.object(youproxy_api, 'available_countries', return_value={'DEU', 'USA'}),
              patch.dict(emoji.UI_ICONS, {'📅': ('1111', '📅')})):
            await self.shop.on_product(countries)
            listed = buttons(countries)
            self.assertEqual(listed[-1], ('Назад', 'home'))
            self.assertEqual(len(listed), 3)
            terms = Target(data=listed[0][1])
            await self.shop.on_qty_number(terms)
            rows = terms.shown[-1][1]['reply_markup'].inline_keyboard
            self.assertEqual([row[0].icon_custom_emoji_id for row in rows[:2]], ['1111', '1111'])
            self.assertEqual(buttons(terms)[-1], ('Назад', buttons(home)[0][1]))
            amount = Target(data=buttons(terms)[0][1])
            await self.shop.on_qty_number(amount)
            step = buttons(amount)
            self.assertEqual(step[-1], ('Назад', listed[0][1]))
            self.assertEqual(len(step), 6)
            self.assertTrue(step[4][0].endswith('Указать email для чека'))
            self.assertEqual(step[2], ('+', 'qn:proxy-isp:2:isp:USA:7|home'))
            self.assertIn('390 ₽', step[3][0])
            dressed = emoji.dress(amount.shown[-1][0])
            self.assertIn('<tg-emoji emoji-id="6032937473162614352">🎁</tg-emoji>', dressed)
            self.assertIn('700 ₽', amount.shown[-1][0])
            self.assertIn('Выгода 10%', amount.shown[-1][0])
            self.assertIn('от 390 ₽', home.shown[-1][0])
            self.assertNotIn('%', home.shown[-1][0])
            self.assertEqual(buttons(catalog)[0][0].removeprefix("🌐 "), 'ISP-прокси от 390 ₽')
            self.assertNotIn('%', countries.shown[-1][0])
            self.assertNotIn('%', terms.shown[-1][0])
            for screen in (home, catalog, countries, terms, amount):
                self.assertNotIn(chr(183), screen.shown[-1][0])
                self.assertNotIn(chr(8212), screen.shown[-1][0])
                self.assertTrue(all(chr(183) not in label for label, _ in buttons(screen)))
            self.assertIn('От 5 шт.', amount.shown[-1][0])

    async def test_the_announcement_has_no_permanent_button_in_the_main_menu(self):
        home = Target()
        await self.shop.show_home(home)
        self.assertNotIn('proxy-news', [callback for _, callback in buttons(home)])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox WHERE kind='broadcast'").fetchone()[0], 0)

    async def test_supplier_post_follows_payment_and_is_single_when_profiles_arrive_late(self):
        now = 1795300353
        self.shop.now = lambda: now
        order = store.create_order(self.conn, 7, 'proxy-isp', 'isp:SGP:7', now)
        vendor = 'different-order-id'
        old_group = {'orderId': 'already-existing', 'ipAddresses': []}
        profile = {'orderId': vendor, 'ipAddressId': 'postpaid-vendor', 'ipAddressIp': '203.0.113.8',
                   'country': 'SGP', 'dateStart': '2026-11-21T22:32:34.520+00:00',
                   'dateEnd': datetime.fromtimestamp(now + 7 * DAY + 3600, timezone.utc).isoformat(),
                   'httpsPort': '8000', 'socks5Port': '8001', 'authInfo': {'login': 'user', 'password': 'test'}}
        new_group = {'orderId': vendor, 'ipAddresses': [profile]}
        with (patch.object(youproxy_api, 'purchase_quote', return_value=youproxy_api.Offer(Decimal('1.27'), Decimal('20'))),
              patch.object(youproxy_api, 'place_order', return_value=youproxy_api.PurchaseReceipt(None, vendor)) as create,
              patch.object(youproxy_api, 'balance', return_value=Decimal('18.73')),
              patch.object(youproxy, '_groups', side_effect=[[old_group], [old_group], [old_group, new_group]]) as groups):
            await self.shop.issue_isp(order)
            create.assert_not_called()
            groups.assert_not_called()
            pid = store.new_payment(self.conn, order['id'], 'fake', now)
            outcome = store.apply_result(self.conn, pid, 'success', 39000, 'RUB', now)
            await self.shop.tell_paid(outcome.order)
            self.assertEqual(store.order(self.conn, order['id'])['status'], store.PAID)
            await self.shop.retry_isp()
            await self.shop.retry_isp()
            create.assert_called_once_with('mock', 'SGP', 7, 1)
            self.assertEqual(groups.call_count, 3)
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.DELIVERED)
        proxy = store.user_proxies(self.conn, 7)[0]
        self.assertEqual(store.isp_profile(self.conn, proxy['id'], 7, now)['vendor_id'], 'postpaid-vendor')
        self.assertIsNone(store.isp_profile(self.conn, proxy['id'], 8, now))

    async def test_ambiguous_supplier_result_never_creates_a_second_order(self):
        order = store.create_order(self.conn, 7, 'proxy-isp', 'isp:DEU:30', NOW)
        paid = store.force_paid(self.conn, order['id'], NOW)
        with (patch.object(youproxy, 'read_groups', return_value=[]),
              patch.object(youproxy_api, 'purchase_quote', return_value=youproxy_api.Offer(Decimal('2.55'), Decimal('20'))),
              patch.object(youproxy_api, 'balance', return_value=Decimal('20')),
              patch.object(youproxy_api, 'place_order', side_effect=youproxy.SupplierError('unknown')) as create):
            await self.shop.issue_isp(paid)
            await self.shop.retry_isp()
            create.assert_called_once_with('mock', 'DEU', 30, 1)
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.PAID)
        self.assertIsNone(store.isp_purchase(self.conn, order['id'])['vendor_order_id'])

    async def test_a_paid_isp_order_with_no_exact_supplier_match_alerts_support_once(self):
        order = store.create_order(self.conn, 7, 'proxy-isp', 'isp:SGP:7', NOW)
        oid = order['id']
        paid = store.force_paid(self.conn, oid, NOW)
        receipt = 'PD-1795300354214-ab'
        with (patch.object(youproxy_api, 'purchase_quote', return_value=youproxy_api.Offer(Decimal('1.27'), Decimal('20'))),
              patch.object(youproxy_api, 'place_order', return_value=youproxy_api.PurchaseReceipt(receipt, None)) as create,
              patch.object(youproxy_api, 'balance', return_value=Decimal('20')),
              patch.object(youproxy, 'read_groups', return_value=[{'orderId': 'unrelated-order', 'ipAddresses': []}])):
            await self.shop.issue_isp(paid)
            self.assertFalse(any('/ispattach' in item[1] for item in self.shop.bot.sent))
            self.shop.now = lambda: NOW + 61
            await self.shop.retry_isp()
            await self.shop.retry_isp()
            create.assert_called_once_with('mock', 'SGP', 7, 1)
        review = [item for item in self.shop.bot.sent if '/ispattach' in item[1]]
        self.assertEqual(len(review), 1)
        self.assertEqual(review[0][0], CFG_SBP['support_chat'])
        self.assertIn(receipt, review[0][1])
        self.assertEqual(store.order(self.conn, oid)['status'], store.PAID)
        self.assertFalse(store.user_proxies(self.conn, 7))


    def supplier_group(self, group_id, host, ip_id, start=NOW, days=7, end=None, country='USA'):
        return {'orderId': group_id, 'ipAddresses': [{
            'orderId': group_id, 'ipAddressId': ip_id, 'ipAddressIp': host, 'country': country,
            'dateStart': datetime.fromtimestamp(start, timezone.utc).isoformat(),
            'dateEnd': datetime.fromtimestamp(end or start + days * DAY, timezone.utc).isoformat(),
            'httpsPort': '8000', 'socks5Port': '8001', 'authInfo': {'login': 'user', 'password': 'test'},
        }]}

    def paid_order(self, user_id=7, source='isp:USA:7'):
        store.upsert_user(self.conn, user_id, None, '', NOW)
        row = store.create_order(self.conn, user_id, 'proxy-isp', source, NOW)
        pid = store.new_payment(self.conn, row['id'], 'fake', NOW)
        paid = store.apply_result(self.conn, pid, 'success', row['amount_kop'], 'RUB', NOW)
        self.assertEqual(paid.kind, 'paid')
        return paid.order, pid

    async def test_pd_orders_are_serialized_and_recovered_after_new_shop_instance(self):
        first, pid = self.paid_order()
        second, _ = self.paid_order(8)
        one = self.supplier_group('first-id', '203.0.113.11', 'first-address')
        two = self.supplier_group('second-id', '203.0.113.12', 'second-address')
        snapshot, available = [], [Decimal('20.00')]
        purchased = []

        def create(*args):
            purchased.append(args)
            available[0] -= Decimal('1.25')
            return youproxy_api.PurchaseReceipt('PD-' + str(len(purchased)), None)

        with (patch.object(youproxy, 'read_groups', side_effect=lambda key: snapshot[:]),
              patch.object(youproxy_api, 'purchase_quote',
                           side_effect=lambda *a: youproxy_api.Offer(Decimal('1.25'), available[0])),
              patch.object(youproxy_api, 'balance', side_effect=lambda key: available[0]),
              patch.object(youproxy_api, 'place_order', side_effect=create)):
            await asyncio.gather(self.shop.tell_paid(first), self.shop.tell_paid(second))
            self.assertEqual(len(purchased), 1)
            duplicate = store.apply_result(self.conn, pid, 'success', first['amount_kop'], 'RUB', NOW)
            self.assertEqual(duplicate.kind, 'already')
            self.shop = botmod.Shop(FakeBot(), self.conn, {'fake': object()},
                                   dict(CFG_SBP, youproxy_api_key='mock', token='mock'))
            self.shop.now = lambda: NOW
            snapshot.append(one)
            await self.shop.retry_isp()
            self.assertEqual(len(purchased), 2)
            snapshot.append(two)
            await self.shop.retry_isp()
        self.assertEqual(store.order(self.conn, first['id'])['status'], store.DELIVERED)
        self.assertEqual(store.order(self.conn, second['id'])['status'], store.DELIVERED)
        for uid, addr in ((7, 'first-address'), (8, 'second-address')):
            proxies = store.user_proxies(self.conn, uid)
            self.assertEqual(len(proxies), 1)
            self.assertEqual(store.isp_profile(self.conn, proxies[0]['id'], uid, NOW)['vendor_id'], addr)

    async def test_pd_delivery_requires_one_new_group_and_exact_spend(self):
        order, _ = self.paid_order()
        snapshot = []
        a = self.supplier_group('candidate', '203.0.113.21', 'one')
        b = self.supplier_group('unrelated', '203.0.113.22', 'two')
        with (patch.object(youproxy, 'read_groups', side_effect=lambda key: snapshot[:]),
              patch.object(youproxy_api, 'purchase_quote', return_value=youproxy_api.Offer(Decimal('1.25'), Decimal('20'))),
              patch.object(youproxy_api, 'balance', side_effect=[Decimal('20'), Decimal('18'), Decimal('18.75')]),
              patch.object(youproxy_api, 'place_order', return_value=youproxy_api.PurchaseReceipt('PD-1', None)) as create):
            await self.shop.issue_isp(order)
            snapshot.append(a)
            await self.shop.retry_isp()
            snapshot.append(b)
            await self.shop.retry_isp()
            self.assertTrue(create.called)
        self.assertEqual(store.order(self.conn, order['id'])['status'], store.PAID)
        self.assertFalse(store.user_proxies(self.conn, 7))

    async def test_renew_only_the_paid_ip_and_keep_the_original_happ_order(self):
        first = self.deliver_week()
        batch, _ = self.paid_order()
        store.claim_isp_purchase(self.conn, batch['id'], NOW)
        store.bind_isp_purchase(self.conn, batch['id'], 'second-group')
        second_row = ('second-ip', 'USA', NOW + 7 * DAY, '203.0.113.12', 8000, 8001, 'user', 'test')
        store.deliver_isp(self.conn, batch['id'], NOW, [second_row])
        end = NOW + 37 * DAY
        before = [self.supplier_group('week-credentials', '203.0.113.15', 'week-vendor-ip'),
                  self.supplier_group('second-group', '203.0.113.12', 'second-ip')]
        after = [self.supplier_group('week-credentials', '203.0.113.15', 'week-vendor-ip', end=end), before[1]]
        before[0]['ipAddresses'][0]['authInfo'] = {'login': 'trial_user', 'password': 'example-pass'}
        after[0]['ipAddresses'][0]['authInfo'] = before[0]['ipAddresses'][0]['authInfo']
        renewal, _ = self.paid_order(source='renew:' + str(first['id']))
        self.assertEqual(store.proxy(self.conn, first['id'])['status'], 'renewing')
        with (patch.object(youproxy, 'read_groups', side_effect=[before, after]),
              patch.object(youproxy_api, 'extend_quote', return_value=youproxy_api.Offer(Decimal('3.50'), Decimal('20'))),
              patch.object(youproxy_api, 'balance', return_value=Decimal('16.50')),
              patch.object(youproxy_api, 'extend', side_effect=youproxy.SupplierError('timeout')) as extend,
              patch.object(youproxy_api, 'place_order') as create):
            await self.shop.issue_isp(renewal)
            await self.shop.retry_isp()
            extend.assert_called_once_with('mock', ('week-vendor-ip',), 30)
            create.assert_not_called()
        self.assertEqual(store.order(self.conn, renewal['id'])['status'], store.DELIVERED)
        self.assertEqual(store.proxy(self.conn, first['id'])['ends_at'], end)
        profile = store.isp_profiles_for_order(self.conn, first['order_id'], 7, NOW + 8 * DAY)[0]
        self.assertEqual(profile['ends_at'], end)
        self.assertEqual(store.isp_profiles_for_order(self.conn, batch['id'], 7, NOW)[0]['ends_at'], NOW + 7 * DAY)


    async def test_refund_during_extension_keeps_supplier_date_and_old_entitlement(self):
        proxy = self.deliver_week()
        renewal, _ = self.paid_order(source='renew:' + str(proxy['id']))
        before = self.supplier_group('week-credentials', '203.0.113.15', 'week-vendor-ip')
        after = self.supplier_group('week-credentials', '203.0.113.15', 'week-vendor-ip', end=NOW + 37 * DAY)

        def extend(*_):
            store.refund(self.conn, renewal['id'], NOW + 1)
            raise youproxy.SupplierError('network')

        with (patch.object(youproxy, 'read_groups', side_effect=[[before], [after]]),
              patch.object(youproxy_api, 'extend_quote', return_value=youproxy_api.Offer(Decimal('3'), Decimal('20'))),
              patch.object(youproxy_api, 'balance', return_value=Decimal('17')),
              patch.object(youproxy_api, 'extend', side_effect=extend) as mutate):
            await self.shop.issue_isp(renewal)
            await self.shop.retry_isp()
        mutate.assert_called_once()
        self.assertIsNone(store.active_isp_request(self.conn))
        self.assertEqual(store.order(self.conn, renewal['id'])['status'], store.REFUNDED)
        self.assertEqual(store.proxy(self.conn, proxy['id'])['ends_at'], NOW + 7 * DAY)
        self.assertEqual(youproxy.access(self.conn, proxy['id'])['ends_at'], NOW + 37 * DAY)
        self.assertFalse(any('Прокси продлён' in text for _, text, _ in self.shop.bot.sent))

    async def test_invoice_quotes_exact_owned_address_and_rejects_changed_source(self):
        proxy = self.deliver_week()
        source = 'renew:' + str(proxy['id'])
        gateway = FakeGateway()
        key = service.link_key('mock')
        app = web.make_app(self.conn, {'fake': gateway}, AsyncMock(), key,
                           member_check=AsyncMock(return_value=True), youproxy_key='mock')
        sig = service.pay_sig(key, 'proxy-isp', 7, source)
        url = '/pocket-shop/v1/pay/proxy-isp/7/' + sig + '?s='
        item = store.product(self.conn, 'proxy-isp')
        direct = urlsplit(checkout_terms.telegram_link(self.conn, key, item, 7, source, 1, int(time.time())))
        link = direct.path + '?' + direct.query
        async with TestClient(TestServer(app)) as client:
            with patch.object(youproxy_api, 'extend_quote', side_effect=youproxy.SupplierError('no quote')) as quote:
                self.assertEqual((await client.get(url + 'renew:999')).status, 403)
                quote.assert_not_called()
                self.assertEqual((await client.get(link, allow_redirects=False)).status, 503)
                quote.assert_called_once_with('mock', ('week-vendor-ip',), 30)
            with patch.object(youproxy_api, 'extend_quote',
                              return_value=youproxy_api.Offer(Decimal('3'), Decimal('20'))) as quote:
                response = await client.get(link, allow_redirects=False)
                self.assertEqual(response.status, 302)
                quote.assert_called_once_with('mock', ('week-vendor-ip',), 30)
        orders = [row for row in store.user_orders(self.conn, 7) if row['source'] == source]
        self.assertEqual(len(orders), 1)
        self.assertEqual([p['id'] for p in store.order_targets(self.conn, orders[0]['id'])], [proxy['id']])

    async def test_single_supplier_quote_rounds_trial_expiry_to_the_actual_midnight(self):
        order, _ = self.paid_order()
        rounded = (NOW // DAY + 8) * DAY - 1
        group = self.supplier_group('new-group', '203.0.113.17', 'ip-17', end=rounded)
        with (patch.object(youproxy, 'read_groups', side_effect=[[], [group]]),
              patch.object(youproxy_api, 'purchase_quote', return_value=youproxy_api.Offer(Decimal('1'), Decimal('21'))),
              patch.object(youproxy_api, 'balance', return_value=Decimal('20')),
              patch.object(youproxy_api, 'place_order', return_value=youproxy_api.PurchaseReceipt('PD-1', None))):
            await self.shop.issue_isp(order)
        self.assertEqual(store.user_proxies(self.conn, 7)[0]['ends_at'], rounded)
        self.assertEqual(store.due_proxy_reminders(self.conn, rounded - 7 * DAY), [])


    async def test_staff_is_alerted_if_refunded_supplier_request_is_still_pending(self):
        order, _ = self.paid_order()
        with (patch.object(youproxy, 'read_groups', return_value=[]),
              patch.object(youproxy_api, 'purchase_quote', return_value=youproxy_api.Offer(Decimal('1'), Decimal('20'))),
              patch.object(youproxy_api, 'balance', return_value=Decimal('20')),
              patch.object(youproxy_api, 'place_order', side_effect=youproxy.SupplierError('timeout')) as spend):
            await self.shop.issue_isp(order)
            store.refund(self.conn, order['id'], NOW + 1)
            self.shop.now = lambda: NOW + 65
            await self.shop.retry_isp()
            await self.shop.retry_isp()
            spend.assert_called_once()
        self.assertIsNotNone(store.active_isp_request(self.conn))
        alerts = [row for row in self.shop.bot.sent if 'ожидает сверки' in row[1]]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0][0], CFG_SBP['support_chat'])

    async def test_owner_ticket_hold_blocks_outbox_reminders_and_auto_close(self):
        proxy = self.deliver_week()
        order = store.order(self.conn, proxy['order_id'])
        t, _ = tickets.for_message(self.conn, 7, 'Заказ %s: %s' % (order['id'], order['title']), NOW)
        tickets.kv_set(self.conn, 'isp_hold_ticket', t['id'])
        self.shop.now = lambda: NOW + 6 * DAY
        await self.shop.flush_due()
        await self.shop.remind_proxies()
        await self.shop.finish_isp_ticket(order)
        self.assertEqual(tickets.by_id(self.conn, t['id'])['status'], 'open')
        self.assertFalse(self.shop.bot.sent)

    def deliver_week(self):
        order = store.create_order(self.conn, 7, 'proxy-isp', 'isp:USA:7', NOW)
        store.force_paid(self.conn, order['id'], NOW)
        store.claim_isp_purchase(self.conn, order['id'], NOW)
        store.bind_isp_purchase(self.conn, order['id'], 'week-credentials')
        rows = [('week-vendor-ip', 'USA', NOW + 7 * DAY, '203.0.113.15', 8000, 8001, 'trial_user', 'example-pass')]
        store.deliver_isp(self.conn, order['id'], NOW, rows)
        return store.user_proxies(self.conn, 7)[0]

    async def test_isp_sends_both_files_once_retries_happ_and_only_then_closes_order_topic(self):
        proxy = self.deliver_week()
        oid = proxy['order_id']
        subject = 'Заказ %s: %s' % (oid, store.order(self.conn, oid)['title'])
        ticket, _ = tickets.for_message(self.conn, 7, subject, NOW)
        tickets.set_topic(self.conn, ticket['id'], 77)
        send = self.shop.bot.send_message

        async def unavailable(chat_id, text, **kwargs):
            if chat_id == 7:
                raise ConnectionError('temporary connection failure')
            return await send(chat_id, text, **kwargs)

        with patch.object(self.shop.bot, 'send_message', side_effect=unavailable):
            await self.shop.flush_due()
        self.assertEqual(tickets.by_id(self.conn, ticket['id'])['status'], 'open')
        chat, media, _ = self.shop.bot.albums[0]
        self.assertEqual(chat, 7)
        self.assertEqual([item.media.filename for item in media],
                         ['Residential-%d-http.json' % proxy['id'], 'Residential-%d-socks5.json' % proxy['id']])
        options = [json.loads(item.media.data) for item in media]
        self.assertEqual([(row['protocol'], row['port']) for row in options], [('http', 8000), ('socks5', 8001)])
        self.shop.now = lambda: NOW + 31
        await self.shop.flush_due()
        await self.shop.flush_due()
        self.assertEqual(len(self.shop.bot.albums), 1)
        buyer = [entry for entry in self.shop.bot.sent if entry[0] == 7]
        self.assertEqual(len(buyer), 1)
        self.assertIn('Подписка для Happ', buyer[0][1])
        self.assertIn('https://shop.polove.ru/pocket-shop/v1/proxy-subscription/' + oid, buyer[0][1])
        self.assertIn('в любом приложении', buyer[0][1])
        self.assertTrue(buyer[0][2]['link_preview_options'].is_disabled)
        self.assertEqual(tickets.by_id(self.conn, ticket['id'])['status'], 'closed')
        self.assertIn(('close', 77), self.shop.bot.calls)

    async def test_isp_files_do_not_close_an_unanswered_question(self):
        proxy = self.deliver_week()
        order = store.order(self.conn, proxy['order_id'])
        subject = 'Заказ %s: %s' % (order['id'], order['title'])
        ticket, _ = tickets.for_message(self.conn, 7, subject, NOW)
        tickets.note_in(self.conn, ticket['id'], NOW + 1)
        await self.shop.flush_due()
        self.assertEqual(len(self.shop.bot.albums), 1)
        self.assertEqual(tickets.by_id(self.conn, ticket['id'])['status'], 'open')

    async def test_happ_link_is_only_visible_to_buyer_in_private_chat(self):
        proxy = self.deliver_week()
        for uid, kind in ((8, 'private'), (7, 'group'), (7, 'private')):
            call = Target(user_id=uid, data='px:h:%d' % proxy['id'])
            call.chat.type = kind
            await self.shop.on_proxy(call)
        self.assertEqual(len(self.shop.bot.sent), 1)
        self.assertEqual(self.shop.bot.sent[0][0], 7)
        self.assertIn('Подписка для Happ', self.shop.bot.sent[0][1])

    async def test_connection_details_go_to_the_buyer_privately(self):
        proxy = self.deliver_week()
        card = Target(data='px:%d' % proxy['id'])
        card.chat.type = 'private'
        await self.shop.on_proxy(card)
        link = next((cb for text, cb in buttons(card) if 'Данные подключения' in text), None)
        self.assertIsNotNone(link)
        for uid, kind in ((8, 'private'), (7, 'group')):
            call = Target(user_id=uid, data=link)
            call.chat.type = kind
            await self.shop.on_proxy(call)
        self.assertFalse(self.shop.bot.sent)
        call = Target(data=link)
        call.chat.type = 'private'
        await self.shop.on_proxy(call)
        self.assertEqual(len(self.shop.bot.sent), 1)
        recipient, content, options = self.shop.bot.sent[0]
        self.assertEqual(recipient, 7)
        for field in ('203.0.113.15', '8000', '8001', 'trial_user', 'example-pass'):
            self.assertIn(field, content)
        self.assertTrue(options['protect_content'])

    async def test_week_reminder_is_not_immediate_and_opens_renewal(self):
        proxy = self.deliver_week()
        await self.shop.remind_proxies()
        self.assertFalse(self.shop.bot.sent)
        self.shop.now = lambda: NOW + 4 * DAY + 1
        await self.shop.remind_proxies()
        await self.shop.remind_proxies()
        self.assertEqual(len(self.shop.bot.sent), 1)
        button = self.shop.bot.sent[0][2]['reply_markup'].inline_keyboard[0][0]
        self.assertIn('Продлить', button.text)
        self.assertEqual(button.callback_data, 'px:%d' % proxy['id'])

    async def test_fails_before_creating_invoice_if_supplier_rejects_quote(self):
        gateway = AsyncMock()
        gateway.name = 'fake'
        sign = service.link_key('mock')
        app = web.make_app(self.conn, {'fake': gateway}, AsyncMock(), sign,
                           member_check=AsyncMock(return_value=True), youproxy_key='supplier-mock')
        with patch.object(youproxy_api, 'quote', side_effect=youproxy.SupplierError('unavailable')):
            async with TestClient(TestServer(app)) as client:
                item = store.product(self.conn, 'proxy-isp')
                uri = urlsplit(checkout_terms.telegram_link(self.conn, sign, item, 7, 'isp:USA:7', 1, int(time.time())))
                response = await client.get(uri.path + '?' + uri.query, allow_redirects=False)
                self.assertEqual(response.status, 503)
        gateway.create.assert_not_called()
        self.assertFalse(store.user_orders(self.conn, 7))

