import React, { useEffect, useState } from "react";
import { request } from "./api";
import { formatMoney } from "./helpers";

const labels = {
  visit: "Вход в магазин",
  start: "Вход в магазин",
  catalog: "Каталог",
  product: "Карточка товара",
  quantity: "Количество",
  checkout: "Начало оплаты",
  paid: "Оплачено",
  purchase: "Оплачено",
  node: "Переход по сценарию",
};
const duration = (value) =>
  value == null ? "Нет данных" : `${Math.round(value / 60)} мин`;
const percent = (value) => (value == null ? "Нет данных" : `${value}%`);
const sourceLabel = (source) => {
  if (!source) return "Неизвестно";
  if (source.startsWith("news_")) return "Объявление";
  if (source.startsWith("isp:")) return "Прокси";
  return ({ main: "Главная", site: "Сайт", shop: "Магазин", catalog: "Каталог", telegram: "Telegram" })[source] || "Другая ссылка";
};

export default function Metrics({ initialNode = "", initialChannel = "" }) {
  const [days, setDays] = useState(30);
  const [sku, setSku] = useState("");
  const [channel, setChannel] = useState(initialChannel);
  const [source, setSource] = useState("");
  const [country, setCountry] = useState("");
  const [term, setTerm] = useState("");
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const query = new URLSearchParams({ days, sku, channel, source, country, term });
    let active = true;
    request(`/metrics?${query}`)
      .then((result) => {
        if (active) {
          setData(result);
          setError("");
        }
      })
      .catch((e) => {
        if (active) setError(e.message);
      });
    return () => {
      active = false;
    };
  }, [days, sku, channel, source, country, term]);
  useEffect(() => setChannel(initialChannel), [initialChannel]);
  const totals = data?.totals || {};
  return (
    <>
      <div className="toolbar filters">
        <label>
          Период
          <select
            value={days}
            onChange={(e) => setDays(Number(e.target.value))}
          >
            {[7, 30, 90].map((n) => (
              <option key={n} value={n}>
                {n} дней
              </option>
            ))}
          </select>
        </label>
        <label>
          Товар
          <input
            value={sku}
            onChange={(e) => setSku(e.target.value)}
            placeholder="Код товара"
          />
        </label>
        <label>
          Канал
          <select value={channel} onChange={(e) => setChannel(e.target.value)}>
            <option value="">Все каналы</option>
            <option value="web">Сайт</option>
            <option value="telegram">Telegram</option>
          </select>
        </label>
        <label>
          Источник
          <input
            value={source}
            onChange={(e) => setSource(e.target.value)}
            placeholder="Все источники"
          />
        </label>
        <label>
          Страна
          <select value={country} onChange={(e) => setCountry(e.target.value)}>
            <option value="">Все страны</option>
            {(data?.country_options || []).map((row) => (
              <option key={row.code} value={row.code}>{row.title}</option>
            ))}
          </select>
        </label>
        <label>
          Срок
          <select value={term} onChange={(e) => setTerm(e.target.value)}>
            <option value="">Все сроки</option>
            <option value="7">7 дней</option>
            <option value="30">30 дней</option>
          </select>
        </label>
      </div>
      {error && (
        <div role="alert" className="alert">
          {error}
        </div>
      )}
      {!data ? (
        <p className="muted">Загружаем показатели</p>
      ) : (
        <>
          <div className="stat-grid">
            <Stat
              label="Оплаченные заказы"
              value={totals.paid_orders ?? 0}
              hint="Подтверждённые оплаты"
            />
            <Stat
              label="Поступления"
              value={formatMoney(totals.net_kop)}
              hint="С учётом подтверждённых возвратов"
            />
            <Stat
              label="Конверсия в оплату"
              value={
                data.cohort?.conversion_percent == null
                  ? "Нет данных"
                  : `${data.cohort.conversion_percent}%`
              }
              hint="От посетителей до оплаты"
            />
            <Stat
              label="Ожидают выдачи"
              value={totals.waiting_orders ?? 0}
              hint="Оплаченные заказы"
            />
          </div>
          <div className="stat-grid">
            <Stat
              label="Продано единиц"
              value={totals.units ?? 0}
              hint="В оплаченных заказах"
            />
            <Stat
              label="Средний заказ"
              value={formatMoney(totals.average_order_kop)}
              hint="Деньги и бонусы"
            />
            <Stat
              label="Заказы от двух единиц"
              value={percent(totals.multiple_order_percent)}
              hint="Доля оплаченных заказов"
            />
            <Stat
              label="Результат по известным расходам"
              value={formatMoney(totals.known_margin_kop)}
              hint={`Заказов с расходами: ${totals.known_margin_orders ?? 0}`}
            />
          </div>
          <div className="columns">
            <section className="panel">
              <div className="panel-head">
                <h2>Путь покупателя</h2>
                <span>Уникальные сессии</span>
              </div>
              {(data.steps || []).length ? (
                <div className="funnel">
                  {data.steps.map((step, i) => (
                    <div className="funnel-row" key={`${step.kind}-${i}`}>
                      <div>
                        <b>{labels[step.kind] || step.kind}</b>
                        <strong>{step.sessions}</strong>
                      </div>
                      <span
                        style={{
                          width: `${Math.max(step.sessions ? 3 : 0, (100 * step.sessions) / Math.max(1, ...data.steps.map((row) => row.sessions)))}%`,
                        }}
                      />
                    </div>
                  ))}
                </div>
              ) : (
                <Empty text="Данные появятся после посещений" />
              )}
              <p>
                Просмотры товаров без остатка:{" "}
                {data.empty_sessions ?? "Нет данных"}
              </p>
              <p>
                Выставлено счетов {data.payment_events?.invoices ?? 0},
                не прошли оплату {data.payment_events?.failed ?? 0}
              </p>
            </section>
            <section className="panel">
              <div className="panel-head">
                <h2>Деньги</h2>
              </div>
              <dl className="details-list">
                <div>
                  <dt>Поступило</dt>
                  <dd>{formatMoney(totals.cash_kop)}</dd>
                </div>
                <div>
                  <dt>Заказы без времени подтверждённого поступления</dt>
                  <dd>{totals.unknown_receipt_orders ?? 0}</dd>
                </div>
                <div>
                  <dt>Оплачено бонусами</dt>
                  <dd>{formatMoney(totals.bonus_kop)}</dd>
                </div>
                <div>
                  <dt>Подтверждённые возвраты</dt>
                  <dd>{formatMoney(totals.confirmed_refunds_kop)}</dd>
                </div>
                <div>
                  <dt>Возвраты без подтверждения</dt>
                  <dd>{totals.unknown_refunds ?? 0}</dd>
                </div>
                <div>
                  <dt>Без себестоимости</dt>
                  <dd>{totals.unknown_cost_orders ?? 0}</dd>
                </div>
                <div>
                  <dt>Без комиссии</dt>
                  <dd>{totals.unknown_fee_orders ?? 0}</dd>
                </div>
              </dl>
            </section>
          </div>
          <div className="columns">
            <section className="panel">
              <div className="panel-head">
                <h2>Продажи по товарам</h2>
              </div>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Товар</th>
                      <th>Заказы</th>
                      <th>Количество</th>
                      <th>Сумма</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(data.products || []).map((row) => (
                      <tr key={row.sku}>
                        <td>{row.title || row.sku}</td>
                        <td>{row.orders}</td>
                        <td>{row.qty}</td>
                        <td>{formatMoney(row.cash_kop)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {!data.products?.length && (
                <Empty text="Продаж за выбранный период нет" />
              )}
            </section>
            <section className="panel">
              <div className="panel-head">
                <h2>Выдача и источники</h2>
              </div>
              <dl className="details-list">
                <div>
                  <dt>Медианное время выдачи</dt>
                  <dd>{duration(data.delivery?.median_seconds)}</dd>
                </div>
                <div>
                  <dt>95% заказов выданы за</dt>
                  <dd>{duration(data.delivery?.p95_seconds)}</dd>
                </div>
                <div>
                  <dt>Ошибки поставщика</dt>
                  <dd>{data.provider_errors ?? "Нет данных"}</dd>
                </div>
              </dl>
              <h3>Источники заказов</h3>
              {(data.sources || []).map((row) => (
                <div className="source-row" key={row.source}>
                  <span>{sourceLabel(row.source)}</span>
                  <b>{row.orders}</b>
                </div>
              ))}
            </section>
          </div>
          <div className="columns">
            <section className="panel">
              <h2>Продление прокси</h2>
              <dl className="details-list">
                <div>
                  <dt>Срок закончился</dt>
                  <dd>{data.renewals?.due ?? "Нет данных"}</dd>
                </div>
                <div>
                  <dt>Продлили вовремя</dt>
                  <dd>{data.renewals?.renewed ?? "Нет данных"}</dd>
                </div>
                <div>
                  <dt>Доля продлений</dt>
                  <dd>{percent(data.renewals?.percent)}</dd>
                </div>
              </dl>
            </section>
            <section className="panel">
              <h2>Количество в заказах</h2>
              {(data.quantities || []).map((row) => (
                <div className="source-row" key={row.qty}>
                  <span>{row.qty} шт.</span>
                  <b>{row.orders}</b>
                </div>
              ))}
              {!data.quantities?.length && <Empty text="Данных пока нет" />}
            </section>
          </div>
          <section className="panel">
            <h2>Переходы по экранам</h2>
            <p className="muted">
              Показы означают доставку экрана в Telegram или появление в видимой части сайта.
              «Не продолжили» считается после 30 минут без действий.
              {data.navigation_started_at && ` Подробные данные собираются с ${new Date(data.navigation_started_at * 1000).toLocaleDateString("ru-RU")}.`}
            </p>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Экран</th>
                    <th>Версия</th>
                    <th>Сессии</th>
                    <th>Продолжили</th>
                    <th>Вернулись назад</th>
                    <th>Ещё выбирают</th>
                    <th>Не продолжили</th>
                  </tr>
                </thead>
                <tbody>
                  {(data.nodes || []).filter((row) => !initialNode || row.node === initialNode).map((row) => (
                    <React.Fragment key={row.channel + ":" + row.node + ":" + row.revision}>
                    <tr>
                      <td>{row.title} {row.channel === "telegram" ? "(Telegram)" : "(Сайт)"}</td>
                      <td>{row.revision || "Нет данных"}</td>
                      <td>{row.sessions}</td>
                      <td>{row.continued}</td>
                      <td>{row.back_sessions}</td>
                      <td>{row.active_sessions}</td>
                      <td>{row.exits} из {row.sessions} ({percent(row.exits_percent)})</td>
                    </tr>
                    {(row.buttons || []).map((button) => (
                      <tr key={button.button}>
                        <td>Кнопка «{button.label}»</td>
                        <td></td>
                        <td>{button.shown}</td>
                        <td>{button.clicks} ({percent(button.percent)})</td>
                        <td colSpan="3"></td>
                      </tr>
                    ))}
                    </React.Fragment>
                  ))}
                </tbody>
              </table>
            </div>
            {!(data.nodes || []).some((row) => !initialNode || row.node === initialNode) && <Empty text="Показов пока нет" />}
          </section>
          <div className="columns">
            <section className="panel">
              <h2>Прокси по странам и срокам</h2>
              {(data.countries || []).map((row) => (
                <div className="source-row" key={row.country + row.days}>
                  <span>
                    {row.country_title}, {row.days} дней
                  </span>
                  <b>{row.orders}</b>
                </div>
              ))}
              {!data.countries?.length && <Empty text="Данных пока нет" />}
            </section>
            <section className="panel">
              <h2>Оплаченные заказы</h2>
              <div className="actions">
                {(data.order_ids || []).map((id) => (
                  <a
                    className="button"
                    href={`#orders?id=${encodeURIComponent(id)}`}
                    key={id}
                  >
                    {id}
                  </a>
                ))}
              </div>
              {!data.order_ids?.length && (
                <Empty text="Заказов за выбранный период нет" />
              )}
            </section>
          </div>
          <section className="panel">
            <h2>Объявления</h2>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Товар</th>
                    <th>Принято Telegram</th>
                    <th>Ошибки</th>
                    <th>Переходы</th>
                    <th>Заказы</th>
                  </tr>
                </thead>
                <tbody>
                  {(data.campaigns || []).map((row) => (
                    <tr key={row.id}>
                      <td>{row.title || (row.sku ? "Товар" : "Объявление о прокси")}</td>
                      <td>{row.sent}</td>
                      <td>{row.failed}</td>
                      <td>{row.clicks}</td>
                      <td>{row.orders}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {!data.campaigns?.length && <Empty text="Данных пока нет" />}
          </section>
        </>
      )}
    </>
  );
}

export function Empty({ text }) {
  return <div className="empty">{text}</div>;
}
function Stat({ label, value, hint }) {
  return (
    <article className="stat">
      <span>{label}</span>
      <strong>{value}</strong>
      <small>{hint}</small>
    </article>
  );
}
