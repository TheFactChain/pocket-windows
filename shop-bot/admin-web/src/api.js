const base = "/pocket-shop/v1/admin";
let csrf = "";

export async function request(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (options.body && !(options.body instanceof Blob))
    headers.set("Content-Type", "application/json");
  if (options.method && options.method !== "GET")
    headers.set("X-CSRF-Token", csrf);
  const response = await fetch(base + path, {
    ...options,
    headers,
    credentials: "same-origin",
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(payload.error || `Ошибка ${response.status}`);
    error.status = response.status;
    error.node = payload.node;
    throw error;
  }
  return payload;
}

export async function session() {
  const data = await request("/session");
  csrf = data.csrf;
  return data;
}

export function write(path, method, data) {
  return request(path, { method, body: JSON.stringify(data) });
}

export const loginUrl = `${base}/login`;
