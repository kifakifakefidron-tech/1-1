/* 1+1 · помощник приложения. Версионированные файлы — из кэша, HTML — из сети.
   Без связи показываем сохранённую страницу по её точному адресу. */
const STATIC = "oneplus-static-v1";
const PAGES = "oneplus-pages-v2";
const PAGE_LIMIT = 24;
const OFFLINE = `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>1+1</title><body style="margin:0;font:17px system-ui;background:#035352;color:#F3E8BC;display:grid;place-items:center;min-height:100vh;text-align:center;padding:20px">
<div><h1 style="font-size:28px">Нет интернета</h1><p>Проверьте связь — страница откроется, как только интернет появится.</p>
<button onclick="location.reload()" style="margin-top:12px;padding:12px 22px;border-radius:999px;border:0;background:#F3E8BC;color:#035352;font:600 16px system-ui">Обновить</button></div>`;

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => {
  event.waitUntil(Promise.all([
    caches.delete("oneplus-pages-v1").catch(() => {}),
    self.registration.navigationPreload?.enable().catch(() => {}),
  ]).then(() => self.clients.claim()));
});

async function rememberPage(request, response) {
  const cache = await caches.open(PAGES);
  await cache.put(request, response);
  const pages = await cache.keys();
  const overflow = pages.length - PAGE_LIMIT;
  if (overflow > 0) {
    await Promise.all(pages.slice(0, overflow).map((key) => cache.delete(key)));
  }
}

async function navigate(event, offlinePages) {
  try {
    const response = await event.preloadResponse || await fetch(event.request);
    if (offlinePages && response.ok && !response.redirected
        && response.headers.get("Content-Type")?.startsWith("text/html")
        && !/\bno-store\b/i.test(response.headers.get("Cache-Control") || "")) {
      event.waitUntil(rememberPage(event.request, response.clone()).catch(() => {}));
    }
    return response;
  } catch (error) {
    if (!offlinePages) throw error;
    const saved = await caches.match(event.request, {cacheName: PAGES}).catch(() => null);
    return saved || new Response(OFFLINE, {headers: {"Content-Type": "text/html; charset=utf-8"}});
  }
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== location.origin) return;
  if (request.mode === "navigate") {
    const offlinePages = !url.pathname.startsWith("/api/") && !url.pathname.startsWith("/c/");
    event.respondWith(navigate(event, offlinePages));
    return;
  }
  if (url.pathname.startsWith("/static/") && url.searchParams.has("v")) {
    event.respondWith(caches.open(STATIC).then(async (cache) => {
      const hit = await cache.match(request);
      if (hit) return hit;
      const response = await fetch(request);
      if (response.ok) event.waitUntil(cache.put(request, response.clone()).catch(() => {}));
      return response;
    }));
  }
});
