// Cache only the bundled icons. Pages, API data, and audio stay on the network.
const CACHE = "nm-shell-icons-v2";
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
  <style>
    :root { color-scheme: light dark; --bg: #fff; --text: #1a1a1a; --muted: #5c5c5c; --rule: #e0e0e0; font: 100%/1.55 system-ui, -apple-system, sans-serif; -webkit-font-smoothing: antialiased; }
    @media (prefers-color-scheme: dark) { :root { --bg: #141414; --text: #ededed; --muted: #a3a3a3; --rule: #2e2e2e; } }
    body { margin: 0; background: var(--bg); color: var(--text); }
    header { border-bottom: 1px solid var(--rule); }
    nav, main { width: min(calc(100% - 2rem), 48rem); margin-inline: auto; }
    nav a { display: inline-flex; align-items: center; min-height: 2.75rem; font-weight: 700; text-decoration: none; }
    main { padding-block: 2rem; }
    h1 { margin: 0 0 .5rem; font-size: 2rem; line-height: 1.2; letter-spacing: -.03em; }
    p { max-width: 65ch; color: var(--muted); }
    a { color: var(--text); text-underline-offset: .2em; }
    .retry { display: inline-flex; align-items: center; min-height: 2.75rem; padding-inline: 1rem; border: 1px solid #858585; border-radius: 3px; font-weight: 500; text-decoration: none; }
    :focus-visible { outline: 2px solid var(--text); outline-offset: 2px; }
  </style>
</head>
<body>
  <header><nav><a href="/">neenmachine</a></nav></header>
  <main>
    <h1>offline</h1>
    <p>cannot reach neenmachine. check the network and tailscale, then retry.
    nothing from the server is stored on this device, so no old data is shown.</p>
    <p><a class="retry" href="">retry</a></p>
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
