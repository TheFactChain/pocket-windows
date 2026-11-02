"""Renders site/index.html from shop/seed.py, so the site and the bot never describe a product differently.
Run: runtime\\python-3.12.14\\python.exe -X utf8 -I -B shop-bot\\site\\build.py
The prices in the page are refreshed in the browser from /pocket-shop/v1/catalog.json, so a /price change shows up without a rebuild."""
import html
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from shop import seed, texts  # noqa: E402

esc = html.escape
BOT = 'https://t.me/FactChainStore_bot'
CONTACT = 'https://t.me/benbadben'

FAQ = (
    ('Как оплатить?', 'Оформление идёт в Telegram-боте. Выбираешь товар, бот показывает сумму и реквизиты для перевода по СБП. '
                      'Переводишь в приложении своего банка и нажимаешь «Я оплатил». Данные банковской карты мы не получаем.'),
    ('Как быстро выдадут заказ?', 'Мы находим оплату, обычно за несколько минут, и бот пишет об этом в чате. Дальше мы оформляем заказ вручную: '
                                  'срок указан в карточке товара, обычно до 30 минут. Если нужны данные от тебя, спросим в чате бота.'),
    ('Что если что-то не работает?', 'Напиши в чат бота: сообщение сразу попадает к нам. Если результат не работает по нашей вине '
                                      'и исправить не получилось, вернём деньги.'),
    ('Можно ли вернуть деньги?', 'До выдачи заказа возвращаем всю сумму по твоей просьбе. Условия после выдачи описаны на странице '
                                  '<a href="/refund.html">«Возврат и отмена»</a>.'),
    ('Безопасно ли платить?', 'Перевод идёт через СБП в приложении твоего банка, мы видим только факт оплаты и сумму. '
                              'Пароли от твоих аккаунтов мы не просим и не храним.'),
    ('Нужен ли мой аккаунт?', 'Для подписок на нейросети да: подписку мы оформляем на твой аккаунт. Если его ещё нет, подскажем, как создать. '
                              'Для подключения Pocket Windows достаточно установленной программы.'),
)

STEPS = ('Открой магазин в Telegram и выбери товар.', 'Переведи сумму по СБП и нажми «Я оплатил». Заказ ждёт оплаты 24 часа.',
         'Мы находим оплату, бот пришлёт сообщение.', 'Мы оформляем заказ вручную и пишем в чате, когда он выдан.')


def li(items):
    return ''.join('<li>%s</li>' % esc(item) for item in items)


def product(item):
    sku = item['sku']
    price = texts.rub(item['price_kop'])
    facts = []
    if item['period']:
        facts.append('<span class="chip">Срок: %s</span>' % esc(item['period']))
    facts.append('<span class="chip">Выдача: %s</span>' % esc(item['delivery']))
    return f"""
      <article class="product" id="{esc(sku)}">
        <header>
          <div class="emoji" aria-hidden="true">{item['emoji']}</div>
          <div>
            <h3>{esc(item['title'])}</h3>
            <p class="tagline">{esc(item['tagline'])}</p>
          </div>
          <div class="price" data-price="{esc(sku)}">{price}</div>
        </header>
        <p>{esc(item['details'])}</p>
        <div class="cols">
          <div><h4>Что входит</h4><ul>{li(item['includes'])}</ul></div>
          <div><h4>Что нужно от тебя</h4><ul>{li(item['needs'])}</ul></div>
        </div>
        <div class="foot">
          <div class="chips">{''.join(facts)}</div>
          <a class="btn" href="{BOT}?start=buy_{esc(sku)}__site">Купить в Telegram</a>
        </div>
      </article>"""


def catalog():
    out, last = [], None
    for item in sorted(seed.PRODUCTS, key=lambda p: p['sort']):
        if item['category'] != last:
            last = item['category']
            out.append('      <h3 class="category">%s</h3>' % esc(last))
        out.append(product(item))
    out.append(f"""
      <article class="product other">
        <header>
          <div class="emoji" aria-hidden="true">➕</div>
          <div><h3>Другая подписка на нейросеть</h3><p class="tagline">другие сервисы по запросу</p></div>
          <div class="price">по запросу</div>
        </header>
        <p>Нужен другой сервис или тариф? Напиши, какой именно, и мы назовём цену и срок. Оформляем так же: на твой аккаунт, после оплаты, вручную.</p>
        <div class="foot"><div class="chips"></div><a class="btn soft" href="{BOT}?start=ask__site">Спросить в Telegram</a></div>
      </article>""")
    return '\n'.join(out)


def render():
    steps = ''.join('<li>%s</li>' % esc(step) for step in STEPS)
    faq = ''.join('<details><summary>%s</summary><p>%s</p></details>' % (esc(q), a) for q, a in FAQ)
    docs = ''.join('<a href="%s">%s</a>' % (url.replace(seed.SITE, ''), esc(name)) for name, url in seed.DOCS)
    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FactChain Store: подписки на нейросети и подключение</title>
<meta name="description" content="Оформляем подписки ChatGPT Plus и Go, Claude Pro и личное подключение для Pocket Windows. Оплата рублями по СБП, поддержка в Telegram.">
<link rel="stylesheet" href="/style.css">
</head>
<body>
<div class="wrap">
  <header class="top">
    <a class="brand" href="/">FactChain Store</a>
    <nav><a href="#catalog">Каталог</a><a href="#how">Как купить</a><a href="#faq">Вопросы</a><a href="#contacts">Контакты</a></nav>
  </header>

  <section class="hero">
    <h1>Подписки на нейросети и личное подключение</h1>
    <p>Оформим подписку на нейросеть для тебя и настроим личное подключение для Pocket Windows. Платишь рублями, заказ выдаём вручную, поддержка отвечает в Telegram.</p>
    <a class="btn big" href="{BOT}?start=site">Открыть магазин в Telegram</a>
    <ul class="trust">
      <li>Оплата рублями по СБП</li>
      <li>Оплату находим за несколько минут</li>
      <li>Выдача вручную, обычно до 30 минут</li>
      <li>Поддержка в чате бота</li>
    </ul>
  </section>

  <section id="catalog">
    <h2>Каталог</h2>
{catalog()}
  </section>

  <section id="how">
    <h2>Как купить</h2>
    <ol class="steps">{steps}</ol>
  </section>

  <section id="faq">
    <h2>Вопросы и ответы</h2>
    <div class="faq">{faq}</div>
  </section>

  <section id="contacts">
    <h2>Контакты и реквизиты</h2>
    <div class="card">
      <p><b>Исполнитель:</b> Побережный Даниил Борисович, плательщик налога на профессиональный доход (самозанятый), ИНН 744515571568.</p>
      <p><b>Связь:</b> бот магазина <a href="{BOT}">@FactChainStore_bot</a> или Telegram <a href="{CONTACT}">t.me/benbadben</a>.</p>
      <p class="docs">{docs}</p>
    </div>
  </section>

  <footer>
    <div>{docs}</div>
    <div>Побережный Даниил Борисович, ИНН 744515571568</div>
  </footer>
</div>
<script>
// Prices come from the shop itself, so a price change in the bot shows here without a rebuild.
fetch('/pocket-shop/v1/catalog.json').then(function (r) {{ return r.ok ? r.json() : null; }}).then(function (data) {{
  if (!data) return;
  data.products.forEach(function (p) {{
    var node = document.querySelector('[data-price="' + p.id + '"]');
    if (node) node.textContent = p.price_rub.toLocaleString('ru-RU').replace(/\\u00a0/g, ' ') + ' ₽';
  }});
}}).catch(function () {{}});
</script>
</body>
</html>
"""


if __name__ == '__main__':
    (HERE / 'index.html').write_text(render(), encoding='utf-8')
    print('index.html written')
