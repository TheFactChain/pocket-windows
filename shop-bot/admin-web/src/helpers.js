export function formatMoney(value) {
  if (value === null || value === undefined) return "Нет данных";
  return `${new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 }).format(value / 100)} ₽`;
}

export function graphConnection(connection) {
  if (
    !connection.source ||
    !connection.target ||
    connection.source === connection.target
  )
    return null;
  return {
    ...connection,
    id: `${connection.source}:${connection.sourceHandle || ""}:${connection.target}`,
  };
}

export function resolveWebNode(flow, nodeId, products, context = {}) {
  const seen = new Set();
  let node = flow.nodes.find((item) => item.id === nodeId);
  while (node && (node.type === "entry" || node.type === "condition")) {
    if (seen.has(node.id)) return null;
    seen.add(node.id);
    let edges = flow.edges.filter((edge) => edge.source === node.id);
    if (node.type === "condition") {
      const product = products.find((item) => item.id === node.data.sku);
      let value = context[node.data.field];
      if (node.data.field === "availability")
        value = product ? String(product.in_stock) : null;
      if (node.data.field === "category") value = product?.section;
      edges = edges.filter(
        (edge) =>
          edge.sourceHandle === (value === node.data.value ? "true" : "false"),
      );
    }
    node =
      edges.length === 1
        ? flow.nodes.find((item) => item.id === edges[0].target)
        : null;
  }
  return node || null;
}

export function sortSteps(value) {
  if (!value.trim()) return "";
  const rows = value
    .trim()
    .split("\n")
    .map((row) => {
      if (!/^\s*\d{1,2}\s+\d{1,7}\s*$/.test(row))
        throw new Error("Укажи количество и цену, например 2 350");
      return row.trim().split(/\s+/).map(Number);
    })
    .sort((a, b) => a[0] - b[0]);
  if (
    rows.length > 5 ||
    rows.some(
      ([qty, price], i) =>
        qty < 2 ||
        qty > 50 ||
        price < 1 ||
        (i && (qty <= rows[i - 1][0] || price >= rows[i - 1][1])),
    )
  ) {
    throw new Error("Должно быть до пяти ступеней с убывающей ценой");
  }
  return rows.map((row) => row.join(" ")).join("\n");
}
