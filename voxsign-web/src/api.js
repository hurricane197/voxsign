/**
 * M5：术语后台 / 课前预生成 / 演示排练三块共用的极简 HTTP 客户端。
 *
 * 后端地址从 WebSocket 地址推出来（``ws://host:port/ws/session`` -> ``http://host:port``），
 * 于是"网页连的是哪个后端、这三块就连哪个后端"——演示时不会出现
 * "手语打出来了，但术语后台连的是另一个进程"这种鬼故事。
 */

export function httpBaseOf(wsUrl) {
  return String(wsUrl || "")
    .replace(/^wss/, "https")
    .replace(/^ws/, "http")
    .replace(/\/ws\/session\/?$/, "");
}

async function request(method, base, path, body) {
  const url = `${base}${path}`;
  const options = { method };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(url, options);
  } catch (err) {
    throw new Error(`连不上后端 ${url}（先在 pipeline/ 跑 python server.py）`);
  }
  const text = await response.text();
  let payload = null;
  try {
    payload = text ? JSON.parse(text) : null;
  } catch {
    payload = text;
  }
  if (!response.ok) {
    const detail = (payload && payload.detail) || text || response.statusText;
    throw new Error(`${method} ${path} -> ${response.status}：${detail}`);
  }
  return payload;
}

export const apiGet = (base, path) => request("GET", base, path);
export const apiPost = (base, path, body) => request("POST", base, path, body);
