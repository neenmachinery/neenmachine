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
    :root { color-scheme: light dark; --fg: #1f2023; --muted: #62656c; --bg: #ffffff; --bg-sidebar: #f7f7f8; --line-soft: rgb(0 0 0 / .075); --line-control: rgb(0 0 0 / .14); --accent: #5e6ad2; font: 14px/1.5 -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Segoe UI', sans-serif; color: var(--fg); background: var(--bg); -webkit-font-smoothing: antialiased; }
    @media (prefers-color-scheme: dark) { :root { --fg: #e4e5e9; --muted: #9b9ea6; --bg: #191a1d; --bg-sidebar: #141517; --line-soft: rgb(255 255 255 / .07); --line-control: rgb(255 255 255 / .12); --accent: #7c86e6; } }
    body { margin: 0; }
    header { display: flex; align-items: center; height: 48px; padding: env(safe-area-inset-top) 20px 0; border-bottom: 1px solid var(--line-soft); background: var(--bg-sidebar); }
    header a { display: flex; align-items: center; gap: 8px; font-weight: 600; text-decoration: none; color: inherit; }
    header span { display: grid; place-items: center; width: 20px; height: 20px; border-radius: 4px; background: var(--fg); color: var(--bg); font-size: 12px; font-weight: 700; }
    main { max-width: 44rem; padding: 24px 20px 64px; }
    h1 { margin: 0 0 8px; font-size: 20px; font-weight: 600; letter-spacing: -.01em; }
    p { margin: 0 0 16px; color: var(--muted); text-wrap: pretty; }
    .retry { display: inline-flex; align-items: center; height: 28px; padding: 0 10px; border: 1px solid var(--line-control); border-radius: 4px; color: var(--fg); font-size: 13px; font-weight: 500; text-decoration: none; }
    :focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; border-radius: 4px; }
    @media (pointer: coarse) { .retry { height: 44px; font-size: 16px; } }
  </style>
</head>
<body>
  <header><a href="/"><span aria-hidden="true">n</span>neenmachine</a></header>
  <main>
    <h1>offline</h1>
    <p>cannot reach neenmachine. check the network and tailscale, then retry.
    nothing from the server is stored on this device, so no old data is shown.</p>
    <a class="retry" href="">retry</a>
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
      // The browser starts the document request while a stopped worker boots.
      .then(() => self.registration.navigationPreload?.enable().catch(() => {}))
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
    // Network only (the preloaded response, else a fetch); on failure show the explicit offline page, never a stored page.
    event.respondWith(
      Promise.resolve(event.preloadResponse)
        .catch(() => undefined)
        .then((preloaded) => preloaded || fetch(request))
        .catch(() => new Response(OFFLINE, { status: 503, headers: { "Content-Type": "text/html; charset=utf-8" } }))
    );
  }
  // Everything else is not intercepted: the browser fetches it from the network.
});
