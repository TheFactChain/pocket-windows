"""Private subscription links for the buyer's active ISP proxies."""
import hashlib
import hmac
import re
import time
from urllib.parse import quote

from aiohttp import web

from . import store, youproxy

PATH = '/pocket-shop/v1/proxy-subscription/'
BASE = 'https://shop.polove.ru' + PATH
ORDER_ID = re.compile(r'[a-f0-9]{8}\Z')
SIGNATURE = re.compile(r'[a-f0-9]{64}\Z')
HEADERS = {'Cache-Control': 'private, no-store', 'Pragma': 'no-cache',
           'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff'}


def url(key, order_id):
    if not key or not ORDER_ID.fullmatch(order_id):
        return ''
    signature = hmac.new(key, b'proxy-subscription:' + order_id.encode('ascii'), hashlib.sha256).hexdigest()
    return BASE + order_id + '/' + signature


def add_routes(app, conn, key):
    async def subscription(request):
        order_id = request.match_info['order']
        signature = request.match_info['signature']
        expected = url(key, order_id) if ORDER_ID.fullmatch(order_id) else ''
        if not expected or not SIGNATURE.fullmatch(signature) or not hmac.compare_digest(expected.rsplit('/', 1)[-1], signature):
            return web.Response(status=404, headers=HEADERS)
        order = store.order(conn, order_id)
        if not order or order['status'] != store.DELIVERED or order['sku'] != youproxy.SKU:
            return web.Response(status=404, headers=HEADERS)
        now = int(time.time())
        lines = []
        for item in store.isp_profiles_for_order(conn, order_id, order['user_id'], now):
            title = 'Резидентский прокси ' + youproxy.COUNTRIES[item['country']]
            lines.append('socks://%s:%s@%s:%d#%s' % (
                quote(item['login'], safe=''), quote(item['password'], safe=''),
                item['host'], item['socks_port'], quote(title, safe='')))
        if not lines:
            return web.Response(status=404, headers=HEADERS)
        return web.Response(text='\n'.join(lines) + '\n', content_type='text/plain',
                            charset='utf-8', headers=HEADERS)

    app.router.add_get(PATH + '{order}/{signature}', subscription)
