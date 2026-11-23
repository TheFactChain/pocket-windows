import React, { useCallback, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { AdminContext, memoryStore, useGetList } from "react-admin";
import "./style.css";
import { request, session, write, loginUrl } from "./api";
import { formatMoney, sortSteps } from "./helpers";
import { Empty } from "./metrics";
import StoreEditor from "./StoreEditor";
import Operations, { DraftDialog } from "./Operations";

const sections = [
  ["products", "Товары"],
  ["activity", "Что происходит"],
];
const messages = { products: "Товары", activity: "Что происходит" };
const asArray = (value) => (Array.isArray(value) ? value : []);

function App() {
  const [owner, setOwner] = useState(null);
  const [page, setPage] = useState(() =>
    location.hash.startsWith("#orders") ? "activity" : "products",
  );
  const [productTarget, setProductTarget] = useState(null);
  const [analyticsTarget, setAnalyticsTarget] = useState(null);
  const [orderSku, setOrderSku] = useState("");
  const [draft, setDraft] = useState(null);
  const [createdProduct, setCreatedProduct] = useState(null);
  const [error, setError] = useState("");
  const [ready, setReady] = useState(false);
  useEffect(() => {
    session()
      .then(setOwner)
      .catch(() => {})
      .finally(() => setReady(true));
  }, []);
  useEffect(() => {
    const handleHash = () => {
      if (location.hash.startsWith("#orders")) setPage("activity");
    };
    window.addEventListener("hashchange", handleHash);
    return () => window.removeEventListener("hashchange", handleHash);
  }, []);
  if (!ready) return <div className="center muted">Загружаем магазин</div>;
  if (!owner)
    return (
      <div className="login">
        <div className="brand-icon">F</div>
        <h1>FactChain Store</h1>
        <p>Управление магазином</p>
        <a className="primary button" href={loginUrl}>
          Войти через Telegram
        </a>
      </div>
    );
  const component = (
    <>
      <div hidden={page !== "products"}>
        <StoreEditor
          createdProduct={createdProduct}
          onProduct={(sku) => setProductTarget({ sku, nonce: Date.now() })}
          onCreateProduct={() =>
            setProductTarget({ create: true, nonce: Date.now() })
          }
          onAnalytics={(node, channel) => {
            setAnalyticsTarget({ node, channel });
            setPage("activity");
          }}
        />
        <details className="panel all-products" open={Boolean(productTarget)}>
          <summary>Все товары и остатки</summary>
          <Products
            target={productTarget}
            onFinished={() => setProductTarget(null)}
            onDraft={setDraft}
            onCreated={setCreatedProduct}
            onOrders={(sku) => {
              setProductTarget(null);
              setAnalyticsTarget(null);
              setOrderSku(sku);
              setPage("activity");
            }}
          />
          <details>
            <summary>Разделы каталога</summary>
            <Sections />
          </details>
        </details>
        {draft && <DraftDialog draft={draft} close={() => setDraft(null)} />}
      </div>
      {page === "activity" && (
        <Operations
          initialNode={analyticsTarget?.node}
          initialChannel={analyticsTarget?.channel}
          initialSku={orderSku}
        />
      )}
    </>
  );
  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-icon">F</span>
          <div>
            <strong>FactChain</strong>
            <small>Управление магазином</small>
          </div>
        </div>
        <nav>
          {sections.map(([key, title]) => (
            <button
              className={page === key ? "nav active" : "nav"}
              key={key}
              onClick={() => {
                setError("");
                if (key === "activity") {
                  setAnalyticsTarget(null);
                  setOrderSku("");
                }
                history.replaceState(
                  null,
                  "",
                  location.pathname + location.search,
                );
                setPage(key);
              }}
            >
              {title}
            </button>
          ))}
        </nav>
        <button
          className="nav logout"
          onClick={() =>
            write("/logout", "POST", {})
              .then(() => location.reload())
              .catch((e) => setError(e.message))
          }
        >
          Выйти
        </button>
      </aside>
      <main className={page === "products" ? "is-board" : undefined}>
        <header hidden={page === "products"}>
          <div>
            <span className="eyebrow">FACTCHAIN STORE</span>
            <h1>{messages[page]}</h1>
          </div>
          <span className="owner">Владелец</span>
        </header>
        {error && (
          <p role="alert" className="alert">
            {error}
          </p>
        )}
        {component}
      </main>
    </div>
  );
}

function useLoad(path) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const reload = useCallback(
    () =>
      request(path)
        .then((value) => {
          setData(value);
          setError("");
        })
        .catch((e) => setError(e.message)),
    [path],
  );
  useEffect(() => {
    reload();
  }, [reload]);
  return [data, reload, error, setError];
}
function useResource(resource) {
  const { data, error: loadError, refetch } = useGetList(resource);
  const [error, setError] = useState("");
  useEffect(() => {
    if (loadError) setError(loadError.message);
  }, [loadError]);
  return [data || null, refetch, error, setError];
}
function Alert({ error }) {
  return error ? (
    <p role="alert" className="alert">
      {error}
    </p>
  ) : null;
}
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
function TextField({ label, value, onChange, multiline = false, ...props }) {
  return (
    <Field label={label}>
      {multiline ? (
        <textarea
          value={value ?? ""}
          onChange={(e) => onChange(e.target.value)}
          {...props}
        />
      ) : (
        <input
          value={value ?? ""}
          onChange={(e) => onChange(e.target.value)}
          {...props}
        />
      )}
    </Field>
  );
}
function Modal({ title, close, children }) {
  return (
    <div
      className="modal-backdrop"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) close();
      }}
    >
      <section
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-label={title}
      >
        <div className="panel-head">
          <h2>{title}</h2>
          <button onClick={close} aria-label="Закрыть">
            Закрыть
          </button>
        </div>
        {children}
      </section>
    </div>
  );
}

function Products({ target, onFinished, onDraft, onCreated, onOrders }) {
  const [rows, reload, error, setError] = useResource("products");
  const [categories] = useResource("sections");
  const [media, reloadMedia] = useLoad("/media");
  const [item, setItem] = useState(null);
  const [movements, setMovements] = useState([]);
  useEffect(() => {
    if (!target) return;
    if (target.create) {
      edit(
        {
          title: "",
          price_kop: 0,
          section: "",
          active: 1,
          mode: "unlimited",
          bulk_prices: "",
        },
        true,
      );
    } else if (rows) {
      const found = rows.find((row) => row.sku === target.sku);
      if (found) edit(found);
    }
  }, [target, rows]);
  useEffect(() => {
    if (!item?.sku || item.isNew) {
      setMovements([]);
      return;
    }
    request("/stock/" + encodeURIComponent(item.sku))
      .then((data) => setMovements(data.movements || []))
      .catch(() => setMovements([]));
  }, [item?.sku, item?.isNew]);
  const close = () => {
    setItem(null);
    onFinished?.();
  };
  const save = async (e) => {
    e.preventDefault();
    try {
      const fields = [
        "title",
        "section",
        "description",
        "steps",
        "notes",
        "delivery",
        "period",
        "emoji",
        "logo",
        "image_id",
        "mode",
        "quantity",
        "revision",
        "copy_from",
      ];
      const value = Object.fromEntries(
        fields
          .filter((key) => item[key] !== undefined)
          .map((key) => [key, item[key]]),
      );
      Object.assign(value, {
        price_kop: Math.round(Number(item.price_rub) * 100),
        cost_kop:
          item.cost_rub === "" || item.cost_rub == null
            ? null
            : Math.round(Number(item.cost_rub) * 100),
        bulk_prices: sortSteps(item.bulk_prices || ""),
        sort: Number(item.sort ?? 100),
        active: Number(Boolean(item.active)),
        low_threshold: Number(item.low_threshold || 0),
      });
      const result = await write(
        item.isNew ? "/products" : "/products/" + encodeURIComponent(item.sku),
        item.isNew ? "POST" : "PUT",
        value,
      );
      if (item.isNew) onCreated(result);
      close();
      if (result.announcement) onDraft(result.announcement);
      await reload();
    } catch (e) {
      setError(e.message);
    }
  };
  const edit = (row, isNew = false) =>
    setItem({
      ...row,
      isNew,
      price_rub: (row.price_kop || 0) / 100,
      cost_rub: row.cost_kop == null ? "" : row.cost_kop / 100,
    });
  return (
    <>
      <div className="toolbar">
        <p>Управляй ценами, оформлением и наличием товаров.</p>
        <button
          className="primary"
          onClick={() =>
            edit(
              {
                title: "",
                price_kop: 0,
                section: "",
                active: 1,
                mode: "unlimited",
                bulk_prices: "",
              },
              true,
            )
          }
        >
          Добавить товар
        </button>
      </div>
      <Alert error={error} />
      <section className="panel table-wrap">
        <table>
          <thead>
            <tr>
              <th>Товар</th>
              <th>Цена</th>
              <th>Наличие</th>
              <th>Статус</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {asArray(rows).map((row) => (
              <tr key={row.sku}>
                <td>
                  <b>
                    {row.emoji} {row.title}
                  </b>
                </td>
                <td>{formatMoney(row.price_kop)}</td>
                <td>
                  {row.mode === "tracked"
                    ? (row.available ?? 0) + " шт."
                    : row.mode === "supplier" || row.mode === "on_demand"
                      ? "У поставщика"
                      : "Без лимита"}
                </td>
                <td>
                  <span className={row.active ? "pill good" : "pill"}>
                    {row.active ? "В продаже" : "Скрыт"}
                  </span>
                </td>
                <td>
                  <button onClick={() => edit(row)}>Изменить</button>{" "}
                  <button
                    onClick={() =>
                      edit(
                        {
                          ...row,
                          sku: "",
                          title: row.title + " копия",
                          copy_from: row.sku,
                          quantity: 0,
                          mode:
                            row.mode === "supplier" ? "unlimited" : row.mode,
                        },
                        true,
                      )
                    }
                  >
                    Копировать
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {rows && !rows.length && <Empty text="Добавь первый товар" />}
      </section>
      {item && (
        <Modal title={item.isNew ? "Новый товар" : item.title} close={close}>
          <Alert error={error} />
          {!item.isNew && (
            <p>
              Доступно{" "}
              {item.available == null ? "без лимита" : item.available + " шт."}
              {item.mode === "tracked" &&
                ", зарезервировано " + (item.reserved || 0) + " шт."}
            </p>
          )}
          <form className="form-grid" onSubmit={save}>
            <TextField
              label="Название"
              value={item.title}
              onChange={(value) => setItem({ ...item, title: value })}
              required
            />
            <Field label="Раздел">
              <select
                value={item.section || item.category || ""}
                onChange={(e) =>
                  setItem({
                    ...item,
                    section: e.target.value,
                    category: e.target.value,
                  })
                }
              >
                <option value="">Выбери раздел</option>
                {asArray(categories).map((row) => (
                  <option key={row.key} value={row.key}>
                    {row.title}
                  </option>
                ))}
              </select>
            </Field>
            <TextField
              label="Цена, ₽"
              type="number"
              min="1"
              step="0.01"
              value={item.price_rub}
              onChange={(value) => setItem({ ...item, price_rub: value })}
              required
            />
            <TextField
              label="Себестоимость за штуку, ₽"
              type="number"
              min="0"
              step="0.01"
              value={item.cost_rub}
              onChange={(value) => setItem({ ...item, cost_rub: value })}
            />
            <Field label="Премиум-эмодзи">
              <select
                value={item.emoji || ""}
                onChange={(e) => setItem({ ...item, emoji: e.target.value })}
              >
                <option value="">Выбери иконку</option>
                {asArray(media?.icons).map((icon) => (
                  <option key={icon.id} value={icon.emoji}>
                    {icon.emoji} {icon.label}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="Логотип товара">
              <select
                value={item.logo || ""}
                onChange={(e) => setItem({ ...item, logo: e.target.value })}
              >
                <option value="">Без логотипа</option>
                {asArray(media?.icons).map((icon) => (
                  <option key={icon.id} value={icon.id}>
                    {icon.emoji} {icon.label}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="Изображение товара">
              <select
                value={item.image_id || ""}
                onChange={(e) => setItem({ ...item, image_id: e.target.value })}
              >
                <option value="">Без изображения</option>
                {asArray(media?.uploads).map((image) => (
                  <option key={image.id} value={image.id}>
                    {image.label || image.id}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="Загрузить изображение товара">
              <input
                type="file"
                accept="image/png,image/jpeg,image/webp"
                onChange={async (e) => {
                  const file = e.target.files?.[0];
                  if (!file) return;
                  try {
                    const image = await request("/media", {
                      method: "POST",
                      headers: { "Content-Type": file.type },
                      body: file,
                    });
                    await reloadMedia();
                    setItem((current) => ({ ...current, image_id: image.id }));
                  } catch (err) {
                    setError(err.message);
                  }
                }}
              />
            </Field>
            <TextField
              label="Описание выдачи"
              value={item.delivery}
              onChange={(value) => setItem({ ...item, delivery: value })}
            />
            <TextField
              label="Срок"
              value={item.period}
              onChange={(value) => setItem({ ...item, period: value })}
            />
            <TextField
              label="Описание"
              multiline
              value={item.description}
              onChange={(value) => setItem({ ...item, description: value })}
            />
            <TextField
              label="Как получить"
              multiline
              value={item.steps}
              onChange={(value) => setItem({ ...item, steps: value })}
            />
            <TextField
              label="Важная информация"
              multiline
              value={item.notes}
              onChange={(value) => setItem({ ...item, notes: value })}
            />
            <TextField
              label="Оптовые цены, количество и цена в каждой строке"
              multiline
              placeholder={"2 350\n10 310"}
              value={item.bulk_prices}
              onChange={(value) => setItem({ ...item, bulk_prices: value })}
            />
            <Field label="Наличие">
              <select
                disabled={item.sku === "proxy-isp" && !item.isNew}
                value={
                  item.mode === "on_demand"
                    ? "supplier"
                    : item.mode || "unlimited"
                }
                onChange={(e) =>
                  setItem({
                    ...item,
                    mode: e.target.value,
                    quantity: item.quantity ?? 0,
                  })
                }
              >
                <option value="unlimited">Без лимита</option>
                <option value="tracked">С остатком</option>
                {item.sku === "proxy-isp" && (
                  <option value="supplier">Под заказ у поставщика</option>
                )}
              </select>
            </Field>
            {item.mode === "supplier" && <SupplierQuote />}
            {item.mode === "tracked" && (
              <TextField
                label="Количество на складе"
                type="number"
                min="0"
                value={item.quantity ?? 0}
                onChange={(value) =>
                  setItem({ ...item, quantity: Number(value) })
                }
              />
            )}
            {item.mode === "tracked" && (
              <TextField
                label="Предупреждать, если осталось не больше"
                type="number"
                min="0"
                value={item.low_threshold ?? 0}
                onChange={(value) =>
                  setItem({ ...item, low_threshold: Number(value) })
                }
              />
            )}
            <TextField
              label="Порядок"
              type="number"
              value={item.sort ?? 100}
              onChange={(value) => setItem({ ...item, sort: value })}
            />
            <label className="check">
              <input
                type="checkbox"
                checked={Boolean(item.active)}
                onChange={(e) => setItem({ ...item, active: e.target.checked })}
              />{" "}
              Показывать в каталоге
            </label>
            <div className="form-actions">
              <button type="button" onClick={close}>
                Отмена
              </button>
              <button className="primary" type="submit">
                Сохранить
              </button>
            </div>
          </form>
          {!item.isNew && (
            <button type="button" onClick={() => onOrders(item.sku)}>
              Заказы этого товара
            </button>
          )}
          {!item.isNew && item.mode === "tracked" && (
            <details className="product-history">
              <summary>История остатков</summary>
              {movements.map((entry) => (
                <p key={entry.id}>
                  {new Date(entry.ts * 1000).toLocaleString("ru-RU", {
                    timeZone: "Asia/Yekaterinburg",
                  })}{" "}
                  {entry.reason || "Изменение"} {entry.delta > 0 ? "+" : ""}
                  {entry.delta} шт.
                </p>
              ))}
              {!movements.length && <p>Истории пока нет.</p>}
            </details>
          )}
        </Modal>
      )}
    </>
  );
}

function SupplierQuote() {
  const [country, setCountry] = useState("USA");
  const [days, setDays] = useState("7");
  const [quote, setQuote] = useState(null);
  useEffect(() => {
    let active = true;
    setQuote(null);
    request("/supplier?" + new URLSearchParams({ country, days }))
      .then((result) => {
        if (active) setQuote(result);
      })
      .catch(() => {
        if (active) setQuote({ status: "unknown" });
      });
    return () => {
      active = false;
    };
  }, [country, days]);
  return (
    <div>
      <Field label="Страна у поставщика">
        <select value={country} onChange={(e) => setCountry(e.target.value)}>
          <option value="USA">США</option>
          <option value="DEU">Германия</option>
        </select>
      </Field>
      <Field label="Срок">
        <select value={days} onChange={(e) => setDays(e.target.value)}>
          <option value="7">7 дней</option>
          <option value="30">30 дней</option>
        </select>
      </Field>
      <p>
        {quote
          ? quote.status === "available"
            ? `Доступно у поставщика за ${quote.price} ${quote.currency}`
            : "Поставщик не ответил или адреса недоступны"
          : "Проверяем поставщика"}
      </p>
    </div>
  );
}

function Sections() {
  const [rows, reload, error, setError] = useResource("sections");
  const [item, setItem] = useState(null);
  return (
    <>
      <div className="toolbar">
        <p>Порядок и оформление разделов каталога.</p>
        <button
          className="primary"
          onClick={() =>
            setItem({ title: "", emoji: "", active: 1, isNew: true })
          }
        >
          Добавить раздел
        </button>
      </div>
      <Alert error={error} />
      <section className="panel table-wrap">
        <table>
          <thead>
            <tr>
              <th>Раздел</th>
              <th>Статус</th>
              <th>Порядок</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {asArray(rows).map((row) => (
              <tr key={row.key}>
                <td>
                  {row.emoji} {row.title}
                </td>
                <td>{row.active ? "Показан" : "Скрыт"}</td>
                <td>{row.sort}</td>
                <td>
                  <button onClick={() => setItem(row)}>Изменить</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
      {item && (
        <Modal
          title={item.isNew ? "Новый раздел" : item.title}
          close={() => setItem(null)}
        >
          <form
            className="form-grid"
            onSubmit={async (e) => {
              e.preventDefault();
              try {
                await write(
                  item.isNew
                    ? "/sections"
                    : "/sections/" + encodeURIComponent(item.key),
                  item.isNew ? "POST" : "PUT",
                  {
                    ...item,
                    sort: Number(item.sort || 0),
                    active: Number(Boolean(item.active)),
                  },
                );
                setItem(null);
                reload();
              } catch (err) {
                setError(err.message);
              }
            }}
          >
            <TextField
              label="Название"
              value={item.title}
              required
              onChange={(value) => setItem({ ...item, title: value })}
            />
            <TextField
              label="Иконка"
              value={item.emoji}
              onChange={(value) => setItem({ ...item, emoji: value })}
            />
            <TextField
              label="Описание"
              multiline
              value={item.blurb}
              onChange={(value) => setItem({ ...item, blurb: value })}
            />
            <TextField
              label="Порядок"
              type="number"
              value={item.sort}
              onChange={(value) => setItem({ ...item, sort: value })}
            />
            <label className="check">
              <input
                type="checkbox"
                checked={Boolean(item.active)}
                onChange={(e) => setItem({ ...item, active: e.target.checked })}
              />{" "}
              Показывать раздел
            </label>
            <div className="form-actions">
              <button className="primary">Сохранить</button>
            </div>
          </form>
        </Modal>
      )}
    </>
  );
}

const dataProvider = {
  getList: async (resource) => {
    const data = asArray(await request("/" + resource));
    return { data, total: data.length };
  },
  getOne: async (resource, params) => ({
    data: await request("/" + resource + "/" + encodeURIComponent(params.id)),
  }),
  update: async (resource, params) => ({
    data: await write(
      "/" + resource + "/" + encodeURIComponent(params.id),
      "PUT",
      params.data,
    ),
  }),
  create: async (resource, params) => ({
    data: await write("/" + resource, "POST", params.data),
  }),
};
createRoot(document.getElementById("root")).render(
  <AdminContext dataProvider={dataProvider} store={memoryStore()}>
    <App />
  </AdminContext>,
);
