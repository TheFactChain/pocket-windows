"""Support desk. One forum topic per buyer's conversation, one admin in charge, orders and delivery live in the same topic.

Nobody owns a topic: any admin of the team answers in it and the answer goes to the buyer; a message that starts with // is a note
for the team and is never sent. The topic name shows the state: 🔴 the buyer waits, 🟡 answered, ✅ closed.
A paid order puts its card into the topic of its buyer (a new one if there is none); "Выдано" closes the topic.
Closed topics are closed in Telegram and deleted after SHOP_TOPIC_KEEP_DAYS, or earlier when the group holds more than
SHOP_TOPIC_LIMIT topics, so the list stays short.

Nothing the buyer writes or the team answers is lost: it is first written to the outbox (outbox.py) and then sent; if Telegram
refuses at that moment the background pass sends it again, and the team sees a note when a message cannot be delivered at all.
"""
import json
import logging

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, ReplyParameters

from . import assistant, net, outbox, store, texts, tickets
from .assistant_desk import AssistantDesk
from .texts import esc
from .ui import kb

log = logging.getLogger('shop')
ICON = {'bot': '🤖', 'new': '🔴', 'answered': '🟡', 'closed': '✅'}
WARN_EVERY = 60
NO_TOPICS_AFTER = 3  # attempts to make a topic before the message goes to the group itself
QUIET_UNDELIVERED_PREFIXES = ('nudge-pay:', 'renew:', 'pxr:', 'pxrem:', 'closed:', 'bonus:')
NUDGE_COOLDOWN = 86400


def topic_link(chat_id, topic_id):
    raw = str(chat_id)
    return 'https://t.me/c/%s/%d' % (raw[4:] if raw.startswith('-100') else raw.lstrip('-'), topic_id)


def mention(user_id, name):
    return '<a href="tg://user?id=%d">%s</a>' % (user_id, esc(name))


class TopicUnavailable(Exception):
    """A topic could not be made right now (Telegram refused or was unreachable)."""


def verdict(error):
    """What to do with a failed delivery: retry later, make a new topic, or give up (the buyer blocked the bot, a bad request)."""
    if isinstance(error, TelegramForbiddenError):
        return 'fail'
    if isinstance(error, TopicUnavailable):
        return 'retry'
    text = str(error).lower()
    if 'thread' in text or 'topic_closed' in text or 'topic_deleted' in text:
        return 'thread'
    if isinstance(error, TelegramBadRequest):
        return 'fail'
    return 'retry'


def dump_markup(markup):
    return markup.model_dump_json(exclude_none=True) if markup is not None else None


class SupportDesk(AssistantDesk):
    """Mixed into Shop: needs bot, conn, cfg, now(), is_admin(), db(), warned."""

    # ----- the outbox: delivery that is not lost -----
    async def send_out(self, key, kind, payload):
        """Write the message down and send it. 'done', 'queued' (Telegram failed now, the background pass will send it) or 'failed'."""
        row, created = await self.db(outbox.add, key, kind, payload, self.now())
        if row['status'] != 'pending':
            return row['status']
        if not created and row['next_at'] > self.now():
            return 'queued'  # an earlier attempt failed and waits for its time
        return await self.flush(row)

    async def flush(self, row):
        if row['key'].startswith(('assistant:', 'owner-question:', 'supervisor:')):
            async with self.assistant_lock:
                current = self.conn.execute('SELECT * FROM outbox WHERE id=?', (row['id'],)).fetchone()
                if current['status'] != 'pending':
                    return current['status']
                return await self._flush(current)
        if row['key'].startswith(('key:', 'isp:')):
            async with self.activation_lock:
                current = self.conn.execute('SELECT * FROM outbox WHERE id=?', (row['id'],)).fetchone()
                if current['status'] != 'pending':
                    return current['status']
                return await self._flush(current)
        return await self._flush(row)

    async def _flush(self, row):
        payload = json.loads(row['payload'])
        error = None
        for attempt in (0, 1):
            try:
                await self.dispatch(row, payload)
                await self.db(outbox.done, row['id'])
                return 'done'
            except Exception as caught:
                error = caught
                if attempt == 0 and verdict(caught) == 'thread' and payload.get('ticket') and row['kind'] != 'owner_question':
                    log.warning('topic of ticket %s is gone, making a new one: %s', payload['ticket'], caught)
                    await self.db(tickets.set_topic, payload['ticket'], None)
                    continue
                break
        if row['kind'] == 'owner_question' or payload.get('owner_private'):
            await self.db(outbox.retry, row['id'], self.now(), type(error).__name__, True)
            return 'queued'
        secret_delivery = row['kind'] in ('isp_ready', 'isp_renewed')
        error_detail = type(error).__name__ if secret_delivery else repr(error)
        if verdict(error) == 'retry':
            if not await self.db(outbox.retry, row['id'], self.now(), error_detail, secret_delivery or bool(payload.get('delivery_order'))):
                return 'queued'
        else:
            await self.db(outbox.fail, row['id'], error_detail)
        log.warning('not delivered %s: %s', row['key'], error_detail)
        await self.report_undelivered(row, payload, error)
        return 'failed'

    async def dispatch(self, row, p):
        kind, chat = row['kind'], self.cfg['support_chat']
        if row['key'].startswith(('isp:', 'pxr:', 'paid:', 'done:')):
            oid = p.get('delivery_order') or p.get('order')
            owner = store.order(self.conn, oid) if oid else None
            if store.isp_paused(self.conn, owner['user_id'] if owner else p.get('chat')):
                return
        if kind == 'owner_question' or row['key'].startswith('assistant-note:'):
            ticket = tickets.by_id(self.conn, p['ticket'])
            if ticket and store.isp_paused(self.conn, ticket['user_id']):
                return
        if kind == 'owner_question':
            return await self.deliver_owner_question(p, row['tries'])
        elif kind == 'text':
            if p.get('assistant_ticket'):
                return await self.deliver_assistant(p)
            if p.get('delivery_order'):
                order = store.order(self.conn, p['delivery_order'])
                current = store.isp_request(self.conn, order['id']) if order and row['key'].startswith('isp:review:') else None
                if order is None or (order['status'] not in (store.PAID, store.TAKEN)
                                     and (not current or current['state'] != 'started')):
                    return  # a refund cancels delivery, but the team still needs to reconcile a supplier charge
            markup = InlineKeyboardMarkup.model_validate_json(p['markup']) if p.get('markup') else None
            token = net.RETRY_IN_OUTBOX.set(bool(p.get('delivery_order')))
            try:
                await self.bot.send_message(p['chat'], p['text'], reply_markup=markup,
                                            **({'parse_mode': None} if (p.get('owner_private') and not p.get('html')) or p.get('plain') else {}))
            finally:
                net.RETRY_IN_OUTBOX.reset(token)
        elif kind == 'isp_ready':
            await self.send_isp_ready(row, p)
        elif kind == 'isp_renewed':
            await self.send_isp_renewed(row, p)
        elif kind == 'broadcast':
            markup = InlineKeyboardMarkup.model_validate_json(p['markup']) if p['markup'] else None
            await self.bot.send_message(p['chat'], p['text'], reply_markup=markup)
        elif kind == 'copy':
            await self.bot.copy_message(p['chat'], p['from'], p['id'])
        elif kind == 'topic_note':
            ticket = tickets.by_id(self.conn, p['ticket'])
            thread = await self.ensure_topic(ticket, reopen=p.get('reopen'), tries=row['tries'])
            await self.bot.send_message(chat, p['text'], **({'message_thread_id': thread} if thread else {}))
        elif kind == 'copy_in':
            ticket = tickets.by_id(self.conn, p['ticket'])
            thread = await self.ensure_topic(ticket, reopen=p.get('reopen'), tries=row['tries'])
            if p.get('note'):
                await self.bot.send_message(chat, '<b>%s</b>' % p['note'], message_thread_id=thread)
            params = {'message_thread_id': thread} if thread else {}
            if p.get('reply_to'):
                params['reply_parameters'] = ReplyParameters(message_id=p['reply_to'], allow_sending_without_reply=True)
            await self.bot.copy_message(chat, p['from'], p['id'], **params)
        else:
            raise ValueError('unknown outbox kind %r' % kind)

    async def report_undelivered(self, row, p, error):
        """The team learns about a message that did not reach the buyer; broadcasts/reminders never spawn junk tickets."""
        if row['kind'] not in ('text', 'copy', 'isp_ready', 'isp_renewed') or p.get('owner_private'):
            return
        if row['key'].startswith(QUIET_UNDELIVERED_PREFIXES):
            return
        reason = 'покупатель заблокировал бота' if isinstance(error, TelegramForbiddenError) else 'Telegram не принял сообщение'
        try:
            await self.to_buyer(p['chat'], '⚠️ Не доставлено покупателю: %s. Напиши ему другим способом.' % reason, subject='Недоставленное сообщение')
        except Exception:
            log.exception('report undelivered')

    async def flush_due(self):
        for row in await self.db(outbox.due, self.now(), 20):
            await self.flush(row)

    async def tell(self, user_id, text, markup=None, key=None):
        """A message to a buyer. With a key it is written to the outbox first and so never lost or sent twice."""
        if key:
            return await self.send_out(key, 'text', {'chat': user_id, 'text': text, 'markup': dump_markup(markup)})
        try:
            await self.bot.send_message(user_id, text, reply_markup=markup)
        except Exception:
            log.exception('message to %s', user_id)

    # ----- ticket view -----
    def buyer_label(self, user_id):
        buyer = self.conn.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        if buyer is None:
            return str(user_id)
        return '@%s' % buyer['username'] if buyer['username'] else (buyer['name'] or str(user_id))

    def topic_name(self, ticket):
        if ticket['status'] == 'closed':
            return ('%s №%d %s' % (ICON['closed'], ticket['id'], self.buyer_label(ticket['user_id'])))[:120]
        waiting_orders = [row['title'] for row in self.conn.execute(
            'SELECT title, sku, source FROM orders WHERE user_id=? AND status IN (?,?,?) ORDER BY created_at',
            (ticket['user_id'], store.PAID, store.TAKEN, store.REVIEW))
            if not (row['sku'] == 'proxy-isp' and (row['source'] or '').startswith('isp:'))]
        order = ' 💰' if waiting_orders else ''
        if ticket['assistant_mode'] == 'auto' and not order:
            state = 'bot'
        elif ticket['last_out'] > ticket['last_in'] and ticket['assistant_mode'] == 'human':
            state = 'answered'
        else:
            state = 'new'
        return ('%s №%d %s%s' % (ICON[state], ticket['id'], self.buyer_label(ticket['user_id']), order))[:120]

    def card_text_for(self, ticket):
        orders = store.user_orders(self.conn, ticket['user_id'], 3)
        buyer = '%s (%d)' % (esc(self.buyer_label(ticket['user_id'])), ticket['user_id'])
        return texts.ticket_card(ticket, buyer, orders)

    @staticmethod
    def ticket_markup(ticket):
        tid = ticket['id']
        if ticket['status'] == 'closed':
            return kb([('Открыть снова', 'tk:reopen:%d' % tid)])
        control = ('Ответить самому', 'tk:human:%d' % tid) if ticket['assistant_mode'] == 'auto' else ('Вернуть поддержку', 'tk:auto:%d' % tid)
        return kb([('Закрыть', 'tk:close:%d' % tid), control],
                  [('🔎 Проверить прокси', 'tk:probe:%d' % tid), ('📎 Файлы прокси', 'tk:pxfiles:%d' % tid)])

    async def refresh_ticket(self, ticket):
        """Topic name and card show the current state; skip redundant renames to keep Telegram chat clean."""
        if not ticket['topic_id']:
            return
        chat = self.cfg['support_chat']
        new_name = self.topic_name(ticket)
        cache = getattr(self, '_topic_names', None)
        if cache is None:
            cache = self._topic_names = {}
        if cache.get(ticket['id']) != new_name:
            try:
                await self.bot.edit_forum_topic(chat_id=chat, message_thread_id=ticket['topic_id'], name=new_name)
                cache[ticket['id']] = new_name
            except Exception:
                log.debug('topic name not changed', exc_info=True)
        if ticket['card_msg']:
            try:
                await self.bot.edit_message_text(self.card_text_for(ticket), chat_id=chat, message_id=ticket['card_msg'],
                                                 reply_markup=self.ticket_markup(ticket))
            except Exception:
                log.debug('card not changed', exc_info=True)

    async def on_topic_service_message(self, message: Message):
        """Delete noisy forum_topic_edited / closed / reopened service messages immediately."""
        try:
            await message.delete()
        except Exception:
            log.debug('service message not deleted', exc_info=True)

    async def refresh_for_user(self, user_id):
        ticket = tickets.current(self.conn, user_id)
        if ticket:
            await self.refresh_ticket(ticket)

    async def create_topic(self, ticket):
        """A topic and a card for a new ticket. Raises when Telegram refuses: the caller retries."""
        chat = self.cfg['support_chat']
        name = self.topic_name(ticket)
        topic = await self.bot.create_forum_topic(chat_id=chat, name=name)
        cache = getattr(self, '_topic_names', None)
        if cache is None:
            cache = self._topic_names = {}
        cache[ticket['id']] = name
        await self.db(tickets.set_topic, ticket['id'], topic.message_thread_id)
        ticket = tickets.by_id(self.conn, ticket['id'])
        card = await self.bot.send_message(chat, self.card_text_for(ticket), message_thread_id=topic.message_thread_id,
                                           reply_markup=self.ticket_markup(ticket))
        await self.db(tickets.set_card, ticket['id'], card.message_id)
        return tickets.by_id(self.conn, ticket['id'])

    async def ensure_topic(self, ticket, reopen=False, tries=0):
        """The topic of the ticket: made when there is none, opened again when the ticket was reopened. None only when the group
        cannot make topics at all (then the message goes to the group itself rather than nowhere)."""
        if ticket['topic_id'] is None:
            try:
                ticket = await self.create_topic(ticket)
            except Exception as error:
                if tries < NO_TOPICS_AFTER:
                    raise TopicUnavailable(str(error)) from error  # not a final refusal: the outbox tries again
                log.exception('ticket topic')
                return None
        elif reopen:
            try:
                await self.bot.reopen_forum_topic(chat_id=self.cfg['support_chat'], message_thread_id=ticket['topic_id'])
            except Exception:
                log.debug('topic not reopened', exc_info=True)
            await self.refresh_ticket(ticket)
        return ticket['topic_id']

    async def to_buyer(self, user_id, text, markup=None, subject='', reply_to=None):
        """A message of the bot into the topic of this buyer (the order card, alerts): found, reopened or made. Raises on failure."""
        now = self.now()
        ticket, kind = await self.db(tickets.for_message, user_id, subject or 'Заказ', now)
        if kind == 'reopened' and ticket['last_in'] > ticket['last_out']:
            await self.db(tickets.note_out, ticket['id'], now)
            ticket = tickets.by_id(self.conn, ticket['id'])
        for attempt in (0, 1):
            try:
                thread = await self.ensure_topic(ticket, reopen=kind == 'reopened' and attempt == 0, tries=NO_TOPICS_AFTER)
                params = {'message_thread_id': thread} if thread else {}
                if reply_to:
                    params['reply_parameters'] = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
                return await self.bot.send_message(self.cfg['support_chat'], text, reply_markup=markup, **params)
            except Exception as error:
                if attempt or verdict(error) != 'thread':
                    raise
                if 'topic_closed' in str(error).lower() and ticket['topic_id']:
                    try:
                        await self.bot.reopen_forum_topic(chat_id=self.cfg['support_chat'], message_thread_id=ticket['topic_id'])
                        continue
                    except Exception:
                        log.debug('topic not reopened on retry', exc_info=True)
                await self.db(tickets.set_topic, ticket['id'], None)  # the topic was deleted by hand: make a new one
                ticket = tickets.by_id(self.conn, ticket['id'])

    # ----- the buyer writes -----
    async def relay_to_support(self, message, subject, note=''):
        """The buyer's message is written down first, then sent to the topic of their ticket (a new ticket gets a topic and a card)."""
        user, now = message.from_user, self.now()
        content = message.text or message.caption or 'Покупатель прислал вложение.'
        async with self.assistant_lock:
            ticket, kind = await self.db(tickets.for_message, user.id, subject, now)
            await self.db(assistant.add_message, ticket['id'], 'user', 'in:%d:%d' % (user.id, message.message_id),
                          content, now, '', self.media_descriptor(message), False)
            name_before = self.topic_name(ticket)
            await self.db(tickets.note_in, ticket['id'], now)  # also serializes a new question with automatic closure
        fresh = tickets.by_id(self.conn, ticket['id'])
        if kind == 'existing' and self.topic_name(fresh) != name_before:
            await self.refresh_ticket(fresh)  # an answered topic waits for the team again
        await self.send_out('in:%d:%d' % (user.id, message.message_id), 'copy_in',
                            {'ticket': ticket['id'], 'from': user.id, 'id': message.message_id, 'reopen': kind == 'reopened',
                             'note': note if kind == 'existing' else ''})
        if kind == 'new':
            await message.answer(texts.ticket_opened(ticket))
        elif kind == 'reopened':
            await message.answer(texts.ticket_reopened(ticket))

    def support_screen(self, user_id):
        ticket = tickets.current(self.conn, user_id)
        return texts.support(ticket)

    async def receipt_to_team(self, message, order):
        """The buyer's screenshot of the transfer goes under the order card, where the team looks for the money."""
        ticket, kind = await self.db(tickets.for_message, message.from_user.id, 'Заказ ' + order['id'], self.now())
        await self.send_out('in:%d:%d' % (message.from_user.id, message.message_id), 'copy_in',
                            {'ticket': ticket['id'], 'from': message.from_user.id, 'id': message.message_id, 'reopen': kind == 'reopened',
                             'reply_to': order['card_msg'], 'note': ''})

    # ----- the team answers -----
    async def note_in_topic(self, ticket, text):
        if not ticket['topic_id']:
            return
        try:
            await self.bot.send_message(self.cfg['support_chat'], text, message_thread_id=ticket['topic_id'])
        except Exception:
            log.debug('note not sent', exc_info=True)

    async def on_owner_reply(self, message: Message):
        if await self.handle_owner_advice(message):
            return
        if message.from_user is None or message.from_user.is_bot or not self.is_admin(message.from_user.id):
            return
        text = message.text or message.caption or ''
        if text.startswith('/'):  # commands, and // for notes among the team
            return
        reply = getattr(message, 'reply_to_message', None)
        reply_from = getattr(reply, 'from_user', None) if reply else None
        if reply_from and getattr(reply_from, 'is_bot', False) and 'Черновик по обращению' in (getattr(reply, 'text', None) or ''):
            return  # replying to an internal draft card stays internal
        ticket = tickets.by_topic(self.conn, message.message_thread_id)
        if ticket is None:
            return await self.deliver_by_reply(message)
        admin, now = message.from_user, self.now()
        await self.db(tickets.touch_staff, admin.id, admin.full_name, admin.username, now)
        self.remember_file(message, ticket['user_id'])
        if ticket['status'] != 'open':
            return await self.warn(ticket, now, 'Обращение закрыто, покупателю это не уйдёт. Нажми «Открыть снова» на карточке.')
        async with self.assistant_lock:
            consult_state = assistant.consultation_state(self.conn, ticket['id'])
            open_consult = assistant.consultation(self.conn, ticket['id'], consult_state.get('request'))
            await self.db(assistant.set_mode, ticket['id'], 'human', now)
        if open_consult:
            await self.close_owner_card(ticket['id'], open_consult['request'], 'Ответил в теме')
        await self.db(assistant.add_message, ticket['id'], 'human', 'out:%d:%d' % (message.chat.id, message.message_id), text, now)
        name_before = self.topic_name(ticket)
        status = await self.send_out('out:%d:%d' % (message.chat.id, message.message_id), 'copy',
                                     {'chat': ticket['user_id'], 'from': message.chat.id, 'id': message.message_id})
        await self.db(tickets.note_out, ticket['id'], now)
        fresh = tickets.by_id(self.conn, ticket['id'])
        if self.topic_name(fresh) != name_before:
            await self.refresh_ticket(fresh)  # 🔴 became 🟡
        if status == 'queued':
            await self.note_in_topic(ticket, '⏳ Telegram не принял сообщение сразу. Отправлю сам, как только получится.')

    async def deliver_by_reply(self, message):
        """Cards of earlier versions lie in the common topic of the orders: an answer to such a card goes to that buyer."""
        reply = message.reply_to_message
        row = self.conn.execute('SELECT id, user_id FROM orders WHERE card_msg=?', (reply.message_id,)).fetchone() if reply else None
        if row is None:
            return
        self.remember_file(message, row['user_id'])
        status = await self.send_out('out:%d:%d' % (message.chat.id, message.message_id), 'copy',
                                     {'chat': row['user_id'], 'from': message.chat.id, 'id': message.message_id})
        if status == 'failed':
            return await self.note_in_orders(message, '⚠️ Не удалось отправить: покупатель мог остановить бота.')
        await self.note_in_orders(message, '✅ Отправлено покупателю по заказу %s. Теперь нажми «Выдано» на карточке.' % row['id']
                                  if status == 'done' else '⏳ Отправлю сам, как только Telegram примет сообщение.')

    async def note_in_orders(self, message, text):
        try:
            await self.bot.send_message(self.cfg['support_chat'], text, message_thread_id=message.message_thread_id,
                                        reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True))
        except Exception:
            log.debug('note not sent', exc_info=True)

    async def warn(self, ticket, now, text):
        if now - self.warned.get(ticket['id'], 0) < WARN_EVERY:
            return
        self.warned[ticket['id']] = now
        await self.note_in_topic(ticket, '⚠️ ' + text)

    async def close_ticket(self, ticket_id, notify=True):
        ticket = await self.db(tickets.close, ticket_id, self.now())
        if ticket is None:
            return None
        await self.refresh_ticket(ticket)
        if ticket['topic_id']:
            try:
                await self.bot.close_forum_topic(chat_id=self.cfg['support_chat'], message_thread_id=ticket['topic_id'])
            except Exception:
                log.debug('topic not closed', exc_info=True)
        if notify:
            await self.tell(ticket['user_id'], texts.ticket_closed_buyer(ticket), key='closed:%d:%d' % (ticket['id'], self.now()))
        return ticket

    async def on_ticket_action(self, call: CallbackQuery):
        if not self.is_admin(call.from_user.id):
            return await call.answer('Недоступно.', show_alert=True)
        parts = call.data.split(':')
        action, raw = parts[1], parts[2]
        ticket, admin, now = tickets.by_id(self.conn, int(raw)), call.from_user, self.now()
        if ticket is None:
            return await call.answer('Обращение не найдено.', show_alert=True)
        await self.db(tickets.touch_staff, admin.id, admin.full_name, admin.username, now)
        if action == 'close':
            if await self.close_ticket(ticket['id']) is None:
                return await call.answer('Уже закрыто.')
        elif action == 'reopen':
            ticket = await self.db(tickets.reopen, ticket['id'], now)
            if ticket is None:
                return await call.answer('Эту тему уже убрали, пусть покупатель напишет заново.', show_alert=True)
            try:
                await self.bot.reopen_forum_topic(chat_id=self.cfg['support_chat'], message_thread_id=ticket['topic_id'])
            except Exception:
                log.debug('topic not reopened', exc_info=True)
            await self.refresh_ticket(ticket)
            await self.note_in_topic(ticket, '🔄 Открыто снова: %s.' % mention(admin.id, admin.full_name))
        elif action in ('human', 'auto'):
            async with self.assistant_lock:
                await self.db(assistant.set_mode, ticket['id'], action, now)
            await self.refresh_ticket(tickets.by_id(self.conn, ticket['id']))
        elif action == 'senddraft' and len(parts) == 4:
            if ticket['status'] != 'open' or store.isp_paused(self.conn, ticket['user_id']):
                return await call.answer('Обращение закрыто или на паузе.', show_alert=True)
            rev = int(parts[3])
            draft = await self.db(assistant.take_draft, ticket['id'], rev)
            if not draft:
                return await call.answer('Черновик уже отправлен или устарел.', show_alert=True)
            await self.db(assistant.add_message, ticket['id'], 'human', 'draft:%d:%d' % (ticket['id'], rev), draft['reply'], now)
            async with self.assistant_lock:
                await self.db(assistant.set_mode, ticket['id'], 'auto', now)
            delivery = await self.send_out('draft:%d:%d' % (ticket['id'], rev), 'text',
                                           {'chat': ticket['user_id'], 'text': draft['reply'], 'plain': True})
            await self.db(tickets.note_out, ticket['id'], now)
            badge = '✅ Отправлено (бот ведёт дальше)' if delivery == 'done' else ('⏳ В очереди отправки' if delivery == 'queued' else '⚠️ Не доставлено')
            try:
                await call.message.edit_reply_markup(reply_markup=kb([(badge, 'tk:noop:%d' % ticket['id'])]))
            except Exception:
                pass
            await self.refresh_ticket(tickets.by_id(self.conn, ticket['id']))
            return await call.answer(badge)
        elif action == 'dropdraft' and len(parts) == 4:
            await self.db(assistant.drop_draft, ticket['id'], int(parts[3]))
            try:
                await call.message.edit_reply_markup(reply_markup=kb([('🚫 Черновик отклонён', 'tk:noop:%d' % ticket['id'])]))
            except Exception:
                pass
            return await call.answer('Черновик отклонён.')
        elif action == 'probe':
            await call.answer('Проверяю прокси...')
            note = await self.admin_probe_buyer(ticket)
            await self.note_in_topic(ticket, note)
            return
        elif action == 'pxfiles':
            await call.answer('Отправляю файлы прокси...')
            sent = await self.admin_resend_proxy_files(ticket)
            await self.note_in_topic(ticket, '📎 Переслал покупателю файлы активных прокси (%d).' % sent if sent else '📎 Активных файлов прокси не найдено.')
            return
        elif action == 'noop':
            return await call.answer()
        await call.answer()

    # ----- overview and reminders -----
    def team_mentions(self, ticket=None):
        """Everybody on the team: nobody owns a topic."""
        return ' '.join(mention(admin, tickets.staff_name(self.conn, admin)) for admin in sorted(self.cfg['admins']))

    async def on_tickets_command(self, message: Message):
        if message.from_user is None or not self.is_admin(message.from_user.id):
            return
        rows = tickets.open_list(self.conn)
        now = self.now()
        items = [{'id': t['id'], 'who': esc(self.buyer_label(t['user_id'])), 'state': texts.ticket_state(t),
                  'minutes': max(0, (now - t['last_in']) // 60) if t['last_in'] > t['last_out'] else 0,
                  'link': topic_link(self.cfg['support_chat'], t['topic_id']) if t['topic_id'] else ''} for t in rows]
        await message.answer(texts.ticket_list(items))

    async def nudge_waiting(self):
        """A buyer who waited too long gets the team's attention at most once per 24h per ticket."""
        now = self.now()
        for ticket in await self.db(tickets.waiting, now, self.cfg['nudge_minutes']):
            if store.isp_paused(self.conn, ticket['user_id']) or ticket['assistant_mode'] in ('bug', 'consult'):
                continue  # the owner already received the evidence; repeated messages must not create repeated pings
            if self.assistant_enabled() and ticket['assistant_mode'] == 'auto':
                continue  # owner notifications are reserved for a bug with quoted diagnostic evidence
            nudge_key = 'nudge-sent:%d' % ticket['id']
            last_nudge = int(tickets.kv_get(self.conn, nudge_key) or 0)
            if last_nudge and now - last_nudge < NUDGE_COOLDOWN:
                await self.db(tickets.mark_nudged, ticket['id'])
                continue
            mentions = self.team_mentions(ticket)
            if ticket['assistant_mode'] == 'bug':
                owner = self.cfg.get('bug_admin')
                mentions = mention(owner, tickets.staff_name(self.conn, owner)) if owner else ''
            await self.note_in_topic(ticket, texts.nudge(self.cfg['nudge_minutes'], mentions))
            await self.db(tickets.mark_nudged, ticket['id'])
            await self.db(tickets.kv_set, nudge_key, now)

    async def clean_topics(self):
        """Topics of long closed tickets are deleted so the group does not fill up (sooner when there are too many);
        the ticket stays in the database."""
        now = self.now()
        rows = list(await self.db(tickets.expired_topics, now, self.cfg['topic_keep_days']))
        known = {t['id'] for t in rows}
        rows += [t for t in await self.db(tickets.surplus_topics, now, self.cfg.get('topic_limit', 400)) if t['id'] not in known]
        for ticket in rows:
            if store.isp_paused(self.conn, ticket['user_id']):
                continue
            try:
                await self.bot.delete_forum_topic(chat_id=self.cfg['support_chat'], message_thread_id=ticket['topic_id'])
            except Exception as error:
                if 'not found' not in str(error).lower() and 'invalid' not in str(error).lower():
                    log.warning('topic %s not deleted: %s', ticket['topic_id'], error)
                    continue
            await self.db(tickets.mark_topic_deleted, ticket['id'])
