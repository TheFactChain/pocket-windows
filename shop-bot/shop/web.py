"""HTTP side on loopback behind the TLS proxy: provider notifications and the catalog for the Launcher."""
import asyncio
import hmac
import json
import logging
import time

from aiohttp import web

from . import service, store
from .providers import BadNotification, ProviderError

MAX_BODY = 64 * 1024
log = logging.getLogger('shop')


def make_app(conn, providers, announce, link_key=b'', urls=None):
    """announce(outcome) is awaited after a payment changed state; it tells the buyer and the owner.
    link_key signs the buy links in the bot; urls are where the payment page sends the buyer back."""

    async def pay(request):
        """The buy button of the bot: a signed link, so nobody can open payments in the name of another buyer."""
        sku, source = request.match_info['sku'], request.query.get('s', '')[:20]
        try:
            user_id = int(request.match_info['uid'])
        except ValueError:
            return web.Response(status=404)
        expected = service.pay_sig(link_key, sku, user_id)
        if not providers or not link_key or not hmac.compare_digest(request.match_info['sig'], expected):
            return web.Response(status=403)
        provider = next(iter(providers.values()))
        try:
            url = await asyncio.to_thread(service.checkout, conn, provider, user_id, sku, source, int(time.time()), urls or {})
        except ProviderError:
            url = None
        if url is None:
            return web.Response(status=503, text='Оплата сейчас недоступна. Вернись в бота и попробуй позже или напиши в тех. поддержку.',
                                content_type='text/plain', charset='utf-8')
        raise web.HTTPFound(url)

    async def notify(request):
        name = request.match_info['provider']
        if name not in providers:
            return web.Response(status=404)
        body = request.query_string.encode() if request.method == 'GET' else await request.read()  # MONETA.RU may use either
        if len(body) > MAX_BODY:
            return web.Response(status=413)
        try:
            outcome = await asyncio.to_thread(service.notification, conn, providers, name, request.headers, body, int(time.time()))
        except BadNotification:
            return web.Response(status=403)
        except ProviderError:
            return web.Response(status=503)  # the provider will send the notice again
        if outcome is not None and outcome.kind not in ('pending', 'already', 'unknown'):
            try:
                await announce(outcome)
            except Exception:
                log.exception('announce')  # the payment is recorded; the background pass sends the missing card
        return web.Response(text=getattr(providers[name], 'ack', 'ok'))

    async def catalog(request):
        data = await asyncio.to_thread(store.catalog, conn, int(time.time()))
        return web.Response(text=json.dumps(data, ensure_ascii=False), content_type='application/json',
                            headers={'Cache-Control': 'max-age=300'})

    async def health(request):
        return web.Response(text='ok')

    app = web.Application(client_max_size=MAX_BODY)
    app.add_routes([web.get('/pocket-shop/v1/pay/{sku}/{uid}/{sig}', pay), web.post('/pocket-shop/v1/notify/{provider}', notify), web.get('/pocket-shop/v1/notify/{provider}', notify),
                    web.get('/pocket-shop/v1/catalog.json', catalog),
                    web.get('/pocket-shop/v1/health', health)])
    return app
