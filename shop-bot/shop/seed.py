"""Product texts. The repository is the source: the bot copies them to its database at every start,
the site builder renders them, and the owner changes only prices and visibility with commands."""

WINDOWS_PRO_SKU = 'windows-11-pro'
WINDOWS_PRO_KEY = 'W269N-WFGWX-YVC9B-4J6C9-T83GX'

# Sections are the first screen of the catalog: a few big buttons, the products open inside.
SECTIONS = (
    {'key': 'chatgpt', 'emoji': '🤖', 'title': 'ChatGPT', 'blurb': 'Нейросеть OpenAI: тексты, код, изображения и голосовой режим.'},
    {'key': 'claude', 'emoji': '🧠', 'title': 'Claude', 'blurb': 'Нейросеть Anthropic: длинные документы, код и аккуратные тексты.'},
    {'key': 'proxy', 'emoji': '💻', 'title': 'Proxy', 'blurb': 'Личное защищённое подключение для Pocket Windows.'},
    {'key': 'windows', 'emoji': '🪟', 'title': 'Windows', 'blurb': 'Ключ Windows 11 Pro и инструкция по активации. Лицензия приобретается отдельно.'},
)


def _ai(sku, sort, section, title, service, price_kop, about, icon=''):
    """A subscription to an AI service that we make for the buyer's own account."""
    return {
        'sku': sku, 'sort': sort, 'section': section, 'category': 'Нейросети', 'emoji': '🤖' if section == 'chatgpt' else '🧠', 'icon': icon,
        'title': title, 'price_kop': price_kop, 'period': '1 месяц', 'period_days': 30, 'delivery': 'до 30 минут',
        'ask': 'Пришли почту, на которую зарегистрирован твой аккаунт %s.' % service,
        'tagline': 'Подписка %s на 1 месяц, оформим на твой аккаунт' % title,
        'details': '%s. Мы оформляем подписку на твой аккаунт, платить зарубежной картой самому не нужно.' % about,
        'includes': ('Подписка %s на 1 месяц' % title, 'Оформление на твой аккаунт %s' % service,
                     'Подсказки по созданию аккаунта, если его ещё нет', 'Помощь, если что-то пошло не так'),
        'needs': ('Почта, на которую зарегистрирован твой аккаунт %s' % service,
                  'Ответы на уточняющие вопросы в чате, если они понадобятся'),
    }


PRODUCTS = (
    _ai('chatgpt-plus', 10, 'chatgpt', 'ChatGPT Plus', 'ChatGPT', 200000,
        'ChatGPT Plus это платный тариф ChatGPT: больше запросов, доступ к более мощным моделям и расширенным функциям',
        icon='Bot24'),
    _ai('chatgpt-go', 11, 'chatgpt', 'ChatGPT Go', 'ChatGPT', 55000,
        'ChatGPT Go это недорогой платный тариф ChatGPT: лимитов больше, чем в бесплатной версии',
        icon='Bot24'),
    _ai('claude-pro', 20, 'claude', 'Claude Pro', 'Claude', 200000,
        'Claude Pro это платный тариф нейросети Claude: больше запросов, доступ к более мощным моделям и приоритет в часы высокой нагрузки',
        icon='claude'),
    {
        'sku': 'proxy', 'sort': 30, 'section': 'proxy', 'category': 'Подключение', 'emoji': '💻', 'icon': 'ShieldLock24',
        'title': 'Proxy для Pocket Windows', 'price_kop': 90000, 'period': '1 месяц', 'period_days': 30, 'delivery': 'до 30 минут',
        'ask': '',
        'tagline': 'Личный профиль защищённого подключения на 1 месяц, с настройкой и поддержкой',
        'details': 'Pocket Windows запускает Windows 11 на твоём компьютере и выходит в интернет через защищённое подключение. '
                   'Мы выдаём личный профиль Hysteria2: добавляешь файл в программу, и всё работает.',
        'includes': ('Личный профиль Hysteria2 только для тебя на 1 месяц', 'Работает по TCP и UDP, выход в интернет по IPv4',
                     'Файл профиля (JSON) для добавления в Pocket Windows', 'Помощь с настройкой и поддержка, если подключение перестало работать'),
        'needs': ('Установленный Pocket Windows', 'Больше ничего: файл профиля пришлём в этот чат'),
    },
    {
        'sku': WINDOWS_PRO_SKU, 'sort': 40, 'section': 'windows', 'category': 'Windows', 'emoji': '🪟', 'icon': '',
        'title': 'Ключ Windows 11 Pro', 'price_kop': 15000, 'period': '', 'period_days': 0,
        'delivery': 'автоматически после подтверждения оплаты', 'ask': '',
        'tagline': 'Ключ Windows 11 Pro с инструкцией; лицензия Windows не входит в стоимость',
        'details': 'Выдаём общедоступный ключ Microsoft для Windows 11 Pro и команды активации. '
                   'Сам ключ опубликован Microsoft бесплатно; оплата за инструкцию и помощь с настройкой. '
                   'Он не заменяет лицензию Windows: для использования требуется действующая лицензия. '
                   'Активация зависит от доступности стороннего сервера; бессрочная активация не гарантируется.',
        'includes': ('Ключ Windows 11 Pro', 'Три команды для CMD от имени администратора',
                     'Автоматическая отправка в этот чат после подтверждения оплаты', 'Помощь с выполнением инструкции'),
        'needs': ('Установленная Windows 11 Pro и действующая лицензия Windows',
                  'Доступ к интернету и права администратора Windows'),
    },
)

SITE = 'https://shop.polove.ru'
DOCS = (('Оферта', SITE + '/offer.html'), ('Возврат и отмена', SITE + '/refund.html'), ('Политика данных', SITE + '/privacy.html'))
