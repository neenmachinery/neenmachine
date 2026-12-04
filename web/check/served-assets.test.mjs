import assert from 'node:assert/strict'
import { once } from 'node:events'
import { createServer } from 'node:http'
import { test } from 'node:test'
import { verifyServedAssets } from './served-assets.mjs'

const entry = '/assets/entry-B6HojpnK.js'
const runner = '/assets/entry-kNXazT_H.js'
const script = `<script type=module src=${entry}></script>`

async function fixture(routes, run) {
  const requests = []
  const server = createServer((req, res) => {
    requests.push(`${req.method} ${req.url}`)
    const [type, body, status = 200, location] = routes[req.url] ?? ['text/plain', '', 404]
    res.writeHead(status, { 'Content-Type': type, ...(location && { Location: location }) }).end(body)
  }).listen(0, '127.0.0.1')
  try {
    await once(server, 'listening')
    await run(new URL(`http://127.0.0.1:${server.address().port}`), requests)
  } finally { await new Promise((resolve) => server.close(resolve)) }
}

const routes = (html = script, sw = undefined) => ({
  '/index.html': ['text/html', html],
  [entry]: ['application/javascript; charset=utf-8', ''],
  ...(sw === undefined ? {} : { '/sw.js': ['text/javascript', sw] }),
})

test('checks served hashes and all HTML and Workbox references, not runner hashes', { timeout: 10000 }, async () => {
  const html = `${script}<script src="/classic.js"></script><link HREF='/module.js' rel=modulepreload>
    <link rel=stylesheet href="/app.css"><link rel="shortcut icon" href=/icon.ico>
    <link rel=apple-touch-icon href=/touch.png><link rel=manifest href=/manifest.webmanifest>
    <!-- <script src=//elsewhere.test/ignored.js></script> -->
    <script>"<link rel=stylesheet href=/ignored.css>"</script>`
  const sw = `define(['./workbox-a'],function(e){ e.precacheAndRoute([
    {url:'assets/ListDetail-B6HojpnK.js',revision:null},{revision:"a", "url":"./offline.html"}, '/app.css'
  ], {}); throw new Error('must never execute') });`
  await fixture({ ...routes(html, sw), '/classic.js': ['text/javascript'], '/module.js': ['text/javascript'],
    '/app.css': ['text/css'], '/icon.ico': ['image/vnd.microsoft.icon'], '/touch.png': ['image/png'],
    '/manifest.webmanifest': ['application/manifest+json'], '/assets/ListDetail-B6HojpnK.js': ['text/javascript'],
    '/offline.html': ['text/html'] }, async (origin, requests) => {
    assert.equal((await fetch(new URL(runner, origin))).status, 404, 'runner hash is not in the served build')
    requests.length = 0
    assert.equal(await verifyServedAssets(origin), 9)
    assert.deepEqual(new Set(requests), new Set(['/index.html', '/sw.js', entry, '/classic.js', '/module.js', '/app.css',
      '/icon.ico', '/touch.png', '/manifest.webmanifest', '/assets/ListDetail-B6HojpnK.js', '/offline.html'].map((path) => `GET ${path}`)))
  })
})

test('reads the current SHELL list and accepts a missing SW (404 or SPA fallback)', { timeout: 10000 }, async () => {
  await fixture({ ...routes(script, 'const SHELL = ["/icon.png"];'), '/icon.png': ['image/png'] }, async (origin) => {
    assert.equal(await verifyServedAssets(origin), 2)
  })
  for (const missing of [{}, { '/sw.js': ['text/html', script] }]) {
    await fixture({ ...routes(), ...missing }, async (origin) => assert.equal(await verifyServedAssets(origin), 1))
  }
})

test('fails closed on missing or wrong-type assets, empty lists and nonliteral precache data', { timeout: 10000 }, async () => {
  for (const [overrides, message] of [
    [{ [entry]: ['text/plain', '', 404] }, /returned 404/],
    [{ [entry]: ['text/html', script] }, /expected text\/javascript/],
    [{ [entry]: ['text/javascript', '', 206] }, /returned 206/],
    [{ '/index.html': ['text/html', '<title>empty</title>'] }, /no assets referenced/],
    [{ '/sw.js': ['text/html', '<title>wrong</title>'] }, /expected text\/javascript/],
    ...['precacheAndRoute([])', 'precacheAndRoute(self.__WB_MANIFEST)', 'precacheAndRoute([{url:getURL(),revision:null}])',
      'precacheAndRoute([{...x,url:"/app.js",revision:null}])', 'precacheAndRoute([,])', 'const SHELL=[]',
      `const example="precacheAndRoute(['/ignored.js'])"`].map((sw) => [{ '/sw.js': ['text/javascript', sw] }, /precache/]),
    [{ '/sw.js': ['text/javascript', ' '.repeat(256 * 1024 + 1)] }, /exceeds 256 KiB/],
  ]) {
    await fixture({ ...routes(), ...overrides }, async (origin) => assert.rejects(verifyServedAssets(origin), message))
  }
})

test('rejects unsafe and cross-origin references before making an asset GET', { timeout: 10000 }, async () => {
  for (const ref of ['https://elsewhere.test/x.js', '//elsewhere.test/x.js', '/assets/../x.js', '/assets/%2e%2e/x.js',
    '/assets\\x.js', '/assets/x.js&#10;', 'https://a@elsewhere.test/x.js', 'data:text/javascript,alert(1)']) {
    await fixture(routes(`<script src="${ref}"></script>`), async (origin, requests) => {
      await assert.rejects(verifyServedAssets(origin), /unsafe|cross-origin/)
      assert.deepEqual(requests, ['GET /index.html'])
    })
  }
  await fixture(routes(script, 'precacheAndRoute(["https://elsewhere.test/x.js"])'), async (origin, requests) => {
    await assert.rejects(verifyServedAssets(origin), /cross-origin/)
    assert.deepEqual(requests, ['GET /index.html', 'GET /sw.js'])
  })
})

test('follows bounded same-origin redirects only and resolves relative assets at the final document path', { timeout: 10000 }, async () => {
  await fixture({ '/index.html': ['text/html', '', 302, '/build/index.html'],
    '/build/index.html': ['text/html', '<script src="./entry.js"></script>'],
    '/build/entry.js': ['text/javascript', '', 307, '/entry.js'], '/entry.js': ['text/javascript'] }, async (origin) => {
    assert.equal(await verifyServedAssets(origin), 1)
  })
  for (const [location, message] of [['https://elsewhere.test/asset.js', /cross-origin/], [entry, /too many asset redirects/]]) {
    await fixture({ ...routes(), [entry]: ['text/javascript', '', 302, location] }, async (origin, requests) => {
      await assert.rejects(verifyServedAssets(origin), message)
      assert.equal(requests.filter((r) => r === `GET ${entry}`).length, location === entry ? 5 : 1)
    })
  }
})
