"""Promo codes: applying takes no place, a purchase does; the discount ends for everyone once the places are bought."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import db, seed, store, texts  # noqa: E402

NOW = 3_000_000
PRICE = 60000  # chatgpt-go, kopecks


class PromoTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.dir.name) / 'shop.sqlite'))
        store.seed_products(self.conn, seed.PRODUCTS, NOW)
        store.run(self.conn, "UPDATE products SET active=1 WHERE sku='proxy'")
        for uid in range(1, 12):
            store.upsert_user(self.conn, uid, 'u%d' % uid, 'U', NOW)

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def apply(self, uid, code='PocketAndroid', now=NOW):
        return store.apply_promo(self.conn, uid, code, now)

    def pay(self, uid, now=NOW, sku='chatgpt-go'):
        row = store.create_order(self.conn, uid, sku, '', now)
        pid = store.new_payment(self.conn, row['id'], 'fake', now)
        self.assertEqual(store.apply_result(self.conn, pid, 'success', row['amount_kop'], 'RUB', now).kind, 'paid')
        return store.order(self.conn, row['id'])

    def test_the_owner_promo_exists_and_unknown_codes_are_refused(self):
        self.assertEqual(self.apply(1, 'NOPE'), (None, 'Такого промокода нет.'))
        row, problem = self.apply(1, ' pocketandroid ')
        self.assertIsNone(problem)
        self.assertEqual((row['code'], row['percent'], row['max_uses']), ('PocketAndroid', 30, 5))
        self.assertIn('PocketAndroid', texts.profile_text('U', 1, store.profile(self.conn, 1, NOW)))

    def test_thirty_percent_off_any_product_then_bonuses_on_the_rest(self):
        self.apply(1)
        self.assertEqual(store.price_plan(self.conn, 1, PRICE, NOW), ('PocketAndroid', 18000, 0, 42000))
        order = self.pay(1, sku='proxy')
        self.assertEqual((order['promo'], order['discount_kop'], order['amount_kop']), ('PocketAndroid', 27000, 63000))
        self.assertIsNone(store.user_promo(self.conn, 1), 'used up by the purchase')
        self.assertEqual(self.apply(1), (None, 'Ты уже использовал этот промокод.'))
        text = texts.product(store.product(self.conn, 'proxy'), 0, 'PocketAndroid', 27000)
        self.assertIn('скидка %s' % texts.rub(27000), text)
        self.assertIn('К оплате: <b>%s</b>' % texts.rub(63000), text)

    def test_applying_takes_no_place_and_the_sixth_buyer_pays_full_price(self):
        for uid in range(1, 11):
            self.assertIsNone(self.apply(uid)[1], 'ten people can apply, nobody bought yet')
        for uid in range(1, 6):
            self.assertEqual(self.pay(uid)['amount_kop'], 42000)
        self.assertEqual(store.price_plan(self.conn, 6, PRICE, NOW), (None, 0, 0, PRICE), 'the discount is gone for the rest')
        self.assertEqual(self.pay(6)['amount_kop'], PRICE)
        self.assertEqual(self.apply(11), (None, 'Промокод закончился.'))
        self.assertIn('закончился', texts.profile_text('U', 7, store.profile(self.conn, 7, NOW)))
        self.assertEqual(store.promo_list(self.conn, NOW)[0][1], 5)

    def test_an_order_waiting_for_payment_holds_its_place_for_half_an_hour(self):
        for uid in range(1, 7):
            self.apply(uid)
        for uid in range(1, 5):
            self.pay(uid)
        waiting = store.create_order(self.conn, 5, 'chatgpt-go', '', NOW)
        self.assertEqual(waiting['discount_kop'], 18000)
        self.assertEqual(store.price_plan(self.conn, 6, PRICE, NOW + 60)[1], 0, 'the fifth place is taken while 5 pays')
        self.assertEqual(store.price_plan(self.conn, 6, PRICE, NOW + store.PROMO_HOLD + 1)[1], 18000, 'free again after the hold')
        late = self.pay(6, now=NOW + store.PROMO_HOLD + 1)
        self.assertEqual(late['discount_kop'], 18000)
        pid = store.new_payment(self.conn, waiting['id'], 'fake', NOW + store.PROMO_HOLD + 2)
        store.apply_result(self.conn, pid, 'success', waiting['amount_kop'], 'RUB', NOW + store.PROMO_HOLD + 2)
        self.assertIn('сверх лимита', store.order(self.conn, waiting['id'])['note'], 'the owner sees the sixth use')

    def test_one_buyer_gets_the_discount_on_one_order_only(self):
        self.apply(1)
        first = store.create_order(self.conn, 1, 'chatgpt-go', '', NOW)
        self.assertEqual(first['discount_kop'], 18000)
        second = store.create_order(self.conn, 1, 'proxy', '', NOW)
        self.assertEqual((second['promo'], second['discount_kop']), (None, 0))
        self.assertEqual(store.create_order(self.conn, 1, 'chatgpt-go', '', NOW)['id'], first['id'], 'a double tap reuses the order')

    def test_an_abandoned_order_loses_the_discount_once_the_places_are_bought(self):
        for uid in range(1, 7):
            self.apply(uid)
        old = store.create_order(self.conn, 6, 'chatgpt-go', '', NOW)
        later = NOW + store.PROMO_HOLD + 10
        for uid in range(1, 6):
            self.pay(uid, now=later)
        again = store.create_order(self.conn, 6, 'chatgpt-go', '', later + 1)
        self.assertNotEqual(again['id'], old['id'])
        self.assertEqual((again['discount_kop'], again['amount_kop']), (0, PRICE))
        self.assertEqual(store.order(self.conn, old['id'])['status'], store.EXPIRED)

    def test_the_discount_never_leaves_less_than_the_payment_minimum(self):
        self.apply(1)
        self.assertEqual(store.price_plan(self.conn, 1, 1200, NOW)[1:], (200, 0, 1000))

    def test_a_refund_gives_the_place_back(self):
        for uid in range(1, 7):
            self.apply(uid)
        orders = [self.pay(uid) for uid in range(1, 6)]
        self.assertEqual(store.price_plan(self.conn, 6, PRICE, NOW)[1], 0)
        store.refund(self.conn, orders[0]['id'], NOW + 10)
        self.assertEqual(store.price_plan(self.conn, 6, PRICE, NOW + 10)[1], 18000)

    def test_the_owner_makes_and_switches_off_codes(self):
        store.save_promo(self.conn, 'Spring', 10, 2)
        self.assertEqual(self.apply(1, 'spring')[0]['percent'], 10)
        store.save_promo(self.conn, 'SPRING', 15, 2, 0)
        self.assertEqual(self.apply(2, 'Spring'), (None, 'Такого промокода нет.'))
        self.assertEqual(store.price_plan(self.conn, 1, PRICE, NOW)[1], 0, 'a switched off code gives nothing to those who applied it')


if __name__ == '__main__':
    unittest.main()
