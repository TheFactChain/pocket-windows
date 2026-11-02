"""Everything the buyer reads in the bot. Pure functions that return Telegram HTML, so tests need no Telegram."""
import html
import time

from . import seed, store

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


def home():
    return ('🛍 <b>Меню</b>\n<blockquote>Подписки на нейросети оформляем на твой аккаунт, зарубежная карта не нужна.\n'
            'Оплата по СБП, выдача обычно до 30 минут.</blockquote>\n\n'
            'Выбери раздел. По любым вопросам пиши боту прямо в чат: мы ответим в ближайшее время.')


def section(info):
    out = ['%s <b>%s</b>' % (info['emoji'], esc(info['title']))]
    if info['blurb']:
        out.append('<blockquote>%s</blockquote>' % esc(info['blurb']))
    out.append('\nВыбери тариф:')
    return '\n'.join(out)


def product(item):
    out = ['%s <b>%s</b>' % (item['emoji'], esc(item['title']))]
    if item['description']:
        out.append('<blockquote>%s</blockquote>' % esc(item['description']))
    if item['includes']:
        out.append('\n<b>Что входит</b>\n' + bullets(item['includes']))
    if item['needs']:
        out.append('\n<b>Что нужно от тебя</b>\n' + bullets(item['needs'], '📝'))
    if item['details']:
        out.append('\n<blockquote expandable>%s</blockquote>' % esc(item['details']))
    facts = []
    if item['period']:
        facts.append('⏱ Срок: %s' % esc(item['period']))
    if item['delivery']:
        facts.append('🚀 Выдача: %s' % esc(item['delivery']))
    if facts:
        out.append('\n' + '\n'.join(facts))
    out.append('💰 <b>Цена: %s</b>' % rub(item['price_kop']))
    return '\n'.join(out)


def pay_sbp(row, number, bank, docs):
    return ('💳 <b>Оплата заказа %s</b>\n%s\n\nПереведи по СБП в приложении любого банка:\n\n'
            '📱 Номер: <code>%s</code>\n🏦 Банк получателя: <b>%s</b>\n💰 Сумма: <code>%s</code> ₽, ровно\n'
            '💬 Комментарий: <code>Заказ %s</code>\n\n'
            '<blockquote>Перед отправкой банк покажет имя получателя: оно должно начинаться с «Даниил». '
            'Комментарий необязателен, но по нему перевод находится быстрее.</blockquote>\n\n'
            'Когда переведёшь, нажми «Я оплатил». Заказ ждёт оплаты 24 часа.\n%s'
            % (row['id'], esc(row['title']), phone(number), esc(bank), plain_rub(row['amount_kop']), row['id'], docs))


def checking(row):
    return ('🔎 <b>Проверяем перевод</b>\nЗаказ %s, %s.\n<blockquote>Обычно это занимает несколько минут. Как только найдём оплату, '
            'напишем здесь. Хочешь ускорить: пришли скриншот чека одним сообщением.</blockquote>' % (row['id'], rub(row['amount_kop'])))


def receipt_saved():
    return '✅ Чек передали, скоро ответим.'


def not_found(row):
    return ('❌ <b>Перевод по заказу %s не нашли</b>\n<blockquote>Проверь сумму %s и номер телефона и нажми «Я оплатил» ещё раз. '
            'Если уверен, что всё верно, напиши в поддержку и пришли чек.</blockquote>' % (row['id'], rub(row['amount_kop'])))


def paid(row, delivery, ask=''):
    promise = delivery or 'в ближайшее время'
    second = '2. %s Нажми кнопку ниже и пришли ответ одним сообщением.' % esc(ask) if ask else '2. Если понадобятся данные, спросим в этом чате.'
    return ('✅ <b>Оплата получена</b>\nЗаказ %s: %s\n\n<blockquote>Что дальше\n1. Оформляем заказ, обычно %s.\n%s\n'
            '3. Когда всё готово, напишем «Выдан».</blockquote>' % (row['id'], esc(row['title']), esc(promise), second))


def answer_prompt(ask):
    return '📝 <b>Данные для заказа</b>\n%s\n\nНапиши ответ одним сообщением.' % esc(ask)


def windows_key(row):
    return ('✅ <b>Оплата получена, заказ %s выдан</b>\nКлюч Windows 11 Pro\n\n'
            'Ключ: <code>%s</code>\n\n<b>Команды для CMD</b>\n'
            'Открой «Командную строку» от имени администратора и выполни команды по очереди:\n\n'
            '<pre>slmgr /ipk %s\nslmgr /skms kms.digiboy.ir\nslmgr /ato</pre>\n\n'
            'Это общедоступный ключ Microsoft, он не заменяет лицензию Windows. '
            'Активация зависит от стороннего сервера и не гарантируется бессрочно. '
            'Если команда выдаёт ошибку, пришли её текст в этот чат, поможем.'
            % (esc(row['id']), seed.WINDOWS_PRO_KEY, seed.WINDOWS_PRO_KEY))


def answer_saved():
    return '✅ Записали, спасибо. Если ошибся, нажми «Отправить данные» ещё раз и пришли исправленное.'


def renewal(row, end):
    return ('⏰ <b>Скоро заканчивается: %s</b>\nЗаказ %s действует до %s. Хочешь продлить на тот же срок, чтобы не остаться без доступа?'
            % (esc(row['title']), row['id'], date(end)))


def delivered(row):
    return '🎉 <b>Заказ %s выдан</b>\n%s\n\nСпасибо! Если что-то не работает, напиши сюда, поможем.' % (row['id'], esc(row['title']))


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
    return '🟡 отвечено' if ticket['last_out'] > ticket['last_in'] else '🔴 ждёт ответа'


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


def nudge(minutes, who):
    return '⏰ Покупатель ждёт ответа больше %d минут. %s' % (minutes, who)


def ask_other():
    return '💬 <b>Другая подписка</b>\nНапиши одним сообщением, какой сервис и тариф нужен (например Gemini Advanced). Назовём цену и срок.'


def help_text(docs):
    return ('💡 <b>Как это работает</b>\n<blockquote>1. Открой /start, выбери подписку и нажми «Купить».\n2. Оплати по СБП на открывшейся странице.\n'
            '3. Оплата подтвердится сама, бот напишет об этом.\n4. Мы оформим подписку на твой аккаунт и пришлём результат в этом чате.</blockquote>\n\n'
            'Если что-то не так, просто напиши сюда: мы ответим в ближайшее время.\n\n%s' % docs)


BOT_DESCRIPTION = ('FactChain Store: ChatGPT Plus и Go, Claude Pro и личное подключение для Pocket Windows. '
                   'Оформляем на твой аккаунт, оплата по СБП, выдача обычно до 30 минут. Нажми «Начать».')
BOT_SHORT = 'ChatGPT, Claude и подключение для Pocket Windows. Оплата по СБП.'
COMMANDS = (('start', 'Меню'), ('support', 'Тех. поддержка'), ('help', 'Как это работает'))
