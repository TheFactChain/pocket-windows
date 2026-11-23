import React, { useEffect, useState } from "react";
import { request, write } from "./api";
import { formatMoney } from "./helpers";
import Metrics from "./metrics";

const list = (value) => (Array.isArray(value) ? value : []);
const date = (value) =>
  value
    ? new Intl.DateTimeFormat("ru-RU", {
        dateStyle: "short",
        timeStyle: "short",
        timeZone: "Asia/Yekaterinburg",
      }).format(new Date(value * 1000))
    : "Нет данных";
const localDate = () =>
  new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Asia/Yekaterinburg",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  })
    .format(new Date())
    .replace(" ", "T");

function Field({ label, children }) {
  return (
    <label className="field">
      <span>{label}</span>
      {React.isValidElement(children)
        ? React.cloneElement(children, { "aria-label": label })
        : children}
    </label>
  );
}

export function DraftDialog({ draft, close }) {
  const [error, setError] = useState("");
  const [sent, setSent] = useState(false);
  return (
    <div className="modal-backdrop">
      <section className="modal" role="dialog" aria-label="Объявление">
        <div className="panel-head">
          <h2>Объявление о товаре</h2>
          <button onClick={close}>Закрыть</button>
        </div>
        {error && (
          <p role="alert" className="alert">
            {error}
          </p>
        )}
        <div className="phone-preview">
          {
            new DOMParser().parseFromString(draft.text || "", "text/html").body
              .textContent
          }
        </div>
        <p>Получателей {draft.recipients ?? "рассчитываются при отправке"}</p>
        {sent ? (
          <p>Объявление поставлено в очередь.</p>
        ) : (
          <div className="actions">
            <button onClick={close}>Оставить черновик</button>
            <button
              className="primary"
              onClick={async () => {
                try {
                  await write("/news/" + draft.id, "POST", { approved: true });
                  setSent(true);
                } catch (e) {
                  setError(e.message);
                }
              }}
            >
              Отправить пользователям
            </button>
          </div>
        )}
      </section>
    </div>
  );
}

function Order({ id, onClose, onChange }) {
  const [view, setView] = useState(null);
  const [error, setError] = useState("");
  const [form, setForm] = useState(null);
  const load = async () =>
    setView(await request("/orders/" + encodeURIComponent(id)));
  useEffect(() => {
    load().catch((e) => setError(e.message));
  }, [id]);
  const act = async (payload) => {
    try {
      await write("/orders/" + encodeURIComponent(id), "POST", payload);
      setForm(null);
      setError("");
      await load();
      onChange();
    } catch (e) {
      setError(e.message);
    }
  };
  const order = view?.order;
  const payments = list(view?.payments);
  const refundable = payments.filter((payment) => payment.refundable_kop > 0);
  const reviewPayments = payments.filter(
    (payment) => payment.received_at && !payment.applied,
  );
  const chosenRefund = refundable.find(
    (payment) => payment.pid === form?.payment_id,
  );
  const issuance = view?.issuance || {};
  return (
    <div className="modal-backdrop">
      <section className="modal" role="dialog" aria-label={"Заказ " + id}>
        <div className="panel-head">
          <h2>Заказ {id}</h2>
          <button onClick={onClose}>Закрыть</button>
        </div>
        {error && (
          <p role="alert" className="alert">
            {error}
          </p>
        )}
        {!order ? (
          <p>Загружаем заказ</p>
        ) : (
          <>
            <h3>Покупатель и товар</h3>
            <dl className="details-list">
              <div>
                <dt>Покупатель</dt>
                <dd>
                  {view.buyer?.label || order.buyer?.label || "Нет данных"}{" "}
                  {view.buyer?.username
                    ? "@" + view.buyer.username.replace(/^@/, "")
                    : ""}
                </dd>
              </div>
              <div>
                <dt>Товар</dt>
                <dd>{order.title}</dd>
              </div>
              <div>
                <dt>Количество</dt>
                <dd>{order.qty} шт.</dd>
              </div>
              <div>
                <dt>Оплата</dt>
                <dd>{order.payment_state_label || "Нет данных"}</dd>
              </div>
              <div>
                <dt>Выдача</dt>
                <dd>{order.delivery_state_label || "Нет данных"}</dd>
              </div>
              <div>
                <dt>Возврат</dt>
                <dd>{order.refund_state_label || "Нет данных"}</dd>
              </div>
            </dl>
            {order.attention && <p className="alert">{order.attention}</p>}
            <h3>Платежи и возвраты</h3>
            {payments.length ? (
              payments.map((payment) => (
                <div className="order-payment" key={payment.pid}>
                  <strong>
                    {payment.label || "Платёж"} {payment.status_label}
                  </strong>
                  <p>
                    {formatMoney(payment.paid_kop)} {date(payment.received_at)}{" "}
                    {payment.role_label}
                  </p>
                  <p>
                    Возвращено {formatMoney(payment.refunded_kop || 0)}.
                    Доступно для возврата{" "}
                    {formatMoney(payment.refundable_kop || 0)}
                  </p>
                </div>
              ))
            ) : (
              <p>Подтверждённых платежей нет.</p>
            )}
            {list(view.refunds).map((refund, index) => (
              <p key={refund.id || index}>
                Возвращено {formatMoney(refund.amount_kop)}{" "}
                {date(refund.occurred_at)} {refund.reason || ""}{" "}
                {refund.reference ? "Операция " + refund.reference : ""}
              </p>
            ))}
            <h3>Выдача</h3>
            <p>
              {issuance.mode_label || "Ручная выдача"}
              {issuance.quantity != null
                ? ", " + issuance.quantity + " шт."
                : ""}
              {issuance.occurred_at ? ", " + date(issuance.occurred_at) : ""}
            </p>
            {issuance.supplier_stage && <p>{issuance.supplier_stage}</p>}
            {issuance.actor_label && <p>Выдал {issuance.actor_label}</p>}
            {issuance.note && <p>{issuance.note}</p>}
            {list(issuance.profiles).map((profile) => (
              <p key={profile.id}>
                Прокси {profile.id} {profile.country} до {date(profile.ends_at)}
              </p>
            ))}
            <h3>История заказа</h3>
            {list(view.history).map((event) => (
              <p key={event.id}>
                {date(event.ts)} {event.label || "Изменение заказа"}
                {event.detail_label ? " " + event.detail_label : ""}
              </p>
            ))}
            <div className="actions">
              {order.status === "review" && (
                <>
                  <button
                    onClick={() => {
                      if (reviewPayments.length > 1)
                        setForm({
                          action: "accept_review",
                          payment_id: reviewPayments[0].pid,
                        });
                      else
                        act({
                          action: "accept_review",
                          ...(reviewPayments.length === 1
                            ? { payment_id: reviewPayments[0].pid }
                            : {}),
                        });
                    }}
                  >
                    Подтвердить оплату
                  </button>
                  <button onClick={() => act({ action: "reject_review" })}>
                    Платёж не найден
                  </button>
                </>
              )}
              {!order.automatic &&
                !order.stock_blocked &&
                order.status === "paid" && (
                  <button onClick={() => act({ action: "take" })}>
                    Взять в работу
                  </button>
                )}
              {!order.automatic &&
                !order.stock_blocked &&
                ["paid", "taken"].includes(order.status) && (
                  <button
                    onClick={() => setForm({ action: "deliver", note: "" })}
                  >
                    Подтвердить выдачу
                  </button>
                )}
              {order.bonus_refundable && (
                <button
                  onClick={() => {
                    if (
                      window.confirm(
                        "Вернуть бонусы покупателю и закрыть заказ?",
                      )
                    )
                      act({ action: "refund_bonus" });
                  }}
                >
                  Вернуть бонусы и закрыть заказ
                </button>
              )}
              {order.supplier_refund_pending && (
                <button
                  onClick={() =>
                    setForm({ action: "resolve_supplier_refund", note: "" })
                  }
                >
                  Закрыть сверку закупки
                </button>
              )}
              <button
                onClick={() =>
                  setForm({
                    action: "cost",
                    cost:
                      view.costs?.cost_kop == null
                        ? ""
                        : view.costs.cost_kop / 100,
                    fee:
                      view.costs?.fee_kop == null
                        ? ""
                        : view.costs.fee_kop / 100,
                    dollars:
                      view.costs?.vendor_minor == null
                        ? ""
                        : view.costs.vendor_minor / 100,
                    rate:
                      view.costs?.usd_rate_kop == null
                        ? ""
                        : view.costs.usd_rate_kop / 100,
                  })
                }
              >
                Расходы по заказу
              </button>
              {refundable.length > 0 && (
                <button
                  onClick={() =>
                    setForm({
                      action: "refund_record",
                      payment_id: refundable[0].pid,
                      amount: "",
                      occurred: localDate(),
                      reference: "",
                      reason: "",
                    })
                  }
                >
                  Записать возврат
                </button>
              )}
            </div>
            {form && (
              <form
                className="adjustment"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (form.action === "deliver")
                    return act({ action: "deliver", note: form.note });
                  if (form.action === "accept_review")
                    return act({
                      action: "accept_review",
                      payment_id: form.payment_id,
                    });
                  if (form.action === "cost") {
                    const payload = {
                      action: "cost",
                      fee_kop:
                        form.fee === ""
                          ? null
                          : Math.round(Number(form.fee) * 100),
                    };
                    if (form.dollars !== "" || form.rate !== "") {
                      if (form.dollars === "" || form.rate === "")
                        return setError("Укажи закупку в долларах и курс.");
                      payload.vendor_minor = Math.round(
                        Number(form.dollars) * 100,
                      );
                      payload.usd_rate_kop = Math.round(
                        Number(form.rate) * 100,
                      );
                    } else
                      payload.cost_kop =
                        form.cost === ""
                          ? null
                          : Math.round(Number(form.cost) * 100);
                    return act(payload);
                  }
                  if (
                    !chosenRefund ||
                    Math.round(Number(form.amount) * 100) >
                      chosenRefund.refundable_kop
                  )
                    return setError(
                      "Сумма превышает доступный остаток по платежу.",
                    );
                  const parsedDate = Date.parse(form.occurred + ":00+05:00");
                  if (!Number.isFinite(parsedDate))
                    return setError("Укажи дату возврата.");
                  act({
                    action: "refund_record",
                    payment_id: form.payment_id,
                    amount_kop: Math.round(Number(form.amount) * 100),
                    occurred_at: Math.floor(parsedDate / 1000),
                    reference: form.reference,
                    reason: form.reason,
                  });
                }}
              >
                {form.action === "deliver" ? (
                  <>
                    <h3>Подтверждение выдачи</h3>
                    <p>
                      Покупатель {view.buyer?.label || order.buyer?.label},{" "}
                      {order.qty} шт.
                    </p>
                    <Field label="Заметка">
                      <textarea
                        value={form.note}
                        onChange={(e) =>
                          setForm({ ...form, note: e.target.value })
                        }
                      />
                    </Field>
                  </>
                ) : form.action === "resolve_supplier_refund" ? (
                  <>
                    <h3>Закрыть сверку закупки</h3>
                    <Field label="Результат проверки поставщика">
                      <textarea
                        required
                        value={form.note}
                        onChange={(e) =>
                          setForm({ ...form, note: e.target.value })
                        }
                      />
                    </Field>
                  </>
                ) : form.action === "accept_review" ? (
                  <>
                    <h3>Выбери поступивший платёж</h3>
                    <Field label="Подтверждённый платёж">
                      <select
                        value={form.payment_id}
                        onChange={(e) =>
                          setForm({ ...form, payment_id: e.target.value })
                        }
                      >
                        {reviewPayments.map((payment) => (
                          <option key={payment.pid} value={payment.pid}>
                            {payment.label || "Платёж"}{" "}
                            {formatMoney(payment.paid_kop)}{" "}
                            {date(payment.received_at)}
                          </option>
                        ))}
                      </select>
                    </Field>
                  </>
                ) : form.action === "cost" ? (
                  <>
                    <h3>Расходы по заказу</h3>
                    <Field label="Себестоимость, ₽">
                      <input
                        type="number"
                        min="0"
                        step="0.01"
                        value={form.cost}
                        disabled={form.dollars !== "" || form.rate !== ""}
                        onChange={(e) =>
                          setForm({ ...form, cost: e.target.value })
                        }
                      />
                    </Field>
                    <Field label="Закупка, $">
                      <input
                        type="number"
                        min="0"
                        step="0.01"
                        value={form.dollars}
                        onChange={(e) =>
                          setForm({ ...form, dollars: e.target.value })
                        }
                      />
                    </Field>
                    <Field label="Курс, ₽ за $">
                      <input
                        type="number"
                        min="0.01"
                        step="0.01"
                        value={form.rate}
                        onChange={(e) =>
                          setForm({ ...form, rate: e.target.value })
                        }
                      />
                    </Field>
                    <Field label="Комиссия, ₽">
                      <input
                        type="number"
                        min="0"
                        step="0.01"
                        value={form.fee}
                        onChange={(e) =>
                          setForm({ ...form, fee: e.target.value })
                        }
                      />
                    </Field>
                  </>
                ) : (
                  <>
                    <h3>Записать проведённый возврат</h3>
                    <Field label="Платёж">
                      <select
                        value={form.payment_id}
                        onChange={(e) =>
                          setForm({ ...form, payment_id: e.target.value })
                        }
                      >
                        {refundable.map((payment) => (
                          <option key={payment.pid} value={payment.pid}>
                            {payment.label || "Платёж"}{" "}
                            {formatMoney(payment.paid_kop)}. Осталось{" "}
                            {formatMoney(payment.refundable_kop)}
                          </option>
                        ))}
                      </select>
                    </Field>
                    <Field label="Сумма возврата, ₽">
                      <input
                        type="number"
                        min="0.01"
                        max={
                          chosenRefund
                            ? chosenRefund.refundable_kop / 100
                            : undefined
                        }
                        step="0.01"
                        required
                        value={form.amount}
                        onChange={(e) =>
                          setForm({ ...form, amount: e.target.value })
                        }
                      />
                    </Field>
                    <Field label="Дата возврата, Екатеринбург">
                      <input
                        type="datetime-local"
                        required
                        value={form.occurred}
                        onChange={(e) =>
                          setForm({ ...form, occurred: e.target.value })
                        }
                      />
                    </Field>
                    <Field label="Номер операции">
                      <input
                        required
                        value={form.reference}
                        onChange={(e) =>
                          setForm({ ...form, reference: e.target.value })
                        }
                      />
                    </Field>
                    <Field label="Причина">
                      <input
                        required
                        value={form.reason}
                        onChange={(e) =>
                          setForm({ ...form, reason: e.target.value })
                        }
                      />
                    </Field>
                  </>
                )}
                <div className="actions">
                  <button type="button" onClick={() => setForm(null)}>
                    Отмена
                  </button>
                  <button className="primary">Сохранить</button>
                </div>
              </form>
            )}
          </>
        )}
      </section>
    </div>
  );
}

function Announcements() {
  const [rows, setRows] = useState([]);
  const [error, setError] = useState("");
  const [draft, setDraft] = useState(null);
  const load = () =>
    request("/news")
      .then(setRows)
      .catch((e) => setError(e.message));
  useEffect(() => {
    load();
  }, []);
  return (
    <section className="panel">
      <h2>Объявления</h2>
      {error && (
        <p role="alert" className="alert">
          {error}
        </p>
      )}
      {rows.length ? (
        rows.map((row) => (
          <div key={row.id} className="announcement-row">
            <div>
              <strong>
                {row.title ||
                  (row.kind === "isp"
                    ? "Резидентские прокси стали доступнее"
                    : "Объявление о товаре")}
              </strong>
              <p>
                {row.status_label || (row.queued_at ? "В очереди" : "Черновик")}
              </p>
              <small>
                Принято {row.sent ?? 0}, ошибок {row.failed ?? 0}, переходов{" "}
                {row.clicks ?? 0}, заказов {row.orders ?? 0}
              </small>
            </div>
            {!row.queued_at && (
              <button
                onClick={() =>
                  setDraft({
                    id: row.id,
                    text: row.text,
                    recipients: row.recipients,
                  })
                }
              >
                Открыть черновик
              </button>
            )}
          </div>
        ))
      ) : (
        <p>Объявлений пока нет.</p>
      )}
      {draft && (
        <DraftDialog
          draft={draft}
          close={() => {
            setDraft(null);
            load();
          }}
        />
      )}
    </section>
  );
}

export default function Operations({
  initialNode,
  initialChannel,
  initialSku,
}) {
  const [rows, setRows] = useState([]);
  const [error, setError] = useState("");
  const [section, setSection] = useState(initialNode ? "analytics" : "orders");
  const [filter, setFilter] = useState(initialSku || "");
  const [selected, setSelected] = useState(null);
  const [bucket, setBucket] = useState("");
  const load = () =>
    request("/orders")
      .then(setRows)
      .catch((e) => setError(e.message));
  useEffect(() => {
    load();
  }, []);
  useEffect(() => {
    if (initialNode) setSection("analytics");
  }, [initialNode]);
  useEffect(() => {
    const openHash = () => {
      const id = new URLSearchParams(location.hash.split("?")[1] || "").get(
        "id",
      );
      if (location.hash.startsWith("#orders") && id) {
        setSection("orders");
        setSelected(id);
      }
    };
    openHash();
    window.addEventListener("hashchange", openHash);
    return () => window.removeEventListener("hashchange", openHash);
  }, []);
  const groups = [
    ["review", "Проверить оплату"],
    ["issue", "Выдать товар"],
    ["problem", "Разобрать проблему"],
  ];
  const visible = list(rows).filter(
    (row) =>
      (!bucket || row.work_bucket === bucket) &&
      (!filter ||
        [
          row.title,
          row.id,
          row.sku,
          row.buyer?.label,
          row.buyer?.username,
        ].some((value) =>
          String(value || "")
            .toLowerCase()
            .includes(filter.toLowerCase()),
        )),
  );
  return (
    <>
      <div className="tabs operation-tabs">
        <button
          className={section === "orders" ? "active" : ""}
          onClick={() => setSection("orders")}
        >
          Заказы
        </button>
        <button
          className={section === "analytics" ? "active" : ""}
          onClick={() => setSection("analytics")}
        >
          Действия покупателей
        </button>
        <button
          className={section === "news" ? "active" : ""}
          onClick={() => setSection("news")}
        >
          Объявления
        </button>
      </div>
      {section === "analytics" && (
        <Metrics initialNode={initialNode} initialChannel={initialChannel} />
      )}
      {section === "news" && <Announcements />}
      {section === "orders" && (
        <>
          <div className="stat-grid work-groups">
            {groups.map(([key, label]) => (
              <button
                key={key}
                className={"stat " + (bucket === key ? "active" : "")}
                onClick={() => setBucket(bucket === key ? "" : key)}
              >
                <span>{label}</span>
                <strong>
                  {rows.filter((row) => row.work_bucket === key).length}
                </strong>
              </button>
            ))}
          </div>
          {error && (
            <p role="alert" className="alert">
              {error}
            </p>
          )}
          <section className="panel table-wrap">
            <div className="toolbar">
              <h2>Заказы</h2>
              <input
                value={filter}
                placeholder="Покупатель, товар или номер заказа"
                aria-label="Поиск заказов"
                onChange={(e) => setFilter(e.target.value)}
              />
            </div>
            <table>
              <thead>
                <tr>
                  <th>Покупатель</th>
                  <th>Товар</th>
                  <th>Оплата</th>
                  <th>Выдача</th>
                  <th>Возврат</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {visible.map((row) => (
                  <tr key={row.id}>
                    <td>
                      {row.buyer?.label || "Покупатель"}
                      <small>{row.id}</small>
                    </td>
                    <td>
                      {row.title}
                      <small>{row.qty} шт.</small>
                    </td>
                    <td>{row.payment_state_label || "Нет данных"}</td>
                    <td>{row.delivery_state_label || "Нет данных"}</td>
                    <td>{row.refund_state_label || "Нет возврата"}</td>
                    <td>
                      <button onClick={() => setSelected(row.id)}>
                        Открыть
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {visible.length === 0 && (
              <p className="empty">Подходящих заказов нет.</p>
            )}
          </section>
        </>
      )}
      {selected && (
        <Order
          id={selected}
          onClose={() => setSelected(null)}
          onChange={load}
        />
      )}
    </>
  );
}
