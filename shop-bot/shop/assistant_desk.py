"""The support agent speaks only through the shop's scoped, durable delivery path."""
import asyncio
import base64
import io
import json
import logging
from urllib.parse import urlsplit, urlunsplit

from aiogram.types import BufferedInputFile
from aiohttp import ClientSession, ClientTimeout
from . import assistant, isp_probe, media, outbox, store, supervisor, texts, tickets, youproxy
from .texts import esc
from .ui import kb

log = logging.getLogger('shop')
NO_NEXT_STEP = 'Пока не могу подсказать надёжный следующий шаг.'
WAIT_NOTICE = 'Уточняю детали, отвечу в этом чате.'


class MediaBuffer(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > media.MAX_BYTES:
            raise ValueError('media download too large')
        return super().write(data)


class AssistantDesk:
    def assistant_enabled(self):
        return (self.cfg.get('support_mode', 'hybrid') != 'off'
                and bool(self.cfg.get('assistant_url') and self.cfg.get('support_agent_key')))

    @staticmethod
    def media_descriptor(message):
        photos = getattr(message, 'photo', None)
        if photos and getattr(photos[-1], 'file_id', None):
            photo = photos[-1]
            return {'kind': 'image', 'file_id': photo.file_id, 'mime': 'image/jpeg', 'size': getattr(photo, 'file_size', 0) or 0}
        clip = getattr(message, 'voice', None) or getattr(message, 'audio', None) or getattr(message, 'document', None)
        if clip is not None:
            mime = getattr(clip, 'mime_type', None) or ('audio/ogg' if getattr(message, 'voice', None) else '')
            fname = (getattr(clip, 'file_name', None) or '').lower()
            size = getattr(clip, 'file_size', 0) or 0
            if (fname.endswith('.zip') or mime in ('application/zip', 'application/x-zip-compressed')) and size <= assistant.ZIP_MAX_BYTES:
                return {'kind': 'zip', 'file_id': clip.file_id, 'mime': mime if mime in media.ZIP_MIMES else 'application/zip',
                        'size': size, 'duration': 0}
            if mime in media.IMAGE_MIMES | media.AUDIO_MIMES:
                return {'kind': 'image' if mime in media.IMAGE_MIMES else 'audio', 'file_id': clip.file_id,
                        'mime': mime, 'size': size, 'duration': getattr(clip, 'duration', 0) or 0}
        return None

    async def process_support_media(self, job):
        try:
            result = job.get('result')
            if result is None:
                buffer = MediaBuffer()
                await self.bot.download(job['descriptor']['file_id'], destination=buffer, timeout=30)
                if job['descriptor']['kind'] == 'zip':
                    info = await self.db(assistant.ingest_zip_report, job['ticket_id'], job['user_id'], buffer.getvalue(), self.now())
                    result = {'kind': 'zip', 'text': 'отчёт %s (%d файлов, версия %s)' % (
                        info['report_id'][:8], info['files'], info['release_id'] or 'не указана')}
                else:
                    result = await self.call_support_runtime('/v1/media', {'kind': job['descriptor']['kind'],
                                                             'mime': job['descriptor']['mime'],
                                                             'data': base64.b64encode(buffer.getvalue()).decode('ascii')}, 300000)
                await self.db(media.save_result, job['key'], result, self.now())
            if job['owner_request']:
                if job['user_id'] != self.cfg.get('bug_admin'):
                    raise ValueError('owner identity changed')
                text = job['caption']
                if result['kind'] == 'audio':
                    text = (text + '\n' + result['text']).strip()
                image_url = result.get('image_url')
                if job['owner_request'].get('manager_chat'):
                    await self.owner_manager_message(job['source_key'], text or 'Посмотри присланное изображение.',
                                                     [{'image_url': image_url}] if image_url else [])
                else:
                    await self.apply_owner_advice(job['source_key'], job['owner_request'], text or 'Системный администратор прислал изображение для текущего вопроса.', image_url)
            async with self.assistant_lock:
                await self.db(media.finish, job['key'], self.now())
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning('support media unavailable: %s', type(error).__name__)
            terminal = await self.db(media.failed, job['key'], self.now())
            if terminal and job['owner_request']:
                await self.send_out('supervisor:media-error:' + job['source_key'], 'text',
                                    {'chat': job['user_id'], 'text': 'Не получилось разобрать вложение. Пришли совет текстом или отправь файл ещё раз.',
                                     'owner_private': True})

    async def learn_owner_fact(self, job):
        if not await self.db(assistant.allow_supervisor_inference, self.now()):
            return await self.db(supervisor.retry_learning, job['key'], self.now(), False)
        try:
            proposal = await self.call_supervisor({
                'purpose': 'knowledge',
                'agent': await self.db(supervisor.manager_context, self.now()),
                'owner_text': job['text'],
                'shared_knowledge': await self.db(supervisor.shared_notes),
            })
            note = await self.db(supervisor.finish_learning, job['key'], proposal, self.now())
            if note:
                markup = kb([('🗑 Забыть', 'ow:forget:' + note['id'])])
                await self.send_out('supervisor:knowledge:' + job['key'], 'text',
                                    {'chat': job['owner_id'], 'text': 'Запомнил для всей поддержки: ' + note['text'],
                                     'markup': markup.model_dump_json(exclude_none=True), 'owner_private': True})
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning('support knowledge unavailable: %s', type(error).__name__)
            await self.db(supervisor.retry_learning, job['key'], self.now())

    def pending_for_owner(self):
        """Waiting questions as the supervisor sees them in the owner's chat: number, problem, question, options."""
        out = []
        for state in assistant.waiting_consultations(self.conn):
            card = state.get('card') or {}
            out.append({'ticket': state['ticket_id'], 'problem': (card.get('problem') or state.get('reason', ''))[:400],
                        'question': (card.get('question') or 'Что ответить клиенту?')[:300], 'options': card.get('options', [])})
        return out

    async def owner_manager_message(self, source_key, text, attachments=None):
        owner = self.cfg['bug_admin']
        await self.db(supervisor.queue_learning, owner, source_key, text[:6000], self.now())
        await self.db(supervisor.add_manager_message, source_key, 'user', text[:6000], self.now())
        key = 'supervisor:reply:' + source_key
        if self.conn.execute('SELECT 1 FROM outbox WHERE key=?', (key,)).fetchone():
            return
        reply, notes = 'Принял сообщение. Общие сведения о продукте проверю для памяти поддержки.', []
        pending = self.pending_for_owner()
        if await self.db(assistant.allow_supervisor_inference, self.now()):
            try:
                result = await self.call_supervisor({'purpose': 'owner_chat', 'agent': await self.db(supervisor.manager_context, self.now()),
                                                     'owner_message': text[:6000], 'history': supervisor.manager_history(self.conn),
                                                     'shared_knowledge': supervisor.shared_notes(self.conn), 'attachments': attachments or [],
                                                     'pending': pending, 'catalog_state': self.catalog_state()})
                reply = ' '.join(assistant.redact(result['reply']).split())
                notes = await self.apply_batch_advice(source_key, result.get('advice') or [], {item['ticket'] for item in pending})
                if result.get('catalog'):
                    await self.propose_catalog(owner, result['catalog'], source_key)
            except Exception as error:
                log.warning('supervisor chat unavailable: %s', type(error).__name__)
        if notes:
            reply = reply + '\n' + '\n'.join(notes)
        await self.send_out(key, 'text', {'chat': owner, 'text': reply, 'owner_private': True})
        await self.db(supervisor.add_manager_message, key, 'assistant', reply, self.now())

    async def apply_batch_advice(self, source_key, items, allowed):
        """Answers to several waiting questions in one message. Only numbers that really wait are accepted."""
        notes, done = [], set()
        for item in items:
            tid = item.get('ticket')
            if tid not in allowed or tid in done:
                continue
            state = assistant.waiting_consultations(self.conn)
            state = next((s for s in state if s['ticket_id'] == tid), None)
            mapping = state and assistant.mapping_for(self.conn, tid, state['request'])
            if not mapping:
                continue
            async with self.assistant_lock:
                accepted = await self.db(assistant.accept_owner_advice, mapping, self.cfg['bug_admin'], item['text'][:2000], self.now())
            if accepted:
                done.add(tid)
                await self.db(supervisor.add_manager_message, '%s:advice:%d' % (source_key, tid), 'user', item['text'][:2000], self.now())
                await self.close_owner_card(tid, state['request'], 'Ответ из чата: ' + item['text'][:300])
                notes.append('✅ №%d: передал агенту.' % tid)
        left = [s['ticket_id'] for s in assistant.waiting_consultations(self.conn)]
        if done and left:
            notes.append('Ещё ждут ответа: ' + ', '.join('№%d' % tid for tid in left) + '. Список: /inbox')
        return notes

    def catalog_state(self):
        return {}

    async def propose_catalog(self, owner, actions, source_key):
        return None

    async def on_inbox_command(self, message):
        if message.from_user is None or message.from_user.id != self.cfg.get('bug_admin'):
            return
        items = assistant.waiting_consultations(self.conn)
        if not items:
            return await message.answer('Вопросов от поддержки нет.')
        lines = ['<b>Ждут твоего ответа: %d</b>' % len(items)]
        for state in items:
            card = state.get('card') or {}
            ticket = tickets.by_id(self.conn, state['ticket_id'])
            link = self.topic_link(ticket)
            number = '<a href="%s">№%d</a>' % (link, ticket['id']) if link else '№%d' % ticket['id']
            lines.append('\n%s %s\n%s' % (number, esc((card.get('problem') or state.get('reason', ''))[:200]),
                                          '❓ ' + esc((card.get('question') or 'Что ответить клиенту?')[:200])))
        lines.append('\nОтветь кнопками на карточках или одним сообщением, например: «по 11: пусть перезапустит, по 12: возврата нет».')
        await message.answer('\n'.join(lines), disable_web_page_preview=True)

    def topic_link(self, ticket):
        chat = self.cfg.get('support_chat')
        if not chat or not ticket or not ticket['topic_id']:
            return ''
        raw = str(chat)
        return 'https://t.me/c/%s/%d' % (raw[4:] if raw.startswith('-100') else raw.lstrip('-'), ticket['topic_id'])

    async def on_notes_command(self, message):
        if message.from_user is None or message.from_user.id != self.cfg.get('bug_admin'):
            return
        notes = await self.db(supervisor.shared_notes)
        if not notes:
            return await message.answer('Общих заметок в памяти поддержки пока нет.')
        lines = ['<b>Память поддержки (%d)</b>' % len(notes)]
        rows = []
        for idx, note in enumerate(notes, 1):
            lines.append('%d. [%s] %s' % (idx, esc(note['topic']), esc(note['text'])))
            rows.append([('🗑 %d. %s' % (idx, note['text'][:28]), 'ow:forget:' + note['id'])])
        await message.answer('\n'.join(lines)[:4096], reply_markup=kb(*rows[:20]))

    async def on_supervisor_message(self, message):
        source = 'owner:%d:%d' % (message.chat.id, message.message_id)
        descriptor = self.media_descriptor(message)
        text = message.text or message.caption or ''
        cmd = text.strip().split()[0].split('@')[0].lower() if text.strip() else ''
        if cmd == '/notes':
            return await self.on_notes_command(message)
        if descriptor:
            try:
                await self.db(media.queue, source, 0, message.from_user.id, descriptor, text, self.now(),
                              {'manager_chat': True, 'owner': self.cfg['bug_admin']})
                return await message.answer('Принял вложение, разберу его.', parse_mode=None)
            except ValueError:
                return await message.answer('Пришли фото до 8 МБ или голосовое до 3 минут; можно написать текстом.', parse_mode=None)
        if text.strip():
            return await self.owner_manager_message(source, text)
        await message.answer('Пришли вопрос текстом, фотографией или голосовым.', parse_mode=None)

    async def claim_support_report(self, message, token):
        ticket = await self.db(assistant.claim_report, token, message.from_user.id, self.now())
        if ticket is None:
            return await message.answer('Ссылка на отчёт истекла или уже привязана к другому аккаунту. Отправь отчёт из приложения ещё раз.')
        if ticket['status'] == 'closed':
            return await message.answer('Этот отчёт уже привязан к закрытому обращению №%d. Для новой проблемы отправь новый отчёт из приложения.' % ticket['id'])
        await self.ensure_topic(ticket, reopen=True)
        row = self.conn.execute('SELECT data FROM support_reports WHERE claim_token=? AND user_id=? AND ticket_id=?',
                                (token, message.from_user.id, ticket['id'])).fetchone()
        report = json.loads(row['data'])
        await self.send_out('report-linked:' + report['report_id'], 'topic_note',
                            {'ticket': ticket['id'], 'text': 'Отчёт <code>%s</code> связан с обращением. Версия: %s.\n%s' %
                             (report['report_id'], esc(report['release_id'] or 'не указана'), esc(report['what'][:1500]))})
        await message.answer('Отчёт получил. Проверю журналы и помогу здесь.', parse_mode=None)
        await self.refresh_ticket(tickets.by_id(self.conn, ticket['id']))

    async def assistant_background(self):
        lanes = {}
        try:
            while True:
                await asyncio.sleep(2)
                if not self.assistant_enabled():
                    continue
                for name, claimer, runner in (
                    ('media', media.claim, self.process_support_media),
                    ('assistant', assistant.claim_job, self.answer_with_assistant),
                    ('learning', supervisor.claim_learning, self.learn_owner_fact),
                ):
                    task = lanes.get(name)
                    if task is not None and not task.done():
                        continue
                    if task is not None:
                        lanes.pop(name, None)
                        if not task.cancelled() and task.exception() is not None:
                            log.warning('support %s lane failed: %s', name, type(task.exception()).__name__)
                    job = await self.db(claimer, self.now())
                    if job is not None:
                        lanes[name] = asyncio.create_task(runner(job))
        except asyncio.CancelledError:
            for task in lanes.values():
                if not task.done():
                    task.cancel()
            if lanes:
                await asyncio.gather(*lanes.values(), return_exceptions=True)
            raise

    async def call_assistant(self, context):
        return await self.call_support_runtime('/v1/reply', context)

    async def call_supervisor(self, context):
        return await self.call_support_runtime('/v1/supervise', context)

    async def call_support_runtime(self, path, context, limit=32768):
        url = self.cfg['assistant_url']
        parsed = urlsplit(url)
        if parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', '::1') or parsed.username or parsed.password:
            raise ValueError('assistant endpoint must be loopback')
        url = urlunsplit((parsed.scheme, parsed.netloc, path, '', ''))
        async with ClientSession(timeout=ClientTimeout(total=150), trust_env=False) as session:
            async with session.post(url, data=json.dumps(context, ensure_ascii=False).encode('utf-8'),
                                    headers={'Authorization': 'Bearer ' + self.cfg['support_agent_key'], 'Content-Type': 'application/json'}, allow_redirects=False) as response:
                if response.status != 200:
                    raise RuntimeError('support runtime HTTP %d' % response.status)
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    if len(body) + len(chunk) > limit:
                        raise ValueError('assistant reply too large')
                    body.extend(chunk)
                return json.loads(body)

    async def answer_with_assistant(self, job):
        tid, revision = job['ticket_id'], job['revision']
        ticket = tickets.by_id(self.conn, tid)
        if ticket and (store.isp_paused(self.conn, ticket['user_id']) or not assistant.can_send(self.conn, tid, revision)):
            return await self.db(assistant.finish_job, tid, revision)
        try:
            scoped = await self.db(assistant.context, tid)
            reason = assistant.consultation_reason(scoped)
            if reason:
                await self.send_out('staff:%d:%d' % (tid, revision), 'text',
                                    {'chat': ticket['user_id'], 'text': 'Позвал сотрудника, он ответит в этом чате.'})
                await self.request_owner_advice(tid, revision, reason)
                return await self.db(assistant.finish_job, tid, revision)
            if not await self.db(assistant.allow_inference, tid, revision, self.now()):
                if assistant.pending_owner_advice(self.conn, tid) and assistant.can_send(self.conn, tid, revision):
                    return await self.db(assistant.retry_job, tid, revision, self.now(), False)
                # Without the model a refund or replacement request must still reach the owner.
                remedy = assistant.consultation_reason(scoped, {'scope': 'support', 'reply': ''})
                if remedy:
                    await self.request_owner_advice(tid, revision, remedy)
                    return await self.db(assistant.finish_job, tid, revision)
                ticket = tickets.by_id(self.conn, tid)
                hour = self.now() // 3600
                if not assistant.quota_notice_sent(self.conn, ticket['user_id'], hour):
                    await self.send_out('assistant:limit:%d:%d:%d:%d' % (ticket['user_id'], hour, tid, revision), 'text',
                                        {'chat': ticket['user_id'], 'text': 'Частые запросы временно приостановлены. Попробуй позже; сотрудник по-прежнему может ответить здесь.',
                                         'assistant_ticket': tid, 'assistant_revision': revision, 'quota_hour': hour})
                return await self.db(assistant.finish_job, tid, revision)
            check = await self.proxy_check(tid, ticket['user_id'], scoped)
            if check:
                scoped['proxy_check'] = check
            raw = await self.call_assistant(scoped)
            answer = assistant.validate_answer(raw, scoped)
            if raw.get('bug') is not None and answer['bug'] is None:
                log.warning('dropping unverified bug evidence for ticket %d', tid)
            if raw.get('attention') is not None and answer['attention'] is None:
                log.warning('dropping unverified attention evidence for ticket %d', tid)
            if not assistant.can_send(self.conn, tid, revision):
                return await self.db(assistant.finish_job, tid, revision)
            repeated = assistant.suppress_repeated_consultation(scoped, answer)
            reason = None if repeated else assistant.consultation_reason(scoped, answer)
            mode = self.cfg.get('support_mode', 'hybrid')
            if mode == 'draft':
                why = answer.get('escalate_reason') or reason or 'Режим черновиков (SHOP_SUPPORT_MODE=draft)'
                facts = self._draft_facts(scoped, check or raw.get('proxy_check'))
                await self.post_draft_card(tid, revision, answer['reply'], why, facts)
                return await self.db(assistant.finish_job, tid, revision)
            through = max((item.get('through_message_id', 0) for item in scoped.get('owner_advice', [])), default=0)
            latest_user = next((item.get('id', 0) for item in reversed(scoped.get('messages', [])) if item['role'] == 'user'), 0)
            already_advised = bool(through and latest_user and latest_user <= through)
            if answer.get('escalate') and not repeated and not reason and not already_advised:
                reason = answer.get('escalate_reason') or 'Требуется совет владельца.'
            if reason or answer['bug'] or answer['attention']:
                evidence = answer['bug'] or answer['attention'] or {}
                kind = 'bug' if answer['bug'] else evidence.get('kind', 'consultation')
                allow_handoff_text = bool(reason or answer.get('escalate')) and kind != 'bug'
                if (answer['scope'] == 'support'
                        and (allow_handoff_text or not assistant.HANDOFF_REPLY.search(answer['reply']))
                        and not assistant.UNKNOWN_REPLY.search(answer['reply'])):
                    await self.db(assistant.record_scope, tid, revision, answer['scope'], self.now())
                    await self.send_out('assistant:%d:%d' % (tid, revision), 'text',
                                        {'chat': ticket['user_id'], 'text': answer['reply'], 'plain': True,
                                         'assistant_ticket': tid, 'assistant_revision': revision,
                                         'memory': answer['memory'], 'resolved': False, 'with_consultation': True})
                elif answer['scope'] == 'support' and kind != 'bug':
                    await self.send_out('staff:%d:%d' % (tid, revision), 'text',
                                        {'chat': ticket['user_id'], 'text': WAIT_NOTICE})
                await self.request_owner_advice(tid, revision, reason or evidence['reason'], kind, evidence)
                return await self.db(assistant.finish_job, tid, revision)
            if assistant.HANDOFF_REPLY.search(answer['reply']):
                if job['attempts'] < 2:
                    return await self.db(assistant.retry_job, tid, revision, self.now())
                if not repeated and not already_advised:
                    await self.send_out('staff:%d:%d' % (tid, revision), 'text',
                                        {'chat': ticket['user_id'], 'text': WAIT_NOTICE})
                    await self.request_owner_advice(tid, revision, 'Агент пообещал передать вопрос сотруднику без явной эскалации.')
                    return await self.db(assistant.finish_job, tid, revision)
                answer.update(reply=NO_NEXT_STEP, memory='', resolved=False)
            ticket = tickets.by_id(self.conn, tid)
            await self.db(assistant.record_scope, tid, revision, answer['scope'], self.now())
            await self.send_out('assistant:%d:%d' % (tid, revision), 'text',
                                {'chat': ticket['user_id'], 'text': answer['reply'], 'plain': True,
                                 'assistant_ticket': tid, 'assistant_revision': revision,
                                 'memory': answer['memory'], 'resolved': answer['resolved']})
            await self.db(assistant.finish_job, tid, revision)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning('support agent unavailable for ticket %d: %s', tid, type(error).__name__)
            if job['attempts'] >= 2 and assistant.can_send(self.conn, tid, revision):
                await self.request_owner_advice(tid, revision, 'Три попытки обработки вопроса завершились ошибкой.',
                                                'failure', {'error': type(error).__name__}, summarize=False)
                return await self.db(assistant.finish_job, tid, revision)
            await self.db(assistant.retry_job, tid, revision, self.now())

    @staticmethod
    def _draft_facts(scoped, check):
        parts = []
        order = scoped.get('support_order')
        if order:
            parts.append('Заказ %s (%s, %s, %s ₽)' % (order['id'], order['title'], order['status'], int(order.get('paid_rub', 0))))
        if scoped.get('terms_accepted'):
            parts.append('Оферта принята')
        if check and check.get('addresses'):
            addr_s = ', '.join('%s=%s (ipinfo=%s, ip2loc=%s, %sms)' % (
                a.get('ordered'), a.get('status'), a.get('ipinfo'), a.get('ip2location'), a.get('ms')) for a in check['addresses'])
            parts.append('Прокси: ' + addr_s)
        if scoped.get('isp_queue'):
            q = scoped['isp_queue']
            parts.append('Очередь ISP: %s (review=%s)' % (q.get('state'), q.get('needs_review')))
        return '; '.join(parts)

    async def post_draft_card(self, tid, revision, reply, reason, facts=''):
        """Post one clean draft card in the topic before switching to human (🔴), so a failure never strands the ticket."""
        ticket = tickets.by_id(self.conn, tid)
        if ticket is None or not assistant.can_send(self.conn, tid, revision):
            return False
        await self.db(assistant.save_draft, tid, revision, reply, reason, facts, self.now())
        card_text = texts.draft_card(tid, reason, reply, facts)
        markup = kb([('✅ Отправить клиенту', 'tk:senddraft:%d:%d' % (tid, revision), 'success'),
                     ('🚫 Отклонить', 'tk:dropdraft:%d:%d' % (tid, revision))])
        for attempt in (0, 1):
            try:
                thread = await self.ensure_topic(ticket, reopen=False)
                await self.bot.send_message(self.cfg['support_chat'], card_text, reply_markup=markup,
                                            **({'message_thread_id': thread} if thread else {}))
                break
            except Exception as err:
                if attempt == 0 and ('thread' in str(err).lower() or 'topic' in str(err).lower()):
                    await self.db(tickets.set_topic, tid, None)
                    ticket = tickets.by_id(self.conn, tid)
                    continue
                raise
        async with self.assistant_lock:
            if not assistant.can_send(self.conn, tid, revision):
                return False
            await self.db(assistant.set_mode, tid, 'human', self.now())
        await self.db(tickets.mark_nudged, tid)
        await self.db(tickets.kv_set, 'nudge-sent:%d' % tid, self.now())
        ticket = tickets.by_id(self.conn, tid)
        await self.refresh_ticket(ticket)
        owner = self.cfg.get('bug_admin')
        if owner:
            link = self.topic_link(ticket)
            who = esc(self.buyer_label(ticket['user_id']))
            ping = '🔴 <a href="%s">Тикет №%d</a> (%s): %s\nЧерновик готов в теме.' % (
                link, tid, who, esc(reason[:180])) if link else '🔴 Тикет №%d (%s): %s' % (tid, who, esc(reason[:180]))
            await self.send_out('draft-ping:%d:%d' % (tid, revision), 'text',
                                {'chat': owner, 'text': ping, 'owner_private': True, 'html': True})
        return True

    async def admin_probe_buyer(self, ticket):
        rows = await self.db(store.isp_profiles_for_user, ticket['user_id'], self.now())
        if not rows:
            manual = self.conn.execute("SELECT id, label, status, ends_at FROM proxies WHERE user_id=? AND status!='closed'",
                                       (ticket['user_id'],)).fetchall()
            if manual:
                return '🔎 В isp_stock нет записей, но в «Моих прокси» есть ручные подключения: ' + ', '.join(
                    '№%d (%s)' % (r['id'], esc(r['label'])) for r in manual[:5])
            return '🔎 Активных прокси у этого покупателя не найдено.'
        try:
            res = await asyncio.wait_for(isp_probe.diagnose([tuple(row)[:8] for row in rows]), 25)
        except Exception as err:
            return '🔎 Проверка прокси не удалась: ' + esc(type(err).__name__)
        lines = ['🔎 <b>Результат проверки прокси:</b>']
        for a in res:
            lines.append('• %s: <b>%s</b> (ipinfo=%s, ip2location=%s, %s мс)' % (
                esc(str(a.get('ordered'))), esc(str(a.get('status'))), esc(str(a.get('ipinfo'))),
                esc(str(a.get('ip2location'))), esc(str(a.get('ms')))))
        return '\n'.join(lines)

    async def buyer_self_probe(self, user_id):
        rows = await self.db(store.isp_profiles_for_user, user_id, self.now())
        if not rows:
            return '🌐 <b>Проверка прокси</b>\n\nАктивных автоматических ISP-прокси в кабинете не найдено. Если покупал прокси раньше или напрямую — напиши сюда, проверим вручную.'
        try:
            res = await asyncio.wait_for(isp_probe.diagnose([tuple(row)[:8] for row in rows]), 25)
        except Exception:
            return '🌐 Не удалось завершить проверку прямо сейчас. Попробуй через минуту или напиши в этот чат.'
        lines = ['🌐 <b>Проверка твоих прокси</b>\n']
        any_bad = False
        for a in res:
            st = a.get('status')
            if st == 'ok':
                lines.append('✅ <b>%s</b> — работает (%s мс, ipinfo: %s, ip2location: %s)' % (
                    esc(str(a.get('ordered'))), esc(str(a.get('ms'))), esc(str(a.get('ipinfo') or '—')), esc(str(a.get('ip2location') or '—'))))
            else:
                any_bad = True
                lines.append('⚠️ <b>%s</b> — статус: %s' % (esc(str(a.get('ordered'))), esc(str(st))))
        if any_bad:
            lines.append('\nВидим проблему на стороне прокси — напиши в этот чат, специалист подключится для замены или починки.')
        else:
            lines.append('\nПрокси исправен. Если Pocket Windows не подключается, скачай JSON-файл заново в «Мои прокси» и переимпортируй профиль.')
        return '\n'.join(lines)

    async def admin_resend_proxy_files(self, ticket):
        rows = await self.db(store.isp_profiles_for_user, ticket['user_id'], self.now())
        sent = 0
        for row in rows[:3]:
            for proto in ('http', 'socks5'):
                try:
                    await self.bot.send_document(ticket['user_id'], self.isp_file(row, proto))
                    sent += 1
                except Exception:
                    log.warning('resend proxy file failed for ticket %d', ticket['id'])
        return sent

    async def proxy_check(self, tid, user_id, scoped):
        """On a proxy/connection complaint check the buyer's addresses automatically (5 min TTL)."""
        key = 'assistant-probe:%d' % tid
        saved = json.loads(tickets.kv_get(self.conn, key) or '{}')
        if saved and self.now() - saved['checked_at'] < assistant.PROXY_CHECK_TTL:
            return saved
        unanswered = []
        for item in reversed(scoped.get('messages', [])):
            if item.get('role') != 'user':
                break
            unanswered.append(item.get('text') or '')
        probe_text = ' '.join(unanswered)
        if not assistant.PROXY_COMPLAINT.search(probe_text):
            return None
        order = scoped.get('support_order') or {}
        rows = await self.db(store.isp_profiles_for_order, order['id'], user_id, self.now()) if order.get('sku') == youproxy.SKU else []
        rows = rows or await self.db(store.isp_profiles_for_user, user_id, self.now())
        if not rows:
            return None
        try:
            result = await asyncio.wait_for(isp_probe.diagnose([tuple(row)[:8] for row in rows]), 25)  # well inside the job lease
        except Exception as error:  # a failed check must not cost the buyer the answer
            log.warning('support proxy check failed for ticket %d: %s', tid, type(error).__name__)
            return None
        saved = {'checked_at': self.now(), 'addresses': result}
        await self.db(tickets.kv_set, key, json.dumps(saved))
        return saved

    async def request_owner_advice(self, tid, revision, reason, kind='consultation', evidence=None, summarize=True):
        ticket = tickets.by_id(self.conn, tid)
        if ticket and store.isp_paused(self.conn, ticket['user_id']):
            return
        summary = {}
        if summarize and await self.db(assistant.allow_supervisor_inference, self.now()):
            try:
                summary = await self.call_supervisor({'purpose': 'question', 'agent': await self.db(supervisor.manager_context, self.now()),
                                                     'case': await self.db(assistant.context, tid),
                                                     'issue': {'kind': kind, 'reason': reason, 'evidence': evidence or {}}})
            except Exception as error:
                log.warning('supervisor summary unavailable: %s', type(error).__name__)
        async with self.assistant_lock:
            row = await self.db(assistant.queue_consultation, tid, revision, self.cfg.get('bug_admin'), reason,
                                self.now(), kind, evidence, summary)
        if row is not None:
            await self.flush(row)
            await self.refresh_ticket(tickets.by_id(self.conn, tid))

    async def deliver_owner_question(self, payload, tries=0):
        tid, request = payload['ticket'], payload['request']
        state = assistant.consultation(self.conn, tid, request)
        if state is None:
            return
        ticket = tickets.by_id(self.conn, tid)
        if not state.get('delivered'):
            scoped = assistant.context(self.conn, tid)
            card = assistant.checked_card(state.get('summary') or {}, scoped)
            proof = state.get('evidence') or {}
            if proof.get('quote') and proof.get('source') and not any(item['quote'] == proof['quote'] for item in card['found']):
                card['found'].insert(0, {'source': proof['source'], 'quote': proof['quote'][:300], 'meaning': proof.get('reason', '')[:300]})
            if not card['problem'].strip():
                card['problem'] = next((item['text'][:240] for item in reversed(scoped['messages'])
                                        if item['role'] == 'user' and item['text'].strip()
                                        and not item['text'].lstrip().startswith(('{', '['))
                                        and not assistant.STAFF_REQUEST.fullmatch(item['text'].strip(' .!?'))), state['reason'])
            if not card['question'].strip():
                card['question'] = 'Можешь взять это обращение?'
            link = self.topic_link(ticket)
            saved_check = json.loads(tickets.kv_get(self.conn, 'assistant-probe:%d' % tid) or '{}')
            facts = self._draft_facts(scoped, saved_check if saved_check.get('addresses') else None)
            text = texts.owner_card(self.buyer_label(ticket['user_id']), card, ticket_id=tid, link=link,
                                    facts=facts, kind=state.get('kind', ''))
            markup = self.owner_card_buttons(tid, request, card, state, link=link)
            sent = await self.bot.send_message(state['owner'], text, reply_markup=markup, disable_web_page_preview=True)
            await self.db(assistant.consultation_delivered, tid, request, state['owner'], sent.message_id, card)
            await self.db(supervisor.add_manager_message, 'question:%d:%d' % (tid, request), 'assistant',
                          'Вопрос по №%d: %s %s' % (tid, card['problem'], card['question']), self.now())
            for idx, item in enumerate(media.attachments(self.conn, tid, state.get('through_message_id'))):
                url = item.get('image_url') if isinstance(item, dict) else ''
                if not isinstance(url, str) or not url.startswith('data:image/jpeg;base64,'):
                    continue
                try:
                    raw_bytes = base64.b64decode(url.split(',', 1)[1], validate=True)
                    if not raw_bytes.startswith(b'\xff\xd8\xff'):
                        continue
                    photo = BufferedInputFile(raw_bytes, filename='ticket-%d-%d.jpg' % (tid, idx + 1))
                    await self.bot.send_photo(state['owner'], photo, caption='📎 Фото от покупателя по обращению №%d' % tid)
                except Exception as err:
                    log.warning('owner advice photo not sent for ticket %d: %s', tid, type(err).__name__)

    @staticmethod
    def owner_card_buttons(tid, request, card, state, link=''):
        rows = []
        for idx, opt in enumerate((card.get('options') or [])[:3]):
            label = ' '.join(str(opt).split())
            if not label:
                continue
            short = label[:36] + ('…' if len(label) > 36 else '')
            rows.append([('%d. %s' % (idx + 1, short), 'ow:o:%d:%d:%d' % (tid, request, idx))])
        rows.append([('✍️ Свой ответ', 'ow:w:%d:%d' % (tid, request)), ('🙋 Отвечу сам', 'ow:h:%d:%d' % (tid, request))])
        rows.append([('✅ Уже решено (не писать)', 'ow:d:%d:%d' % (tid, request))])
        if link:
            rows.append([('↗️ Открыть тему', link)])
        if state.get('kind') == 'bug' or card.get('fix'):
            rows.append([('📁 Задача на исправление', 'ow:f:%d:%d' % (tid, request))])
        return kb(*rows)

    async def close_owner_card(self, tid, request, note):
        """The answered card loses its buttons and says how it was answered, so the chat shows what is still open."""
        state = assistant.consultation_state(self.conn, tid)
        if state.get('request') != request or not state.get('message_id'):
            return
        card = state.get('card') or {}
        rows = [[('✅ ' + note[:60], 'ow:x:%d:%d' % (tid, request))]]
        if state.get('kind') == 'bug' or card.get('fix'):
            rows.append([('📁 Задача на исправление', 'ow:f:%d:%d' % (tid, request))])
        try:
            await self.bot.edit_message_reply_markup(chat_id=state['owner'], message_id=state['message_id'], reply_markup=kb(*rows))
        except Exception:
            log.debug('owner card not updated', exc_info=True)

    async def on_owner_button(self, call):
        owner = self.cfg.get('bug_admin')
        if call.from_user.id != owner:
            return await call.answer('Недоступно.', show_alert=True)
        parts = call.data.split(':')
        action = parts[1] if len(parts) > 1 else ''
        if action == 'noop':
            return await call.answer()
        if action == 'forget' and len(parts) >= 3:
            removed = await self.db(supervisor.delete_note, parts[2])
            if removed:
                await call.answer('Заметку удалил из памяти поддержки.')
                msg = getattr(call, 'message', None)
                if msg and hasattr(msg, 'edit_reply_markup'):
                    old_rows = getattr(getattr(msg, 'reply_markup', None), 'inline_keyboard', None) or []
                    if len(old_rows) > 1:
                        kept = [[(b.text, b.callback_data) for b in row if b.callback_data != call.data] for row in old_rows]
                        new_markup = kb(*[r for r in kept if r])
                    else:
                        new_markup = kb([('🗑 Забыто', 'ow:noop')])
                    try:
                        await msg.edit_reply_markup(reply_markup=new_markup)
                    except Exception:
                        pass
            else:
                await call.answer('Заметка уже удалена.')
            return
        if len(parts) < 4:
            return await call.answer()
        tid, request = int(parts[2]), int(parts[3])
        if action == 'x':
            return await call.answer('Уже отвечено.')
        if action == 'c':
            await self.db(tickets.kv_delete, 'assistant-owner-awaiting:%d' % owner)
            await call.answer('Ввод ответа отменён.')
            msg = getattr(call, 'message', None)
            if msg and hasattr(msg, 'edit_reply_markup'):
                try:
                    await msg.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
            return
        if action == 'f':
            await call.answer()
            return await self.send_fix_task(owner, tid, request)
        mapping = assistant.mapping_for(self.conn, tid, request)
        if mapping is None:
            await call.answer('Этот вопрос уже закрыт или передан сотруднику.', show_alert=True)
            return await self.close_owner_card(tid, request, 'уже не актуально')
        if action == 'o':
            options = (assistant.consultation_state(self.conn, tid).get('card') or {}).get('options', [])
            index = int(parts[4])
            if index >= len(options):
                return await call.answer('Вариант не найден.', show_alert=True)
            await call.answer('Передаю вариант %d.' % (index + 1))
            if await self.apply_owner_advice('owner-button:%d:%d:%d' % (tid, request, index), mapping, options[index]):
                await self.close_owner_card(tid, request, 'Вариант %d' % (index + 1))
        elif action == 'w':
            await self.db(assistant.await_owner_text, owner, mapping, self.now())
            await call.answer()
            await self.bot.send_message(
                owner,
                'Напиши ответ по обращению №%d одним сообщением (текст, фото или голосовое). '
                'Я передам его агенту, он продолжит разговор с клиентом.' % tid,
                reply_markup=kb([('❌ Отмена', 'ow:c:%d:%d' % (tid, request))]),
            )
        elif action == 'h':
            async with self.assistant_lock:
                await self.db(assistant.set_mode, tid, 'human', self.now())
            await call.answer('Агент отключён в этой теме, отвечай клиенту сам.')
            await self.close_owner_card(tid, request, 'Отвечаю сам')
            await self.refresh_ticket(tickets.by_id(self.conn, tid))
        elif action == 'd':
            async with self.assistant_lock:
                dismissed = await self.db(assistant.dismiss_consultation, mapping, owner, self.now())
            await call.answer('Снято, клиенту ничего не отправляем.' if dismissed else 'Уже не актуально.')
            await self.close_owner_card(tid, request, 'Решено (не пишем)')
            await self.refresh_ticket(tickets.by_id(self.conn, tid))

    async def send_fix_task(self, owner, tid, request):
        """Everything a developer needs for the fix in one Markdown file: symptom, version, log quotes, cause and the proposed change."""
        state = assistant.consultation_state(self.conn, tid)
        if state.get('request') != request:
            return await self.bot.send_message(owner, 'По этому вопросу уже нет данных.')
        scoped = assistant.context(self.conn, tid)
        card = state.get('card') or assistant.checked_card(state.get('summary') or {}, scoped)
        report = (scoped.get('reports') or [{}])[0]
        repo = self.cfg.get('reports_repo', 'TheFactChain/pocket-windows-support')
        issue = 'https://github.com/%s/issues/%d' % (repo, report['issue_number']) if report.get('issue_number') else ''
        data = texts.fix_task(tid, card, state, report, issue,
                              [m for m in scoped['messages'] if m['role'] == 'user'][-5:]).encode('utf-8')
        await self.bot.send_document(owner, BufferedInputFile(data, filename='fix-%d.md' % tid),
                                     caption='Задача на исправление по обращению №%d. Отдай файл Claude или Codex вместе с архивом отчёта.' % tid)

    async def handle_owner_advice(self, message):
        owner = self.cfg.get('bug_admin')
        if message.from_user is None or getattr(message.from_user, 'is_bot', False):
            return False
        reply = getattr(message, 'reply_to_message', None)
        mapping = None
        if reply is not None and message.chat.id in (owner, self.cfg['support_chat']):
            mapping = assistant.owner_question(self.conn, message.chat.id, reply.message_id)
        if not mapping and message.chat.id == owner and message.from_user.id == owner:
            mapping = await self.db(assistant.take_owner_text, owner, self.now())
        if not mapping:
            return False
        if message.from_user.id != owner:
            return True  # A team member's reply to this internal question must not reach the buyer.
        advice = message.text or message.caption or ''
        source = 'owner:%d:%d' % (message.chat.id, message.message_id)
        descriptor = self.media_descriptor(message)
        if descriptor:
            try:
                await self.db(media.queue, source, mapping['ticket_id'], owner, descriptor, advice, self.now(), mapping)
                await message.answer('Принял вложение с советом, разберу его.', parse_mode=None)
            except ValueError:
                await message.answer('Этот запрос уже обработан или вложение не подходит. Пришли совет текстом либо фото до 8 МБ и аудио до 3 минут.', parse_mode=None)
            return True
        if not advice.strip() or len(advice) > 6000:
            await message.answer('Пришли совет текстом, фотографией или голосовым ответом на запрос поддержки.', parse_mode=None)
            return True
        await self.apply_owner_advice(source, mapping, advice)
        return True

    async def apply_owner_advice(self, source_key, mapping, advice, image_url=None):
        owner = self.cfg['bug_admin']
        async with self.assistant_lock:
            accepted = await self.db(assistant.accept_owner_advice, mapping, owner, advice, self.now(), image_url)
        if accepted:
            await self.db(supervisor.add_manager_message, source_key, 'user', advice, self.now())
            if not source_key.startswith('owner-button:'):
                await self.close_owner_card(mapping['ticket_id'], mapping['request'], 'Свой ответ')
        await self.send_out('supervisor:advice:' + source_key, 'text',
                            {'chat': owner, 'text': 'Совет сохранён для обращения №%d. Клиентский агент продолжит диалог.' % mapping['ticket_id'] if accepted else
                             'Этот запрос уже обработан, закрыт или передан сотруднику. Совет повторно не отправляю.', 'owner_private': True})
        return accepted

    async def deliver_assistant(self, payload):
        tid, revision = payload['assistant_ticket'], payload['assistant_revision']
        # An older outbox may still contain the customer handoff announcement.
        if (payload.get('consultation_request') or store.isp_paused(self.conn, payload['chat'])
                or not assistant.can_send(self.conn, tid, revision, payload.get('with_consultation', False))):
            return
        if 'quota_hour' in payload and (payload['quota_hour'] != self.now() // 3600
                                       or assistant.quota_notice_sent(self.conn, payload['chat'], payload['quota_hour'])):
            return
        key = 'assistant:%d:%d' % (tid, revision)
        if assistant.HANDOFF_REPLY.search(payload['text']) and not payload.get('with_consultation'):
            payload.update(text=NO_NEXT_STEP, memory='', resolved=False)
        if not self.conn.execute('SELECT 1 FROM support_messages WHERE source_key=?', (key,)).fetchone():
            await self.bot.send_message(payload['chat'], payload['text'], parse_mode=None)
            await self.db(assistant.add_message, tid, 'assistant', key, payload['text'], self.now())
            await self.db(tickets.note_out, tid, self.now())
        await self.db(assistant.finish_owner_advice, tid, revision)
        if 'quota_hour' in payload:
            await self.db(tickets.kv_set, 'assistant-quota-notice:%d' % payload['chat'], payload['quota_hour'])
        await self.db(assistant.remember, tid, revision, payload.get('memory', ''), self.now())
        ticket = tickets.by_id(self.conn, tid)
        await self.send_out('assistant-note:%d:%d' % (tid, revision), 'topic_note',
                            {'ticket': tid, 'text': 'Ответ поддержки:\n' + esc(payload['text'])})
        await self.refresh_ticket(ticket)
        if payload.get('resolved'):
            closed = await self.db(assistant.close_resolved, tid, revision, self.now())
            if closed is not None:
                await self.refresh_ticket(closed)
                if closed['topic_id']:
                    try:
                        await self.bot.close_forum_topic(chat_id=self.cfg['support_chat'], message_thread_id=closed['topic_id'])
                    except Exception:
                        log.warning('resolved forum topic could not close: %d', tid)
