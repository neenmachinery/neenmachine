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
    :root { color-scheme: light dark; --fg: #1a1a1a; --muted: #666664; --accent: #4a4a48; --bg: #fdfdfc; font: 15px/1.6 -apple-system, BlinkMacSystemFont, sans-serif; color: var(--fg); background: var(--bg); -webkit-font-smoothing: antialiased; }
    @media (prefers-color-scheme: dark) { :root { --fg: #e6e6e3; --muted: #8f8f8b; --accent: #c4c4c0; --bg: #161616; } }
    body { margin: 0; }
    header, main { box-sizing: border-box; max-width: 52rem; margin-inline: auto; padding-inline: 1.25rem; }
    nav { padding-top: 2rem; }
    nav a { padding: .7rem .35rem; margin: -.7rem -.35rem; color: var(--muted); font-weight: 600; text-decoration: none; }
    main { padding-block: 2.25rem 4rem; }
    h1 { margin: 0 0 .35rem; font-size: 1.85rem; font-weight: 600; line-height: 1.25; letter-spacing: -.01em; }
    p { max-width: 65ch; color: var(--muted); text-wrap: pretty; }
    a { color: inherit; text-underline-offset: .2em; }
    .retry { display: inline-block; padding: .7rem .35rem; margin: -.7rem -.35rem; color: var(--fg); }
    :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 2px; }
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
