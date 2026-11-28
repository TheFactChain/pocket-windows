"""First texts of the catalog. The bot copies them to its database once (and again only when TEXTS_VERSION grows);
after that the owner changes everything from Telegram: /shop or a plain message to the bot."""

WINDOWS_PRO_SKU = 'windows-11-pro'
WINDOWS_PRO_KEY = 'W269N-WFGWX-YVC9B-4J6C9-T83GX'
TEXTS_VERSION = 4  # raise to overwrite the owner's texts and prices with the ones below on the next start

# Premium emoji ids of brand logos (pack app_set) and interface icons (pack tgmacicons).
LOGO = {'chatgpt': '5246801734638002426', 'claude': '5417984549642601364', 'windows': '5249337925711196866',
        'proxy': '5258476306152038031'}

# Sections are the first screen of the catalog: a few big buttons, the products open inside.
SECTIONS = (
    {'key': 'chatgpt', 'sort': 10, 'emoji': '🤖', 'logo': LOGO['chatgpt'], 'title': 'ChatGPT',
     'blurb': 'Сопровождение подключения тарифов Plus и Go на твой аккаунт.'},
    {'key': 'claude', 'sort': 20, 'emoji': '🧠', 'logo': LOGO['claude'], 'title': 'Claude', 'blurb': 'Предложения сняты с продажи.', 'active': False},
    {'key': 'proxy', 'sort': 0, 'emoji': '🔒', 'logo': LOGO['proxy'], 'title': 'ISP-прокси', 'blurb': 'Статические IP с выбором страны и готовыми профилями.'},
    {'key': 'windows', 'sort': 40, 'emoji': '🪟', 'logo': LOGO['windows'], 'title': 'Windows', 'blurb': 'Активация Windows 11 Pro за пару минут.'},
)

CHATGPT_STEPS = ('Уточни способ подключения в поддержке перед оплатой',)
CHATGPT_NOTES = ('Не отправляй пароль, коды входа или токены сессии.',)


def _chatgpt(sku, sort, plan, price_kop):
    return {'sku': sku, 'sort': sort, 'section': 'chatgpt', 'category': 'Нейросети', 'emoji': '🤖', 'logo': LOGO['chatgpt'], 'icon': 'Bot24',
            'title': 'Подключение тарифа ChatGPT ' + plan, 'price_kop': price_kop, 'period': '1 месяц', 'period_days': 30,
            'delivery': 'вручную, обычно до 30 минут, не более 24 часов', 'ask': '',
            'tagline': 'Техническое сопровождение подключения тарифа %s к твоему аккаунту ChatGPT на 1 месяц.' % plan,
            'steps': CHATGPT_STEPS, 'notes': CHATGPT_NOTES}


WARN = ('Продлевай заранее, за 1-2 дня до окончания',
        'Если продлить позже срока, IPv4 может уйти, и вернуть его не получится',
        'Если не оплатить продление совсем, IP будет потерян точно')
_PROXY = {'section': 'proxy', 'category': 'Подключение', 'emoji': '🔒', 'logo': LOGO['proxy'], 'icon': 'ShieldLock24',
          'period': '1 месяц', 'period_days': 30, 'delivery': 'до 30 минут', 'ask': '',
          'steps': ('Выбери количество и оплати', 'Пришлём файл профиля на каждый IP в этот чат',
                    'Добавь файл в Pocket на странице подключения')}
PROXY_KINDS = {'proxy': 'ip', 'proxy-isp': 'isp', 'proxy-mobile': 'mobile'}  # sku -> kind of the address
# The ISP card states the technical conditions before payment: the offer (п. 5) relies on them being shown here.
ISP_TITLE = 'ISP-прокси со статическим IP'
ISP_TAGLINE = 'Индивидуальный статический IPv4 с поддержкой HTTP(S) и SOCKS5 и готовыми профилями для Pocket и Happ.'
ISP_DELIVERY = 'автоматически, обычно до 5 минут'
ISP_STEPS = ('Выбери страну, срок и количество', 'После оплаты открой настройки подключения и файлы в разделе «Мои прокси»',
             'Проверь подключение в первые 12 часов')
ISP_NOTES = ('Адрес серверный (ISP), не домашний. Страна в WHOIS и ASN может отличаться от фактической',
             'Страна проверяется по ipinfo.io и ip2location.com: достаточно совпадения в одной из них',
             'Elite: прокси не передаёт твой IP в заголовках. Оценки антифрод-сервисов и отсутствие капч не гарантируются',
             'Сайты банков, платёжных систем, госорганов и почтовые порты (SMTP) закрыты',
             'Выдача обычно до 5 минут, при технических работах до 24 часов',
             'При заказе от двух адресов цена за каждый ниже',
             'США рекомендуем, если страна не принципиальна')


PRODUCTS = (
    _chatgpt('chatgpt-plus', 10, 'Plus', 180000),
    _chatgpt('chatgpt-go', 11, 'Go', 60000),
    {'sku': 'claude-pro', 'sort': 20, 'section': 'claude', 'category': 'Нейросети', 'emoji': '🧠', 'logo': LOGO['claude'], 'icon': 'claude',
     'title': 'Claude Pro', 'price_kop': 210000, 'period': '1 месяц', 'period_days': 30, 'delivery': 'по старому заказу', 'active': False,
     'ask': '',
     'tagline': 'Предложение снято с продажи. По старому заказу напиши в поддержку.',
     'steps': ('По старому заказу напиши в поддержку в этом чате',),
     'notes': ('Не присылай данные для входа, токены, cookies или документы',)},
    {'sku': 'claude-kyc', 'sort': 21, 'section': 'claude', 'category': 'Нейросети', 'emoji': '🧠', 'logo': LOGO['claude'], 'icon': 'claude',
     'title': 'Запрос на верификацию Claude (KYC)', 'price_kop': 25000, 'period': '', 'period_days': 0,
     'delivery': 'вручную в чате', 'active': False,
     'ask': 'Опиши словами, что Claude показывает при попытке открыть проверку личности. Не присылай данные для входа, токены, cookies, документы или скриншоты с личными данными.',
     'tagline': 'Консультация по проверке личности в Claude: подскажем официальный порядок действий. Проверку проходишь сам.',
     'steps': ('После оплаты опиши словами, что Claude показывает при открытии проверки личности',
               'Поддержка вручную подскажет доступный официальный порядок действий Claude',
               'Если Claude предлагает проверку, пройди её самостоятельно в официальной форме Claude и Persona'),
     'notes': ('Доступность и результат проверки определяет Claude',
               'Документы и селфи загружай только в официальную форму Claude и Persona',
               'Не присылай в чат логин, пароль, токены, cookies, документы или селфи',
               'Если форма проверки недоступна, напиши в чат, и будет оформлен возврат оплаты',
               'Справка Claude https://support.claude.com/en/articles/14328960-identity-verification-on-claude')},
    dict(_PROXY, sku='proxy', sort=30, title='Proxy Обычный для Pocket', price_kop=90000, extra_price_kop=30000, active=False,
         tagline='Личный IPv4 для продуктов Pocket: Pocket Windows и Pocket Android, на 1 месяц.',
         notes=('Подходит для Pocket Windows и Pocket Android', 'Дополнительные IP дешевле: 300 ₽') + WARN),
    dict(_PROXY, sku='proxy-isp', sort=31, title=ISP_TITLE, price_kop=99000, period='30 дней',
         tagline=ISP_TAGLINE, delivery=ISP_DELIVERY, steps=ISP_STEPS, notes=ISP_NOTES),
    dict(_PROXY, sku='proxy-mobile', sort=32, title='Proxy Мобильный для Pocket', price_kop=339000, extra_price_kop=259000, active=False,
         tagline='Динамический мобильный IP реальных GSM операторов для мобильных задач и тестирования, на 1 месяц.',
         notes=('Подходит для Pocket Windows и Pocket Android', 'Для нейросетей не подходит', 'Страна Чехия, ротация по ссылке и по времени', 'Скорость 5-40 Мбит/с, HTTPS и SOCKS5, трафик безлимитный',
                'Управление по API и привязка по IP', 'Характеристики и способ ротации зависят от оператора',
                'Дополнительные IP дешевле: 2 590 ₽') + WARN),
    {'sku': WINDOWS_PRO_SKU, 'active': False, 'sort': 40, 'section': 'windows', 'category': 'Windows', 'emoji': '🪟', 'logo': LOGO['windows'], 'icon': '',
     'title': 'Активация Windows 11 Pro', 'price_kop': 15000, 'period': '', 'period_days': 0, 'delivery': 'сразу после оплаты', 'ask': '',
     'tagline': 'Активируем Windows 11 Pro за пару минут: ключ и 3 команды.',
     'steps': ('После оплаты бот сразу пришлёт ключ и команды', 'Открой «Командную строку» от имени администратора',
               'Выполни команды по очереди'),
     'notes': ('Если что-то не получится, поможем в этом чате', 'Это активация системы, а не покупка лицензии Microsoft')},
)

SITE = 'https://shop.polove.ru'
DOCS = (('Оферта', SITE + '/offer'), ('Пользовательское соглашение', SITE + '/terms'), ('Политика данных', SITE + '/privacy'),
        ('Возврат и отмена', SITE + '/refund'))
