"""Everything the buyer reads in the bot. Pure functions that return Telegram HTML, so tests need no Telegram."""
import html
import time

from . import seed, store, youproxy

esc = html.escape
BRAND = 'FactChain Store'

STATUS = {store.PENDING: ('⏳', 'ждёт оплаты'), store.PAID: ('✅', 'оплачен, оформляем'), store.TAKEN: ('🛠', 'оформляем'),
          store.DELIVERED: ('🎉', 'выдан'), store.REVIEW: ('🔎', 'проверяем оплату'), store.DISPUTED: ('⚠️', 'спор по оплате'),
          store.REFUNDED: ('↩️', 'возврат оформлен'), store.EXPIRED: ('⌛', 'не оплачен вовремя'), store.FAILED: ('❌', 'платёж не прошёл')}


def rub(kop):
    whole, rest = divmod(kop, 100)
    text = '{:,}'.format(whole).replace(',', ' ')
    return '%s,%02d ₽' % (text, rest) if rest else text + ' ₽'


def date(timestamp):
    """dd.mm.yyyy in Moscow time, the way the buyers read dates."""
    moment = time.gmtime(timestamp + 3 * 3600)
    return '%02d.%02d.%d' % (moment.tm_mday, moment.tm_mon, moment.tm_year)


def lines(value):
    return [line for line in (value or '').split('\n') if line.strip()]


def bullets(value, mark='✅'):
    return '\n'.join('%s %s' % (mark, esc(line)) for line in lines(value))


def status_word(status):
    icon, word = STATUS.get(status, ('', status))
    return ('%s %s' % (icon, word)).strip()


def phone(number):
    """+79193514358 -> +7 919 351-43-58"""
    d = number.lstrip('+')
    return '+%s %s %s-%s-%s' % (d[0], d[1:4], d[4:7], d[7:9], d[9:]) if len(d) == 11 else number


def plain_rub(kop):
    """The amount the way a bank form wants it: digits only, kopecks after a dot when there are any."""
    whole, rest = divmod(kop, 100)
    return '%d.%02d' % (whole, rest) if rest else str(whole)


def docs_line(docs):
    return ', '.join('<a href="%s">%s</a>' % (url, esc(name)) for name, url in docs)


def logo(emoji_id, char):
    """A premium emoji by id; clients without it, and the plain fallback of emoji.Fancy, show the character."""
    return '<tg-emoji emoji-id="%s">%s</tg-emoji>' % (emoji_id, char)


def mark(item):
    """The logo of a product or section as a premium emoji, its plain emoji otherwise."""
    return logo(item['logo'], item['emoji'] or '•') if item['logo'] else (item['emoji'] or '')


def home(name, proxy_price=''):
    out = ['👋 <b>Привет, %s! Добро пожаловать в FactChain Store.</b>' % esc(name or 'друг')]
    if proxy_price:
        out.append('💎 <b>ISP-прокси %s</b> с автовыдачей после оплаты, плюс подписки на топовые нейросети с ручным оформлением.' % esc(proxy_price))
    else:
        out.append('🛍 ISP-прокси выдаются автоматически после оплаты, подписки и остальные услуги оформляем вручную в этом чате.')
    out.append('🎁 <b>Кэшбэк %d%% на баланс</b> с каждой выполненной подписки и услуги (тратится на любой заказ, включая прокси).' % store.CASHBACK_PERCENT)
    return '\n\n'.join(out)


def catalog_text():
    return '🛍 <b>Каталог товаров</b>\nВыбери нужный раздел.'


def balance_text(amount_kop, history):
    lines_out = [
        '💰 <b>Твой баланс: %s</b>' % rub(amount_kop),
        '──────────────────────',
        'Баланс списывается автоматически при оплате любого товара или ISP-прокси в этом боте.',
        '',
        '🎁 <b>Как копить баланс</b>',
        '– Кэшбэк <b>%d%%</b> с каждой выполненной подписки и услуги от 100 ₽' % store.CASHBACK_PERCENT,
        '– От <b>3%% до 7%%</b> с заказов друзей по твоей реферальной ссылке',
    ]
    labels = {'cashback': 'Кэшбэк за заказ', 'bonus': 'Бонус за друга', 'spend': 'Оплата заказа',
              'unspend': 'Возврат бонусов', 'cancel': 'Отмена бонуса', 'cashback-cancel': 'Отмена кэшбэка'}
    if history:
        lines_out.append('')
        lines_out.append('📖 <b>Последние операции</b>')
        for row in history:
            sign = '+' if row['delta_kop'] > 0 else '-'
            lines_out.append('– %s%s (%s, %s)' % (sign, rub(abs(row['delta_kop'])), labels.get(row['kind'], row['kind']), date(row['ts'])))
    return '\n'.join(lines_out)


def partner_text():
    return (
        '🤝 <b>Стать партнёром FactChain Store</b>\n'
        '──────────────────────\n\n'
        'Предлагаем партнёрство авторам каналов, блогов и сообществ про ИИ и технологии.\n\n'
        '💎 <b>Условия для блогеров и каналов</b>\n'
        '– Повышенный процент с покупок рефералов с выводом живыми деньгами\n'
        '– Единоразовые выплаты от <b>500 до 5 000 ₽</b> за рекламную интеграцию\n'
        '– Именной промокод на скидку для твоей аудитории\n\n'
        '⭐️ <b>Для всех пользователей</b>\n'
        '– Реферальная ссылка работает сразу без заявок: от 3% до 7% на баланс с каждого заказа друзей\n\n'
        'Нажми «Подать заявку», чтобы обсудить условия и подключить партнёрскую ставку.'
    )


def partner_apply_prompt():
    return (
        '✍️ <b>Заявка в партнёры FactChain Store</b>\n\n'
        'Пришли одним сообщением ссылку на канал или блог, примерный охват и удобный формат сотрудничества '
        '(процент с продаж или разовая интеграция). Ответим в этом чате.'
    )


def cashback_earned(kop):
    return '🎁 +%s кэшбэка зачислено на твой баланс. Потрать на следующий заказ или статический ISP-прокси.' % rub(kop)


def restock_notice(item):
    return (
        '🔔 <b>Товар снова в наличии!</b>\n\n'
        '%s <b>%s</b>\n'
        '💰 <b>Цена:</b> <b>%s</b>\n\n'
        'Успей оформить, пока есть свободные места.'
        % (mark(item), esc(item['title']), rub(item['price_kop']))
    )


def abandoned_order(order):
    return (
        '💬 <b>Заказ %s ещё ждёт оплаты</b>\n'
        '%s (%s)\n\n'
        'Если не прошла оплата или остался вопрос по активации, просто напиши в этот чат, поможем.'
        % (esc(order['id']), esc(order['title']), rub(order['amount_kop']))
    )


def profile_text(name, user_id, info):
    return ('👤 <b>Профиль %s</b>\nID: <code>%d</code>\n\n📖 <b>Информация</b>\n├ Покупок: %d\n└ Сумма заказов: %s\n\n'
            '💰 Бонусный баланс: <b>%s</b>%s%s' % (esc(name or ''), user_id, info['count'], rub(info['sum']), rub(info['balance']),
                                                   promo_line(info.get('promo')), loyalty_line(info.get('loyalty'), info.get('proxies'))))


def promo_line(promo):
    if not promo:
        return ''
    code, percent, problem = promo
    return '\n🏷 Промокод <b>%s</b>: %s' % (esc(code), esc(problem) if problem else 'скидка %d%% на следующий заказ' % percent)


def promo_ask():
    return '🏷 <b>Промокод</b>\nОтправь промокод одним сообщением.'


def promo_applied(code, percent):
    return '✅ Промокод <b>%s</b> применён.\nСкидка %d%% на следующий заказ.' % (esc(code), percent)


def referral_text(stats, link):
    nxt = ('\n\n📈 <b>До следующего уровня</b>\n%d купивших' % stats['left']) if stats['left'] else ''
    return ('🤝 <b>Реферальная программа</b>\n\nПолучай бонус с каждого заказа друзей. Бонусом можно оплатить услуги.\n\n'
            'Приглашено: <b>%d</b>\nКупили: <b>%d</b>\nЗаработано: <b>%s</b>\n\n⭐️ <b>Твой уровень: %d%%</b>\n'
            '3%% сразу, 5%% от 7 купивших, 7%% от 15.%s\n\n🔗 <b>Твоя ссылка</b>\n<code>%s</code>'
            % (stats['invited'], stats['bought'], rub(stats['earned']), stats['percent'], nxt, link))


def help_short():
    return '📄 <b>Правила магазина</b>'


def bonus_earned(kop):
    return '💰 +%s на бонусный баланс. Друг оформил заказ.' % rub(kop)


def section(info):
    out = ['%s <b>%s</b>' % (mark(info), esc(info['title']))]
    if info['blurb']:
        out.append(esc(info['blurb']))
    out.append('\nВыбери услугу.')
    return '\n'.join(out)


def delivery_text(item):
    """Everything except proxies (and legacy Windows key) is fulfilled manually by the owner."""
    value = (item['delivery'] or '').strip().rstrip('.')
    if item['sku'] in seed.PROXY_KINDS or item['sku'] == seed.WINDOWS_PRO_SKU:
        return value
    if not value:
        return 'вручную'
    return value if 'ручн' in value.lower() else 'вручную, ' + value


def product(item, bonus=0, promo=None, discount=0, *, total=None, qty=1, bought_month=0, available=None, waiting=False, sold_out=None):
    """The product card; long cards are sent as text instead of a photo caption."""
    is_sold_out = (available is not None and available <= 0) if sold_out is None else bool(sold_out)
    head = '%s <b>%s</b>' % (mark(item), esc(item['title']))
    if item['period']:
        head += ', %s' % esc(item['period'])
    out = [head + '\n──────────────────────']
    if item['description']:
        out.append(esc(item['description']))
    steps = lines(item['steps'])
    notes = lines(item['notes'])
    if steps:
        out.append('\n⚡️ <b>Что входит и как получить</b>\n' + '\n'.join('– %s' % esc(line) for line in steps))
    if notes:
        out.append('\n⚙️ <b>Условия и важное</b>\n' + '\n'.join('– %s' % esc(line) for line in notes))
    footer = ['💰 <b>Цена:</b> <b>%s</b>' % rub(item['price_kop'])]
    tiers = store.bulk_prices(item)
    if tiers:
        footer.append('\n🏷 <b>Оптовые цены</b>\n' + '\n'.join('– От %d шт. по %s' % (n, rub(price)) for n, price in tiers))
    if item['extra_price_kop']:
        footer = ['💰 <b>Цена:</b> <b>%s</b> за первый IP\n➕ <b>%s</b> за каждый дополнительный' % (rub(item['price_kop']), rub(item['extra_price_kop']))]
    if bought_month > 0:
        footer.append('🔥 <b>Купили за месяц:</b> <b>%d</b>' % bought_month)
    if is_sold_out:
        footer.append('📦 <b>Нет в наличии</b> (0 шт.)')
    elif available is not None and available > 0:
        footer.append('📦 <b>В наличии:</b> <b>%d шт.</b>' % available)
    delivery = delivery_text(item)
    if is_sold_out:
        footer.append('⚡️ <b>Выдача:</b> временно недоступен')
        footer.append('🔔 ' + ('Ты уже в списке ожидания, напишем сразу при поступлении.'
                               if waiting else 'Товар закончился. Нажми кнопку ниже, напишем при поступлении.'))
    elif delivery:
        footer.append('⚡️ <b>Выдача:</b> %s' % esc(delivery))
    net_pay = (item['price_kop'] if total is None else total) - discount - bonus
    cb = store.cashback_kop(net_pay, item['sku']) if not is_sold_out else 0
    if cb > 0:
        footer.append('🎁 <b>Кэшбэк на баланс:</b> +%s (%d%%)' % (rub(cb), store.CASHBACK_PERCENT))
    if discount:
        footer.append(('🏷 Промокод %s: скидка %s' % (esc(promo), rub(discount))) if promo else '🏷 Скидка постоянного клиента: %s' % rub(discount))
    if bonus:
        footer.append('⭐️ Спишем бонусами %s' % rub(bonus))
    if tiers:
        footer.append('\n📦 Выбрано: <b>%d шт.</b>' % qty)
    if tiers or discount or bonus:
        footer.append('💰 К оплате: <b>%s</b>' % rub(net_pay))
    out.append('\n' + '\n'.join(footer))
    return '\n'.join(out)


def my_orders(rows):
    if not rows:
        return '📦 <b>Мои заказы</b>\nЗаказов пока нет.'
    out = ['📦 <b>Мои заказы</b>']
    for row in rows:
        out.append('\n<b>%s</b>, %s\nЗаказ %s от %s\n%s' % (esc(row['title']), rub(row['amount_kop'] + row['bonus_kop']), row['id'],
                                                     date(row['created_at']), status_word(row['status'])))
    return '\n'.join(out)


def admin_product(item, section_title):
    """The owner's view of a product: the card as buyers see it and what is not filled yet."""
    state = '👁 виден покупателям' if item['active'] else '❌ скрыт'
    missing = [name for name, field in (('коротко о товаре', 'description'), ('как это работает', 'steps'), ('важно', 'notes'))
               if not item[field]]
    out = ['⚙️ <b>%s</b>\n%s, раздел «%s»' % (esc(item['title']), state, esc(section_title or 'Другое')), '', product(item)]
    if missing:
        out.append('\nНе заполнено: %s.' % ', '.join(missing))
    if len(product(item)) > 1024:
        out.append('\n❗️ Карточка длиннее 1024 знаков: покупатель увидит её без картинки. Сократи текст.')
    return '\n'.join(out)


def pay_sbp(row, number, bank, docs, *, savings=0):
    saving_line = '\n🎁 <b>Выгода %d%%</b> за количество' % savings if savings else ''
    return ('💳 <b>Оплата заказа %s</b>\n%s%s\n\nПереведи по СБП в приложении любого банка:\n\n'
            '📱 Номер: <code>%s</code>\n🏦 Банк получателя: <b>%s</b>\n💰 Сумма: <code>%s</code> ₽, ровно\n'
            '💬 Комментарий: <code>Заказ %s</code>\n\n'
            '<blockquote>Перед отправкой банк покажет имя получателя: оно должно начинаться с «Даниил». '
            'Комментарий необязателен, но по нему перевод находится быстрее.</blockquote>\n\n'
            'Когда переведёшь, нажми «Я оплатил». Заказ ждёт оплаты 24 часа.\n%s'
            % (row['id'], esc(row['title']), saving_line, phone(number), esc(bank), plain_rub(row['amount_kop']), row['id'], docs))


def checking(row):
    return ('🔎 <b>Проверяем перевод</b>\nЗаказ %s, %s.\n<blockquote>Обычно это занимает несколько минут. Как только найдём оплату, '
            'напишем здесь. Хочешь ускорить: пришли скриншот чека одним сообщением.</blockquote>' % (row['id'], rub(row['amount_kop'])))


def receipt_saved():
    return '✅ Чек передали, скоро ответим.'


def not_found(row):
    return ('❌ <b>Перевод по заказу %s не нашли</b>\n<blockquote>Проверь сумму %s и номер телефона и нажми «Я оплатил» ещё раз. '
            'Если уверен, что всё верно, напиши в поддержку и пришли чек.</blockquote>' % (row['id'], rub(row['amount_kop'])))


def paid(row, delivery, ask=''):
    promise = (delivery or '').strip().rstrip('.')
    if not promise:
        first = '1. Оформляем заказ вручную в ближайшее время.'
    elif 'ручн' in promise.lower():
        first = '1. Оформляем заказ: %s.' % esc(promise) if not promise.lower().startswith('вручн') else '1. Оформляем заказ %s.' % esc(promise)
    else:
        first = '1. Оформляем заказ вручную, %s.' % esc(promise)
    second = '2. %s Нажми кнопку ниже и пришли ответ одним сообщением.' % esc(ask) if ask else '2. Если понадобятся данные, спросим в этом чате.'
    return ('✅ <b>Оплата получена</b>\nЗаказ %s: %s\n\n<blockquote>Что дальше\n%s\n%s\n'
            '3. Когда всё готово, напишем «Выдан».</blockquote>' % (row['id'], esc(row['title']), first, second))


def answer_prompt(ask):
    return '📝 <b>Данные для заказа</b>\n%s\n\nНапиши ответ одним сообщением.' % esc(ask)


def windows_key(row):
    return ('✅ <b>Оплата получена, заказ %s выдан</b>\nАктивация Windows 11 Pro\n\n'
            'Ключ: <code>%s</code>\n\n<b>Команды для CMD</b>\n'
            'Открой «Командную строку» от имени администратора и выполни команды по очереди:\n\n'
            '<pre>slmgr /ipk %s\nslmgr /skms kms.digiboy.ir\nslmgr /ato</pre>\n\n'
            'Если команда выдаёт ошибку, пришли её текст в этот чат, поможем.'
            % (esc(row['id']), seed.WINDOWS_PRO_KEY, seed.WINDOWS_PRO_KEY))


def answer_saved():
    return '✅ Записали, спасибо. Если ошибся, нажми «Отправить данные» ещё раз и пришли исправленное.'


def renewal(row, end):
    return ('⏰ <b>Скоро заканчивается: %s</b>\nЗаказ %s действует до %s. Хочешь продлить на тот же срок, чтобы не остаться без доступа?'
            % (esc(row['title']), row['id'], date(end)))


PROXY_CHECK = ('Проверь прокси в первые 24 часа после получения доступа и напиши, если нужна помощь. '
               'Позже обратиться тоже можно. <a href="https://shop.polove.ru/refund">Условия возврата</a>.')


def delivered(row):
    message = '🎉 <b>Заказ %s выдан</b>\n%s\n\nСпасибо! Если что-то не работает, напиши сюда, поможем.' % (row['id'], esc(row['title']))
    if row['sku'] in seed.PROXY_KINDS and not store.is_renewal(row['source']):
        message += '\n\n' + PROXY_CHECK
    return message


def support(ticket=None):
    out = ('💬 <b>Тех. поддержка</b>\n<blockquote>Пиши сообщение прямо в этот чат: вопрос, номер заказа или скриншот. '
           'Мы ответим здесь в ближайшее время.</blockquote>')
    if ticket:
        out += '\n\n🎫 <b>Обращение №%d</b> открыто. Можно дописать детали, всё попадёт в то же обращение.' % ticket['id']
    return out


def ticket_opened(ticket):
    return ('✅ <b>Обращение №%d принято</b>\nОтветим здесь, в этом чате. Можно дописать детали или прислать скриншот.' % ticket['id'])


def support_opened(ticket, kind):
    """The answer to the "Тех. поддержка" link: the ticket is open, now the buyer writes."""
    head = ('🎫 <b>Обращение №%d открыто</b>' if kind != 'existing' else '🎫 <b>Обращение №%d уже открыто</b>') % ticket['id']
    return head + '\n<blockquote>Опиши, что случилось, и приложи скриншот: мы ответим здесь в ближайшее время.</blockquote>'


def ticket_reopened(ticket):
    return '🔄 Продолжаем обращение №%d. Ответим здесь.' % ticket['id']


def ticket_closed_buyer(ticket):
    return '✅ Обращение №%d закрыто. Если вопрос остался, просто напиши сюда, продолжим.' % ticket['id']


def ticket_state(ticket):
    if ticket['status'] == 'closed':
        return '✅ закрыто'
    if ticket['assistant_mode'] == 'auto':
        return '🤖 ведёт бот'
    return '🟡 отвечено' if ticket['last_out'] > ticket['last_in'] else '🔴 ждёт человека'


def draft_card(ticket_id, reason, draft, facts=''):
    parts = ['🤖 <b>Черновик по обращению №%d</b> (покупателю НЕ отправлен)' % ticket_id]
    if reason:
        parts.append('<b>Причина передачи:</b> %s' % esc(reason[:400]))
    if facts:
        parts.append('<b>Факты:</b> %s' % esc(facts[:600]))
    parts.append('<b>Предлагаемый ответ:</b>\n<blockquote>%s</blockquote>' % esc(draft[:1500]))
    return '\n\n'.join(parts)


def ticket_card(ticket, buyer, orders):
    out = ['🎫 <b>Обращение №%d</b>' % ticket['id'], 'Покупатель: %s' % buyer]
    if ticket['subject']:
        out.append('Тема: %s' % esc(ticket['subject']))
    if orders:
        out.append('Заказы: ' + '; '.join('%s %s, %s' % (esc(o['title']), o['id'], status_word(o['status'])) for o in orders))
    out.append('Статус: %s' % ticket_state(ticket))
    out.append('\nОтвечает любой из команды прямо в этой теме, ответ уходит покупателю. Заметка для своих: начни сообщение с //.')
    return '\n'.join(out)


def ticket_list(items):
    if not items:
        return 'Открытых обращений нет.'
    out = ['<b>Открытые обращения</b>']
    for item in items:
        wait = ', ждёт %d мин' % item['minutes'] if item['minutes'] else ''
        title = '<a href="%s">№%d</a>' % (item['link'], item['id']) if item['link'] else '№%d' % item['id']
        out.append('%s %s: %s%s' % (title, item['who'], item['state'], wait))
    return '\n'.join(out)


OWNER_KIND = {'bug': '🐛 Баг', 'payment': '💳 Оплата', 'security': '🛡 Безопасность', 'failure': '⚠️ Сбой'}


def owner_card(who, card, ticket_id=None, link='', facts='', kind=''):
    problem = ' '.join((card.get('problem') or '').split())
    question = ' '.join((card.get('question') or '').split())
    header_parts = []
    if kind in OWNER_KIND:
        header_parts.append(OWNER_KIND[kind])
    if ticket_id is not None:
        header_parts.append('<a href="%s">#%d</a>' % (esc(link), ticket_id) if link else '#%d' % ticket_id)
    buyer = ' '.join(str(who or '').split())
    if buyer:
        header_parts.append(esc(buyer))
    header = ' '.join(header_parts)
    parts = []
    if header and problem:
        parts.append('<b>%s</b>\n%s' % (header, esc(problem)))
    elif header:
        parts.append('<b>%s</b>' % header)
    elif problem:
        parts.append(esc(problem))
    clean_facts = ' '.join(str(facts or '').split())[:600]
    if clean_facts:
        parts.append('📋 <b>Факты:</b> %s' % esc(clean_facts))
    found = [item for item in (card.get('found') or []) if isinstance(item, dict) and item.get('quote')][:3]
    if found:
        quotes = []
        for item in found:
            src = esc(str(item.get('source') or ''))
            quote = esc(' '.join(str(item.get('quote') or '').split())[:220])
            meaning = esc(' '.join(str(item.get('meaning') or '').split())[:180])
            line = '• <code>%s</code>: <code>%s</code>' % (src, quote) if src else '• <code>%s</code>' % quote
            if meaning:
                line += ' (%s)' % meaning
            quotes.append(line)
        parts.append('🔎 <b>В журналах:</b>\n' + '\n'.join(quotes))
    if question:
        parts.append('❓ ' + esc(question))
    options = [' '.join(str(opt).split())[:200] for opt in (card.get('options') or []) if str(opt).strip()][:3]
    if options:
        parts.append('<b>Варианты:</b>\n' + '\n'.join('%d. %s' % (idx, esc(opt)) for idx, opt in enumerate(options, 1)))
    return '\n\n'.join(parts)


def fix_task(tid, card, state, report, issue, messages):
    """Markdown for a developer: one file with the symptom, the evidence and the proposed change."""
    lines = ['# Обращение №%d: %s' % (tid, card.get('problem') or state.get('reason', '')), '',
             '- Версия Pocket Windows: %s' % (report.get('release_id') or 'не указана'),
             '- Версия шлюза: %s' % (report.get('gateway_version') or 'не указана'),
             '- Отчёт: %s' % (report.get('report_id') or 'нет'), '- Архив журналов: %s' % (issue or 'нет'), '',
             '## Что пишет клиент', '']
    lines += ['> %s' % ' '.join(m['text'].split())[:500] for m in messages] or ['нет сообщений']
    if report.get('steps'):
        lines += ['', '## Шаги из отчёта', '', report['steps'][:2000]]
    lines += ['', '## Что в журналах', '']
    lines += ['- `%s`: %s\n  ```\n  %s\n  ```' % (item['source'], item['meaning'], item['quote']) for item in card.get('found', [])] or ['цитат нет']
    if report.get('missing_sources'):
        lines += ['', 'Не попали в отчёт: ' + ', '.join(report['missing_sources'][:20])]
    lines += ['', '## Вероятная причина', '', card.get('cause') or 'не установлена', '',
              '## Что исправить', '', card.get('fix') or 'не предложено', '',
              '## Проверка', '', 'Повторить шаги клиента на той же версии, убедиться, что сбой ушёл, и добавить тест на этот случай.']
    if report.get('logs'):
        digest = next((log['text'] for log in report['logs'] if log['source'] == 'digest.txt'), '')
        if digest:
            lines += ['', '## Сводка ошибок из отчёта', '', '```', digest[:12000], '```']
    return '\n'.join(lines) + '\n'


def nudge(minutes, who):
    return '⏰ Покупатель ждёт ответа больше %d минут. %s' % (minutes, who)


def ask_other():
    return '💬 <b>Другая подписка</b>\nНапиши одним сообщением, какой сервис и тариф нужен (например Gemini Advanced). Назовём цену и срок.'


def help_text(docs):
    return ('💡 <b>Как это работает</b>\n<blockquote>1. Открой /start, выбери товар и нажми «Оплатить».\n2. Оплати картой или по СБП на открывшейся странице.\n'
            '3. Оплата подтвердится сама, бот напишет об этом.\n4. ISP-прокси выдаются автоматически после оплаты, остальные товары оформляем вручную в этом чате.</blockquote>\n\n'
            'Если что-то не так, просто напиши сюда: мы ответим в ближайшее время.\n\n%s' % docs)


BOT_DESCRIPTION = ('FactChain Store. ISP-прокси на 7 и 30 дней с автоматической выдачей после оплаты, '
                   'а также подписки на нейросети с ручной выдачей в чате. Нажми «Начать».')
BOT_SHORT = 'ISP-прокси с автовыдачей и подписки на нейросети с ручной выдачей. Карта и СБП.'
COMMANDS = (('start', 'Меню'), ('support', 'Тех. поддержка'), ('help', 'Как это работает'))


# ----- proxies: the buyer's connections, the discount for regular customers, reminders -----
PX_KIND = {'proxy': 'Обычный', 'proxy-isp': 'ISP-прокси', 'proxy-mobile': 'Мобильный'}
PX_STATE = {'active': ('✅', 'активен'), 'soon': ('⏰', 'скоро заканчивается'), 'expired': ('⌛', 'срок закончился'),
            'renewing': ('🛠', 'оплачено, продлеваем'), 'closed': ('', 'закрыт')}


def date_time(timestamp):
    """dd.mm.yyyy, hh:mm in Moscow time."""
    moment = time.gmtime(timestamp + 3 * 3600)
    return '%02d.%02d.%d, %02d:%02d' % (moment.tm_mday, moment.tm_mon, moment.tm_year, moment.tm_hour, moment.tm_min)


def time_left(seconds):
    if seconds <= 0:
        return 'срок закончился'
    days, hours, minutes = seconds // 86400, seconds % 86400 // 3600, seconds % 3600 // 60
    return 'осталось %s' % ('%d дн. %d ч.' % (days, hours) if days else '%d ч. %d мин.' % (hours, minutes) if hours else '%d мин.' % max(1, minutes))


def px_plain(row):
    return '%s%s' % (PX_KIND.get(row['sku'], row['sku']), (' «%s»' % row['label']) if row['label'] else ' №%d' % row['id'])


def px_name(row):
    return esc(px_plain(row))


def loyalty_line(info, proxies=0):
    """The discount on proxies, shown to someone who has bought a proxy."""
    if not info or not (info['count'] or proxies):
        return ''
    out = '\n\n🏷 <b>Скидка на прокси: %d%%</b>\nОплачено заказов прокси: %d' % (info['percent'], info['count'])
    if info['left']:
        out += '\nЕщё %d %s до скидки %d%%' % (info['left'], 'заказ' if info['left'] == 1 else 'заказа' if info['left'] < 5 else 'заказов', info['next'])
    return out


def px_list(rows, now):
    if not rows:
        return '🔒 <b>Мои прокси</b>\nПодключений пока нет. Купленные и продлённые прокси появятся здесь.'
    counts = {}
    for row in rows:
        counts[row['sku']] = counts.get(row['sku'], 0) + 1
    summary = '\n'.join('%s: %d' % (PX_KIND.get(sku, sku), count) for sku, count in counts.items())
    return ('🔒 <b>Мои прокси</b>\n%s\n\nВыбери подключение, чтобы посмотреть срок, продлить или получить файл. '
            'Продлевай заранее: после срока IPv4 может быть потерян.' % summary)


def px_card(row, now, price, list_price, state):
    icon, word = PX_STATE[state]
    out = ['🔒 <b>%s</b>' % px_name(row), '%s %s' % (icon, word), 'Действует до: <b>%s</b>' % date_time(row['ends_at'])]
    if state in ('active', 'soon'):
        out.append(time_left(row['ends_at'] - now).capitalize())
    if state == 'renewing':
        out.append('Оплата получена. Продлеваем резервирование IP, напишем, когда срок обновится.')
    elif price is not None:
        out.append('Продление: <b>%s</b>%s' % (rub(price), (' (скидка %s)' % rub(list_price - price)) if price < list_price else ''))
    if state == 'expired':
        out.append('Чем раньше продлишь, тем больше шанс сохранить тот же IP.')
    return '\n'.join(out)


WARN_LINE = 'Продли заранее: если не продлить вовремя, IPv4 может уйти, а без оплаты IP будет потерян точно.'


def px_reminder(row, stage, ends_at, price, list_price):
    """The reminder for one stage: 7, 3, 2, 1 days, 1 hour before the end, and the end itself."""
    name = px_name(row)
    cost = ('Продление с твоей скидкой: %s.' if price < list_price else 'Продление: %s.') % rub(price)
    if stage == 0:
        return ('⌛ <b>Срок прокси закончился: %s</b>\nДействовал до %s.\n%s\n'
                'Если продлить сейчас, тот же IP ещё может сохраниться, но гарантии нет. Без оплаты IP будет потерян.'
                % (name, date_time(ends_at), cost))
    head = '⏰ <b>Скоро заканчивается: %s</b>\nСрок действия: до %s.\n%s\n' % (name, date_time(ends_at), cost)
    if stage <= 3600:
        return head + 'Сохранить тот же IP может уже не получиться. Оплати как можно скорее, без оплаты IP будет потерян.'
    if stage <= 86400:
        return head + 'Оплати сейчас, чтобы продление успело пройти и IP сохранился. Без оплаты IP будет потерян.'
    return head + 'Оплати не позднее %s, чтобы продление успело пройти и IP сохранился. %s' % (date_time(ends_at - 86400), WARN_LINE)


def px_reminder_many(items, stage, price, list_price):
    """One reminder for several proxies of one buyer; items are (proxy, price) pairs, the most urgent stage decides the tone."""
    lines_ = ['• %s: до %s' % (px_name(row), date_time(row['ends_at'])) for row, _ in items[:10]]
    if len(items) > 10:
        lines_.append('и ещё %d' % (len(items) - 10))
    head = ('⌛ <b>Закончился срок прокси: %d</b>' if stage == 0 else '⏰ <b>Скоро заканчиваются прокси: %d</b>') % len(items)
    cost = ('Продление всех с твоей скидкой: %s.' if price < list_price else 'Продление всех: %s.') % rub(price)
    tail = ('Если продлить сейчас, IP ещё может сохраниться, но гарантии нет.' if stage == 0
            else 'Сохранить IP может уже не получиться.' if stage <= 3600 else 'Оплати сейчас, чтобы продление успело пройти.'
            if stage <= 86400 else WARN_LINE)
    return '%s\n%s\n%s\n%s Без оплаты IP будет потерян.' % (head, '\n'.join(lines_), cost, tail)


def px_paid(rows):
    names = ', '.join(px_name(row) for row in rows[:5]) + (' и ещё %d' % (len(rows) - 5) if len(rows) > 5 else '')
    return '✅ <b>Оплата получена</b>\n%s\nПродлеваем резервирование IP. Напишем, когда срок обновится.' % names


def px_renewed(rows):
    lines_ = ['%s: до %s' % (px_name(row), date_time(row['ends_at'])) for row in rows[:15]]
    return '✅ <b>Прокси продлён</b>\n%s' % '\n'.join(lines_) if len(rows) == 1 else '✅ <b>Прокси продлены: %d</b>\n%s' % (len(rows), '\n'.join(lines_))


def px_admin_stalled(row, now):
    return ('⚠️ Прокси %s (№%d) оплачен, но не продлён у поставщика, %s. После продления нажми «Продлено» на карточке заказа '
            'или введи /pxend %d дата.' % (px_name(row), row['id'], time_left(row['ends_at'] - now), row['id']))


def px_qty(item, own):
    """The quantity screen of a proxy product."""
    first, extra = item['price_kop'], item['extra_price_kop'] or item['price_kop']
    out = '🔒 <b>%s</b>\nЦена: <b>%s</b> за первый IP, <b>%s</b> за дополнительный.' % (esc(item['title']), rub(first), rub(extra))
    if own:
        out += '\nУ тебя уже есть такой прокси, поэтому все новые считаются по цене дополнительного.'
    return out + '\n\n🔢 Выбери количество:'


def px_qty_ask():
    return '✏️ <b>Количество</b>\nПришли число от 1 до 50 одним сообщением.'


ISP_USE = 'Используй прокси в любом приложении или на устройстве с поддержкой HTTP или SOCKS5. Выбери подходящий протокол.'


def isp_quantity(item, country, qty, maximum, quote, *, days=30, pair_total=None):
    out = ['🌐 <b>%s</b>' % esc(item['title']), '<b>%s</b>, %d дней' % (esc(country), days), '']
    if maximum is None:
        if pair_total is not None:
            pair_discount = youproxy.savings_percent(item, days, 2, pair_total)
            if pair_discount:
                out.extend(('🎁 <b>Выгода %d%% на два прокси</b>\nВся пара за <b>%s</b>' %
                            (pair_discount, rub(pair_total)), ''))
        out.append('🏷 <b>Цена за один IP</b>')
        for minimum, _, _ in youproxy.PRICE_TIERS:
            label = '%d шт.' % minimum if minimum < 3 else 'От %d шт.' % minimum
            percent = youproxy.savings_percent(item, days, minimum)
            benefit = ' <i>(выгода %d%%)</i>' % percent if percent else ''
            out.append('%s по <b>%s</b>%s' % (label, rub(youproxy.plan_price(item, days, minimum)), benefit))
        out.append('')
        savings = youproxy.savings_percent(item, days, qty, quote['total'])
        if qty > 1 and savings:
            out.append('💎 <b>Выгода %d%%</b> на этом количестве' % savings)
    else:
        out.append('📦 Доступно для заказа <b>%d шт.</b>' % maximum)
    out.append('📦 Выбрано <b>%d шт. по %s</b>' % (qty, rub(quote['total'] // qty)))
    if quote.get('invoice'):
        out.append('Действует цена открытого счёта.')
    if quote['discount']:
        out.append('🏷 Скидка %s' % rub(quote['discount']))
    if quote['bonus']:
        out.append('⭐️ Бонусами %s' % rub(quote['bonus']))
    out.extend(('💰 К оплате <b>%s</b>' % rub(quote['to_pay']), '', ISP_USE,
                '⚡️ После оплаты бот пришлёт по два файла для каждого IP и ссылку для Happ.'))
    return '\n'.join(out)


def px_qty_sum(item, qty, own, first, extra, quote):
    if own or qty == 1 and first == extra:
        split = '%d по %s' % (qty, rub(extra if own else first))
    else:
        split = '1 по %s%s' % (rub(first), (' и %d по %s' % (qty - 1, rub(extra))) if qty > 1 else '')
    out = ['🔒 <b>%s</b>' % esc(item['title']), 'Количество: <b>%d</b>' % qty, split]
    if quote['discount']:
        out.append('🏷 %s: скидка %s' % (('Промокод %s' % esc(quote['code'])) if quote['code'] else 'Скидка постоянного клиента', rub(quote['discount'])))
    if quote['bonus']:
        out.append('⭐️ Спишем бонусами %s' % rub(quote['bonus']))
    out.append('К оплате: <b>%s</b>' % rub(quote['to_pay']))
    out.append('\n⚠️ Продлевай за 1-2 дня до конца. После срока IPv4 может быть потерян, без оплаты IP потеряется точно.')
    return '\n'.join(out)


def terms_gate():
    return ('📄 <b>Условия сервиса</b>\n\nПрежде чем пользоваться магазином, прочитай документы по кнопкам ниже: '
            'публичную оферту, пользовательское соглашение, политику конфиденциальности и условия возврата.\n\n'
            '<b>Принимаешь условия этих документов?</b>')


def terms_declined():
    return ('Без согласия с условиями оформить заказ нельзя. Мои заказы, прокси и поддержка остаются доступны.\n'
            'Если передумаешь, нажми «Принять условия».')
