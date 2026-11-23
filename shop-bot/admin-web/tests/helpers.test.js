import test from 'node:test';
import assert from 'node:assert/strict';
import { formatMoney, graphConnection, sortSteps, resolveWebNode } from '../src/helpers.js';
import { addScreen, boardHistory, boardProblems, cardHeight, connectScreen, foldNode, isCollapsed, isDeadEnd, nodeGroups, nodeKind, overlapping, removeFromBoard,
  tidyBoard, unlinkedButtons } from '../src/board.js';

const shopFlow = () => ({
  nodes: [
    { id: 'entry', type: 'entry', data: {} },
    { id: 'home', type: 'screen', data: { title: 'Главная', native: 'home', buttons: [{ id: 'help', label: 'Помощь' }, { id: 'deal', label: 'Товар дня' }] } },
    { id: 'product', type: 'screen', data: { title: 'Карточка товара', native: 'product' } },
    { id: 'gpt', type: 'screen', data: { title: 'ChatGPT', native: 'product', sku: 'chatgpt-go' } },
    { id: 'quantity', type: 'screen', data: { title: 'Количество', native: 'quantity' } },
    { id: 'term', type: 'screen', data: { title: 'Срок', native: 'term' } },
    { id: 'faq', type: 'screen', data: { title: 'Вопросы', buttons: [] } },
  ],
  edges: [
    { id: 'start', source: 'entry', target: 'home' },
    { id: 'deal', source: 'home', sourceHandle: 'deal', target: 'product' },
  ],
});

test('generic templates are dead ends except quantity after a term choice', () => {
  const flow = shopFlow();
  const byId = Object.fromEntries(flow.nodes.map((node) => [node.id, node]));
  assert.equal(isDeadEnd(byId.product, byId.home), true);
  assert.equal(isDeadEnd(byId.gpt, byId.home), false);
  assert.equal(isDeadEnd(byId.quantity, byId.home), true);
  assert.equal(isDeadEnd(byId.quantity, byId.term), false);
  assert.deepEqual(flow.nodes.map(nodeKind), ['entry', 'system', 'template', 'product', 'template', 'product', 'custom']);
  assert.equal(connectScreen(flow, 'home', 'help', 'product'), null);
  assert.ok(connectScreen(flow, 'home', 'help', 'gpt'));
});

test('publication problems name the button and its screen', () => {
  const problems = boardProblems(shopFlow());
  assert.deepEqual(problems.map((item) => [item.node, item.button]), [['home', 'help'], ['home', 'deal']]);
  assert.match(problems[0].text, /«Помощь».*«Главная».*никуда не ведёт/);
  assert.match(problems[1].text, /шаблон «Карточка товара»/);
});

test('a new button starts its own row and rows over eight are reported', () => {
  const flow = shopFlow();
  flow.nodes[1].data.buttons = [{ id: 'a', label: 'A', row: 1 }, { id: 'b', label: 'B', row: 2 }];
  const added = connectScreen(flow, 'home', '+', 'gpt');
  assert.equal(added.flow.nodes[1].data.buttons.at(-1).row, 3);
  flow.nodes[6].data.buttons = Array.from({ length: 9 }, (_, i) => ({ id: 'x' + i, label: 'X', row: 0 }));
  assert.ok(boardProblems(flow).some((item) => item.node === 'faq' && /больше 8/.test(item.text)));
});

test('search groups hide the entry and templates and filter by title', () => {
  const groups = nodeGroups(shopFlow(), 'chat');
  assert.deepEqual(groups.map((group) => [group.kind, group.items.map((node) => node.id)]), [['product', ['gpt']]]);
  const all = nodeGroups(shopFlow()).flatMap((group) => group.items.map((node) => node.id));
  assert.ok(!all.includes('entry') && !all.includes('product') && !all.includes('quantity'));
});

test('a standalone screen is added and typing in one field is a single undo step', () => {
  const added = addScreen(shopFlow(), { x: 10, y: 20 }, 'Акции');
  assert.equal(added.flow.nodes.at(-1).data.title, 'Акции');
  assert.deepEqual(added.flow.nodes.at(-1).boardPosition, { x: 10, y: 20 });
  const start = { graph: { n: 0 }, past: [] };
  const typed = ['a', 'ab', 'abc'].reduce((state, value) =>
    boardHistory(state, { type: 'edit', update: (old) => ({ ...old, n: value }), merge: 'title:home' }), start);
  assert.equal(typed.graph.n, 'abc');
  assert.equal(typed.past.length, 1);
  assert.equal(boardHistory(typed, { type: 'undo' }).graph, start.graph);
});

test('overlapping saved positions are detected and tidied into columns', () => {
  const flow = shopFlow();
  flow.nodes.forEach((node) => { node.boardPosition = { x: 0, y: 0 }; });
  const graph = { telegram: flow, web: { nodes: [], edges: [] } };
  assert.equal(overlapping(graph), true);
  assert.equal(overlapping(tidyBoard(graph)), false);
});

test('amounts in kopecks are displayed as rubles', () => {
  assert.equal(formatMoney(123456), '1 234,56 ₽');
  assert.equal(formatMoney(null), 'Нет данных');
});

test('connections preserve a button identifier and cannot be attached to themselves', () => {
  assert.equal(graphConnection({ source: 'a', target: 'a' }), null);
  assert.deepEqual(graphConnection({ source: 'a', sourceHandle: 'buy', target: 'b' }), {
    id: 'a:buy:b', source: 'a', sourceHandle: 'buy', target: 'b'
  });
});

test('bulk price rows are parsed to store format and validated', () => {
  assert.equal(sortSteps('2 350\n10 310'), '2 350\n10 310');
  assert.throws(() => sortSteps('2 350\n2 310'));
  assert.throws(() => sortSteps('text'));
});

test('web branches use the selected product and terminate automatic cycles', () => {
  const flow = { nodes: [
    { id:'c',type:'condition',data:{ field:'availability',sku:'p',value:'true' } },
    { id:'yes',type:'screen',data:{} }, { id:'no',type:'screen',data:{} }
  ], edges: [
    { source:'c',sourceHandle:'true',target:'yes' }, { source:'c',sourceHandle:'false',target:'no' }
  ] };
  assert.equal(resolveWebNode(flow,'c',[{id:'p',in_stock:true}]).id,'yes');
  assert.equal(resolveWebNode(flow,'c',[{id:'p',in_stock:false}]).id,'no');
  flow.edges[0].target = 'c';
  assert.equal(resolveWebNode(flow,'c',[{id:'p',in_stock:true}]),null);
});

test('board removal keeps incoming buttons, protects the entry and can be undone after saving', () => {
  const telegram = {
    nodes: [
      { id: 'start', type: 'entry', data: {} },
      { id: 'home', type: 'screen', data: { buttons: [{ id: 'next' }] } },
      { id: 'child', type: 'screen', data: { title: 'Подробности' } },
    ],
    edges: [
      { id: 'start-home', source: 'start', target: 'home' },
      { id: 'home-child', source: 'home', sourceHandle: 'next', target: 'child' },
    ],
  };
  const graph = { telegram };
  const remove = (kind, id) => removeFromBoard(graph, { channel: 'telegram', kind, id });
  assert.equal(remove('node', 'home'), graph);
  assert.equal(remove('edge', 'start-home'), graph);
  const disconnected = remove('edge', 'home-child');
  assert.equal(disconnected.telegram.nodes, telegram.nodes);
  assert.deepEqual([...unlinkedButtons(disconnected.telegram)], ['home:next']);
  const deleted = boardHistory({ graph, past: [] }, { type: 'edit', update: () => remove('node', 'child') });
  assert.equal(deleted.graph.telegram.nodes.length, 2);
  assert.equal(deleted.graph.telegram.edges.length, 1);
  const saved = boardHistory(deleted, { type: 'replace', graph: structuredClone(deleted.graph) });
  assert.deepEqual(boardHistory(saved, { type: 'undo' }), { graph, past: [] });
});

test('big generated screens start folded and the owner choice wins', () => {
  const byId = Object.fromEntries(shopFlow().nodes.map((node) => [node.id, node]));
  assert.equal(isCollapsed(byId.home), false);
  assert.equal(isCollapsed(byId.product), true);
  assert.equal(isCollapsed(byId.gpt), true);
  assert.equal(isCollapsed(byId.faq), false);
  assert.equal(isCollapsed({ ...byId.gpt, boardCollapsed: false }), false);
  const big = { ...byId.faq, data: { ...byId.faq.data, buttons: Array.from({ length: 9 }, (_, i) => ({ id: 'b' + i })) } };
  assert.equal(isCollapsed(big), true);
  assert.ok(cardHeight(big) < cardHeight({ ...big, boardCollapsed: false }));
});

test('unfolding a card moves the cards below it so nothing overlaps', () => {
  const flow = shopFlow();
  flow.nodes.forEach((node, i) => { node.boardPosition = { x: 0, y: i * 52 }; });
  const product = flow.nodes.find((node) => node.id === 'gpt');
  const opened = foldNode(flow, 'gpt', false);
  const graph = { telegram: opened, web: { nodes: [], edges: [] } };
  assert.equal(opened.nodes.find((node) => node.id === 'gpt').boardCollapsed, false);
  assert.equal(opened.nodes.find((node) => node.id === 'home').boardPosition.y, 52);
  assert.ok(opened.nodes.find((node) => node.id === 'quantity').boardPosition.y > product.boardPosition.y + 52);
  assert.equal(overlapping({ telegram: { ...opened, nodes: opened.nodes.filter((node) => node.id !== 'entry' && node.id !== 'home') }, web: graph.web }), false);
});
