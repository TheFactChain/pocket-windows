import { resolveWebNode } from "./helpers";

const mount = document.getElementById("storefront-flow");
const hasCookieConsent = () => {
  try {
    return localStorage.getItem("fc_cookie_consent") === "yes";
  } catch {
    return false;
  }
};
const telemetry = (event, details = {}) =>
  hasCookieConsent()
    ? fetch("/pocket-shop/v1/telemetry", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ event, id: crypto.randomUUID(), consent: true, ...details }),
      })
        .then((response) => (response.ok ? response.json() : {}))
        .catch(() => ({}))
    : Promise.resolve({});
const read = (path) =>
  fetch("/pocket-shop/v1/" + path, { credentials: "same-origin" }).then(
    (response) => (response.ok ? response.json() : null),
  );

if (mount)
  read("storefront.json")
    .then(async (result) => {
      if (!result?.published || !result.graph?.web) return;
      const flow = result.graph.web;
      if (flow.baseline) {
        const edges = (list) => list.map(({ id, source, target, sourceHandle }) => ({
          id, source, target, sourceHandle: sourceHandle ?? null,
        }));
        const current = {
          nodes: flow.nodes.map(({ id, type, data }) => ({ id, type, data })),
          edges: edges(flow.edges),
        };
        const baseline = { nodes: flow.baseline.nodes, edges: edges(flow.baseline.edges) };
        if (JSON.stringify(current) === JSON.stringify(baseline)) return;
      }
      if (
        !result.graph.web.nodes.some(
          (node) =>
            node.data.puck?.content?.length ||
            node.data.text ||
            node.data.banner,
        )
      )
        return;
      const catalog = (await read("catalog.json")) || { products: [] };
      const { nodes, edges } = result.graph.web;
      const start = nodes.find((node) => node.type === "entry");
      const initial = resolveWebNode(
        result.graph.web,
        start?.id,
        catalog.products || [],
      );
      if (!initial) return;
      const [{ createElement: h }, { createRoot }, { ScreenRender }, { IconPreview }] =
        await Promise.all([
          import("react"),
          import("react-dom/client"),
          import("./puck"),
          import("./IconPicker"),
        ]);
      const root = createRoot(mount);
      const legacy = document.getElementById("legacy-storefront");
      const revision = String(result.published);
      telemetry("visit", { node: initial.id, revision });
      let observer;
      const show = (node, path = []) => {
        observer?.disconnect();
        mount.hidden = false;
        const hasLayout = Boolean(node.data.puck?.content?.length);
        const native = node.data.native;
        if (legacy)
          legacy.hidden =
            !["home", "catalog", "product"].includes(native) || hasLayout || node.data.managed && native === "home";
        const image =
          node.data.banner &&
          h("img", {
            src: node.data.banner,
            alt: "",
            style: { maxWidth: "100%" },
          });
        const body = hasLayout
          ? h(ScreenRender, { data: node.data.puck, buttons: node.data.buttons })
          : h(
              "article",
              null,
              image,
              h("h1", null, h(IconPreview, { value: node.data.icon, publicAssets: true }), node.data.icon ? " " : "", node.data.title),
              node.data.text && h("p", null, node.data.text),
              (node.data.buttons || []).map((button) =>
                h(
                  "button",
                  {
                    type: "button",
                    key: button.id,
                    "data-flow-button": button.id,
                  },
                  h(IconPreview, { value: button.icon, publicAssets: true }),
                  button.icon ? " " : "",
                  button.label,
                ),
              ),
            );
        root.render(
          h(
            "div",
            { className: "wrap" },
            body,
            path.length
              ? h("button", { type: "button", "data-flow-back": true }, "Назад")
              : null,
            legacy?.hidden && !flow.baseline
              ? h(
                  "button",
                  { type: "button", "data-legacy-catalog": true },
                  "Каталог магазина",
                )
              : null,
          ),
        );
        requestAnimationFrame(() => {
          if (!mount.isConnected || mount.hidden) return;
          const capture = () =>
            telemetry("screen_view", {
              node: node.id,
              revision,
              sku: node.data.sku || "",
              buttons: (node.data.buttons || []).map(({ id, label }) => ({ id, label })),
            });
          if (!("IntersectionObserver" in window)) return capture();
          observer = new IntersectionObserver((entries) => {
            if (entries.some((entry) => entry.isIntersecting)) {
              capture();
              observer.disconnect();
            }
          }, { threshold: 0.01 });
          observer.observe(mount);
        });
        mount.onclick = async (event) => {
          if (event.target.closest("[data-flow-back]") && path.length) {
            telemetry("button_click", { node: node.id, revision, button: "back", direction: "back" });
            show(path[path.length - 1], path.slice(0, -1));
            return;
          }
          if (event.target.closest("[data-legacy-catalog]")) {
            if (legacy) legacy.hidden = false;
            mount.hidden = true;
            document.getElementById("catalog")?.scrollIntoView();
            return;
          }
          const telegram = event.target.closest("[data-telegram-sku]");
          if (telegram) {
            const sku = telegram.dataset.telegramSku;
            const result = await telemetry("checkout", {
              node: node.id,
              revision,
              sku,
              link: true,
            });
            const start = sku
              ? "buy_" + sku + "__" + (result.link || "site")
              : "site" + (result.link ? "_" + result.link : "");
            location.href =
              "https://t.me/FactChainStore_bot?start=" +
              encodeURIComponent(start);
            return;
          }
          const button = event.target.closest("[data-flow-button]");
          if (button) telemetry("button_click", {
            node: node.id, revision, button: button.dataset.flowButton, direction: "forward",
          });
          const edge = edges.find(
            (item) =>
              item.source === node.id &&
              item.sourceHandle === button?.dataset.flowButton,
          );
          if (edge) {
            const target = resolveWebNode(
              result.graph.web,
              edge.target,
              catalog.products || [],
              { choice: button.dataset.flowButton },
            );
            if (
              target?.data?.puck?.content?.length ||
              (target?.type === "screen" &&
                (target.data.text ||
                  target.data.banner ||
                  target.data.buttons?.length ||
                  !target.data.native))
            ) {
              if (
                ["catalog", "product", "quantity", "checkout"].includes(
                  target.data.native,
                )
              ) {
                telemetry(target.data.native, {
                  node: target.id,
                  revision,
                  sku: target.data.sku || "",
                });
              }
              show(target, [...path, node]);
            } else if (
              ["home", "catalog", "product"].includes(target?.data?.native) ||
              ["home", "catalog"].includes(target?.data?.action)
            ) {
              show(target, [...path, node]);
              if (legacy) {
                legacy.hidden = false;
                legacy.before(mount);
              }
              const destination =
                target.data.native === "product"
                  ? target.data.sku
                  : target.data.native === "catalog" ||
                      target.data.action === "catalog"
                    ? "catalog"
                    : "legacy-storefront";
              (
                document.getElementById(destination) ||
                document.getElementById("catalog")
              )?.scrollIntoView();
            } else if (
              target?.type === "action" ||
              ["quantity", "checkout"].includes(target?.data?.native)
            ) {
              const sku = target.data.sku || "";
              const action = target.data.action;
              const response = await telemetry(sku ? "checkout" : "visit", {
                node: target.id,
                revision,
                sku,
                link: true,
              });
              const start = sku
                ? "buy_" + sku + "__" + (response.link || "site")
                : ["profile", "support", "orders", "proxies"].includes(action)
                  ? "flow_" + action
                  : "site" + (response.link ? "_" + response.link : "");
              location.href =
                "https://t.me/FactChainStore_bot?start=" +
                encodeURIComponent(start);
            }
          }
        };
      };
      show(initial);
      if (
        legacy &&
        !legacy.hidden &&
        (initial.data.text || initial.data.banner)
      )
        legacy.before(mount);
      document.body.dataset.storefrontActive = "true";
    })
    .catch(() => {});
