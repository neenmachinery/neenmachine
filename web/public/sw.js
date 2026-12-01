// Cache only the bundled icons. Pages, API data, and audio stay on the network.
const CACHE = "nm-shell-icons-v1";
const SHELL = [
  "/pwa/icon-192.png",
  "/pwa/icon-512.png",
  "/pwa/icon-maskable-512.png",
  "/pwa/apple-touch-icon.png"
];

const OFFLINE = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta http-equiv="refresh" content="30">
  <title>offline · neenmachine</title>
  <style>html { color-scheme: light dark; font: 100%/1.55 system-ui, sans-serif; } body { margin: 2rem auto; padding: 0 1rem; max-width: 48rem; }</style>
</head>
<body>
  <header><nav><a href="/">neenmachine</a></nav></header>
  <main>
    <h1>offline</h1>
    <p>cannot reach neenmachine. check the network and tailscale, then retry.
    nothing from the server is stored on this device, so no old data is shown.</p>
    <p><a href="">retry</a></p>
  </main>
</body>
</html>`;

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      .then((cache) => cache.addAll(SHELL.map((path) => new Request(path, { cache: "reload" }))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((key) => key.startsWith("nm-shell-") && key !== CACHE).map((key) => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);
  const shell = request.method === "GET" && url.origin === self.location.origin && !url.search && SHELL.includes(url.pathname);
  if (shell) {
    event.respondWith(caches.match(request, { cacheName: CACHE }).then((hit) => hit || fetch(request)));
  } else if (request.mode === "navigate") {
    // Network only; on failure show the explicit offline page, never a stored page.
    event.respondWith(
      fetch(request).catch(
        () => new Response(OFFLINE, { status: 503, headers: { "Content-Type": "text/html; charset=utf-8" } })
      )
    );
  }
  // Everything else is not intercepted: the browser fetches it from the network.
});
