import React, { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import { request, write } from "./api";
import { formatMoney } from "./helpers";

import FlowBoard from "./FlowBoard";
import IconPicker, { IconPreview } from "./IconPicker";
import { addScreen, boardHistory, boardProblems, cardHeight, connectScreen, foldNode, freePosition, kinds, nodeKind,
  overlapping, prepareBoard, removeFromBoard, tidyBoard } from "./board";

const channel = "telegram";
const list = (value) => (Array.isArray(value) ? value : []);

function rootScreen(flow) {
  const entry = flow.nodes.find((node) => node.type === "entry");
  return (
    flow.edges.find((edge) => edge.source === entry?.id)?.target ||
    flow.nodes.find((node) => node.data?.native === "home")?.id
  );
}

function Field({ label, children }) {
  return (
    <label className="field">
      <span>{label}</span>
      {children}
    </label>
  );
}

function problemsWord(count) {
  if (count % 10 === 1 && count % 100 !== 11) return "проблема";
  if ([2, 3, 4].includes(count % 10) && ![12, 13, 14].includes(count % 100)) return "проблемы";
  return "проблем";
}

const blankButton = (graph) =>
  graph.telegram.nodes.some((node) => [...list(node.data.buttons), ...list(node.data.controls)].some((button) => !button.label));

// Pure graph edits used by the board; they only touch the Telegram flow.
function withNode(graph, nodeId, update) {
  return {
    ...graph,
    telegram: {
      ...graph.telegram,
      nodes: graph.telegram.nodes.map((node) => (node.id === nodeId ? { ...node, data: update(node.data) } : node)),
    },
  };
}
const markManaged = (data) => (["home", "catalog", "section"].includes(data.native) ? { managed: true } : {});

const statusText = {
  saved: "Сохранено",
  pending: "Есть изменения",
  saving: "Сохраняем…",
  error: "Не сохранилось",
};

export default function StoreEditor({ onProduct, onCreateProduct, onAnalytics, createdProduct }) {
  const [state, setState] = useState(null);
  const [{ graph, past }, dispatchGraph] = useReducer(boardHistory, { graph: null, past: [] });
  const setGraph = useCallback((update, merge) => dispatchGraph({ type: "edit", update, merge }), []);
  const graphRef = useRef(null);
  graphRef.current = graph;
  const saved = useRef(null);
  const revision = useRef(0);
  const saving = useRef(null);
  const lastError = useRef("");
  const [saveStatus, setSaveStatus] = useState("saved");
  const [saveError, setSaveError] = useState("");
  const [selected, setSelected] = useState(null);
  const [focus, setFocus] = useState(null);
  const [media, setMedia] = useState({ icons: [], uploads: [], banners: [] });
  const [products, setProducts] = useState([]);
  const [metrics, setMetrics] = useState(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [serverProblem, setServerProblem] = useState(null);
  const [showProblems, setShowProblems] = useState(false);
  const [rendered, setRendered] = useState(null);
  const [busy, setBusy] = useState(false);
  const [expanded, setExpanded] = useState(false);
  // The phone panel floats over the board, so it starts open only where it leaves room for the scheme.
  const [phone, setPhone] = useState(() => window.innerWidth >= 1500);

  const replaceGraph = (value, reset = false) => {
    let prepared = prepareBoard(value);
    if (reset && overlapping(prepared)) prepared = tidyBoard(prepared);
    saved.current = prepared;
    dispatchGraph({ type: "replace", graph: prepared, reset });
    setSaveStatus("saved");
    setSaveError("");
  };
  const applyState = (result, reset = false) => {
    revision.current = result.revision;
    setState(result);
    replaceGraph(result.graph, reset);
  };
  const goTo = useCallback((id, center = true) => {
    setSelected(id);
    if (center) setFocus({ id, nonce: Date.now() });
  }, []);

  const settle = async () => {
    while (saving.current) await saving.current.catch(() => {});
  };
  const persist = useCallback(async () => {
    await settle();
    const sending = graphRef.current;
    if (!sending || sending === saved.current) return true;
    if (blankButton(sending)) {
      setSaveStatus("pending");
      lastError.current = "Дай каждой кнопке название, тогда черновик сохранится.";
      setSaveError(lastError.current);
      return false;
    }
    setSaveStatus("saving");
    const run = write("/flows", "PUT", { revision: revision.current, graph: sending });
    saving.current = run;
    try {
      const result = await run;
      revision.current = result.revision;
      saved.current = sending;
      setState((old) => ({ ...old, revision: result.revision, published: result.published, versions: result.versions }));
      setSaveError("");
      setSaveStatus(graphRef.current === sending ? "saved" : "pending");
      return true;
    } catch (e) {
      setSaveStatus("error");
      lastError.current = e.message;
      setSaveError(e.message);
      if (e.node) setServerProblem({ node: e.node, text: e.message });
      return false;
    } finally {
      saving.current = null;
    }
  }, []);

  const load = async () => {
    const [flow, pictures, goods, report] = await Promise.all([
      request("/flows"),
      request("/media"),
      request("/products"),
      request("/metrics?days=30").catch(() => null),
    ]);
    applyState(flow, true);
    setMedia(pictures);
    setProducts(goods);
    setMetrics(report);
    setSelected(rootScreen(flow.graph.telegram));
  };
  useEffect(() => {
    load().catch((e) => setError(e.message));
  }, []);

  useEffect(() => {
    if (!graph || graph === saved.current) return;
    setSaveStatus((old) => (old === "saving" ? old : "pending"));
    const timer = window.setTimeout(() => persist(), 1000);
    return () => window.clearTimeout(timer);
  }, [graph, persist]);
  useEffect(() => {
    if (saveStatus === "saved") return;
    const warn = (event) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [saveStatus]);
  useEffect(() => () => {
    // Leaving the page inside the admin keeps the last edits.
    if (graphRef.current && graphRef.current !== saved.current) persist();
  }, [persist]);
  useEffect(() => {
    if (!expanded) return;
    const close = (event) => {
      if (event.key === "Escape" && !event.defaultPrevented) setExpanded(false);
    };
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [expanded]);

  const flow = graph?.telegram;
  const node = flow?.nodes.find((item) => item.id === selected) || flow?.nodes.find((item) => item.id === rootScreen(flow));
  const buttons = list(node?.data?.buttons);
  useEffect(() => {
    if (!graph || !node) return;
    let active = true;
    const timer = window.setTimeout(() => {
      write("/flows/preview", "POST", { graph, channel, node: node.id })
        .then((value) => active && setRendered(value))
        .catch(() => active && setRendered(null));
    }, 300);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [graph, node?.id]);

  useEffect(() => {
    if (!createdProduct) return;
    setProducts((old) => [...old.filter((item) => item.sku !== createdProduct.sku), createdProduct]);
    // The catalog adds the new product button itself; reload instead of adding a second one here.
    (async () => {
      if (!(await persist())) return;
      applyState(await request("/flows"));
    })().catch((e) => setError(e.message));
  }, [createdProduct]);

  const edit = useMemo(() => ({
    fold: (id, value) => setGraph((old) => ({ ...old, telegram: foldNode(old.telegram, id, value) })),
    data: (id, changes, field) => setGraph((old) => withNode(old, id, (data) => ({ ...data, ...changes })), field + ":" + id),
    button: (id, buttonId, changes) => setGraph((old) => withNode(old, id, (data) => ({
      ...data,
      buttons: list(data.buttons).map((button) => (button.id === buttonId ? { ...button, ...changes } : button)),
    })), "button:" + id + ":" + buttonId + ":" + Object.keys(changes).join()),
    control: (id, controlId, label) => setGraph((old) => withNode(old, id, (data) => ({
      ...data,
      controls: list(data.controls).map((control) => (control.id === controlId ? { ...control, label } : control)),
    })), "control:" + id + ":" + controlId),
    moveButton: (id, index, shift) => setGraph((old) => withNode(old, id, (data) => {
      const sorted = [...list(data.buttons)];
      const next = index + shift;
      if (next < 0 || next >= sorted.length) return data;
      [sorted[index], sorted[next]] = [sorted[next], sorted[index]];
      return { ...data, ...markManaged(data), buttons: sorted.map((button, row) => ({ ...button, row })) };
    })),
    sameRow: (id, index, paired) => setGraph((old) => withNode(old, id, (data) => {
      const items = list(data.buttons);
      let row = 0;
      return {
        ...data,
        ...markManaged(data),
        buttons: items.map((button, position) => {
          if (position > 0) {
            const previousSame = (items[position].row ?? position) === (items[position - 1].row ?? position - 1);
            if (!(position === index ? paired : previousSame)) row += 1;
          }
          return { ...button, row };
        }),
      };
    })),
    removeButton: (id, buttonId) => setGraph((old) => {
      const next = withNode(old, id, (data) => ({
        ...data,
        managed: true,
        buttons: list(data.buttons).filter((button) => button.id !== buttonId),
      }));
      return {
        ...next,
        telegram: {
          ...next.telegram,
          edges: next.telegram.edges.filter((edge) => !(edge.source === id && edge.sourceHandle === buttonId)),
        },
      };
    }),
  }), [setGraph]);

  const occupied = () => flow.nodes.map((item) => ({ ...item.boardPosition, height: cardHeight(item) }));
  const connect = (source, handle, target, position, data) => {
    if (busy) return;
    const from = flow.nodes.find((item) => item.id === source)?.boardPosition;
    const place = freePosition(position || { x: (from?.x || 0) + 340, y: from?.y || 0 }, 240, occupied());
    const result = connectScreen(flow, source, handle, target, place, data);
    if (!result) {
      setError("Не получилось соединить. Кнопку можно вести только на экран, раздел или конкретный товар.");
      return;
    }
    setGraph((old) => ({ ...old, telegram: result.flow }));
    setError("");
    if (result.child) goTo(result.child);
  };
  const create = (position, title) => {
    const result = addScreen(flow, freePosition(position, 240, occupied()), title);
    if (!result) return setError("На схеме уже максимум экранов.");
    setGraph((old) => ({ ...old, telegram: result.flow }));
    goTo(result.child, false);
  };
  const moveNodes = (dragged) => {
    const moves = new Map(dragged.map((item) => [item.id, item.position]));
    setGraph((old) => {
      let changed = false;
      const nodes = old.telegram.nodes.map((item) => {
        const position = moves.get(item.id);
        if (!position || (position.x === item.boardPosition?.x && position.y === item.boardPosition?.y)) return item;
        changed = true;
        return { ...item, boardPosition: position };
      });
      return changed ? { ...old, telegram: { ...old.telegram, nodes } } : old;
    });
  };
  const undo = () => {
    if (busy || !past.length) return;
    dispatchGraph({ type: "undo" });
    setError("");
  };

  const problems = useMemo(() => (flow ? boardProblems(flow) : []), [flow]);
  const allProblems = serverProblem ? [serverProblem, ...problems.filter((item) => item.text !== serverProblem.text)] : problems;

  const publish = async () => {
    if (problems.length) {
      setShowProblems(true);
      return;
    }
    setBusy(true);
    setNotice("");
    try {
      if (!(await persist())) {
        setServerProblem((old) => old || { text: "Черновик не сохранился: " + (lastError.current || "попробуй ещё раз") });
        setShowProblems(true);
        return;
      }
      applyState(await write("/flows/publish", "POST", { revision: revision.current }));
      setServerProblem(null);
      setShowProblems(false);
      setNotice("Опубликовано. Бот уже показывает новую схему.");
    } catch (e) {
      setServerProblem({ node: e.node, text: e.message });
      setShowProblems(true);
    } finally {
      setBusy(false);
    }
  };
  const restore = async (version) => {
    const question = version == null
      ? "Вернуть исходное меню бота? Схема на доске заменится стандартной, а неопубликованные правки пропадут. Бот сразу покажет исходное меню, сохранённые версии останутся в списке."
      : `Вернуть версию ${version}? Бот сразу покажет её, доска заменится этой версией, а неопубликованные правки пропадут.`;
    if (!window.confirm(question)) return;
    setBusy(true);
    try {
      await settle();
      const result = await write("/flows/rollback", "POST", { version });
      applyState(result, true);
      setSelected(rootScreen(result.graph.telegram));
      setServerProblem(null);
      setNotice(version == null ? "Бот показывает исходное меню." : `Бот показывает версию ${version}.`);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };
  const upload = async (file) => {
    if (!file) return;
    try {
      const image = await request("/media", { method: "POST", headers: { "Content-Type": file.type }, body: file });
      setMedia(await request("/media"));
      edit.data(node.id, { banner: image.url }, "banner");
    } catch (e) {
      setError(e.message);
    }
  };
  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(""), 5000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  if (!graph || !node) return <section className="panel">{error || "Загружаем магазин"}</section>;

  const kind = nodeKind(node);
  const actual = rendered?.node?.id === node.id ? rendered : null;
  const previewButtons = actual?.buttons || buttons;
  const previewText = actual?.text || node.data.text || node.data.title;
  const display = (value, button) => {
    const item = products.find((product) => product.sku === (button?.sku || node.data.sku));
    return String(value || "")
      .replaceAll("{name}", "Покупатель")
      .replaceAll("{price}", item ? formatMoney(item.price_kop) : "цена товара")
      .replaceAll("{country}", "США")
      .replaceAll("{week_price}", "390 ₽")
      .replaceAll("{month_price}", formatMoney(products.find((product) => product.sku === "proxy-isp")?.price_kop));
  };
  const buttonRows = previewButtons.reduce((rows, button, index) => {
    const row = button.row ?? index;
    if (!rows.length || rows[rows.length - 1].row !== row) rows.push({ row, buttons: [] });
    rows[rows.length - 1].buttons.push(button);
    return rows;
  }, []);
  const targetOf = (button) => flow.edges.find((edge) => edge.source === node.id && edge.sourceHandle === button.id)?.target;
  const nodeMetrics = list(metrics?.nodes).find((item) => item.node === node.id && item.channel === channel);
  const product = products.find((item) => item.sku === (node.data.sku || (node.data.native === "country" ? "proxy-isp" : "")));
  const sectionProducts = node.data.section ? products.filter((item) => item.section === node.data.section) : [];
  const published = state.published ? `В боте сейчас версия ${state.published}` : "В боте сейчас исходное меню";

  return (
    <>
      <div className={"editor-workbench" + (expanded ? " is-expanded" : "") + (phone ? " has-phone" : "")}
        onKeyDown={(event) => {
          if (event.defaultPrevented || event.shiftKey || event.altKey || !(event.ctrlKey || event.metaKey) ||
              event.code !== "KeyZ" || event.target.closest("input, textarea, select, [contenteditable]")) return;
          event.preventDefault();
          undo();
        }}>
        <FlowBoard graph={graph} active={node.id} icons={media.icons} busy={busy} problems={problems} focus={focus}
          edit={edit} onPick={(id, center) => goTo(id, !!center)} onConnect={connect} onCreate={create}
          onMove={moveNodes} onRemove={(selection) => setGraph((old) => removeFromBoard(old, selection))}
          onPhone={(id) => { setPhone(true); goTo(id, false); }}
          canUndo={past.length > 0} onUndo={undo}
          onTidy={() => setGraph((old) => tidyBoard(old))}
          header={(
            <div className="fc-heading">
              <b>Схема бота</b>
              <span className={"fc-save fc-save-" + saveStatus} role="status" title={published}>{statusText[saveStatus]}</span>
            </div>
          )}
          actions={(
            <div className="fc-bar fc-actions">
              {saveStatus === "error" && <button type="button" onClick={() => {
                if (window.confirm("Загрузить схему с сервера заново? Несохранённые правки на доске пропадут."))
                  load().catch((e) => setError(e.message));
              }}>Загрузить заново</button>}
              <button type="button" className="primary" disabled={busy} onClick={publish} title={published}>
                {problems.length ? `Опубликовать · ${problems.length} ${problemsWord(problems.length)}` : "Опубликовать в боте"}
              </button>
              <button type="button" aria-pressed={phone} onClick={() => setPhone(!phone)}>Телефон</button>
              <button type="button" aria-pressed={expanded} onClick={() => setExpanded(!expanded)}>
                {expanded ? "Обычный вид" : "На весь экран"}
              </button>
            </div>
          )} />
        <div className="fc-toasts">
          {saveError && <p role="alert" className="fc-toast fc-toast-warn">{saveError}</p>}
          {error && (
            <p role="alert" className="fc-toast fc-toast-error">
              <span>{error}</span>
              <button type="button" onClick={() => setError("")}>Закрыть</button>
            </p>
          )}
          {notice && <p role="status" className="fc-toast">{notice}</p>}
        </div>
        {showProblems && allProblems.length > 0 && (
          <section className="fc-problems" role="alert" aria-label="Что мешает публикации">
            <div className="panel-head">
              <h3>Перед публикацией исправь</h3>
              <button type="button" onClick={() => setShowProblems(false)}>Скрыть</button>
            </div>
            <ul>
              {allProblems.map((problem, index) => (
                <li key={index}>
                  <span>{problem.text}</span>
                  {problem.node && flow.nodes.some((item) => item.id === problem.node) &&
                    <button type="button" onClick={() => goTo(problem.node)}>Показать</button>}
                </li>
              ))}
            </ul>
          </section>
        )}
        {phone && (
            <fieldset className="board-inspector" disabled={busy} aria-label="Телефон и детали экрана">
              <div className="editor-heading">
                <div>
                  <small>{kinds[kind]}</small>
                  <h2>{node.data.title || "Экран"}</h2>
                  {nodeMetrics && <small>{nodeMetrics.sessions} открытий за 30 дней</small>}
                </div>
                <button type="button" onClick={() => setPhone(false)}>Скрыть</button>
              </div>
              <div className="phone-preview">
                {(actual?.banner || node.data.banner) && <img className="preview-banner" src={actual?.banner || node.data.banner} alt="" />}
                <p><IconPreview value={node.data.icon} icons={media.icons} /> {display(previewText)}</p>
                {buttonRows.map((row) => (
                  <div className="preview-row" key={row.row}>
                    {row.buttons.map((button) => (
                      <button type="button" className="preview-button" key={button.id}
                        title={targetOf(button) ? "Открыть этот экран на схеме" : undefined}
                        onClick={() => targetOf(button) && goTo(targetOf(button))}>
                        <IconPreview value={button.icon} icons={media.icons} /> {display(button.label, button)}
                      </button>
                    ))}
                  </div>
                ))}
              </div>
              {actual?.dynamic_note && <p className="muted">{actual.dynamic_note}</p>}
              {node.type === "screen" && (
                <>
                  <IconPicker value={node.data.icon || ""} icons={media.icons}
                    onChange={(icon) => edit.data(node.id, { icon }, "icon")} label="Иконка экрана" />
                  <Field label="Картинка над сообщением">
                    <select value={node.data.banner || ""} onChange={(e) => edit.data(node.id, { banner: e.target.value }, "banner")}>
                      <option value="">Картинка магазина</option>
                      {[...list(media.banners), ...list(media.uploads)].map((image) => (
                        <option key={image.id} value={image.url}>{image.label || image.id}</option>
                      ))}
                    </select>
                  </Field>
                  <Field label="Загрузить свою картинку">
                    <input type="file" accept="image/png,image/jpeg,image/webp" onChange={(e) => upload(e.target.files?.[0])} />
                  </Field>
                  {buttons.map((button) => (
                    <IconPicker key={button.id} value={button.icon || ""} icons={media.icons}
                      label={"Иконка кнопки «" + (button.label || "без названия") + "»"}
                      onChange={(icon) => edit.button(node.id, button.id, { icon })} />
                  ))}
                </>
              )}
              {product && (
                <section className="product-inline">
                  <b>{product.title}</b>
                  <span>{product.available == null ? "Под заказ" : "Доступно " + product.available + " шт."}</span>
                  <button type="button" onClick={() => onProduct(product.sku)}>Изменить товар и остаток</button>
                </section>
              )}
              {sectionProducts.length > 0 && (
                <div className="section-products">
                  <h3>Товары в разделе</h3>
                  {sectionProducts.map((item) => (
                    <div className="source-row" key={item.sku}>
                      <span>{item.emoji} {item.title}</span>
                      <button type="button" onClick={() => onProduct(item.sku)}>Изменить товар</button>
                    </div>
                  ))}
                </div>
              )}
              <div className="actions">
                <button type="button" onClick={onCreateProduct}>Добавить товар</button>
                <button type="button" onClick={() => onAnalytics(node.id, channel)}>Действия покупателей</button>
              </div>
            </fieldset>
        )}
      </div>
      <details className="panel">
        <summary>Версии и тексты уведомлений</summary>
        <div className="version-list">
          {list(state.versions).map((version) => (
            <div className="source-row" key={version.id}>
              <span>Версия {version.id}{version.id === state.published ? ", сейчас в боте" : ""}</span>
              <button type="button" disabled={busy} onClick={() => restore(version.id)}>Вернуть эту версию</button>
            </div>
          ))}
          <button type="button" disabled={busy} onClick={() => restore(null)}>Вернуть исходное меню бота</button>
        </div>
        {[
          ["paid", "Оплата получена"],
          ["delivered", "Заказ выдан"],
          ["stock_wait", "Ожидаем товар"],
          ["proxy_renewal", "Напоминание о продлении"],
        ].map(([key, label]) => (
          <Field key={key} label={label}>
            <textarea value={graph.templates[key] || ""}
              onChange={(e) => setGraph((old) => ({ ...old, templates: { ...old.templates, [key]: e.target.value } }), "template:" + key)} />
          </Field>
        ))}
      </details>
    </>
  );
}
