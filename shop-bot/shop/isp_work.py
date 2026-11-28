"""Reconcile one paid YouProxy operation at a time on the shop account."""
import asyncio
import json
import os
from decimal import Decimal

from . import isp_probe, store, youproxy, youproxy_api

REVIEW_AFTER = 60
PROVISION_GRACE = 300  # YouProxy ISP provisioning normally takes 1-4 minutes; avoid false "needs review" alerts
CUSTOMER_DELAY_AFTER = 300
FAST_POLL_DELAYS = (4, 6, 8, 12, 15)
CLOCK_MARGIN = 5
TERM_MARGIN = 300


async def quote_renewal(conn, key, user_id, source):
    selection = await asyncio.to_thread(store.isp_checkout_targets, conn, user_id, source)
    if selection[1]:
        offer = await asyncio.to_thread(youproxy_api.extend_quote, key, selection[1], youproxy.DAYS)
        if offer.balance < offer.price:
            raise youproxy.SupplierError('Продление временно недоступно.')
    return selection


def supplier_addresses(groups, ids):
    return {row[0]: row for group in groups
            if any(item['ipAddressId'] in ids for item in group['ipAddresses'])
            for row in youproxy.parse_group(group) if row[0] in ids}


def valid_term(start, end, days):
    expected = start + days * 86400
    # YouProxy can round the end of an ISP lease up to 23:59:59 UTC.
    day_end = (int(start) // 86400 + days + 1) * 86400 - 1
    return expected - TERM_MARGIN <= end <= max(expected + TERM_MARGIN, day_end)


def renewal_rows(groups, request, now):
    targets = json.loads(request['targets'])
    confirmed = supplier_addresses(groups, targets)
    if (not targets or set(confirmed) != set(targets) or any(
            row[2] <= max(now, targets[addr])
            or not valid_term(max(request['started_at'], targets[addr]), row[2], youproxy.DAYS)
            for addr, row in confirmed.items())):
        return []
    return list(confirmed.values())


def matching_group(groups, request, order, now):
    before = set(json.loads(request['snapshot']))
    new = [group for group in groups if group['orderId'] not in before]
    if request['exact_order_id']:
        new = [group for group in new if group['orderId'] == request['exact_order_id']]
    elif len(new) == 1 and new[0].get('orderNumber') and request['order_number']:
        if new[0]['orderNumber'] != request['order_number']:
            return None
    if len(new) != 1 or len(new[0]['ipAddresses']) != order['qty']:
        return None
    country, days = youproxy.plan_of(order['source'])
    times = youproxy.address_dates(new[0])
    rows = youproxy.parse_group(new[0])
    if any(row[1] != country or row[2] <= now
           or not request['started_at'] - CLOCK_MARGIN <= times[row[0]][0] <= now + CLOCK_MARGIN
           or not valid_term(times[row[0]][0], row[2], days)
           for row in rows):
        return None
    return new[0]['orderId'], rows


class IspDesk:
    async def start_supplier_work(self, order):
        key = self.cfg['youproxy_api_key']
        plan = youproxy.plan_of(order['source'])
        oid = order['id']
        targets = {}
        try:
            groups = await asyncio.to_thread(youproxy.read_groups, key)
            if any((item.get('extendInfo') or {}).get('autoExtend') is True
                   for g in groups for item in g['ipAddresses']):
                return None
            if plan:
                offer = await asyncio.to_thread(youproxy_api.purchase_quote, key, *plan, order['qty'])
            else:
                proxies = await self.db(store.order_targets, oid)
                linked = await self.db(store.isp_renewal_addresses, proxies)
                targets = {row['vendor_id']: row['ends_at'] for row in linked}
                listed = supplier_addresses(groups, targets)
                if len(targets) != order['qty'] or any(
                        a['vendor_id'] not in listed or listed[a['vendor_id']][1:4] != (a['country'], a['ends_at'], a['host'])
                        for a in linked):
                    return None
                offer = await asyncio.to_thread(youproxy_api.extend_quote, key, tuple(sorted(targets)), youproxy.DAYS)
            if offer.balance < offer.price:
                return None
        except youproxy.SupplierError:
            return None
        claimed = await self.db(store.start_isp_request, oid, self.now(), offer,
                                [group['orderId'] for group in groups], targets)
        if not claimed:
            return None
        current = store.order(self.conn, oid)
        if current['status'] not in (store.PAID, store.TAKEN) or store.isp_paused(self.conn, current['user_id']):
            await self.db(store.reject_isp_request, oid, self.now())
            return await self.db(store.isp_request, oid)
        try:
            if plan:
                receipt = await asyncio.to_thread(youproxy_api.place_order, key, *plan, order['qty'])
                await self.db(store.record_isp_receipt, oid, receipt)
            else:
                await asyncio.to_thread(youproxy_api.extend, key, tuple(sorted(targets)), youproxy.DAYS)
        except youproxy_api.Rejected:
            # Confirm that a documented refusal did not change the account before releasing the queue.
            try:
                balance = await asyncio.to_thread(youproxy_api.balance, key)
                after = await asyncio.to_thread(youproxy.read_groups, key)
                unchanged = {g['orderId'] for g in after} == set(json.loads(claimed['snapshot']))
                if targets:
                    unchanged = unchanged and {a[0]: a[2] for a in supplier_addresses(after, targets).values()} == targets
                if balance == offer.balance and unchanged:
                    await self.db(store.reject_isp_request, oid, self.now())
            except youproxy.SupplierError:
                pass
        except youproxy.SupplierError:
            # A timeout or an unrecognised response may still have charged the wallet.
            await self.db(store.log, oid, 'isp-provider-unconfirmed', None, self.now())
        return await self.db(store.isp_request, oid)

    async def verify_new_addresses(self, order, rows):
        if not rows:
            return False
        if not self.cfg.get('isp_preflight'):
            return True
        result = await isp_probe.check(rows)
        if result == 'ok':
            return True
        oid = order['id']
        reason = ('не совпали выходной IP или страна по IPinfo' if result == 'mismatch'
                  else 'не прошла проверка HTTP-подключения через IPinfo')
        await self.send_out('isp:preflight:%s:%s' % (oid, result), 'text', {
            'chat': self.cfg['support_chat'], 'delivery_order': oid,
            'text': 'Выдача заказа %s ожидает сверки: %s.' % (oid, reason),
        })
        return False

    async def supplier_fetch_result(self, order, success):
        oid = order['id']
        failures = await self.db(store.record_isp_fetch, oid, self.now(), success)
        if failures == 3 and order['status'] in (store.PAID, store.TAKEN):
            owner = self.cfg.get('office_owner') or self.cfg.get('bug_admin') or self.cfg['support_chat']
            await self.send_out('isp:api-alert:' + oid, 'text', {
                'chat': owner, 'delivery_order': oid,
                'text': '⚠️ Три сбоя подряд при сверке прокси по заказу %s. Проверь закупку перед выдачей.' % oid,
            })

    async def reconcile_supplier_work(self, order, request):
        key, now = self.cfg['youproxy_api_key'], self.now()
        targets = json.loads(request['targets'])
        oid = order['id']
        if request['needs_review']:
            return None
        try:
            groups = await asyncio.to_thread(youproxy.read_groups, key)
            balance = await asyncio.to_thread(youproxy_api.balance, key)
        except youproxy.SupplierError:
            await self.supplier_fetch_result(order, False)
            return None
        await self.supplier_fetch_result(order, True)
        try:
            spent = Decimal(request['balance_before']) - balance
            price = Decimal(request['price'])
            new = {g['orderId'] for g in groups} - set(json.loads(request['snapshot']))
            if spent not in (Decimal(0), price) or len(new) > (0 if targets else 1):
                await self.db(store.flag_isp_request, oid)
                return None
            if spent != price:
                return None
            if not targets:
                if not request['exact_order_id'] and not store.isp_exclusive_account(self.conn):
                    return None
                match = matching_group(groups, request, order, now)
                if not match:
                    return None
                supplier_id, rows = match
                if order['status'] not in (store.PAID, store.TAKEN):
                    return await self.db(store.finish_cancelled_isp_request, oid, now, supplier_id)
                if not await self.verify_new_addresses(order, rows):
                    return None
                return await self.db(store.deliver_isp, oid, self.now(), rows, supplier_id=supplier_id)
            rows = renewal_rows(groups, request, now)
            if rows:
                return await self.db(store.finish_isp_renewal, oid, now, rows)
        except youproxy.SupplierError:
            return None

    async def alert_isp_wait(self, order, request=None):
        if order['status'] in (store.PAID, store.TAKEN) and order['paid_at'] and self.now() - order['paid_at'] >= CUSTOMER_DELAY_AFTER:
            await self.send_out('isp:customer-review:' + order['id'], 'text', {
                'chat': order['user_id'], 'delivery_order': order['id'],
                'text': 'Оплата заказа %s получена. Выдача задерживается. Сообщим здесь, когда подключение будет готово.' % order['id'],
            })
        immediate = request and (request['state'] == 'rejected' or request['needs_review'])
        normal_provisioning = (
            order['status'] in (store.PAID, store.TAKEN)
            and request is not None
            and request['state'] == 'started'
            and not request['needs_review']
            and bool(request['order_number'] or request['exact_order_id'] or json.loads(request['targets'] or '{}'))
        )
        wait_limit = PROVISION_GRACE if normal_provisioning else REVIEW_AFTER
        if not immediate and (not order['paid_at'] or self.now() - order['paid_at'] < wait_limit):
            return
        oid = order['id']
        renewal = store.is_renewal(order['source'])
        purchase = await self.db(store.isp_purchase, oid) if not renewal else None
        prefix = 'Продление прокси' if renewal else 'Выдача прокси'
        text = '⚠️ <b>%s по заказу %s ожидает сверки.</b>\n' % (prefix, oid)
        vendor = (request['order_number'] or request['exact_order_id']) if request else (
            purchase['vendor_order_id'] if purchase else None)
        if vendor:
            text += 'Номер закупки YouProxy <code>%s</code>.\n' % vendor
        if request and request['state'] == 'rejected':
            text += 'YouProxy отклонил операцию. Списание не обнаружено. Проверь условия заказа.'
        elif renewal:
            text += ('Сверь дату окончания в YouProxy. Если продление подтверждено, используй '
                     '<code>/ispresolve %s extended</code>.') % oid
        elif purchase:
            text += 'После проверки закупки можно привязать её командой <code>/ispattach %s orderId</code>.' % oid
        else:
            text += 'Проверь доступность страны и баланс YouProxy.'
        await self.send_out('isp:review:' + oid, 'text', {
            'chat': self.cfg['support_chat'], 'delivery_order': oid, 'text': text,
        })

    async def on_isp_resolve(self, message, command):
        if not self.is_admin(message.from_user.id):
            return
        parts = (command.args or '').split()
        if len(parts) != 2 or parts[1] != 'extended':
            return await message.answer('После сверки продления в YouProxy укажи /ispresolve номер extended.')
        oid = parts[0]
        async with self.isp_lock:
            request = await self.db(store.isp_request, oid)
            order = await self.db(store.order, oid)
            now = self.now()
            if (not request or request['state'] != 'started' or not order
                    or now - request['started_at'] < REVIEW_AFTER or store.isp_paused(self.conn, order['user_id'])):
                return await message.answer('Нет открытой операции для сверки.')
            try:
                key = self.cfg.get('youproxy_api_key', '')
                groups = await asyncio.to_thread(youproxy.read_groups, key)
                rows = renewal_rows(groups, request, now)
                if rows:
                    ready = await self.db(store.finish_isp_renewal, oid, now, rows)
                    if ready and ready['status'] == store.DELIVERED:
                        await self.send_isp_result(ready)
                    if (await self.db(store.isp_request, oid))['state'] == 'done':
                        return await message.answer('Сроки сверены. Очередь открыта.')
            except youproxy.SupplierError:
                return await message.answer('YouProxy сейчас не подтвердил состояние заказа.')
        await message.answer('Данные YouProxy ещё не подтверждают выбранный результат.')

    async def send_isp_result(self, order):
        kind = 'isp_renewed' if store.is_renewal(order['source']) else 'isp_ready'
        key = 'isp:renew:' if kind == 'isp_renewed' else 'isp:'
        await self.send_out(key + order['id'], kind, {'chat': order['user_id'], 'order': order['id']})

    async def issue_isp(self, order):
        if order['status'] not in (store.PAID, store.TAKEN) or store.isp_paused(self.conn, order['user_id']):
            return
        if store.is_renewal(order['source']):
            await self.tell_proxy_paid(order)
        await self.retry_isp()
        current = await self.db(store.order, order['id'])
        if current and current['status'] in (store.PAID, store.TAKEN) and not store.is_renewal(order['source']):
            await self.tell(order['user_id'], '💰 Оплата получена. Готовим прокси для заказа %s.' % order['id'],
                            key='paid:' + order['id'])

    async def retry_isp(self):
        if self.isp_lock.locked():
            return
        async with self.isp_lock:
            for order in await self.db(store.pending_isp):
                if not youproxy.plan_of(order['source']) and not store.is_renewal(order['source']):
                    ready = await self.db(store.deliver_isp, order['id'], self.now())
                    if ready:
                        await self.send_isp_result(ready)
            if not self.cfg.get('youproxy_api_key'):
                for order in await self.db(store.pending_isp):
                    if store.isp_manages_order(self.conn, order):
                        await self.alert_isp_wait(order)
                return
            request = await self.db(store.active_isp_request)
            if request:
                order = await self.db(store.order, request['order_id'])
                if store.isp_paused(self.conn, order['user_id']):
                    return
                ready = await self.reconcile_supplier_work(order, request)
                if ready and ready['status'] == store.DELIVERED:
                    await self.send_isp_result(ready)
                if await self.db(store.active_isp_request):
                    await self.alert_isp_wait(order, request)
                    return
            pending = await self.db(store.pending_isp)
            for order in pending:
                oid = order['id']
                purchase = await self.db(store.isp_purchase, oid)
                if purchase is None or await self.db(store.isp_request, oid):
                    continue
                # Purchases from the previous build have no balance/snapshot proof. Only exact lookups are safe.
                try:
                    addresses = await asyncio.to_thread(youproxy.fetch_order, self.cfg['youproxy_api_key'], purchase['vendor_order_id'])
                    await self.supplier_fetch_result(order, True)
                except youproxy.SupplierError:
                    await self.supplier_fetch_result(order, False)
                    addresses = ()
                ready = (await self.db(store.deliver_isp, oid, self.now(), addresses)
                         if await self.verify_new_addresses(order, addresses) else None)
                if not ready:
                    await self.alert_isp_wait(order)
                    return
                await self.send_isp_result(ready)
            for order in pending:
                oid = order['id']
                current = await self.db(store.order, oid)
                if (current['status'] not in (store.PAID, store.TAKEN) or await self.db(store.isp_request, oid)
                        or not store.isp_manages_order(self.conn, current)):
                    continue
                request = await self.start_supplier_work(order)
                if request is None or request['state'] == 'rejected':
                    await self.alert_isp_wait(order, request)
                    continue
                ready = await self.reconcile_supplier_work(order, request)
                if not ready and os.environ.get('SHOP_ISP_FAST_POLL', '0') == '1':
                    for delay in FAST_POLL_DELAYS:
                        live_req = await self.db(store.isp_request, oid)
                        if not live_req or live_req['state'] != 'started' or live_req['needs_review']:
                            break
                        await asyncio.sleep(delay)
                        ready = await self.reconcile_supplier_work(order, live_req)
                        if ready:
                            break
                if ready and ready['status'] == store.DELIVERED:
                    await self.send_isp_result(ready)
                elif await self.db(store.active_isp_request):
                    await self.alert_isp_wait(order, await self.db(store.isp_request, oid))
                break
