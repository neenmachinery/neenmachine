// neenmachine service worker. The dashboard serves it at /sw.js (scope /) and
// replaces the VERSION placeholder with a hash of the shell files, so any change installs a
// fresh cache. Only the immutable, non-private shell below is ever cached.
// Pages, API data, and audio always go to the network and are never stored.
const VERSION = "__VERSION__";
const CACHE = `nm-shell-${VERSION}`;
const SHELL = [
  "/_nm/base.css",
  "/pwa/manifest.webmanifest",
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
  <link rel="stylesheet" href="/_nm/base.css">
</head>
<body>
  <header class="nm-header"><nav class="nm-nav"><a class="nm-home" href="/">neenmachine</a></nav></header>
  <main class="nm-content">
    <h1 style="font-size: 1.5rem; letter-spacing: -0.02em">offline</h1>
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
      .then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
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
