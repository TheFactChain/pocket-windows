import React, { useEffect, useMemo, useRef, useState } from "react";
import { Background, Controls, Handle, MiniMap, Position, ReactFlow, useNodesState } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { IconPreview } from "./IconPicker";
import { addPort, boardId, boardPositions, canRemove, isCollapsed, isDeadEnd, kinds, nodeGroups, nodeKind,
  visibleEdges } from "./board";

const channel = "telegram";
const fixedPort = "@built-in";
const helpKey = "factchain-board-hint";
const kindColors = { entry: "#3fb37f", custom: "#4b8df8", section: "#a46cf0", product: "#f0973c", system: "#7d7686", template: "#4d4752" };

function buttonsWord(count) {
  if (count % 10 === 1 && count % 100 !== 11) return count + " кнопка";
  if ([2, 3, 4].includes(count % 10) && ![12, 13, 14].includes(count % 100)) return count + " кнопки";
  return count + " кнопок";
}

function ScreenNode({ data }) {
  const { node, kind, edit, icons, problems, orphan } = data;
  const buttons = node.data.buttons || [];
  const controls = node.data.controls || [];
  const id = node.id;
  const folded = isCollapsed(node);
  const links = [
    ...buttons.map((button) => ({ id: button.id, connectable: true })),
    ...controls.filter((control) => data.controlsWithLinks.includes(control.id)).map((control) => ({ id: "@" + control.id })),
  ];
  return (
    <div className={"fc-node fc-" + kind + (folded ? " fc-collapsed" : "") + (problems.size ? " fc-has-problem" : "")}>
      <Handle type="target" position={Position.Left} isConnectable={kind !== "entry" && kind !== "template"} />
      <div className="fc-head" title={kinds[kind] + (orphan ? ". Сюда пока не ведёт ни одна кнопка" : "")}
        onDoubleClick={(event) => {
          if (kind === "entry" || event.target.closest("input, button")) return;
          event.stopPropagation();
          edit.fold(id, !folded);
        }}>
        {kind === "entry" ? <strong>Старт: покупатель нажал /start</strong> : (
          <>
            <IconPreview value={node.data.icon} icons={icons} />
            <input className="nodrag" aria-label="Название экрана" maxLength={100} value={node.data.title || ""}
              onChange={(event) => edit.data(id, { title: event.target.value }, "title")} />
            {folded && links.length > 0 && <small className="fc-count">{buttonsWord(links.length)}</small>}
            <button type="button" className="fc-fold nodrag" aria-expanded={!folded}
              onClick={() => edit.fold(id, !folded)}>{folded ? "Развернуть" : "Свернуть"}</button>
          </>
        )}
        {data.fixed && <Handle id={fixedPort} type="source" position={Position.Right} isConnectable={false} />}
      </div>
      {folded ? (
        // Folded cards keep every output so the wires stay on the board; they all leave from the title bar.
        <div className="fc-folded" aria-hidden="true">
          {links.map((link) => (
            <Handle key={link.id} id={link.id} type="source" position={Position.Right} isConnectable={!!link.connectable} />
          ))}
        </div>
      ) : (
        <div className="fc-body">
          {orphan && <p className="fc-note">Сюда пока не ведёт ни одна кнопка</p>}
          {kind === "template" && (
            <p className="fc-note">Общий шаблон. Кнопки сюда не подключаются: выбери конкретный раздел или товар.</p>
          )}
          {kind !== "entry" && (
            <textarea className="nodrag nowheel" rows={2} maxLength={4000} aria-label="Текст сообщения"
              placeholder="Текст, который увидит покупатель" value={node.data.text || ""}
              onChange={(event) => edit.data(id, { text: event.target.value }, "text")} />
          )}
          {buttons.map((button, index) => {
            const paired = index > 0 && (button.row ?? index) === (buttons[index - 1].row ?? index - 1);
            return (
              <div className={"fc-port" + (problems.has(button.id) ? " fc-problem" : "") + (paired ? " fc-paired" : "")}
                key={button.id}>
                <div className="fc-port-row">
                  <IconPreview value={button.icon} icons={icons} />
                  <input className="nodrag" aria-label="Подпись кнопки" maxLength={64} value={button.label}
                    placeholder="Название кнопки"
                    title={problems.has(button.id) ? "Кнопка не подключена: протяни точку справа к экрану" : undefined}
                    onChange={(event) => edit.button(id, button.id, { label: event.target.value })} />
                  {problems.has(button.id) && <small className="fc-port-note">не подключена</small>}
                </div>
                <div className="fc-port-tools nodrag">
                  <button type="button" disabled={index === 0} onClick={() => edit.moveButton(id, index, -1)}>Выше</button>
                  <button type="button" disabled={index === buttons.length - 1} onClick={() => edit.moveButton(id, index, 1)}>Ниже</button>
                  {index > 0 && (
                    <label><input type="checkbox" checked={paired}
                      onChange={(event) => edit.sameRow(id, index, event.target.checked)} /> В ряд с предыдущей</label>
                  )}
                  <button type="button" onClick={() => edit.removeButton(id, button.id)}>Убрать</button>
                </div>
                <Handle id={button.id} type="source" position={Position.Right} title="Протяни к экрану, который откроет кнопка" />
              </div>
            );
          })}
          {controls.map((control) => (
            <div className="fc-port fc-control" key={control.id}>
              <div className="fc-port-row">
                <IconPreview value={control.icon} icons={icons} />
                <input className="nodrag" aria-label="Подпись встроенной кнопки" maxLength={64} value={control.label}
                  title="Встроенная кнопка: подпись менять можно, переход задан ботом"
                  onChange={(event) => edit.control(id, control.id, event.target.value)} />
              </div>
              {data.controlsWithLinks.includes(control.id) &&
                <Handle id={"@" + control.id} type="source" position={Position.Right} isConnectable={false} />}
            </div>
          ))}
          {node.type === "screen" && kind !== "template" && (
            <div className="fc-port fc-add">
              <button type="button" className="nodrag" onClick={(event) => {
                event.stopPropagation();
                data.onAddButton(id, event);
              }}>+ Кнопка</button>
              <Handle id={addPort} type="source" position={Position.Right} title="Протяни, чтобы добавить кнопку" />
            </div>
          )}
        </div>
      )}
    </div>
  );
}

const nodeTypes = { screen: ScreenNode };

function AddMenu({ menu, flow, onChoose, onClose }) {
  const [query, setQuery] = useState("");
  const source = menu.source && flow.nodes.find((node) => node.id === menu.source.node);
  const groups = nodeGroups(flow, query)
    .map((group) => ({ ...group, items: group.items.filter((node) => node.id !== source?.id && !(source && isDeadEnd(node, source))) }))
    .filter((group) => group.items.length);
  return (
    <div className="fc-menu nodrag nopan nowheel" style={{ left: menu.x, top: menu.y }} role="dialog"
      aria-label={source ? "Куда ведёт кнопка" : "Добавить экран"}
      onKeyDown={(event) => { if (event.key === "Escape") { event.stopPropagation(); onClose(); } }}>
      <input autoFocus value={query} placeholder="Найди экран или впиши название нового"
        aria-label="Поиск экрана" onChange={(event) => setQuery(event.target.value)}
        onKeyDown={(event) => { if (event.key === "Enter") onChoose({ create: query }); }} />
      <button type="button" className="fc-menu-new" onClick={() => onChoose({ create: query })}>
        Новый экран{query.trim() ? " «" + query.trim() + "»" : ""}
      </button>
      <div className="fc-menu-list">
        {groups.map((group) => (
          <section key={group.kind}>
            <h4>{source ? group.title : group.title + ": перейти"}</h4>
            {group.items.map((node) => (
              <button type="button" key={node.id} onClick={() => onChoose({ target: node.id })}>
                {node.data.title || "Экран"}
              </button>
            ))}
          </section>
        ))}
      </div>
      <button type="button" className="fc-menu-close" onClick={onClose}>Закрыть</button>
    </div>
  );
}

function Help({ onClose }) {
  return (
    <section className="fc-help nodrag nopan nowheel" aria-label="Как работать со схемой">
      <ol>
        <li><b>Двойной клик</b> по пустому месту или «Добавить экран»: создать экран или найти существующий.</li>
        <li><b>Протяни точку</b> справа от кнопки к экрану, который она откроет. Отпусти на пустом месте, чтобы выбрать или создать экран.</li>
        <li>Текст и кнопки правь прямо в карточке. Двойной клик по заголовку сворачивает карточку.</li>
        <li>Всё сохраняется само. Покупатели увидят изменения после «Опубликовать в боте».</li>
      </ol>
      <ul className="fc-legend" aria-label="Цвета карточек">
        {Object.entries(kinds).map(([kind, label]) => (
          <li key={kind}><span style={{ background: kindColors[kind] }} />{label}</li>
        ))}
      </ul>
      <button type="button" onClick={onClose}>Понятно</button>
    </section>
  );
}

export default function FlowBoard({ graph, active, icons, busy, problems, focus, edit, header, actions,
  onPick, onConnect, onCreate, onMove, onRemove, onPhone, canUndo, onUndo, onTidy }) {
  const [view, setView] = useState(null);
  const [selection, setSelection] = useState(null);
  const [menu, setMenu] = useState(null);
  const [context, setContext] = useState(null);
  const [help, setHelp] = useState(() => {
    try { return localStorage.getItem(helpKey) !== "hidden"; } catch { return true; }
  });
  const board = useRef(null);
  const map = useRef(null);
  const flow = graph[channel];
  const byBoardId = useMemo(() => new Map(flow.nodes.map((node) => [boardId(channel, node.id), node])), [flow]);

  const pointIn = (event) => {
    const box = map.current.getBoundingClientRect();
    return {
      x: Math.max(8, Math.min(event.clientX - box.left, box.width - 300)),
      y: Math.max(8, Math.min(event.clientY - box.top, box.height - 320)),
    };
  };
  const openMenu = (event, source) => {
    if (busy || !view) return;
    setContext(null);
    setMenu({ ...pointIn(event), at: view.screenToFlowPosition({ x: event.clientX, y: event.clientY }), source });
  };
  const centerPoint = () => {
    const box = map.current.getBoundingClientRect();
    return { clientX: box.left + box.width / 2 - 145, clientY: box.top + box.height / 3 };
  };
  const closeHelp = () => {
    setHelp(false);
    try { localStorage.setItem(helpKey, "hidden"); } catch { /* the help simply opens again next time */ }
  };

  const chart = useMemo(() => {
    const positions = boardPositions(graph);
    const links = visibleEdges(flow);
    const byId = new Map(flow.nodes.map((node) => [node.id, node]));
    const reached = new Set(flow.edges.map((edge) => edge.target));
    const problemsByNode = new Map();
    for (const problem of problems) {
      if (!problemsByNode.has(problem.node)) problemsByNode.set(problem.node, new Set());
      if (problem.button) problemsByNode.get(problem.node).add(problem.button);
    }
    const nodes = flow.nodes.map((node) => {
      const kind = nodeKind(node);
      return {
        id: boardId(channel, node.id),
        type: "screen",
        position: positions[boardId(channel, node.id)],
        selected: selection ? selection.kind === "node" && selection.id === node.id : active === node.id,
        ariaLabel: node.data.title || "Экран",
        data: {
          node, kind, icons, edit, onAddButton: (id, event) => openMenu(event, { node: id, handle: addPort }),
          problems: problemsByNode.get(node.id) || new Set(),
          orphan: kind === "custom" && !reached.has(node.id),
          controlsWithLinks: links.filter((edge) => edge.source === node.id && edge.controlId).map((edge) => edge.controlId),
          fixed: links.some((edge) => edge.source === node.id && !edge.controlId &&
            !node.data.buttons?.some((button) => button.id === edge.sourceHandle)),
        },
      };
    });
    const edges = [];
    for (const edge of links) {
      const source = byId.get(edge.source);
      if (!source || !byId.has(edge.target)) continue;
      const buttonPort = source.data.buttons?.some((button) => button.id === edge.sourceHandle);
      edges.push({
        id: boardId(channel, edge.id),
        source: boardId(channel, edge.source), target: boardId(channel, edge.target),
        sourceHandle: buttonPort ? edge.sourceHandle : edge.controlId ? "@" + edge.controlId : fixedPort,
        className: buttonPort ? "board-link" : "board-fixed-link",
        data: { kind: "edge", id: edge.id },
        selected: selection?.kind === "edge" && selection.id === edge.id,
      });
    }
    return { nodes, edges };
    // openMenu only reads refs and the current view, so it does not need to rebuild the chart.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [graph, flow, active, icons, selection, problems, edit, view, busy]);
  const [nodes, setNodes, onNodesChange] = useNodesState(chart.nodes);
  useEffect(() => setNodes(chart.nodes), [chart, setNodes]);
  useEffect(() => {
    if (!selection) return;
    const collection = selection.kind === "node" ? flow.nodes : flow.edges;
    if (!collection.some((item) => item.id === selection.id)) setSelection(null);
  }, [flow, selection]);
  useEffect(() => {
    if (!focus || !view) return;
    const target = view.getNode(boardId(channel, focus.id));
    if (!target) return;
    setSelection({ kind: "node", id: focus.id });
    view.setCenter(target.position.x + 120, target.position.y + 60, { zoom: Math.max(view.getZoom(), 0.9), duration: 300 });
  }, [focus, view]);

  const entry = flow.nodes.find((node) => node.type === "entry");
  // The start of the scheme sits in the top-left corner under the toolbar, at a readable scale.
  const startView = (instance = view, duration = 240) => {
    if (!instance) return;
    const first = new Set([entry?.id, flow.edges.find((edge) => edge.source === entry?.id)?.target]);
    const points = chart.nodes.filter((item) => first.has(item.data.node.id)).map((item) => item.position);
    if (!points.length) return instance.fitView();
    const zoom = 0.9;
    const top = (map.current?.querySelector(".fc-top")?.offsetHeight || 60) + 34;
    instance.setViewport({ x: 28 - Math.min(...points.map((p) => p.x)) * zoom, y: top - Math.min(...points.map((p) => p.y)) * zoom, zoom },
      { duration });
  };

  const removable = !!selection && canRemove(flow, { ...selection, channel });
  const focusBoard = () => board.current?.focus({ preventScroll: true });
  const remove = (item = selection) => {
    if (busy || !item || !canRemove(flow, { ...item, channel })) return;
    onRemove({ ...item, channel });
    setSelection(null);
    setContext(null);
    focusBoard();
  };
  const select = (item, event) => {
    setSelection(item);
    setContext(null);
    // A click into a card field must keep the caret there; only bare clicks move keyboard focus to the board.
    if (!event?.target?.closest?.("input, textarea, select, button, label")) focusBoard();
  };
  const choose = (choice) => {
    const current = menu;
    setMenu(null);
    if (current.source) onConnect(current.source.node, current.source.handle, choice.target || null, current.at,
      choice.target ? undefined : { title: choice.create?.trim() || "Новый экран" });
    else if (choice.target) onPick(choice.target, true);
    else onCreate(current.at, choice.create?.trim());
    focusBoard();
  };

  const valid = ({ source, target, sourceHandle }) => {
    const from = byBoardId.get(source);
    const to = byBoardId.get(target);
    return !busy && from?.type === "screen" && !!to && from.id !== to.id && to.type !== "entry" && !isDeadEnd(to, from) &&
      (sourceHandle === addPort || (from.data.buttons || []).some((button) => button.id === sourceHandle));
  };
  const contextNode = context && flow.nodes.find((node) => node.id === context.id);

  return (
    <section className="board-area" aria-label="Схема бота" ref={board} tabIndex={-1}
      onKeyDown={(event) => {
        if (event.defaultPrevented || event.target.closest("input, textarea, select, button, [contenteditable]")) return;
        if (event.key === "Escape") { setMenu(null); setContext(null); }
        // The page continues below the board; these keys must not scroll it out from under the cursor.
        if (["End", "Home", "PageUp", "PageDown", " "].includes(event.key)) event.preventDefault();
        if (event.key === "Delete" || event.key === "Backspace") {
          event.preventDefault();
          remove();
        }
      }}>
      <div className="store-map" ref={map}
        onDoubleClick={(event) => {
          if (event.target.closest(".react-flow__pane") && !event.target.closest(".react-flow__node, .react-flow__edge"))
            openMenu(event, null);
        }}>
        <ReactFlow
          nodes={nodes} edges={chart.edges} nodeTypes={nodeTypes}
          colorMode="dark"
          onInit={(instance) => { setView(instance); startView(instance, 0); }}
          nodeDragThreshold={3}
          nodeClickDistance={3}
          minZoom={0.15} maxZoom={2}
          zoomOnDoubleClick={false}
          deleteKeyCode={null}
          nodesDraggable={!busy}
          nodesConnectable={!busy}
          onNodesChange={onNodesChange}
          onNodeClick={(event, item) => {
            select({ kind: "node", id: item.data.node.id }, event);
            onPick(item.data.node.id);
          }}
          onNodeContextMenu={(event, item) => {
            event.preventDefault();
            setMenu(null);
            select({ kind: "node", id: item.data.node.id });
            onPick(item.data.node.id);
            setContext({ ...pointIn(event), id: item.data.node.id, event: { clientX: event.clientX, clientY: event.clientY } });
          }}
          onPaneContextMenu={(event) => { event.preventDefault(); openMenu(event, null); }}
          onEdgeClick={(_, edge) => { if (edge.data) select(edge.data); }}
          onPaneClick={() => { select(null); setMenu(null); }}
          onNodeDragStop={(_, item, dragged) => {
            onMove((dragged?.length ? dragged : [item]).map((entry) => ({ id: entry.data.node.id, position: entry.position })));
            focusBoard();
          }}
          isValidConnection={valid}
          onConnect={({ source, target, sourceHandle }) => {
            onConnect(byBoardId.get(source).id, sourceHandle, byBoardId.get(target).id);
            focusBoard();
          }}
          onConnectEnd={(event, connection) => {
            if (!view || connection.isValid || connection.toHandle || connection.fromHandle?.type !== "source") return;
            const from = connection.fromNode?.data?.node;
            if (from?.type !== "screen") return;
            const point = "changedTouches" in event ? event.changedTouches[0] : event;
            if (!point) return;
            const element = document.elementFromPoint(point.clientX, point.clientY);
            if (!element?.closest(".react-flow__pane") || element.closest(".react-flow__node,.react-flow__edge")) return;
            openMenu(point, { node: from.id, handle: connection.fromHandle.id });
          }}
        >
          <Background color="#34303a" gap={20} size={1.1} />
          <Controls showInteractive={false} position="bottom-left" />
          <MiniMap pannable zoomable ariaLabel="Мини-карта схемы" bgColor="#1b191e" maskColor="#0d0c0fb3"
            style={{ width: 170, height: 110 }}
            nodeColor={(item) => kindColors[item.data?.kind] || "#666"} />
        </ReactFlow>
        <div className="fc-top">
          <div className="fc-bar">
            {header}
            <div className="fc-tools">
              <button type="button" disabled={busy} onClick={() => openMenu(centerPoint(), null)}>Добавить экран</button>
              <button type="button" onClick={() => startView()}>К началу</button>
              <button type="button" onClick={() => view?.fitView({ padding: 0.08, duration: 240 })}>Показать всё</button>
              <button type="button" disabled={busy} onClick={onTidy}>Разложить</button>
              <button type="button" disabled={busy || !canUndo} onClick={() => { setSelection(null); onUndo(); }}
                aria-keyshortcuts="Control+z Meta+z">Отменить</button>
              <button type="button" disabled={busy || !removable} onClick={() => remove()}
                aria-keyshortcuts="Delete Backspace"
                title={selection && !removable ? "Встроенный экран или переход удалить нельзя" : "Удалить выбранный экран или связь"}>
                {selection?.kind === "edge" ? "Удалить связь" : "Удалить"}
              </button>
              <button type="button" aria-pressed={help} onClick={() => (help ? closeHelp() : setHelp(true))}>Справка</button>
            </div>
          </div>
          {actions}
        </div>
        {help && <Help onClose={closeHelp} />}
        {menu && <AddMenu menu={menu} flow={flow} onChoose={choose} onClose={() => setMenu(null)} />}
        {context && contextNode && (
          <div className="fc-context" style={{ left: context.x, top: context.y }} role="menu">
            <button type="button" role="menuitem" onClick={() => { onPhone(context.id); setContext(null); }}>Показать в телефоне</button>
            {contextNode.type === "screen" && nodeKind(contextNode) !== "template" && (
              <button type="button" role="menuitem" onClick={() => {
                // The new button must be visible and editable right away.
                if (isCollapsed(contextNode)) edit.fold(context.id, false);
                openMenu(context.event, { node: context.id, handle: addPort });
              }}>
                Добавить кнопку
              </button>
            )}
            {contextNode.type === "screen" && (
              <button type="button" role="menuitem" onClick={() => { edit.fold(context.id, !isCollapsed(contextNode)); setContext(null); }}>
                {isCollapsed(contextNode) ? "Развернуть карточку" : "Свернуть карточку"}
              </button>
            )}
            <button type="button" role="menuitem" disabled={!canRemove(flow, { channel, kind: "node", id: context.id })}
              onClick={() => remove({ kind: "node", id: context.id })}>Удалить экран</button>
            <button type="button" role="menuitem" onClick={() => setContext(null)}>Закрыть</button>
          </div>
        )}
      </div>
    </section>
  );
}
