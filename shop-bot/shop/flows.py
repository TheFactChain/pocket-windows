"""Published shop navigation graphs and owner-editable drafts."""
import copy
import hashlib
import html
import json
import re
import secrets
import sqlite3
import time

from . import db

MIGRATIONS = [
    "CREATE TABLE shop_flows (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, draft TEXT NOT NULL, published INTEGER)",
    "CREATE TABLE shop_flow_versions (id INTEGER PRIMARY KEY AUTOINCREMENT, graph TEXT NOT NULL, owner INTEGER NOT NULL, created_at INTEGER NOT NULL)",
]

NATIVES = {'home', 'catalog', 'section', 'product', 'quantity', 'checkout', 'profile', 'support', 'orders', 'proxies',
           'country', 'term', 'order_result', 'rules'}
ACTIONS = {'home', 'catalog', 'profile', 'support', 'orders', 'proxies', 'telegram'}
FIELDS = {'availability', 'category', 'choice'}
IDENTIFIER = re.compile(r'^[A-Za-z0-9_-]{1,24}$')
CONTROLS = {
    'profile': [('pxs', 'Мои прокси', '🔒'), ('orders', 'Мои заказы', '📦'),
                ('promo', 'Промокод', '🏷'), ('referral', 'Реферальная программа', '⭐️'), ('back', 'Назад', '⬅️')],
    'support': [('back', 'Назад', '⬅️')],
    'orders': [('pay', 'Оплатить заказ №{order}', '💳'), ('back', 'Назад', '⬅️')],
    'proxies': [('back', 'Назад', '⬅️')],
    'rules': [('offer', 'Оферта', '📝'), ('refund', 'Возврат', '💸'),
              ('privacy', 'Политика данных', '🔒'), ('agreement', 'Соглашение', '📄'), ('back', 'Назад', '⬅️')],
    'country': [('back', 'Назад', '⬅️')],
    'term': [('back', 'Назад', '⬅️')],
    'product': [('quantity-down', '−', ''), ('quantity', '{count} шт.', ''),
                ('quantity-up', '+', ''), ('buy', 'Купить за {price}', '🛒'), ('back', 'Назад', '⬅️')],
    'quantity': [('quantity-down', '−', ''), ('quantity', '{count} шт.', ''),
                 ('quantity-up', '+', ''), ('buy', 'Купить за {price}', '🛒'), ('back', 'Назад', '⬅️')],
    'checkout': [('paid', 'Я оплатил', ''), ('back', 'Назад', '⬅️')],
}


def default_graph():
    graphs = {}
    for channel in ('telegram', 'web'):
        account_menu = 'profile' if channel == 'telegram' else 'home'
        graphs[channel] = {
            'nodes': [
                {'id': channel + '-entry', 'type': 'entry', 'position': {'x': 0, 'y': 100}, 'data': {'title': 'Вход'}},
                {'id': channel + '-home', 'type': 'screen', 'position': {'x': 260, 'y': 100}, 'data': {'title': 'Главная', 'native': 'home'}},
                {'id': channel + '-catalog', 'type': 'screen', 'position': {'x': 540, 'y': 100}, 'data': {'title': 'Каталог', 'native': 'catalog'}},
                {'id': channel + '-product', 'type': 'screen', 'position': {'x': 820, 'y': 100}, 'data': {'title': 'Карточка товара', 'native': 'product'}},
                {'id': channel + '-quantity', 'type': 'screen', 'position': {'x': 1100, 'y': 100}, 'data': {'title': 'Количество', 'native': 'quantity'}},
                {'id': channel + '-checkout', 'type': 'screen', 'position': {'x': 1380, 'y': 100}, 'data': {'title': 'Оформление заказа', 'native': 'checkout'}},
                {'id': channel + '-section', 'type': 'screen', 'position': {'x': 680, 'y': 280}, 'data': {'title': 'Раздел товаров', 'native': 'section'}},
                {'id': channel + '-profile', 'type': 'screen', 'position': {'x': 540, 'y': 460}, 'data': {'title': 'Профиль', 'native': 'profile'}},
                {'id': channel + '-support', 'type': 'screen', 'position': {'x': 540, 'y': 640}, 'data': {'title': 'Поддержка', 'native': 'support'}},
                {'id': channel + '-orders', 'type': 'screen', 'position': {'x': 820, 'y': 460}, 'data': {'title': 'Мои заказы', 'native': 'orders'}},
                {'id': channel + '-proxies', 'type': 'screen', 'position': {'x': 820, 'y': 640}, 'data': {'title': 'Мои прокси', 'native': 'proxies'}},
            ],
            'edges': [
                {'id': channel + '-start', 'source': channel + '-entry', 'target': channel + '-home'},
                {'id': channel + '-browse', 'source': channel + '-home', 'target': channel + '-catalog'},
                {'id': channel + '-catalog-section', 'source': channel + '-catalog', 'target': channel + '-section'},
                {'id': channel + '-section-product', 'source': channel + '-section', 'target': channel + '-product'},
                {'id': channel + '-product-quantity', 'source': channel + '-product', 'target': channel + '-quantity'},
                {'id': channel + '-quantity-checkout', 'source': channel + '-quantity', 'target': channel + '-checkout'},
                {'id': channel + '-home-profile', 'source': channel + '-home', 'target': channel + '-profile'},
                {'id': channel + '-home-support', 'source': channel + '-home', 'target': channel + '-support'},
                {'id': channel + '-' + account_menu + '-orders', 'source': channel + '-' + account_menu, 'target': channel + '-orders'},
                {'id': channel + '-' + account_menu + '-proxies', 'source': channel + '-' + account_menu, 'target': channel + '-proxies'},
            ],
        }
    telegram = graphs['telegram']
    for key, label, x, y in (('country', 'Страна прокси', 620, -105), ('term', 'Срок прокси', 890, -105),
                             ('order_result', 'Результат оплаты', 1600, 100), ('rules', 'Правила', 560, 810)):
        telegram['nodes'].append({'id': 'telegram-' + key, 'type': 'screen', 'position': {'x': x, 'y': y},
                                  'data': {'title': label, 'native': key}})
    for start, target in (('home', 'country'), ('country', 'term'), ('term', 'quantity'), ('checkout', 'order_result'), ('home', 'rules')):
        telegram['edges'].append({'id': start + '-' + target, 'source': 'telegram-' + start, 'target': 'telegram-' + target})
    graphs['templates'] = {}
    return graphs


class ValidationError(ValueError):
    def __init__(self, message, node):
        super().__init__(message)
        self.node = node


def _bad(message, node=None):
    raise ValidationError(message, node)


def validate(graph, *, draft=False):
    if not isinstance(graph, dict) or set(graph) != {'telegram', 'web', 'templates'} or not isinstance(graph['templates'], dict):
        _bad('Некорректная структура сценариев')
    for name, value in graph['templates'].items():
        if name not in ('paid', 'delivered', 'stock_wait', 'proxy_renewal') or not isinstance(value, str) or len(value) > 4000:
            _bad('Некорректный шаблон уведомления')
    try:
        raw = json.dumps(graph, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError):
        _bad('Сценарий содержит недопустимые данные')
    if len(raw.encode('utf-8')) > 1024 * 1024:
        _bad('Сценарий слишком большой')
    for channel in ('telegram', 'web'):
        flow = graph[channel]
        if not isinstance(flow, dict) or not isinstance(flow.get('nodes'), list) or not isinstance(flow.get('edges'), list):
            _bad('Некорректная схема ' + channel)
        if len(flow['nodes']) > 200 or len(flow['edges']) > 500:
            _bad('Слишком много элементов')
        nodes, outgoing = {}, {}
        for node in flow['nodes']:
            if not isinstance(node, dict):
                _bad('Некорректный узел')
            nid, kind, data = node.get('id'), node.get('type'), node.get('data')
            if not isinstance(nid, str) or not IDENTIFIER.fullmatch(nid) or nid in nodes:
                _bad('Некорректный или повторяющийся идентификатор узла')
            if kind not in ('entry', 'screen', 'condition', 'action') or not isinstance(data, dict):
                _bad('Некорректный тип узла', nid)
            if data.get('native') is not None and data['native'] not in NATIVES:
                _bad('Неизвестный встроенный экран', nid)
            if kind == 'action' and data.get('action') not in ACTIONS:
                _bad('Неизвестное действие', nid)
            if kind == 'condition' and data.get('field') not in FIELDS:
                _bad('Неизвестное условие', nid)
            if kind == 'condition' and data['field'] in ('availability', 'category') and not (draft and not data.get('sku')) and (
                    not isinstance(data.get('sku'), str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,31}', data['sku'])):
                _bad('Укажи код товара для условия', nid)
            if kind == 'condition' and data['field'] == 'availability' and data.get('value') not in (('true', 'false', '') if draft else ('true', 'false')):
                _bad('Наличие задаётся как true или false', nid)
            for field, limit in (('title', 100), ('text', 4000), ('icon', 40), ('banner', 200)):
                value = data.get(field, '')
                if not isinstance(value, str) or len(value) > limit:
                    _bad('Некорректное поле ' + field, nid)
            buttons = data.get('buttons', [])
            if not isinstance(buttons, list) or len(buttons) > 50:
                _bad('Некорректные кнопки', nid)
            seen = set()
            for button in buttons:
                if not isinstance(button, dict) or not isinstance(button.get('id'), str) or not IDENTIFIER.fullmatch(button['id']) or button['id'] in seen:
                    _bad('Некорректный идентификатор кнопки', nid)
                if not isinstance(button.get('label'), str) or not 1 <= len(button['label']) <= 64:
                    _bad('Некорректная подпись кнопки', nid)
                if not isinstance(button.get('icon', ''), str) or len(button.get('icon', '')) > 40:
                    _bad('Некорректная иконка кнопки', nid)
                seen.add(button['id'])
            controls = data.get('controls', [])
            allowed = {item[0] for item in CONTROLS.get(data.get('native'), ())}
            if not isinstance(controls, list) or len(controls) > 20:
                _bad('Некорректные системные кнопки', nid)
            control_ids = set()
            for control in controls:
                if (not isinstance(control, dict) or control.get('id') not in allowed
                        or control['id'] in control_ids or not isinstance(control.get('label'), str)
                        or not 1 <= len(control['label']) <= 64 or not isinstance(control.get('icon', ''), str)
                        or len(control.get('icon', '')) > 40):
                    _bad('Некорректная системная кнопка', nid)
                control_ids.add(control['id'])
            layout = data.get('puck')
            if layout is not None:
                if channel != 'web' or not isinstance(layout, dict) or not isinstance(layout.get('content'), list):
                    _bad('Некорректная страница', nid)
                for block in layout['content']:
                    if (not isinstance(block, dict) or block.get('type') not in ('Heading', 'Text', 'Image', 'Button', 'Telegram')
                            or not isinstance(block.get('props'), dict)):
                        _bad('На странице есть неизвестный блок', nid)
                    props = block['props']
                    if any(not isinstance(value, str) or len(value) > 4000 for key, value in props.items() if key != 'puck'):
                        _bad('Некорректное значение в блоке страницы', nid)
                    if block['type'] == 'Image':
                        url = props.get('src', '')
                        if url and not (url.startswith('https://') or re.fullmatch(r'/pocket-shop/v1/(?:media|banner|emoji)/[A-Za-z0-9_.-]+', url)):
                            _bad('У изображения должна быть HTTPS-ссылка или файл из медиатеки', nid)
                    if not draft and block['type'] == 'Button' and props.get('target') not in seen:
                        _bad('Укажи код кнопки на схеме в блоке страницы', nid)
            nodes[nid] = node
            outgoing[nid] = []
        entries = [node for node in nodes.values() if node['type'] == 'entry']
        if len(entries) != 1:
            _bad('Нужен один вход для ' + channel)
        edge_ids = set()
        for edge in flow['edges']:
            if not isinstance(edge, dict) or not isinstance(edge.get('id'), str) or edge['id'] in edge_ids:
                _bad('Некорректная связь')
            edge_ids.add(edge['id'])
            source, target = edge.get('source'), edge.get('target')
            if source not in nodes or target not in nodes:
                _bad('Связь ведёт к отсутствующему экрану')
            outgoing[source].append(edge)
        if draft:
            continue
        for nid, node in nodes.items():
            edges = outgoing[nid]
            if node['type'] == 'entry' and len(edges) != 1:
                _bad('Вход должен вести к одному экрану', nid)
            if node['type'] == 'condition' and sorted(edge.get('sourceHandle') for edge in edges if isinstance(edge.get('sourceHandle'), str)) != ['false', 'true']:
                _bad('Условие должно иметь ветки true и false', nid)
            if node['type'] == 'screen':
                rows = [button.get('row') for button in node['data'].get('buttons', [])]
                if channel == 'telegram' and any(row is not None and rows[i:i + 9].count(row) == 9 for i, row in enumerate(rows)):
                    _bad('На экране «%s» больше 8 кнопок в одном ряду, Telegram столько не покажет' % (node['data'].get('title') or nid), nid)
                handles = [edge.get('sourceHandle') for edge in edges]
                for button in node['data'].get('buttons', []):
                    if handles.count(button['id']) != 1:
                        _bad('Кнопка «%s» на экране «%s» никуда не ведёт' % (button['label'], node['data'].get('title') or nid), nid)
                    target = nodes[next(edge['target'] for edge in edges if edge.get('sourceHandle') == button['id'])]
                    if channel == 'telegram' and dead_end(target, node):
                        _bad('Кнопка «%s» ведёт на шаблон «%s», в боте это откроет Главную. Выбери конкретный раздел или товар'
                             % (button['label'], target['data'].get('title') or target['id']), nid)
                    if channel == 'telegram' and len(callback_data(999999999, nid, button['id']).encode('utf-8')) > 64:
                        _bad('Слишком длинный идентификатор кнопки', nid)
        visiting, done = set(), set()
        def visit(nid):
            if nid in visiting:
                _bad('Автоматический цикл', nid)
            if nid in done or nodes[nid]['type'] not in ('entry', 'condition'):
                return
            visiting.add(nid)
            for edge in outgoing[nid]:
                visit(edge['target'])
            visiting.remove(nid)
            done.add(nid)
        for nid in nodes:
            visit(nid)
    return graph


def dead_end(target, source=None):
    """Generic template screens that the bot cannot open from a button (see Shop.show_flow_node)."""
    data = target['data']
    native = data.get('native')
    if native == 'section':
        return not data.get('section')
    if native in ('product', 'checkout'):
        return not data.get('sku')
    if native == 'quantity':  # term buttons carry the chosen country and term into the quantity screen
        return not data.get('sku') and (source or {}).get('data', {}).get('native') != 'term'
    return False


def _row(conn):
    return conn.execute('SELECT revision,draft,published FROM shop_flows WHERE id=1').fetchone()


def editable_graph(conn, graph):
    """Expose the existing menu as actual editable buttons, without rewriting stored versions."""
    graph = copy.deepcopy(graph)
    flow = graph['telegram']
    nodes = {node['id']: node for node in flow['nodes']}
    native = {node['data'].get('native'): node for node in flow['nodes'] if node['type'] == 'screen'}
    home = native.get('home')
    if home and not home['data'].get('managed') and not home['data'].get('buttons'):
        try:
            from . import texts
            text = texts.home('{name}', 'от 390 ₽')
            home['data']['text'] = html.unescape(re.sub(r'<[^>]+>', '', text))
        except (ImportError, AttributeError):
            home['data']['text'] = 'Привет, {name}!'
        home['data']['banner'] = '/pocket-shop/v1/banner/store-front.png'
        home['data']['managed'] = True
        destinations = (
            ('proxy', 'ISP-прокси от 390 ₽', '🌐', 'country', 0),
            ('catalog', 'Каталог', '🛍', 'catalog', 1),
            ('profile', 'Профиль', '👤', 'profile', 2),
            ('support', 'Поддержка', '💬', 'support', 2),
            ('rules', 'Правила магазина', 'ℹ️', 'rules', 3),
        )
        home['data']['buttons'] = []
        for ident, label, icon, target, row in destinations:
            if target not in native:
                continue
            home['data']['buttons'].append({'id': ident, 'label': label, 'icon': icon, 'row': row})
            flow['edges'].append({'id': 'actual-home-' + ident, 'source': home['id'],
                                  'sourceHandle': ident, 'target': native[target]['id']})
    catalog = native.get('catalog')
    if catalog and not catalog['data'].get('managed') and not catalog['data'].get('buttons'):
        try:
            from . import store, texts
            sections = store.grouped(conn)
            catalog['data']['text'] = html.unescape(re.sub(r'<[^>]+>', '', texts.catalog_text()))
        except (ImportError, AttributeError, sqlite3.OperationalError):
            sections = []
        if sections:
            catalog['data']['managed'] = True
            catalog['data']['buttons'] = []
            catalog['data']['catalog_known'] = [section['key'] for section in sections]
            for section in sections:
                key = section['key']
                ident = 's' + hashlib.sha256(key.encode()).hexdigest()[:12]
                if key == 'proxy' and native.get('country'):
                    target = native['country']['id']
                    label = 'ISP-прокси от 390 ₽'
                else:
                    target = 'section-' + ident
                    label = section['title']
                    if target not in nodes:
                        node = {'id': target, 'type': 'screen', 'position': {'x': 800, 'y': 100 + len(nodes) * 30},
                                'data': {'title': label, 'native': 'section', 'section': key}}
                        flow['nodes'].append(node)
                        nodes[target] = node
                catalog['data']['buttons'].append({'id': ident, 'label': label,
                                                   'icon': section['logo'] or section['emoji'], 'section': key})
                flow['edges'].append({'id': 'actual-catalog-' + ident, 'source': catalog['id'],
                                      'sourceHandle': ident, 'target': target})
            if home:
                catalog['data']['buttons'].append({'id': 'back', 'label': 'Назад', 'icon': '⬅️'})
                flow['edges'].append({'id': 'actual-catalog-back', 'source': catalog['id'],
                                      'sourceHandle': 'back', 'target': home['id']})
    try:
        from . import store, texts
        grouped = {section['key']: section for section in store.grouped(conn)}
    except (ImportError, AttributeError, sqlite3.OperationalError):
        grouped = {}
    if catalog and 'catalog_known' in catalog['data']:
        for key, section in grouped.items():
            if key in catalog['data']['catalog_known']:
                continue
            catalog['data']['catalog_known'].append(key)
            ident = 's' + hashlib.sha256(key.encode()).hexdigest()[:12]
            target = native['country']['id'] if key == 'proxy' and native.get('country') else 'section-' + ident
            if target not in nodes:
                node = {'id': target, 'type': 'screen', 'position': {'x': 800, 'y': 100 + len(nodes) * 30},
                        'data': {'title': section['title'], 'native': 'section', 'section': key}}
                flow['nodes'].append(node)
                nodes[target] = node
            label = 'ISP-прокси от 390 ₽' if key == 'proxy' else section['title']
            button = {'id': ident, 'label': label, 'icon': section['logo'] or section['emoji'], 'section': key}
            at = next((i for i, item in enumerate(catalog['data']['buttons']) if item['id'] == 'back'),
                      len(catalog['data']['buttons']))
            catalog['data']['buttons'].insert(at, button)
            flow['edges'].append({'id': 'actual-catalog-' + ident, 'source': catalog['id'],
                                  'sourceHandle': ident, 'target': target})
    for node in list(flow['nodes']):
        data = node['data']
        section = grouped.get(data.get('section'))
        if data.get('native') != 'section' or not section:
            continue
        if not data.get('managed') and not data.get('buttons'):
            data['managed'] = True
            data['text'] = html.unescape(re.sub(r'<[^>]+>', '', texts.section(section)))
            data['buttons'] = []
            data['products_known'] = []
        if 'products_known' not in data:
            continue
        for product in section['items']:
            if product['sku'] in data['products_known']:
                continue
            data['products_known'].append(product['sku'])
            ident = 'p' + hashlib.sha256(product['sku'].encode()).hexdigest()[:12]
            target = 'product-' + ident
            if target not in nodes:
                item = {'id': target, 'type': 'screen',
                        'position': {'x': node['position']['x'] + 280, 'y': node['position']['y']},
                        'data': {'title': product['title'], 'native': 'product', 'sku': product['sku']}}
                flow['nodes'].append(item)
                nodes[target] = item
            label = '%s, {price}' % product['title'][:45]
            button = {'id': ident, 'label': label, 'icon': product['logo'] or product['emoji'], 'sku': product['sku']}
            at = next((i for i, item in enumerate(data['buttons']) if item['id'] == 'back'), len(data['buttons']))
            data['buttons'].insert(at, button)
            flow['edges'].append({'id': 'actual-' + node['id'] + '-' + ident,
                                  'source': node['id'], 'sourceHandle': ident, 'target': target})
        if catalog and not any(button['id'] == 'back' for button in data['buttons']):
            data['buttons'].append({'id': 'back', 'label': 'Назад', 'icon': '⬅️'})
            flow['edges'].append({'id': 'actual-back-' + node['id'], 'source': node['id'],
                                  'sourceHandle': 'back', 'target': catalog['id']})
    country, term, quantity = (native.get(name) for name in ('country', 'term', 'quantity'))
    if country and term and not country['data'].get('managed') and not country['data'].get('buttons'):
        from . import youproxy
        country['data'].update({
            'managed': True, 'dynamic': 'country',
            'text': '🌐 ISP-прокси\nСтатический IP в одни руки и выдача после оплаты.\n\n'
                    '7 дней за {week_price}\n30 дней за {month_price}\n\n🌐 Выбери страну',
            'buttons': [{'id': 'country-' + code, 'label': title + (' (рекомендуем)' if code == 'USA' else '')}
                        for code, title in youproxy.SALE_COUNTRIES.items()],
        })
        flow['edges'].extend({'id': 'actual-country-' + code, 'source': country['id'],
                              'sourceHandle': 'country-' + code, 'target': term['id']}
                             for code in youproxy.SALE_COUNTRIES)
    if term and quantity and not term['data'].get('managed') and not term['data'].get('buttons'):
        term['data'].update({
            'managed': True, 'dynamic': 'term',
            'text': '🌐 {country}\n\nВыбери срок подключения.',
            'buttons': [{'id': 'term-7', 'label': '7 дней за {price}', 'icon': '📅'},
                        {'id': 'term-30', 'label': '30 дней за {price}', 'icon': '📅'}],
        })
        flow['edges'].extend({'id': 'actual-term-' + days, 'source': term['id'],
                              'sourceHandle': 'term-' + days, 'target': quantity['id']}
                             for days in ('7', '30'))
    for item in flow['nodes']:
        data = item['data']
        if data.get('native') in CONTROLS and 'controls' not in data:
            data['controls'] = [{'id': key, 'label': label, 'icon': icon}
                                for key, label, icon in CONTROLS[data['native']]]
    web = graph['web']
    web_nodes = {node['id']: node for node in web['nodes']}
    web_home = next((node for node in web['nodes'] if node['data'].get('native') == 'home'), None)
    web_catalog = next((node for node in web['nodes'] if node['data'].get('native') == 'catalog'), None)
    if web_home and web_catalog and not web_home['data'].get('managed') and not (
            web_home['data'].get('buttons') or web_home['data'].get('text') or web_home['data'].get('puck')):
        web_home['data'].update({
            'managed': True,
            'title': 'ISP-прокси и сопровождение онлайн-сервисов',
            'text': 'Статические IP с готовыми профилями для браузеров и приложений от 390 ₽. '
                    'В каталоге также есть консультация по KYC в Claude.',
            'buttons': [{'id': 'telegram', 'label': 'Открыть магазин'},
                        {'id': 'catalog', 'label': 'Каталог товаров'}],
        })
        if 'web-telegram' not in web_nodes:
            web['nodes'].append({'id': 'web-telegram', 'type': 'action', 'position': {'x': 540, 'y': -80},
                                 'data': {'title': 'Открыть магазин в Telegram', 'action': 'telegram'}})
        web['edges'].extend([
            {'id': 'web-home-actual-telegram', 'source': web_home['id'],
             'sourceHandle': 'telegram', 'target': 'web-telegram'},
            {'id': 'web-home-actual-catalog', 'source': web_home['id'],
             'sourceHandle': 'catalog', 'target': web_catalog['id']},
        ])
        web['baseline'] = {'nodes': [{'id': item['id'], 'type': item['type'], 'data': copy.deepcopy(item['data'])}
                                    for item in web['nodes']], 'edges': copy.deepcopy(web['edges'])}
    return graph


def state(conn):
    row = _row(conn)
    versions = [dict(v) for v in conn.execute('SELECT id,created_at FROM shop_flow_versions ORDER BY id DESC LIMIT 50')]
    return {'revision': row['revision'] if row else 0, 'graph': editable_graph(conn, json.loads(row['draft']) if row else default_graph()),
            'published': row['published'] if row else None, 'versions': versions}


def save(conn, graph, expected, owner, now):
    validate(graph, draft=True)
    payload = json.dumps(graph, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    with db.tx(conn):
        row = _row(conn)
        revision = row['revision'] if row else 0
        if type(expected) is not int or expected != revision:
            _bad('Черновик уже изменён, обнови страницу')
        if row:
            conn.execute('UPDATE shop_flows SET revision=?,draft=? WHERE id=1', (revision + 1, payload))
        else:
            conn.execute('INSERT INTO shop_flows(id,revision,draft) VALUES(1,?,?)', (1, payload))
    return state(conn)


def publish(conn, expected, owner, now):
    with db.tx(conn):
        row = _row(conn)
        revision = row['revision'] if row else 0
        if type(expected) is not int or expected != revision:
            _bad('Черновик уже изменён, обнови страницу')
        graph = json.loads(row['draft']) if row else default_graph()
        validate(graph)
        payload = json.dumps(graph, ensure_ascii=False, separators=(',', ':'))
        vid = conn.execute('INSERT INTO shop_flow_versions(graph,owner,created_at) VALUES(?,?,?)', (payload, owner, now)).lastrowid
        if row:
            conn.execute('UPDATE shop_flows SET published=?,revision=revision+1 WHERE id=1', (vid,))
        else:
            conn.execute('INSERT INTO shop_flows(id,revision,draft,published) VALUES(1,1,?,?)', (payload, vid))
    return state(conn)


def rollback(conn, version, owner, now):
    """Make the chosen version (or the original storefront) both live and the draft shown on the board."""
    with db.tx(conn):
        if version is not None:
            row = conn.execute('SELECT graph FROM shop_flow_versions WHERE id=?', (version,)).fetchone()
            if not row:
                _bad('Версия не найдена')
            validate(json.loads(row['graph']), draft=True)  # it was live already; newer publish rules must not lock it out
            draft = row['graph']
        else:
            draft = json.dumps(default_graph(), ensure_ascii=False, separators=(',', ':'))
        if _row(conn):
            conn.execute('UPDATE shop_flows SET published=?,draft=?,revision=revision+1 WHERE id=1', (version, draft))
        else:
            conn.execute('INSERT INTO shop_flows(id,revision,draft,published) VALUES(1,1,?,?)', (draft, version))
    return state(conn)


def public(conn, version=None):
    row = _row(conn)
    version = version if version is not None else (row['published'] if row else None)
    found = conn.execute('SELECT graph FROM shop_flow_versions WHERE id=?', (version,)).fetchone() if version else None
    graph = json.loads(found['graph']) if found else None
    if graph and any('catalog_known' in node['data'] for node in graph['telegram']['nodes']):
        graph = editable_graph(conn, graph)
    return {'published': version if found else None, 'graph': graph}


def preview(conn, graph, channel, node):
    validate(graph, draft=True)
    if channel not in ('telegram', 'web'):
        _bad('Неизвестный канал')
    item = next((n for n in graph[channel]['nodes'] if n['id'] == node), None)
    if not item:
        _bad('Экран не найден')
    data = item['data']
    result = {'node': copy.deepcopy(item), 'text': data.get('text', '').replace('{name}', 'Покупатель'),
              'buttons': copy.deepcopy(data.get('buttons', [])), 'banner': data.get('banner', ''),
              'dynamic_note': ''}
    if channel != 'telegram':
        return result
    from . import inventory, store, texts, youproxy
    controls = {control['id']: control for control in data.get('controls', [])}
    def sample(ident, fallback, **values):
        control = copy.deepcopy(controls.get(ident, {'id': ident, 'label': fallback}))
        for key, value in values.items():
            control['label'] = control['label'].replace('{' + key + '}', value)
        return control
    sku = data.get('sku') or (youproxy.SKU if data.get('native') in ('country', 'term', 'quantity') else '')
    try:
        product = store.product(conn, sku) if sku else None
        if data.get('native') == 'product' and product:
            stock = inventory.info(conn, sku, int(time.time()))
            actual = html.unescape(re.sub(r'<[^>]+>', '', texts.product(product, total=product['price_kop'], qty=1)))
            result['text'] = (result['text'] + '\n\n' if result['text'] else '') + actual
            if stock['available'] == 0:
                result['text'] += '\n\n📦 Нет в наличии'
                result['buttons'].append(sample('back', 'Назад'))
            else:
                if store.bulk_prices(product):
                    result['buttons'].extend([sample('quantity-down', '−'), sample('quantity', '{count} шт.', count='1'),
                                              sample('quantity-up', '+')])
                result['buttons'].extend([sample('buy', 'Купить за {price}', price=texts.rub(product['price_kop'])),
                                          sample('back', 'Назад')])
            result['dynamic_note'] = 'Пример для одной штуки. Итог зависит от количества и бонусов покупателя.'
        elif data.get('native') in ('country', 'term') and product:
            result['text'] = (result['text'].replace('{country}', '🇺🇸 США')
                              .replace('{week_price}', texts.rub(youproxy.WEEK_PRICE_KOP))
                              .replace('{month_price}', texts.rub(product['price_kop'])))
            for button in result['buttons']:
                match = re.fullmatch(r'term-(7|30)', button['id'])
                if match:
                    button['label'] = button['label'].replace('{price}', texts.rub(youproxy.plan_price(product, int(match.group(1)))))
            result['buttons'].append(sample('back', 'Назад'))
            result['dynamic_note'] = 'Пример. В магазине показаны страны, доступные у поставщика.'
        elif data.get('native') == 'quantity' and product:
            result['text'] += ('\n\n' if result['text'] else '') + '🌐 ISP-прокси\n🇺🇸 США, 7 дней\n\nВыбрано 1 шт.\nК оплате ' + texts.rub(youproxy.WEEK_PRICE_KOP)
            result['buttons'].extend([sample('quantity-down', '−'), sample('quantity', '{count} шт.', count='1'),
                                      sample('quantity-up', '+'), sample('buy', 'Купить за {price}', price=texts.rub(youproxy.WEEK_PRICE_KOP)),
                                      sample('back', 'Назад')])
            result['dynamic_note'] = 'Пример для США и недели. Цена зависит от срока и количества.'
        elif data.get('native') in ('profile', 'support', 'rules', 'orders', 'proxies', 'checkout'):
            result['buttons'].extend(sample(control['id'], control['label'], order='12345678')
                                     for control in data.get('controls', []))
            result['dynamic_note'] = 'Пример. Доступные действия зависят от покупателя и состояния заказа.'
    except (sqlite3.OperationalError, KeyError):
        result['dynamic_note'] = 'Пример появится после выбора товара.'
    return result


def resolve(graph, channel, node_id, context=None):
    flow = graph[channel]
    nodes = {n['id']: n for n in flow['nodes']}
    node = nodes.get(node_id)
    visited = set()
    while node and node['type'] in ('entry', 'condition'):
        if node['id'] in visited:
            return None
        visited.add(node['id'])
        edges = [e for e in flow['edges'] if e['source'] == node['id']]
        if node['type'] == 'condition':
            data = node['data']
            lookup = (context or {}).get('lookup')
            value = lookup(data) if lookup and data['field'] in ('availability', 'category') else (context or {}).get(data['field'])
            handle = 'true' if value == data.get('value') else 'false'
            edges = [e for e in edges if e.get('sourceHandle') == handle]
        node = nodes.get(edges[0]['target']) if len(edges) == 1 else None
    return node


def next_node(graph, channel, node_id, button_id, context=None):
    edges = [edge for edge in graph[channel]['edges'] if edge['source'] == node_id and edge.get('sourceHandle') == button_id]
    return resolve(graph, channel, edges[0]['target'], context) if len(edges) == 1 else None


def callback_data(version, node, button):
    return 'fg:%s:%s:%s' % (version, node, button)


def parse_callback(value):
    parts = value.split(':')
    if len(parts) != 4 or parts[0] != 'fg' or not parts[1].isdigit():
        return None
    if not IDENTIFIER.fullmatch(parts[2]) or not IDENTIFIER.fullmatch(parts[3]):
        return None
    return int(parts[1]), parts[2], parts[3]


def remember_path(conn, user_id, version, path, now, choices=None):
    if not path or len(path) > 30:
        raise ValueError('Слишком длинный путь по магазину.')
    token = secrets.token_hex(8)
    value = json.dumps({'user': user_id, 'version': version, 'path': path, 'choices': choices or {},
                        'expires': now + 7 * 86400})
    with db.tx(conn):
        conn.execute('INSERT INTO kv(key,value) VALUES (?,?)', ('flow-path:' + token, value))
    return token


def read_path(conn, token, user_id, now):
    if not re.fullmatch(r'[0-9a-f]{16}', token):
        return None
    row = conn.execute('SELECT value FROM kv WHERE key=?', ('flow-path:' + token,)).fetchone()
    if not row:
        return None
    value = json.loads(row['value'])
    if value['user'] != user_id or value['expires'] <= now:
        return None
    return value


def purge_paths(conn, now):
    with db.tx(conn):
        conn.execute("DELETE FROM kv WHERE key LIKE 'flow-path:%' AND json_extract(value,'$.expires')<=?", (now,))
