"""HTTP side on loopback behind the TLS proxy: provider notifications and the catalog for the Launcher."""
import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time

from aiohttp import web

from . import assistant, checkout_terms, db, fiscal, flows, isp_probe, metrics, office as office_api, proxy_subscription, seed, service, store, tickets, youproxy, youproxy_api
from .isp_work import quote_renewal
from .providers import BadNotification, ProviderError

MAX_BODY = 64 * 1024
log = logging.getLogger('shop')


def make_app(conn, providers, announce, link_key=b'', urls=None, support_key='', bot_username='', pictures=None, member_check=None, *, youproxy_key='', office=None, uploads=None, banners=None, on_order=None, agent_key=''):
    """announce(outcome) is awaited after a payment changed state; it tells the buyer and the owner.
    link_key signs the buy links in the bot; urls are where the payment page sends the buyer back."""

    async def pay(request):
        """The buy button of the bot: a signed link, so nobody can open payments in the name of another buyer."""
        sku, source = request.match_info['sku'], request.query.get('s', '')[:20]
        qty = int(request.query['q']) if request.query.get('q', '').isascii() and request.query.get('q', '').isdigit() and len(request.query['q']) < 4 else 1
        try:
            user_id = int(request.match_info['uid'])
        except ValueError:
            return web.Response(status=404)
        expected = service.pay_sig(link_key, sku, user_id, source, qty)
        if not providers or not link_key or not hmac.compare_digest(request.match_info['sig'], expected):
            return web.Response(status=403, text='Ссылка недействительна или устарела. Открой товар в боте заново.',
                                content_type='text/plain', charset='utf-8')
        purpose = request.headers.get('Sec-Purpose', '') + ' ' + request.headers.get('Purpose', '')
        if request.method == 'HEAD' or 'prefetch' in purpose.lower() or 'prerender' in purpose.lower():
            return web.Response(status=204, headers={'Cache-Control': 'no-store'})
        if store.user_banned(conn, user_id):
            return web.Response(status=403, text='Доступ ограничен.')
        try:
            member = await member_check(user_id) if member_check else None
        except Exception as error:
            log.warning('Subscription check failed: %s', type(error).__name__)
            member = None
        if member is None:
            return web.Response(status=503, text='Не удалось проверить подписку. Попробуй позже.', content_type='text/plain', charset='utf-8')
        if not member:
            return web.Response(status=403, text='Подпишись на канал и вернись в магазин: https://t.me/TheFactChain',
                                content_type='text/plain', charset='utf-8')
        item = store.product(conn, sku)
        if not item or not item['active'] or not conn.execute('SELECT 1 FROM users WHERE id=?', (user_id,)).fetchone():
            return web.Response(status=503, text='Заказ недоступен. Открой каталог в боте.')
        if not 1 <= qty <= store.MAX_QTY:
            return web.Response(status=400, text='Недопустимое количество.')
        plan = youproxy.plan_of(source) if sku == youproxy.SKU else None
        country = youproxy.country_of(source) if sku == youproxy.SKU else None
        if sku == youproxy.SKU and not store.is_renewal(source) and country not in youproxy.SALE_COUNTRIES:
            return web.Response(status=503, text='Этот вариант прокси снят с продажи.')
        now = int(time.time())
        details = checkout_terms.quote(conn, item, user_id, source, qty, now)
        if details is None:
            return web.Response(status=503, text='Подключение для продления недоступно.')
        qty, amount = details
        acceptance = None
        receipt_context = None
        if sku == 'test-rub' and item['section'] == store.HIDDEN:
            if amount != 100:
                return web.Response(status=503, text='Сумма тестовой оплаты должна быть 1 ₽.')
        else:
            if request.method == 'GET' and 'a' not in request.query:
                if bot_username:
                    raise web.HTTPFound('https://t.me/%s?start=checkout_%s' % (bot_username, sku),
                                        headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})
                return web.Response(status=410, text='Открой товар в боте заново, чтобы получить ссылку на оплату.')
            try:
                docs = checkout_terms.versions()
            except OSError:
                return web.Response(status=503, text='Документы временно недоступны. Попробуй позже.')
            if request.method == 'GET':
                pending_id, email = store.checkout_receipt(conn, user_id, sku, source, now, qty)
                receipt_context = (None if request.query.get('n') == '1' else pending_id, email)
                token = request.query['a']
            else:
                # An acceptance form already open in a browser can still be submitted until its token expires.
                if request.content_type != 'application/x-www-form-urlencoded' or (request.content_length or 0) > 1024:
                    return web.Response(status=403, text='Открой заказ в боте заново.')
                token = (await request.post()).get('accept')
            acceptance = checkout_terms.verify(link_key, user_id, item, source, qty, docs, token, now, amount, receipt_context)
            if acceptance is None:
                return web.Response(status=403, text='Ссылка устарела. Открой заказ в боте заново.')
        if plan:
            try:
                await asyncio.to_thread(youproxy_api.quote, youproxy_key, *plan, qty)
            except youproxy.SupplierError:
                return web.Response(status=503, text='Этот вариант прокси временно недоступен. Выбери другой срок или страну в боте.',
                                    content_type='text/plain', charset='utf-8')
        renewal = None
        if sku == youproxy.SKU and store.is_renewal(source):
            try:
                renewal = await quote_renewal(conn, youproxy_key, user_id, source)
            except youproxy.SupplierError:
                return web.Response(status=503, text='Сейчас не удалось подтвердить продление. Открой «Мои прокси» заново.',
                                    content_type='text/plain', charset='utf-8')
        provider = next(iter(providers.values()))
        try:
            url = await asyncio.to_thread(service.checkout, conn, provider, user_id, sku, source, int(time.time()), urls or {}, qty,
                                          renewal_quote=renewal, acceptance=acceptance, receipt_context=receipt_context)
        except ProviderError:
            url = None
        if url is None:
            return web.Response(status=503, text='Оплата сейчас недоступна. Вернись в бота и попробуй позже или напиши в тех. поддержку.',
                                content_type='text/plain', charset='utf-8')
        raise web.HTTPFound(url, headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})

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
        provider = providers[name]
        if outcome is not None and outcome.receipt_amount_kop is not None:
            order = outcome.order
            amount = outcome.receipt_amount_kop
            quantity = order['qty'] if amount == order['amount_kop'] else 1
            response = web.Response(body=provider.receipt_response(outcome.payment['pid'], fiscal.order_receipt_title(conn, order), amount, quantity,
                                                                  customer_email=order['receipt_email']),
                                    content_type='application/xml', charset='utf-8')
        else:
            response = web.Response(text=getattr(provider, 'ack', 'ok'))
        if outcome is not None and outcome.kind not in ('pending', 'already', 'unknown'):
            try:
                await announce(outcome)
            except Exception:
                log.exception('announce')  # the payment is recorded; the background pass sends the missing card
        return response

    async def catalog(request):
        data = await asyncio.to_thread(store.catalog, conn, int(time.time()), seed.SITE + '/pocket-shop/v1' if pictures else '', public_only=True)
        return web.Response(text=json.dumps(data, ensure_ascii=False), content_type='application/json',
                            headers={'Cache-Control': 'max-age=30'})

    async def picture(request):
        name = request.match_info['id']
        path = pictures / (name + '.png') if pictures and name.isdigit() and len(name) < 25 else None
        if path is None or not path.is_file():
            return web.Response(status=404)
        return web.FileResponse(path, headers={'Cache-Control': 'max-age=86400'})

    async def health(request):
        return web.Response(text='ok')

    async def register_report(request):
        if not support_key or not hmac.compare_digest(request.headers.get('Authorization', ''), 'Bearer ' + support_key):
            return web.Response(status=403)
        try:
            if request.content_length is None or request.content_length > 256 * 1024:
                return web.Response(status=413)
            payload = await request.json()
            result = await asyncio.to_thread(assistant.register_report, conn, payload, int(time.time()), bot_username)
        except (ValueError, TypeError, UnicodeError):
            return web.json_response({'error': 'Некорректный отчёт.'}, status=400)
        return web.json_response(result)

    async def storefront(request):
        return web.json_response(flows.public(conn), headers={'Cache-Control': 'no-cache'})

    visit_cookie = 'factchain_visit'
    event_key = re.compile(r'[A-Za-z0-9_:-]{0,64}\Z')
    device_key = re.compile(r'[A-Za-z0-9_-]{32}\Z')
    # Keep public analytics traffic bounded independently of payment or issuance.
    telemetry_minute = [0, 0]
    telemetry_devices = {}

    async def telemetry(request):
        now = int(time.time())
        origin = request.headers.get('Origin')
        if (origin != (office.origin if office else seed.SITE)
                or request.content_type != 'application/json' or (request.content_length or 0) > 4096):
            return web.json_response({'error': 'Недопустимое событие.'}, status=403)
        try:
            event = json.loads(await request.content.readexactly(request.content_length)) if request.content_length else None
            kind = event.get('event') if isinstance(event, dict) else None
            if kind not in ('visit', 'catalog', 'product', 'quantity', 'checkout', 'node', 'empty_view',
                            'screen_view', 'button_click', 'choice'):
                raise ValueError()
            dimensions = [event.get(field, '') for field in ('id', 'sku', 'node', 'source')]
            if not all(isinstance(value, str) and event_key.fullmatch(value) for value in dimensions):
                raise ValueError()
            eid, sku, node, source = dimensions
            revision = event.get('revision', '')
            if not event_key.fullmatch(str(revision)):
                raise ValueError()
            if sku:
                product = store.product(conn, sku)
                if not product or not product['active'] or product['section'] == store.HIDDEN:
                    raise ValueError()
        except (ValueError, TypeError, asyncio.IncompleteReadError):
            return web.json_response({'error': 'Некорректное событие.'}, status=400)
        device = request.cookies.get(visit_cookie, '')
        if not device_key.fullmatch(device):
            device = secrets.token_urlsafe(24)
        minute = now // 60
        if telemetry_minute[0] != minute:
            telemetry_minute[:] = [minute, 0]
            telemetry_devices.clear()
        telemetry_minute[1] += 1
        telemetry_devices[device] = telemetry_devices.get(device, 0) + 1
        if telemetry_minute[1] > 1200 or telemetry_devices[device] > 90:
            return web.json_response({'error': 'Повтори немного позже.'}, status=429)
        try:
            with db.tx(conn):
                session = metrics.session(conn, 'web', hashlib.sha256(device.encode('ascii')).hexdigest(), now)
                metrics.capture(conn, session + ':' + (eid or secrets.token_hex(8)), kind, now,
                                session=session, channel='web', source=source or 'site', sku=sku, node=node, revision=revision,
                                button=event.get('button', ''), buttons=event.get('buttons', ()),
                                country=event.get('country', ''), term=event.get('term', ''),
                                direction=event.get('direction', ''))
                token = metrics.create_link(conn, session, source or 'site', now) if event.get('link') is True else None
        except (ValueError, TypeError):
            return web.json_response({'error': 'Некорректное событие.'}, status=400)
        response = web.json_response({'link': token} if token else {'ok': True}, headers={'Cache-Control': 'no-store'})
        if event.get('consent') is not False:
            response.set_cookie(visit_cookie, device, path='/pocket-shop/v1', httponly=True, secure=True,
                                samesite='Lax', max_age=90 * 86400)
        return response

    async def support_proxy_check(request):
        if request.remote not in ('127.0.0.1', '::1', None):
            return web.Response(status=403)
        if not agent_key or not hmac.compare_digest(request.headers.get('Authorization', ''), 'Bearer ' + agent_key):
            return web.Response(status=403)
        try:
            payload = await request.json()
            tid = payload.get('ticket_id') if isinstance(payload, dict) else None
            if type(tid) is not int or tid < 1:
                raise ValueError()
        except (ValueError, TypeError):
            return web.json_response({'error': 'invalid ticket_id'}, status=400)
        ticket = tickets.by_id(conn, tid)
        if ticket is None or ticket['status'] != 'open' or store.isp_paused(conn, ticket['user_id']):
            return web.json_response({'addresses': []})
        now = int(time.time())
        key = 'assistant-probe:%d' % tid
        saved = json.loads(tickets.kv_get(conn, key) or '{}')
        if saved and now - saved.get('checked_at', 0) < assistant.PROXY_CHECK_TTL:
            return web.json_response(saved)
        rows = await asyncio.to_thread(store.isp_profiles_for_user, conn, ticket['user_id'], now)
        if not rows:
            return web.json_response({'checked_at': now, 'addresses': []})
        try:
            addresses = await asyncio.wait_for(isp_probe.diagnose([tuple(row)[:8] for row in rows]), 24)
        except Exception:
            return web.json_response({'checked_at': now, 'addresses': [], 'error': 'probe_timeout'})
        result = {'checked_at': now, 'addresses': addresses}
        await asyncio.to_thread(tickets.kv_set, conn, key, json.dumps(result))
        return web.json_response(result)

    app = web.Application(client_max_size=1200 * 1024)
    app.add_routes([web.get('/pocket-shop/v1/pay/{sku}/{uid}/{sig}', pay), web.post('/pocket-shop/v1/pay/{sku}/{uid}/{sig}', pay), web.post('/pocket-shop/v1/notify/{provider}', notify), web.get('/pocket-shop/v1/notify/{provider}', notify),
                    web.get('/pocket-shop/v1/catalog.json', catalog), web.get('/pocket-shop/v1/emoji/{id}.png', picture),
                    web.get('/pocket-shop/v1/health', health),
                    web.post('/pocket-shop/v1/support/reports', register_report),
                    web.post('/pocket-shop/v1/support/proxy-check', support_proxy_check),
                    web.get('/pocket-shop/v1/storefront.json', storefront), web.post('/pocket-shop/v1/telemetry', telemetry)])
    proxy_subscription.add_routes(app, conn, link_key)
    office_api.add_routes(app, conn, office, pictures=pictures, uploads=uploads, banners=banners,
                          on_order=on_order, youproxy_key=youproxy_key)
    return app
