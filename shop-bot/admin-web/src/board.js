export const channels = { telegram: "Telegram", web: "Сайт" };
export const boardId = (channel, node) => channel + ":" + node;
export const addPort = "+";
const uid = (prefix) => prefix + Math.random().toString(36).slice(2, 10);
const automaticControls = {
  "profile:orders": "orders",
  "profile:proxies": "pxs",
  "orders:profile": "back",
  "proxies:profile": "back",
};

export const nodeWidth = 240;
const column = 300;
const ports = (node) => (node.data.buttons?.length || 0) + (node.data.controls?.length || 0);

// Big generated screens start folded so the board stays readable; the owner's choice is kept in boardCollapsed.
export function isCollapsed(node) {
  if (typeof node.boardCollapsed === "boolean") return node.boardCollapsed;
  if (node.type !== "screen") return false;
  const kind = nodeKind(node);
  return kind === "template" || ports(node) > 8 ||
    (["product", "system"].includes(kind) && node.data.native !== "home" && !node.data.buttons?.length);
}

export const cardHeight = (node) => node.type === "entry" ? 44 : isCollapsed(node) ? 34 :
  116 + ports(node) * 25; // measured in the browser

// Folding changes a card's height; cards below it in the same column move by the difference, so an unfolded
// card never covers its neighbours (an overlap on load would otherwise re-tidy the whole board).
export function foldNode(flow, id, value) {
  const node = flow.nodes.find((item) => item.id === id);
  if (!node) return flow;
  const folded = { ...node, boardCollapsed: value };
  const shift = cardHeight(folded) - cardHeight(node);
  const at = node.boardPosition;
  return { ...flow, nodes: flow.nodes.map((item) => {
    if (item === node) return folded;
    const place = item.boardPosition;
    if (shift <= 0 || !at || !place || Math.abs(place.x - at.x) >= nodeWidth + 20 || place.y < at.y + cardHeight(node) - 1) return item;
    return { ...item, boardPosition: { ...place, y: place.y + shift } };
  }) };
}

export function overlapping(graph) {
  const boxes = graph.telegram.nodes.map((node) => ({ ...node.boardPosition, height: cardHeight(node) }));
  return boxes.some((a, i) => Number.isFinite(a.x) && boxes.some((b, j) => j > i && Number.isFinite(b.x) &&
    Math.abs(a.x - b.x) < nodeWidth + 20 && a.y < b.y + b.height && b.y < a.y + a.height));
}

// Forget saved coordinates on the Telegram board so prepareBoard lays it out again in columns.
export function tidyBoard(graph) {
  return prepareBoard({ ...graph, telegram: { ...graph.telegram,
    nodes: graph.telegram.nodes.map(({ boardPosition, ...node }) => node) } });
}

export function canRemove(flow, { channel, kind, id }) {
  if (kind === "edge") {
    const edge = flow.edges.find((item) => item.id === id);
    return !!edge?.sourceHandle && flow.nodes.some((node) => node.id === edge.source &&
      node.data.buttons?.some((button) => button.id === edge.sourceHandle));
  }
  const node = flow.nodes.find((item) => item.id === id);
  const entry = flow.nodes.find((item) => item.type === "entry");
  return !!node && node.type !== "entry" && !(node.data.native && id === channel + "-" + node.data.native) &&
    !flow.edges.some((edge) => edge.target === id && edge.source === entry?.id);
}

export function removeFromBoard(graph, selection) {
  const flow = graph[selection.channel];
  if (!canRemove(flow, selection)) return graph;
  const { id, kind } = selection;
  return {
    ...graph,
    [selection.channel]: {
      ...flow,
      nodes: kind === "node" ? flow.nodes.filter((node) => node.id !== id) : flow.nodes,
      edges: flow.edges.filter((edge) => kind === "edge" ? edge.id !== id : edge.source !== id && edge.target !== id),
    },
  };
}

export function unlinkedButtons(flow) {
  const linked = new Set(flow.edges.map((edge) => boardId(edge.source, edge.sourceHandle)));
  return new Set(flow.nodes.flatMap((node) =>
    (node.data.buttons || []).map((button) => boardId(node.id, button.id)).filter((key) => !linked.has(key))));
}

export function boardHistory(state, action) {
  if (action.type === "replace") return { graph: action.graph, past: action.reset ? [] : state.past };
  if (action.type === "undo") {
    return state.past.length ? { graph: state.past.at(-1), past: state.past.slice(0, -1) } : state;
  }
  const graph = action.update(state.graph);
  if (graph === state.graph) return state;
  // Typing into one field is one undo step, not one step per letter.
  if (action.merge && action.merge === state.merge) return { ...state, graph };
  return { graph, past: [...state.past.slice(-49), state.graph], merge: action.merge };
}

// Mirrors flows.dead_end: generic templates the bot cannot open from a button.
export function isDeadEnd(node, source) {
  const data = node?.data || {};
  if (data.native === "section") return !data.section;
  if (data.native === "product" || data.native === "checkout") return !data.sku;
  if (data.native === "quantity") return !data.sku && source?.data?.native !== "term";
  return false;
}

export const kinds = {
  entry: "Старт",
  custom: "Мой экран",
  section: "Каталог и разделы",
  product: "Товар",
  system: "Системный экран",
  template: "Шаблон",
};

export function nodeKind(node) {
  const native = node.data?.native;
  if (node.type === "entry") return "entry";
  if (node.type !== "screen") return "system";
  if (!native) return "custom";
  if (isDeadEnd(node)) return "template";
  if (native === "catalog" || native === "section") return "section";
  if (["product", "country", "term"].includes(native)) return "product";
  return "system";
}

export function boardProblems(flow) {
  const nodes = new Map(flow.nodes.map((node) => [node.id, node]));
  const problems = [];
  for (const node of flow.nodes) {
    const title = node.data.title || "Экран";
    const rows = (node.data.buttons || []).map((button) => button.row);
    if (rows.some((row, i) => row != null && rows.slice(i, i + 9).filter((item) => item === row).length === 9))
      problems.push({ node: node.id, text: `На экране «${title}» больше 8 кнопок в одном ряду, Telegram столько не покажет` });
    if ((node.data.controls || []).some((control) => !control.label?.trim()))
      problems.push({ node: node.id, text: `На экране «${title}» у встроенной кнопки нет названия` });
    for (const button of node.data.buttons || []) {
      const edges = flow.edges.filter((edge) => edge.source === node.id && edge.sourceHandle === button.id);
      const target = edges.length === 1 ? nodes.get(edges[0].target) : null;
      if (!target) problems.push({ node: node.id, button: button.id,
        text: `Кнопка «${button.label || "без названия"}» на экране «${title}» никуда не ведёт` });
      else if (isDeadEnd(target, node)) problems.push({ node: node.id, button: button.id,
        text: `Кнопка «${button.label}» на экране «${title}» ведёт на шаблон «${target.data.title}». Выбери конкретный раздел или товар` });
      else if (!button.label?.trim()) problems.push({ node: node.id, button: button.id,
        text: `На экране «${title}» есть кнопка без названия` });
    }
  }
  return problems;
}

export function nodeGroups(flow, query = "") {
  const text = query.trim().toLowerCase();
  const groups = { section: [], product: [], custom: [], system: [] };
  for (const node of flow.nodes) {
    const kind = nodeKind(node);
    if (!groups[kind] || text && !String(node.data.title || "").toLowerCase().includes(text)) continue;
    groups[kind].push(node);
  }
  return Object.entries(groups).filter(([, items]) => items.length).map(([kind, items]) => ({ kind, title: kinds[kind], items }));
}

export function addScreen(flow, position, title) {
  if (flow.nodes.length >= 200) return null;
  const id = uid("screen");
  const node = { id, type: "screen", position, boardPosition: position,
    data: { title: (title || "Новый экран").slice(0, 100), text: "", buttons: [] } };
  return { flow: { ...flow, nodes: [...flow.nodes, node] }, child: id };
}

export function visibleEdges(flow) {
  const sameRoute = (edge) => edge.source + ":" + edge.target;
  const routes = new Set(flow.edges.filter((edge) => edge.sourceHandle).map(sameRoute));
  const nodes = new Map(flow.nodes.map((node) => [node.id, node]));
  return flow.edges.flatMap((edge) => {
    if (edge.sourceHandle) return [edge];
    const from = nodes.get(edge.source);
    const to = nodes.get(edge.target);
    const controlId = automaticControls[from?.data.native + ":" + to?.data.native];
    if (controlId && from?.data.controls?.some((control) => control.id === controlId))
      return [{ ...edge, controlId }];
    if (routes.has(sameRoute(edge)) || from?.data.managed) return [];
    return [edge];
  });
}

export function boardPositions(graph) {
  const positions = {};
  const occupied = [];
  for (const channel of Object.keys(channels)) {
    for (const node of graph[channel].nodes) {
      const position = node.boardPosition;
      if (Number.isFinite(position?.x) && Number.isFinite(position?.y)) {
        positions[boardId(channel, node.id)] = position;
        occupied.push({ ...position, height: cardHeight(node) });
      }
    }
  }
  let top = 65;
  for (const channel of Object.keys(channels)) {
    const flow = graph[channel];
    const edges = visibleEdges(flow);
    const entry = flow.nodes.find((node) => node.type === "entry");
    const queue = entry ? [entry.id] : [];
    const depths = new Map(queue.map((id) => [id, 0]));
    for (const source of queue) {
      for (const edge of edges) {
        if (edge.source !== source || (edge.sourceHandle || edge.controlId) === "back" || depths.has(edge.target)) continue;
        depths.set(edge.target, depths.get(source) + 1);
        queue.push(edge.target);
      }
    }
    const bottoms = new Map();
    for (const node of flow.nodes) {
      const depth = depths.get(node.id) ?? 2;
      const height = cardHeight(node) + 18;
      const key = boardId(channel, node.id);
      const fallback = { x: 55 + depth * column, y: bottoms.get(depth) ?? top };
      if (!positions[key]) {
        positions[key] = freePosition(fallback, height, occupied);
        occupied.push({ ...positions[key], height });
      }
      bottoms.set(depth, (positions[key].x === fallback.x ? positions[key].y : fallback.y) + height);
    }
    top = Math.max(top, ...bottoms.values()) + 100;
  }
  return positions;
}

export function freePosition(position, height, occupied) {
  const next = { ...position };
  for (const place of [...occupied].sort((a, b) => a.y - b.y)) {
    if (Math.abs(place.x - next.x) < nodeWidth + 20 && place.y < next.y + height && place.y + place.height > next.y)
      next.y = place.y + place.height + 18;
  }
  return next;
}

export function prepareBoard(graph) {
  const positions = boardPositions(graph);
  const next = { ...graph };
  for (const channel of Object.keys(channels)) {
    next[channel] = {
      ...graph[channel],
      nodes: graph[channel].nodes.map((node) => ({ ...node, boardPosition: positions[boardId(channel, node.id)] })),
    };
  }
  return next;
}

export function connectScreen(flow, source, handle, target, position, data) {
  const parent = flow.nodes.find((node) => node.id === source);
  const buttons = parent?.data.buttons || [];
  if (parent?.type !== "screen" || target === source) return null;
  if (target && !flow.nodes.some((node) => node.id === target && node.type !== "entry" && !isDeadEnd(node, parent))) return null;
  const adding = handle === addPort;
  if (adding ? buttons.length >= 50 : !buttons.some((button) => button.id === handle)) return null;
  if (!target && flow.nodes.length >= 200) return null;

  const title = target ? flow.nodes.find((node) => node.id === target).data.title : data?.title;
  const buttonId = adding ? uid("b") : handle;
  const child = target ? null : {
    id: uid("screen"),
    type: "screen",
    position,
    boardPosition: position,
    data: { title: "Новый экран", text: "", buttons: [], ...data },
  };
  const targetId = target || child.id;
  let nodes = flow.nodes;
  if (adding) {
    nodes = nodes.map((node) => node !== parent ? node : {
      ...node,
      data: {
        ...node.data,
        ...(["home", "catalog", "section"].includes(node.data.native) ? { managed: true } : {}),
        buttons: [...buttons, {
          id: buttonId,
          label: (title || "Новый экран").slice(0, 64),
          icon: data?.icon || "",
          row: Math.max(-1, ...buttons.map((button, index) => button.row ?? index)) + 1,
        }],
      },
    });
  }
  const previous = flow.edges.findIndex((edge) => edge.source === source && edge.sourceHandle === buttonId);
  const edges = [...flow.edges];
  if (previous >= 0) {
    edges[previous] = { ...edges[previous], target: targetId };
  } else {
    if (edges.length >= 500) return null;
    edges.push({ id: uid("e"), source, sourceHandle: buttonId, target: targetId });
  }
  return {
    flow: {
      ...flow,
      nodes: child ? [...nodes, child] : nodes,
      edges,
    },
    child: child?.id,
  };
}
