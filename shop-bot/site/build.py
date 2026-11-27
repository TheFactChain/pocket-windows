"""Renders site/index.html from shop/seed.py, so the site and the bot never describe a product differently.
Run: runtime\\python-3.12.14\\python.exe -X utf8 -I -B shop-bot\\site\\build.py
The prices in the page are refreshed in the browser from /pocket-shop/v1/catalog.json, so a /price change shows up without a rebuild."""
import html
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from shop import seed, texts, youproxy  # noqa: E402
import legal  # noqa: E402

esc = html.escape
BOT = 'https://t.me/FactChainStore_bot'
CONTACT = 'https://t.me/benbadben'

FAQ = (
    ('Как оплатить?', 'Открой заказ в Telegram. Бот покажет подключённый платёжный сервис или реквизиты СБП для этого заказа. '
                      'После оплаты формируется электронный чек НПД.'),
    ('Как быстро выполняется заказ?', 'ISP-прокси выдаются автоматически: обычно от нескольких секунд до 5 минут, при технических работах '
                                      'или ручной проверке до 24 часов. Настройки появятся в разделе «Мои прокси». Все остальные услуги '
                                      'выдаются вручную после оплаты: точный срок указан в карточке. Если нужны данные от тебя, спросим в чате бота.'),
    ('Что если что-то не работает?', 'Напиши в чат бота: обращение сразу попадает в поддержку. Если неисправность подтвердится и '
                                      'исправить её не получится, деньги вернутся по правилам страницы <a href="/refund">«Возврат и отмена»</a>.'),
    ('Можно ли вернуть деньги?', 'До выдачи заказа по твоей просьбе возвращается вся сумма. Условия после выдачи описаны по закону «О защите прав потребителей» на странице '
                                  '<a href="/refund">«Возврат и отмена»</a>.'),
    ('Безопасно ли платить?', 'Используй способ оплаты, который показан в заказе. Не отправляй данные карты, пароли и коды входа в чат.'),
    ('Нужен ли аккаунт?', 'Требования для конкретного сервиса указаны в карточке в Telegram.'),
)

STEPS = ('Открой бота в Telegram, выбери услугу и подтверди условия.', 'Оплати заказ способом, который покажет бот.',
         'Бот сам увидит оплату и пришлёт сообщение.', 'ISP-прокси придут автоматически, остальные заказы выдадим вручную в этом чате.')
HIDDEN = ('chatgpt', 'claude', 'google-ai', 'perplexity', 'grok', 'antigravity')  # services of other brands are sold in the bot only, the site shows no third-party marks


def li(items):
    return ''.join('<li>%s</li>' % esc(item) for item in items)


def product(item):
    sku = item['sku']
    price = 'от ' + texts.rub(youproxy.WEEK_PRICE_KOP) if sku == youproxy.SKU else texts.rub(item['price_kop'])
    facts = []
    if item['period']:
        period = '7 или 30 дней' if sku == youproxy.SKU else item['period']
        facts.append('<span class="chip">Срок: %s</span>' % esc(period))
    delivery = texts.delivery_text(item)
    if delivery:
        facts.append('<span class="chip">Выдача: %s</span>' % esc(delivery))
    return f"""
      <article class="product" id="{esc(sku)}">
        <header>
          <div class="emoji" aria-hidden="true">{item['emoji']}</div>
          <div>
            <h3 data-f="title">{esc(item['title'])}</h3>
            <p class="tagline" data-f="description">{esc(item['tagline'])}</p>
          </div>
          <div class="price" data-price="{esc(sku)}">{price}</div>
        </header>
        <div class="cols">
          <div><h4>Как это работает</h4><ol data-f="steps">{li(item['steps'])}</ol></div>
          <div><h4>Важно</h4><ul data-f="notes">{li(item['notes'])}</ul></div>
        </div>
        <div class="foot">
          <div class="chips" data-f="chips">{''.join(facts)}</div>
          <a class="btn" href="{BOT}?start=buy_{esc(sku)}__site">Оформить в Telegram</a>
        </div>
      </article>"""


def catalog():
    out, last = [], None
    sections = {section['key']: section for section in seed.SECTIONS}
    for item in sorted(seed.PRODUCTS, key=lambda p: (sections.get(p['section'], {}).get('sort', 999), p['sort'])):
        if item['section'] in HIDDEN or not item.get('active', True):
            continue
        title = sections.get(item['section'], {}).get('title', 'Другое')
        if title != last:
            last = title
            out.append('      <h3 class="category">%s</h3>' % esc(last))
        out.append(product(item))
    out.append(f"""
      <article class="product other">
        <header>
          <div class="emoji" aria-hidden="true">➕</div>
          <div><h3>Сопровождение других онлайн-сервисов</h3><p class="tagline">по запросу</p></div>
          <div class="price">по запросу</div>
        </header>
        <p>Нужно подключить тариф другого онлайн-сервиса или ИИ-инструмента? Напиши, какой именно: поддержка назовёт цену и срок. Подключение на твой аккаунт, после оплаты, вручную.</p>
        <div class="foot"><div class="chips"></div><a class="btn soft" href="{BOT}?start=ask__site">Спросить в Telegram</a></div>
      </article>""")
    return '\n'.join(out)


NAV_DOCS = (('offer', 'Оферта'), ('terms', 'Соглашение'), ('privacy', 'Конфиденциальность'), ('consent', 'Согласие ПДн'), ('refund', 'Возврат'))
HEAD = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%s</title>
<meta name="description" content="%s">
<meta name="color-scheme" content="dark">
<link rel="stylesheet" href="/style.css">
</head>
<body>
<div class="glow" aria-hidden="true"></div>
"""


def docs_links():
    return ''.join('<a href="/%s">%s</a>' % (slug, name) for slug, name in NAV_DOCS)


def top(nav):
    return f"""<header class="top"><div class="wrap bar">
  <a class="brand" href="/"><span class="logo">F</span>FactChain Store</a>
  <nav>{nav}</nav>
</div></header>
"""


FOOT = f"""<footer><div class="wrap">
  <div class="docs">{docs_links()}<a href="#cookie-settings" id="cookie-settings">Настройки cookie</a></div>
  <div class="small">Побережный Даниил Борисович, плательщик налога на профессиональный доход, ИНН 744515571568. Связь: бот <a href="{BOT}">@FactChainStore_bot</a>, <a href="{CONTACT}">t.me/benbadben</a></div>
  <div class="small">Исполнитель оказывает самостоятельные информационно-технологические услуги. Точные технические параметры и условия каждого тарифа указаны в карточке услуги в Telegram-боте до оплаты.</div>
</div></footer>
<aside id="cookie-banner" class="cookie-banner" hidden aria-label="Настройки cookie">
  <div class="cookie-text">Мы используем собственный аналитический cookie <code>factchain_visit</code> (хранится на сервере в РФ до 90 дней) для учёта посещений витрины и переходов в Telegram-бот. Рекламные трекеры не используются. Подробнее: <a href="/privacy">Политика данных</a> и <a href="/consent">Согласие на ПДн</a>.</div>
  <div class="cookie-actions">
    <button type="button" class="btn" id="cookie-accept">Принять</button>
    <button type="button" class="btn ghost" id="cookie-decline">Отклонить</button>
  </div>
</aside>
"""


COOKIE_DOC_SCRIPT = """<script>
(function () {
  var banner = document.getElementById("cookie-banner");
  if (!banner) return;
  var saved = null;
  try { saved = localStorage.getItem("fc_cookie_consent"); } catch (_) {}
  if (saved !== "yes" && saved !== "no") banner.hidden = false;
  var accept = document.getElementById("cookie-accept");
  var decline = document.getElementById("cookie-decline");
  var settings = document.getElementById("cookie-settings");
  if (accept) accept.addEventListener("click", function () { try { localStorage.setItem("fc_cookie_consent","yes"); } catch (_) {} banner.hidden = true; });
  if (decline) decline.addEventListener("click", function () { try { localStorage.setItem("fc_cookie_consent","no"); } catch (_) {} banner.hidden = true; });
  if (settings) settings.addEventListener("click", function (e) { e.preventDefault(); try { localStorage.removeItem("fc_cookie_consent"); } catch (_) {} banner.hidden = false; });
})();
</script>
"""


def document(slug):
    title, lead, parts = legal.PAGES[slug]
    body = ''.join(parts)
    others = ''.join('<a href="/%s">%s</a>' % (key, name) for key, name in NAV_DOCS if key != slug)
    return (HEAD % (esc(title) + ': FactChain Store', esc(lead)) + top('<a href="/">Главная</a>' + others) + f"""<main class="wrap doc">
  <h1>{esc(title)}</h1>
  <p class="date">{legal.UPDATED_PURCHASE if slug in ('offer', 'terms', 'refund') else legal.UPDATED}</p>
  {body}
</main>
""" + FOOT + COOKIE_DOC_SCRIPT + '</body>\n</html>\n')


def render():
    steps = ''.join('<li>%s</li>' % esc(step) for step in STEPS)
    faq = ''.join('<details><summary>%s</summary><p>%s</p></details>' % (esc(q), a) for q, a in FAQ)
    why = ''.join('<div class="why"><h3>%s</h3><p>%s</p></div>' % (esc(t), esc(d)) for t, d in WHY)
    return (HEAD % ('FactChain Store. ISP-прокси и сопровождение онлайн-сервисов',
                    'Статические ISP-прокси с готовыми профилями и сопровождение онлайн-сервисов.')
            + '<div id="legacy-storefront">'
            + top('<a href="#catalog">Каталог</a><a href="#how">Как заказать</a><a href="/offer">Оферта</a><a href="/refund">Возврат</a><a href="#contacts">Контакты</a>')
            + f"""<main>
  <section class="hero"><div class="wrap">
    <h1>ISP-прокси<br><span class="grad">и сопровождение онлайн-сервисов</span></h1>
    <p class="lead">Статические IPv4 для разработки, тестирования ПО, сетевой диагностики и веб-аналитики с готовыми профилями для Pocket, Happ и клиентов HTTP(S)/SOCKS5 <strong>от {texts.rub(youproxy.WEEK_PRICE_KOP)}</strong>. Технические условия указаны в карточке услуги.</p>
    <p class="note">Выбор страны, срока и количества в Telegram-боте</p>
    <div class="actions"><a class="btn big" href="{BOT}?start=site">Открыть магазин</a><a class="btn ghost big" href="#catalog">Каталог услуг</a></div>
  </div></section>

  <section id="catalog"><div class="wrap">
    <h2>Каталог услуг</h2>
    <p class="sub">Базовый перечень услуг. Полный каталог и технические параметры конкретных тарифов — в Telegram-боте до оплаты</p>
    <p class="notice">Услуги предназначены исключительно для правомерных задач (разработка, тестирование, аналитика) и не предназначены для обхода установленных законом РФ ограничений доступа к информации.</p>
{catalog()}
  </div></section>

  <section id="how"><div class="wrap">
    <h2>Как это работает</h2>
    <p class="sub">Заказ занимает пару минут</p>
    <ol class="steps">{steps}</ol>
  </div></section>

  <section><div class="wrap">
    <h2>Почему это удобно</h2>
    <div class="whys">{why}</div>
  </div></section>

  <section id="faq"><div class="wrap">
    <h2>Вопросы и ответы</h2>
    <div class="faq">{faq}</div>
  </div></section>

  <section id="contacts"><div class="wrap">
    <h2>Контакты и реквизиты</h2>
    <div class="card">
      <p><b>Исполнитель:</b> Побережный Даниил Борисович, плательщик налога на профессиональный доход (самозанятый), ИНН 744515571568.</p>
      <p><b>Связь:</b> бот магазина <a href="{BOT}">@FactChainStore_bot</a> или Telegram <a href="{CONTACT}">t.me/benbadben</a>.</p>
      <p class="docs">{docs_links()}</p>
    </div>
  </div></section>
</main>
""" + FOOT + '</div><div id="storefront-flow"></div>\n'
            + SCRIPT + '<script type="module" src="/admin/assets/storefront.js"></script>\n</body>\n</html>\n')


SCRIPT = """<script>
// Prices, texts and visibility come from the shop itself, so the owner's changes in the bot show here without a rebuild.
fetch('/pocket-shop/v1/catalog.json').then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
  if (!data) return;
  var shown = {};
  data.products.forEach(function (p) {
    if (p.section === 'chatgpt' || p.section === 'claude' || p.section === 'google-ai' || p.section === 'perplexity' || p.section === 'grok' || p.section === 'antigravity' || /^(chatgpt|claude|google-ai|perplexity|grok|antigravity)-/.test(p.id)) return;
    shown[p.id] = true;
    var card = document.getElementById(p.id);
    if (!card) {
      var list = document.querySelector('#catalog .wrap');
      if (!list) return;
      card = document.createElement('article');
      card.className = 'product';
      card.id = p.id;
      card.innerHTML = '<header><div><h3 data-f="title"></h3><p class="tagline" data-f="description"></p></div><div class="price" data-price></div></header><div class="cols"><div><h4>Как это работает</h4><ol data-f="steps"></ol></div><div><h4>Важно</h4><ul data-f="notes"></ul></div></div><div class="foot"><div class="chips" data-f="chips"></div><a class="btn" href="">Оформить в Telegram</a></div>';
      card.querySelector('a').href = 'https://t.me/FactChainStore_bot?start=buy_' + encodeURIComponent(p.id) + '__site';
      var other = list.querySelector('.product.other');
      if (p.category) {
        var headings = list.querySelectorAll('h3.category');
        var lastHeading = headings.length ? headings[headings.length - 1].textContent : '';
        if (lastHeading !== p.category) {
          var h = document.createElement('h3');
          h.className = 'category';
          h.textContent = p.category;
          if (other) list.insertBefore(h, other); else list.appendChild(h);
        }
      }
      if (other) list.insertBefore(card, other); else list.appendChild(card);
    }
    var node = card.querySelector('[data-price]');
    if (node) node.textContent = (p.starting_price_rub ? 'от ' : '') + (p.starting_price_rub || p.price_rub).toLocaleString('ru-RU').replace(/\\u00a0/g, ' ') + ' ₽';
    var chips = card.querySelector('[data-f="chips"]');
    if (chips) {
      chips.textContent = '';
      var period = p.id === 'proxy-isp' ? '7 или 30 дней' : (p.period || '');
      if (period) {
        var sp = document.createElement('span');
        sp.className = 'chip';
        sp.textContent = 'Срок: ' + period;
        chips.appendChild(sp);
      }
      var delivery = (p.delivery || '').trim().replace(/\\.+$/, '');
      if (['proxy', 'proxy-isp', 'windows-11-pro'].indexOf(p.id) === -1) {
        delivery = !delivery ? 'вручную' : (/ручн/i.test(delivery) ? delivery : 'вручную, ' + delivery);
      }
      if (delivery) {
        var sd = document.createElement('span');
        sd.className = 'chip';
        sd.textContent = 'Выдача: ' + delivery;
        chips.appendChild(sd);
      }
    }
    var buy = card.querySelector('.foot a');
    var stock = card.querySelector('[data-stock]');
    if (!stock && buy) {
      stock = document.createElement('span');
      stock.setAttribute('data-stock', '');
      buy.parentNode.insertBefore(stock, buy);
    }
    if (stock) stock.textContent = p.in_stock === false ? 'Нет в наличии' : (typeof p.available === 'number' ? 'В наличии ' + p.available + ' шт.' : '');
    if (buy) buy.style.display = p.in_stock === false ? 'none' : '';
    ['title', 'description'].forEach(function (f) {
      var el = card.querySelector('[data-f="' + f + '"]');
      if (el && p[f]) el.textContent = p[f];
    });
    ['steps', 'notes'].forEach(function (f) {
      var el = card.querySelector('[data-f="' + f + '"]');
      if (!el || !p[f] || !p[f].length) return;
      el.textContent = '';
      p[f].forEach(function (line) { var li = document.createElement('li'); li.textContent = line; el.appendChild(li); });
    });
  });
  if (data.products.length) document.querySelectorAll('article.product[id]').forEach(function (card) {
    if (!shown[card.id]) card.hidden = true;
  });
  observeStoreScreens();
}).catch(function () {});
var source = new URLSearchParams(location.search).get('utm_source') || 'site';
if (!/^[A-Za-z0-9_-]{1,40}$/.test(source)) source = 'site';
function hasCookieConsent() {
  try { return localStorage.getItem('fc_cookie_consent') === 'yes'; } catch (_) { return false; }
}
function shopEvent(event, options) {
  if (!hasCookieConsent()) return Promise.resolve(null);
  var data = Object.assign({event: event, id: crypto.randomUUID(), source: source, consent: true}, options || {});
  return fetch('/pocket-shop/v1/telemetry', {method: 'POST', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)}).then(function (r) {
      return r.ok ? r.json() : null;
    }).catch(function () { return null; });
}
var observedScreens = new WeakSet();
function observeStoreScreens() {
    if (!hasCookieConsent() || !window.crypto || !crypto.randomUUID || !('IntersectionObserver' in window)) return;
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting || entry.target.closest('[hidden]')) return;
        var el = entry.target;
        var id = el.classList.contains('product') ? 'web-product' : el.id === 'catalog' ? 'web-catalog' : 'web-home';
        var sku = el.classList.contains('product') ? el.id : '';
        var links = Array.from(el.querySelectorAll('a')).slice(0, 40).map(function (link, index) {
          return {id: 'link-' + index, label: (link.textContent || '').trim().slice(0, 80)};
        });
        shopEvent('screen_view', {node: id, sku: sku, buttons: links});
        observer.unobserve(el);
      });
    }, {threshold: 0.01});
    document.querySelectorAll('#legacy-storefront .hero, #legacy-storefront #catalog, #legacy-storefront article.product[id]').forEach(function (el) {
      if (!observedScreens.has(el)) { observedScreens.add(el); observer.observe(el); }
    });
}
function initCookieBanner() {
  var banner = document.getElementById('cookie-banner');
  if (!banner) return;
  var saved = null;
  try { saved = localStorage.getItem('fc_cookie_consent'); } catch (_) {}
  if (saved !== 'yes' && saved !== 'no') banner.hidden = false;
  var accept = document.getElementById('cookie-accept');
  var decline = document.getElementById('cookie-decline');
  var settings = document.getElementById('cookie-settings');
  if (accept) accept.addEventListener('click', function () {
    try { localStorage.setItem('fc_cookie_consent', 'yes'); } catch (_) {}
    banner.hidden = true;
    if (window.crypto && crypto.randomUUID) { shopEvent('visit'); observeStoreScreens(); }
  });
  if (decline) decline.addEventListener('click', function () {
    try { localStorage.setItem('fc_cookie_consent', 'no'); } catch (_) {}
    banner.hidden = true;
  });
  if (settings) settings.addEventListener('click', function (e) {
    e.preventDefault();
    try { localStorage.removeItem('fc_cookie_consent'); } catch (_) {}
    banner.hidden = false;
  });
}
initCookieBanner();
if (window.crypto && crypto.randomUUID) {
  if (hasCookieConsent()) {
    shopEvent('visit');
    observeStoreScreens();
  }
  document.addEventListener('click', function (event) {
    if (!hasCookieConsent()) return;
    var link = event.target.closest('a');
    if (!link) return;
    if (link.getAttribute('href') === '#catalog') {
      shopEvent('catalog');
      shopEvent('button_click', {node: 'web-home', button: 'catalog', direction: 'forward'});
    }
    var url;
    try { url = new URL(link.href); } catch (_) { return; }
    if (url.hostname !== 't.me' || url.pathname !== '/FactChainStore_bot') return;
    var match = /^buy_([a-z0-9-]+)__site$/.exec(url.searchParams.get('start') || '');
    if (!match && url.searchParams.get('start') !== 'site') return;
    event.preventDefault();
    var sku = match ? match[1] : '';
    shopEvent('button_click', {node: sku ? 'web-product' : 'web-home', sku: sku, button: sku ? 'buy' : 'telegram', direction: 'forward'});
    shopEvent(sku ? 'product' : 'visit', {sku: sku, link: true}).then(function (data) {
      if (data && data.link) url.searchParams.set('start', sku ? 'buy_' + sku + '__' + data.link : 'site_' + data.link);
      location.href = url.href;
    });
  });
}
</script>
"""

WHY = (('Автовыдача и ручное оформление', 'ISP-прокси выдаются автоматически после оплаты, остальные услуги оформляем вручную в чате бота.'),
       ('Понятные условия', 'Срок, цена, способ выдачи и технические условия указаны в карточке услуги. Условия возврата описаны отдельной страницей.'),
       ('Живая поддержка', 'Сообщение в чате бота сразу попадает в поддержку. Вопросы по заказу решаются там же.'))


def write_all():
    (HERE / 'index.html').write_text(render(), encoding='utf-8')
    for slug in legal.PAGES:
        page = document(slug)
        (HERE / (slug + '.html')).write_text(page, encoding='utf-8')  # the old address stays alive
        (HERE / slug).mkdir(exist_ok=True)
        (HERE / slug / 'index.html').write_text(page, encoding='utf-8')  # /offer opens without a web server rule


if __name__ == '__main__':
    write_all()
    print('pages written')
