import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, metrics, store

NOW = 1_800_000_000


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.tmp.name) / 'shop.sqlite'))
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', NOW)
        store.save_product(self.conn, 'test', 'Test', 10000, NOW)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def make_order(self):
        return store.create_order(self.conn, 7, 'test', 'main', NOW)

    def test_review_is_not_paid_and_duplicate_paid_event_counts_once(self):
        order = self.make_order()
        store.report_paid(self.conn, order['id'], NOW + 1, '')
        self.assertEqual(metrics.report(self.conn, NOW + 3)['totals']['paid_orders'], 0)
        store.accept_review(self.conn, order['id'], NOW + 2)
        metrics.capture(self.conn, 'paid:' + order['id'], 'paid', NOW + 2, order_id=order['id'])
        metrics.capture(self.conn, 'paid:' + order['id'], 'paid', NOW + 2, order_id=order['id'])
        totals = metrics.report(self.conn, NOW + 3)['totals']
        self.assertEqual((totals['paid_orders'], totals['cash_kop']), (1, 10000))
        self.assertEqual(totals['unknown_cost_orders'], 1)

    def test_refund_needs_confirmed_money_and_known_cost_and_fees(self):
        order = self.make_order()
        store.force_paid(self.conn, order['id'], NOW + 1)
        metrics.set_cost(self.conn, order['id'], 3000, 200, NOW + 1)
        store.refund(self.conn, order['id'], NOW + 2)
        totals = metrics.report(self.conn, NOW + 3)['totals']
        self.assertEqual((totals['confirmed_refunds_kop'], totals['unknown_refunds']), (0, 1))
        self.conn.execute("INSERT INTO shop_refunds(order_id,amount_kop,occurred_at,recorded_at,reference) VALUES(?,?,?,?,?)",
                          (order['id'], 10000, NOW + 3, NOW + 3, 'refund-1'))
        totals = metrics.report(self.conn, NOW + 4)['totals']
        self.assertEqual((totals['confirmed_refunds_kop'], totals['net_kop'], totals['unknown_refunds']), (10000, 0, 0))
        self.assertEqual((totals['known_cost_kop'], totals['known_fees_kop']), (3000, 200))

    def test_funnel_deduplicates_events_and_excludes_unlinked_orders(self):
        session = metrics.session(self.conn, 'telegram', 'a' * 64, NOW)
        self.assertEqual(session, metrics.session(self.conn, 'telegram', 'a' * 64, NOW + 5))
        self.assertNotEqual(session, metrics.session(self.conn, 'telegram', 'a' * 64, NOW + 1806))
        metrics.capture(self.conn, 'v1', 'visit', NOW, session=session, channel='telegram')
        metrics.capture(self.conn, 'v1', 'visit', NOW, session=session, channel='telegram')
        metrics.capture(self.conn, 'p1', 'product', NOW + 1, session=session, channel='telegram', sku='test', node='product')
        order = self.make_order()
        store.force_paid(self.conn, order['id'], NOW + 2)
        metrics.capture(self.conn, 'co1', 'checkout', NOW + 1, session=session, channel='telegram', sku='test', order_id=order['id'])
        metrics.capture(self.conn, 'paid:' + order['id'], 'paid', NOW + 2, order_id=order['id'])
        data = metrics.report(self.conn, NOW + 3)
        self.assertEqual(data['cohort']['visitors'], 1)
        self.assertEqual(data['cohort']['paid_sessions'], 1)
        self.assertEqual(next(row['sessions'] for row in data['steps'] if row['kind'] == 'visit'), 1)

    def test_link_is_short_expires_and_carries_session(self):
        session = metrics.session(self.conn, 'web', 'b' * 64, NOW)
        token = metrics.create_link(self.conn, session, 'campaign1', NOW)
        self.assertLessEqual(len(token), 20)
        self.assertEqual(metrics.resolve_link(self.conn, token, NOW + 1)['session'], session)
        self.assertIsNone(metrics.resolve_link(self.conn, token, NOW + 7 * 86400 + 1))

    def test_rejects_untrusted_event_dimensions(self):
        with self.assertRaises(ValueError):
            metrics.capture(self.conn, 'e', 'visit', NOW, source='https://secret.example/?key=abc')

    def test_return_in_period_is_counted_when_purchase_is_older(self):
        order = self.make_order()
        store.force_paid(self.conn, order['id'], NOW + 1)
        metrics.capture(self.conn, 'paid:' + order['id'], 'paid', NOW + 1, order_id=order['id'])
        self.conn.execute("INSERT INTO shop_refunds(order_id,amount_kop,occurred_at,recorded_at,reference) VALUES(?,?,?,?,?)",
                          (order['id'], 4000, NOW + 8 * 86400, NOW + 8 * 86400, 'refund-old'))
        totals = metrics.report(self.conn, NOW + 9 * 86400, days=7)['totals']
        self.assertEqual((totals['paid_orders'], totals['confirmed_refunds_kop'], totals['net_kop']), (0, 4000, -4000))

    def test_source_filter_inherits_first_session_source(self):
        session = metrics.session(self.conn, 'web', 'b' * 64, NOW)
        metrics.capture(self.conn, 'source-visit', 'visit', NOW, session=session, channel='web', source='campaign')
        metrics.capture(self.conn, 'source-product', 'product', NOW + 1, session=session, channel='telegram', sku='test')
        order = self.make_order()
        store.force_paid(self.conn, order['id'], NOW + 2)
        metrics.capture(self.conn, 'source-checkout', 'checkout', NOW + 1, session=session, channel='telegram', order_id=order['id'])
        metrics.capture(self.conn, 'source-paid', 'paid', NOW + 2, order_id=order['id'])
        data = metrics.report(self.conn, NOW + 3, channel='web', source='campaign')
        self.assertEqual(data['totals']['paid_orders'], 1)
        self.assertEqual(next(row['sessions'] for row in data['steps'] if row['kind'] == 'product'), 1)

    def test_site_visit_survives_country_selection_and_checkout(self):
        web = metrics.session(self.conn, 'web', 'b' * 64, NOW)
        metrics.capture(self.conn, 'site-visit', 'visit', NOW, session=web, channel='web', source='campaign')
        token = metrics.create_link(self.conn, web, 'campaign', NOW)
        self.assertEqual(metrics.bind_user(self.conn, 7, token, NOW + 1)['session'], web)
        self.assertEqual(metrics.telegram_visit(self.conn, 7, NOW + 2, 'isp:USA:7')['session'], web)
        order = self.make_order()
        metrics.checkout(self.conn, order, NOW + 3)
        store.force_paid(self.conn, order['id'], NOW + 4)
        metrics.capture(self.conn, 'paid:' + order['id'], 'paid', NOW + 4, order_id=order['id'])
        self.assertEqual(metrics.report(self.conn, NOW + 5, source='campaign')['cohort']['paid_sessions'], 1)
        self.assertIsNone(metrics.buyer_session(self.conn, 7, NOW + 7 * 86400 + 2))

    def test_cost_correction_preserves_old_snapshot(self):
        order = self.make_order()
        store.force_paid(self.conn, order['id'], NOW + 1)
        metrics.set_cost(self.conn, order['id'], 3000, 200, NOW + 1)
        metrics.set_cost(self.conn, order['id'], 3500, 250, NOW + 2)
        self.assertEqual(metrics.report(self.conn, NOW + 3)['totals']['known_cost_kop'], 3500)
        self.assertEqual(metrics.report(self.conn, NOW + 1)['totals']['known_cost_kop'], 3000)

    def test_confirmed_receipts_use_actual_sum_and_count_duplicates_once(self):
        order = self.make_order()
        store.force_paid(self.conn, order['id'], NOW + 1)
        self.conn.execute("UPDATE payments SET paid_kop=8000 WHERE order_id=?", (order['id'],))
        self.conn.execute("INSERT INTO payments(pid,order_id,provider,status,paid_kop,created_at,received_at,received_currency) "
                          "VALUES(?,?,?,'success',?,?,?,'RUB')",
                          ('second', order['id'], 'lava', 5000, NOW, NOW + 2))
        metrics.capture(self.conn, 'cash:one', 'cash_received', NOW + 1, order_id=order['id'], amount_kop=8000)
        metrics.capture(self.conn, 'cash:two', 'cash_received', NOW + 2, order_id=order['id'], amount_kop=5000)
        metrics.capture(self.conn, 'cash:two', 'cash_received', NOW + 2, order_id=order['id'], amount_kop=5000)
        totals = metrics.report(self.conn, NOW + 3)['totals']
        self.assertEqual((totals['paid_orders'], totals['cash_kop']), (1, 13000))

    def test_screen_views_count_buttons_and_ordered_revisits(self):
        session = metrics.session(self.conn, 'telegram', 'c' * 64, NOW)
        common = {'session': session, 'channel': 'telegram', 'revision': '1'}
        metrics.capture(self.conn, 'view-a', 'screen_view', NOW, node='home',
                        buttons=[{'id': 'proxy', 'label': 'Прокси'}], **common)
        metrics.capture(self.conn, 'click-a', 'button_click', NOW + 1, node='home',
                        button='proxy', direction='forward', **common)
        metrics.capture(self.conn, 'view-b', 'screen_view', NOW + 2, node='proxy', **common)
        metrics.capture(self.conn, 'click-back', 'button_click', NOW + 3, node='proxy',
                        button='back', direction='back', **common)
        metrics.capture(self.conn, 'view-a-again', 'screen_view', NOW + 4, node='home',
                        buttons=[{'id': 'proxy', 'label': 'Прокси'}], **common)
        data = metrics.report(self.conn, NOW + 1805)
        home = next(row for row in data['nodes'] if row['node'] == 'home')
        proxy = next(row for row in data['nodes'] if row['node'] == 'proxy')
        self.assertEqual((home['sessions'], home['continued'], home['exits']), (1, 1, 1))
        self.assertEqual((proxy['sessions'], proxy['back_sessions'], proxy['exits']), (1, 1, 0))
        self.assertEqual((home['buttons'][0]['shown'], home['buttons'][0]['clicks']), (1, 1))
        self.assertEqual(home['exits_percent'], 100.0)

    def test_active_session_is_not_reported_as_exit(self):
        session = metrics.session(self.conn, 'web', 'd' * 64, NOW)
        metrics.capture(self.conn, 'visible', 'screen_view', NOW, session=session, channel='web', node='home')
        row = metrics.report(self.conn, NOW + 1799)['nodes'][0]
        self.assertEqual((row['active_sessions'], row['exits']), (1, 0))

    def test_untrusted_button_snapshot_is_rejected(self):
        with self.assertRaises(ValueError):
            metrics.capture(self.conn, 'x', 'screen_view', NOW, session='s', channel='web',
                            node='home', buttons=[{'id': 'a', 'label': 'x' * 81}])

    def test_web_link_retains_source_after_thirty_minutes_but_starts_new_session(self):
        web = metrics.session(self.conn, 'web', 'e' * 64, NOW)
        metrics.capture(self.conn, 'original', 'visit', NOW, session=web, channel='web', source='promo')
        token = metrics.create_link(self.conn, web, 'promo', NOW)
        metrics.bind_user(self.conn, 7, token, NOW + 1)
        new = metrics.telegram_visit(self.conn, 7, NOW + 1801)
        self.assertNotEqual(new['session'], web)
        metrics.capture(self.conn, 'new-session', 'screen_view', NOW + 1801, session=new['session'],
                        channel='telegram', source=new['source'], node='home')
        order = self.make_order()
        metrics.checkout(self.conn, order, NOW + 1802)
        store.force_paid(self.conn, order['id'], NOW + 1803)
        report = metrics.report(self.conn, NOW + 1804, channel='web', source='promo')
        self.assertEqual(report['totals']['paid_orders'], 1)
        self.assertEqual(report['cohort']['paid_sessions'], 1)

    def test_expired_navigation_is_removed_but_money_is_preserved(self):
        session = metrics.session(self.conn, 'web', 'f' * 64, NOW)
        metrics.capture(self.conn, 'old-view', 'screen_view', NOW, session=session, channel='web', node='home')
        order = self.make_order()
        store.force_paid(self.conn, order['id'], NOW + 1)
        metrics.purge_navigation(self.conn, NOW + 91 * 86400)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM metric_events WHERE id='old-view'").fetchone())
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM metric_events WHERE id=?", ('paid:' + order['id'],)).fetchone())

    def test_old_refund_events_do_not_duplicate_authoritative_refunds(self):
        order = self.make_order()
        store.force_paid(self.conn, order['id'], NOW + 1)
        metrics.capture(self.conn, 'legacy-refund', 'refund_confirmed', NOW + 2,
                        order_id=order['id'], amount_kop=3000)
        self.conn.execute("INSERT INTO shop_refunds(order_id,amount_kop,occurred_at,recorded_at,reference) VALUES(?,?,?,?,?)",
                          (order['id'], 3000, NOW + 2, NOW + 3, 'legacy-refund'))
        self.assertEqual(metrics.report(self.conn, NOW + 4)['totals']['confirmed_refunds_kop'], 3000)

    def test_old_node_events_do_not_count_as_screen_views(self):
        session = metrics.session(self.conn, 'telegram', 'd' * 64, NOW)
        metrics.capture(self.conn, 'old-click', 'node', NOW, session=session, channel='telegram', node='old-node')
        self.assertEqual(metrics.report(self.conn, NOW + 1801)['nodes'], [])

    def test_web_to_telegram_screens_keep_their_own_channel(self):
        session = metrics.session(self.conn, 'web', 'f' * 64, NOW)
        metrics.capture(self.conn, 'site-view', 'screen_view', NOW,
                        session=session, channel='web', node='web-home')
        metrics.capture(self.conn, 'bot-view', 'screen_view', NOW + 1,
                        session=session, channel='telegram', node='telegram-home')
        web = metrics.report(self.conn, NOW + 1802, channel='web')['nodes']
        telegram = metrics.report(self.conn, NOW + 1802, channel='telegram')['nodes']
        self.assertEqual([node['node'] for node in web], ['web-home'])
        self.assertEqual(web[0]['exits'], 0)
        self.assertEqual([node['node'] for node in telegram], ['telegram-home'])
        self.assertEqual(telegram[0]['exits'], 1)


if __name__ == '__main__':
    unittest.main()
