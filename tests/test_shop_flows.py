import copy
import asyncio
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shop-bot'))
from shop import bot, db, flows, inventory, seed, store
from test_shop_bot import CFG_SBP, FakeBot, Target, buttons


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:', isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        for sql in flows.MIGRATIONS:
            self.conn.execute(sql)

    def test_draft_publish_and_rollback_preserve_versions(self):
        original = flows.state(self.conn)
        graph = copy.deepcopy(original['graph'])
        graph['telegram']['nodes'][1]['data']['text'] = 'Привет, {name}!'
        saved = flows.save(self.conn, graph, original['revision'], 10, 100)
        self.assertEqual(flows.public(self.conn)['published'], None)
        first = flows.publish(self.conn, saved['revision'], 10, 101)
        self.assertEqual(flows.public(self.conn)['graph']['telegram']['nodes'][1]['data']['text'], 'Привет, {name}!')
        graph['telegram']['nodes'][1]['data']['text'] = 'Новое приветствие'
        saved = flows.save(self.conn, graph, first['revision'], 10, 102)
        flows.publish(self.conn, saved['revision'], 10, 103)
        rolled = flows.rollback(self.conn, first['published'], 10, 104)
        self.assertEqual(flows.public(self.conn)['graph']['telegram']['nodes'][1]['data']['text'], 'Привет, {name}!')
        self.assertEqual(rolled['graph']['telegram']['nodes'][1]['data']['text'], 'Привет, {name}!')
        with self.assertRaises(ValueError):
            flows.save(self.conn, graph, original['revision'], 10, 105)
        reset = flows.rollback(self.conn, None, 10, 106)
        self.assertIsNone(flows.public(self.conn)['published'])
        self.assertNotEqual(reset['graph']['telegram']['nodes'][1]['data'].get('text'), 'Привет, {name}!')

    def test_buttons_to_generic_templates_are_rejected_with_the_screen(self):
        graph = flows.default_graph()
        home = graph['telegram']['nodes'][1]
        home['data']['buttons'] = [{'id': 'deal', 'label': 'Товар дня'}]
        graph['telegram']['edges'].append({'id': 'home-deal', 'source': home['id'], 'sourceHandle': 'deal', 'target': 'telegram-product'})
        with self.assertRaises(flows.ValidationError) as caught:
            flows.validate(graph)
        self.assertEqual(caught.exception.node, home['id'])
        self.assertIn('Товар дня', str(caught.exception))
        flows.validate(graph, draft=True)
        # A version published before this rule can still be restored.
        vid = self.conn.execute('INSERT INTO shop_flow_versions(graph,owner,created_at) VALUES(?,?,?)',
                                (flows.json.dumps(graph), 10, 100)).lastrowid
        self.assertEqual(flows.rollback(self.conn, vid, 10, 101)['published'], vid)
        product = next(n for n in graph['telegram']['nodes'] if n['id'] == 'telegram-product')
        product['data']['sku'] = 'chatgpt-go'
        flows.validate(graph)

    def test_more_than_eight_buttons_in_a_telegram_row_are_rejected(self):
        graph = flows.default_graph()
        home = graph['telegram']['nodes'][1]
        home['data']['buttons'] = [{'id': 'b%d' % i, 'label': str(i), 'row': 0} for i in range(9)]
        graph['telegram']['edges'].extend({'id': 'e%d' % i, 'source': home['id'], 'sourceHandle': 'b%d' % i,
                                           'target': 'telegram-catalog'} for i in range(9))
        with self.assertRaisesRegex(flows.ValidationError, 'больше 8 кнопок'):
            flows.validate(graph)
        home['data']['buttons'][8]['row'] = 1
        flows.validate(graph)

    def test_broken_graph_rejected_without_changing_live(self):
        state = flows.state(self.conn)
        graph = copy.deepcopy(state['graph'])
        graph['telegram']['edges'][0]['target'] = 'missing'
        with self.assertRaises(ValueError):
            flows.save(self.conn, graph, state['revision'], 10, 100)
        self.assertIsNone(flows.public(self.conn)['published'])

    def test_automatic_cycle_rejected(self):
        graph = copy.deepcopy(flows.state(self.conn)['graph'])
        graph['telegram']['edges'].append({'id': 'loop', 'source': 'telegram-entry', 'target': 'telegram-entry'})
        with self.assertRaises(ValueError):
            flows.validate(graph)

    def test_snapshot_can_be_loaded_by_version(self):
        state = flows.state(self.conn)
        live = flows.publish(self.conn, state['revision'], 10, 100)
        self.assertEqual(flows.public(self.conn, live['published'])['published'], live['published'])
        self.assertIsNone(flows.public(self.conn, 999)['graph'])

    def test_button_routing_and_versioned_callbacks(self):
        graph = flows.default_graph()
        home = graph['telegram']['nodes'][1]
        home['data']['buttons'] = [{'id': 'browse', 'label': 'Каталог'}]
        graph['telegram']['edges'].append({'id': 'home-browse', 'source': home['id'], 'sourceHandle': 'browse', 'target': 'telegram-catalog'})
        flows.validate(graph)
        self.assertEqual(flows.next_node(graph, 'telegram', home['id'], 'browse')['data']['native'], 'catalog')
        self.assertIsNone(flows.next_node(graph, 'telegram', home['id'], 'missing'))
        callback = flows.callback_data(123, home['id'], 'browse')
        self.assertLessEqual(len(callback.encode('utf8')), 64)
        self.assertEqual(flows.parse_callback(callback), (123, home['id'], 'browse'))

    def test_ambiguous_native_buttons_rejected(self):
        graph = flows.default_graph()
        node = graph['telegram']['nodes'][1]
        node['data']['buttons'] = [{'id': 'browse', 'label': 'Каталог'}]
        with self.assertRaises(ValueError):
            flows.validate(graph)

    def test_condition_looks_up_product_at_the_moment_of_click(self):
        graph = flows.default_graph()
        graph['telegram']['nodes'].append({'id': 'stock-check', 'type': 'condition', 'position': {'x': 0, 'y': 0},
                                            'data': {'title': 'Наличие', 'field': 'availability', 'value': 'true', 'sku': 'chatgpt-go'}})
        graph['telegram']['edges'].extend([
            {'id': 'stock-yes', 'source': 'stock-check', 'sourceHandle': 'true', 'target': 'telegram-product'},
            {'id': 'stock-no', 'source': 'stock-check', 'sourceHandle': 'false', 'target': 'telegram-catalog'}])
        flows.validate(graph)
        self.assertEqual(flows.resolve(graph, 'telegram', 'stock-check', {'lookup': lambda data: 'false'})['data']['native'], 'catalog')
        self.assertEqual(flows.resolve(graph, 'telegram', 'stock-check', {'lookup': lambda data: 'true'})['data']['native'], 'product')

    def test_notification_templates_require_safe_text(self):
        graph = flows.default_graph()
        graph['templates']['paid'] = 'Заказ {order}'
        flows.validate(graph)
        graph['templates']['paid'] = 'x' * 4001
        with self.assertRaises(ValueError):
            flows.validate(graph)


class TelegramFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.conn = db.connect(str(Path(self.temp.name) / 'shop.sqlite'))
        store.seed_products(self.conn, seed.PRODUCTS, 100)
        store.upsert_user(self.conn, 7, 'buyer', 'Buyer', 100)
        self.shop = bot.Shop(FakeBot(), self.conn, {}, CFG_SBP)
        self.shop.now = lambda: 100

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def test_editor_initial_graph_uses_real_home_buttons(self):
        graph = flows.state(self.conn)['graph']
        home = next(n for n in graph['telegram']['nodes'] if n['data'].get('native') == 'home')
        labels = [button['label'] for button in home['data']['buttons']]
        self.assertIn('Каталог', labels)
        self.assertIn('ISP-прокси от 390 ₽', labels)
        self.assertIn('Профиль', labels)
        self.assertNotIn('Мои прокси', labels)
        self.assertNotIn('Мои заказы', labels)
        profile = next(n for n in graph['telegram']['nodes'] if n['data'].get('native') == 'profile')
        self.assertTrue({'pxs', 'orders'}.issubset(control['id'] for control in profile['data']['controls']))
        self.assertTrue(home['data']['text'])
        self.assertIn('store-front.png', home['data']['banner'])

    def test_published_home_button_opens_nested_screen_and_back_returns_parent(self):
        graph = flows.state(self.conn)['graph']
        home = next(n for n in graph['telegram']['nodes'] if n['data'].get('native') == 'home')
        home['data']['buttons'].append({'id': 'specials', 'label': 'Спецпредложения'})
        graph['telegram']['nodes'].append({'id': 'specials', 'type': 'screen', 'position': {'x': 1, 'y': 1},
                                           'data': {'title': 'Спецпредложения', 'text': 'Выгодные товары', 'buttons': []}})
        graph['telegram']['edges'].append({'id': 'home-specials', 'source': home['id'],
                                           'sourceHandle': 'specials', 'target': 'specials'})
        saved = flows.save(self.conn, graph, 0, 1, 100)
        flows.publish(self.conn, saved['revision'], 1, 101)
        target = Target()
        asyncio.run(self.shop.show_home(target))
        callback = dict(buttons(target))['Спецпредложения']
        nested = Target(data=callback)
        asyncio.run(self.shop.on_flow_button(nested))
        self.assertIn('Выгодные товары', nested.shown[-1][0])
        back = dict(buttons(nested))['Назад']
        returned = Target(data=back)
        asyncio.run(self.shop.on_flow_button(returned))
        self.assertIn('Привет', returned.shown[-1][0])

    def test_custom_screen_keeps_buttons_marked_for_one_row(self):
        graph = flows.state(self.conn)['graph']
        home = next(n for n in graph['telegram']['nodes'] if n['data'].get('native') == 'home')
        catalog = next(n for n in graph['telegram']['nodes'] if n['data'].get('native') == 'catalog')
        home['data']['buttons'].append({'id': 'faq', 'label': 'Вопросы'})
        graph['telegram']['nodes'].append({'id': 'faq', 'type': 'screen', 'position': {'x': 1, 'y': 1}, 'data': {
            'title': 'Вопросы', 'text': 'Ответы', 'buttons': [
                {'id': 'yes', 'label': 'Да', 'row': 0}, {'id': 'no', 'label': 'Нет', 'row': 0}, {'id': 'more', 'label': 'Ещё', 'row': 1}]}})
        graph['telegram']['edges'].append({'id': 'home-faq', 'source': home['id'], 'sourceHandle': 'faq', 'target': 'faq'})
        graph['telegram']['edges'].extend({'id': 'faq-' + b, 'source': 'faq', 'sourceHandle': b, 'target': catalog['id']}
                                          for b in ('yes', 'no', 'more'))
        saved = flows.save(self.conn, graph, 0, 1, 100)
        flows.publish(self.conn, saved['revision'], 1, 101)
        target = Target()
        asyncio.run(self.shop.show_home(target))
        nested = Target(data=dict(buttons(target))['Вопросы'])
        asyncio.run(self.shop.on_flow_button(nested))
        rows = [[b.text for b in row] for row in nested.shown[-1][1]['reply_markup'].inline_keyboard]
        self.assertIn(['Да', 'Нет'], rows)
        self.assertIn(['Ещё'], rows)

    def test_proxy_country_and_term_nodes_control_real_choices(self):
        graph = flows.state(self.conn)['graph']
        country = next(n for n in graph['telegram']['nodes'] if n['data'].get('native') == 'country')
        term = next(n for n in graph['telegram']['nodes'] if n['data'].get('native') == 'term')
        usa = next(b for b in country['data']['buttons'] if b['id'] == 'country-USA')
        usa['label'] = 'США, надёжный выбор'
        usa['icon'] = '123456789'
        next(b for b in term['data']['buttons'] if b['id'] == 'term-7')['label'] = 'Неделя за {price}'
        saved = flows.save(self.conn, graph, 0, 1, 100)
        flows.publish(self.conn, saved['revision'], 1, 101)
        self.shop.cfg = dict(CFG_SBP, youproxy_api_key='test')
        screen = Target(data='p:proxy-isp:home')
        with patch('shop.youproxy_api.available_countries', return_value={'USA'}):
            asyncio.run(self.shop.show_product(screen, 'proxy-isp', ''))
        self.assertEqual(buttons(screen)[0][0], 'США, надёжный выбор')
        self.assertEqual(screen.shown[-1][1]['reply_markup'].inline_keyboard[0][0].icon_custom_emoji_id, '123456789')
        choice = Target(data=buttons(screen)[0][1])
        asyncio.run(self.shop.on_flow_button(choice))
        self.assertIn('США', choice.shown[-1][0])
        self.assertIn('Неделя за 390', buttons(choice)[0][0])
        week = Target(data=buttons(choice)[0][1])
        asyncio.run(self.shop.on_flow_button(week))
        self.assertIn('7 дней', week.shown[-1][0])
        plus = Target(data=dict(buttons(week))['+'])
        asyncio.run(self.shop.on_flow_button(plus))
        self.assertIn('2 шт.', plus.shown[-1][0])
        back_to_term = Target(data=dict(buttons(plus))['⬅️ Назад'] if '⬅️ Назад' in dict(buttons(plus)) else dict(buttons(plus))['Назад'])
        asyncio.run(self.shop.on_flow_button(back_to_term))
        self.assertIn('США', back_to_term.shown[-1][0])
        self.assertTrue(any('Неделя за 390' in label for label, _ in buttons(back_to_term)))

    def test_new_profile_connection_preserves_native_buttons(self):
        graph = flows.state(self.conn)['graph']
        profile = next(n for n in graph['telegram']['nodes'] if n['data'].get('native') == 'profile')
        profile['data']['managed'] = True
        profile['data']['buttons'] = [{'id': 'extra', 'label': 'Новая кнопка'}]
        graph['telegram']['edges'].append({'id': 'profile-extra', 'source': profile['id'], 'sourceHandle': 'extra',
                                            'target': 'telegram-home'})
        saved = flows.save(self.conn, graph, 0, 1, 100)
        flows.publish(self.conn, saved['revision'], 1, 101)
        screen = Target(data='prof')
        asyncio.run(self.shop.on_profile(screen))
        self.assertIn('Мои заказы', dict(buttons(screen)))
        self.assertIn('Новая кнопка', dict(buttons(screen)))
        self.assertEqual(buttons(screen)[-1][1], 'home')

    def test_two_nested_back_steps_survive_restart_and_new_publication(self):
        graph = flows.state(self.conn)['graph']
        home = next(n for n in graph['telegram']['nodes'] if n['data'].get('native') == 'home')
        home['data']['buttons'].append({'id': 'first', 'label': 'Первый раздел'})
        for ident, title in (('first', 'Первый раздел'), ('second', 'Второй раздел')):
            graph['telegram']['nodes'].append({'id': ident, 'type': 'screen', 'position': {'x': 1, 'y': 1},
                                               'data': {'title': title, 'text': title, 'buttons': []}})
        first = next(n for n in graph['telegram']['nodes'] if n['id'] == 'first')
        first['data']['buttons'].append({'id': 'next', 'label': 'Открыть второй'})
        graph['telegram']['edges'].extend([
            {'id': 'edge-first', 'source': home['id'], 'sourceHandle': 'first', 'target': 'first'},
            {'id': 'edge-second', 'source': 'first', 'sourceHandle': 'next', 'target': 'second'},
        ])
        saved = flows.save(self.conn, graph, 0, 1, 100)
        published = flows.publish(self.conn, saved['revision'], 1, 101)
        start = Target()
        asyncio.run(self.shop.show_home(start))
        first_screen = Target(data=dict(buttons(start))['Первый раздел'])
        asyncio.run(self.shop.on_flow_button(first_screen))
        second_screen = Target(data=dict(buttons(first_screen))['Открыть второй'])
        asyncio.run(self.shop.on_flow_button(second_screen))
        saved = flows.save(self.conn, graph, published['revision'], 1, 102)
        flows.publish(self.conn, saved['revision'], 1, 103)
        self.shop = bot.Shop(FakeBot(), self.conn, {}, CFG_SBP)
        self.shop.now = lambda: 104
        back = Target(data=dict(buttons(second_screen))['Назад'])
        asyncio.run(self.shop.on_flow_button(back))
        self.assertIn('Первый раздел', back.shown[-1][0])
        home_again = Target(data=dict(buttons(back))['Назад'])
        asyncio.run(self.shop.on_flow_button(home_again))
        self.assertIn('Привет', home_again.shown[-1][0])

    def test_new_catalog_products_appear_without_resurrecting_removed_buttons(self):
        graph = flows.state(self.conn)['graph']
        catalog = next(n for n in graph['telegram']['nodes'] if n['data'].get('native') == 'catalog')
        hidden = next(b for b in catalog['data']['buttons'] if b.get('section') == 'claude')
        catalog['data']['buttons'].remove(hidden)
        graph['telegram']['edges'] = [e for e in graph['telegram']['edges']
                                       if not (e['source'] == catalog['id'] and e.get('sourceHandle') == hidden['id'])]
        saved = flows.save(self.conn, graph, 0, 1, 100)
        flows.publish(self.conn, saved['revision'], 1, 101)
        section = store.add_section(self.conn, 'Почта', '📧', 102)
        store.save_product(self.conn, 'mail-demo', 'Почта', 9900, 102, section=section)
        live = flows.public(self.conn)['graph']['telegram']
        catalog = next(n for n in live['nodes'] if n['data'].get('native') == 'catalog')
        self.assertFalse(any(b.get('section') == 'claude' for b in catalog['data']['buttons']))
        self.assertTrue(any(b.get('section') == section for b in catalog['data']['buttons']))
        screen = next(n for n in live['nodes'] if n['data'].get('section') == section)
        self.assertTrue(any(b.get('sku') == 'mail-demo' for b in screen['data']['buttons']))

    def test_product_control_changes_apply_to_old_product_link(self):
        graph = flows.state(self.conn)['graph']
        product = next(n for n in graph['telegram']['nodes'] if n['data'].get('sku') == 'chatgpt-go')
        next(control for control in product['data']['controls'] if control['id'] == 'buy')['label'] = 'Оформить за {price}'
        saved = flows.save(self.conn, graph, 0, 1, 100)
        flows.publish(self.conn, saved['revision'], 1, 101)
        screen = Target(data='p:chatgpt-go:')
        asyncio.run(self.shop.show_product(screen, 'chatgpt-go', ''))
        self.assertTrue(any('Оформить за' in label for label, _ in buttons(screen)))
        preview = flows.preview(self.conn, graph, 'telegram', product['id'])
        self.assertTrue(any('Оформить за' in button['label'] for button in preview['buttons']))
        self.assertIn('одной штуки', preview['dynamic_note'])

    def test_live_custom_home_button_opens_catalog_and_old_version_survives(self):
        graph = flows.default_graph()
        home = graph['telegram']['nodes'][1]
        home['data'].update(text='Привет, {name}!', buttons=[{'id': 'browse', 'label': 'Товары'}])
        graph['telegram']['edges'].append({'id': 'open-catalog', 'source': home['id'], 'sourceHandle': 'browse',
                                           'target': 'telegram-catalog'})
        saved = flows.save(self.conn, graph, 0, 1, 100)
        version = flows.publish(self.conn, saved['revision'], 1, 101)['published']
        target = Target()
        asyncio.run(self.shop.show_home(target))
        self.assertIn('Привет, Buyer!', target.shown[-1][0])
        callback = buttons(target)[0][1]
        self.assertEqual(flows.parse_callback(callback)[0], version)
        asyncio.run(self.shop.on_flow_button(Target(data=callback)))

    def test_out_of_stock_has_no_buy_button(self):
        with db.tx(self.conn):
            inventory.configure(self.conn, 'chatgpt-go', 'tracked', 0, 0, None, 1, 100, 'test')
        target = Target()
        asyncio.run(self.shop.show_product(target, 'chatgpt-go', ''))
        self.assertIn('Нет в наличии', target.shown[-1][0])
        self.assertEqual([label for label, _ in buttons(target)], ['🔔 Сообщить о поступлении', 'Категория', 'Меню'])
        self.assertFalse(any(cb.startswith(('b:', 'bn:', 'bb:', 'http')) for _, cb in buttons(target)))

    def test_waiting_stock_does_not_issue_windows_key(self):
        with db.tx(self.conn):
            inventory.configure(self.conn, seed.WINDOWS_PRO_SKU, 'tracked', 1, 0, None, 1, 100, 'test')
        store.run(self.conn, 'UPDATE products SET active=1 WHERE sku=?', (seed.WINDOWS_PRO_SKU,))
        order = store.create_order(self.conn, 7, seed.WINDOWS_PRO_SKU, '', 100)
        store.expire_orders(self.conn, order['expires_at'])
        with db.tx(self.conn):
            inventory.configure(self.conn, seed.WINDOWS_PRO_SKU, 'tracked', 0, 0, None, 1, order['expires_at'], 'test')
        paid = store.force_paid(self.conn, order['id'], order['expires_at'] + 1)
        self.shop.send_out = AsyncMock()
        self.shop.tell = AsyncMock()
        asyncio.run(self.shop.tell_paid(paid))
        self.shop.send_out.assert_not_awaited()
        self.shop.tell.assert_awaited_once()

    def test_notice_template_escapes_input_and_keeps_order_information(self):
        graph = flows.default_graph()
        graph['templates']['paid'] = 'Спасибо, {name}! Заказ {order}'
        saved = flows.save(self.conn, graph, 0, 1, 100)
        flows.publish(self.conn, saved['revision'], 1, 100)
        store.upsert_user(self.conn, 7, 'buyer', '<Buyer>', 100)
        message = self.shop.notice('paid', 'Статус заказа', 'abc123', 7)
        self.assertIn('&lt;Buyer&gt;', message)
        self.assertIn('abc123', message)
        self.assertIn('Статус заказа', message)

    def test_custom_banner_only_reads_the_designated_media_folder(self):
        data = Path(self.temp.name)
        folder = data / 'storefront'
        folder.mkdir()
        image = folder / ('a' * 64 + '.png')
        image.touch()
        self.shop.cfg = dict(CFG_SBP, data=data)
        self.assertEqual(self.shop.flow_banner('/pocket-shop/v1/media/' + image.name), image)
        self.assertIsNone(self.shop.flow_banner('/pocket-shop/v1/media/../../secret.png'))


if __name__ == '__main__':
    unittest.main()
