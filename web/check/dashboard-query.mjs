import assert from 'node:assert/strict'
import { EventEmitter, once } from 'node:events'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const now = Date.parse('2026-12-03T12:00:00Z')
const checked_at = new Date(now).toISOString()
const endpoint = '/api/services'
const json = (response, body, status = 200) => {
  response.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' })
  response.end(JSON.stringify(body))
}

// After `bun run build`, run `node check/dashboard-query.mjs`.
// With the worker active, WebKit can bypass Playwright routing. Serve the API
// over HTTP so an unhandled interception cannot fall through to index.html.
let serveSnapshot
const server = await preview({
  root: fileURLToPath(new URL('..', import.meta.url)),
  preview: { host: '127.0.0.1', port: 0 },
  plugins: [{
    name: 'dashboard-query-fixture',
    configurePreviewServer({ middlewares }) {
      middlewares.use((request, response, next) => {
        if (request.url === endpoint) serveSnapshot(response)
        else if (request.url === '/hello/api/status') json(response, { server_time: checked_at, last_run: null })
        else next()
      })
    },
  }],
})
const base = `http://127.0.0.1:${server.httpServer.address().port}`

try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [390, 1440]) for (const colorScheme of ['light', 'dark']) {
        await check(browser, { viewport: { width, height: 844 }, colorScheme })
        console.log(`PASS ${engine.name()} ${width} ${colorScheme}: shared cache, delayed success, errors/offline, focus/visibility, navigation abort`)
      }
    } finally {
      await browser.close()
    }
  }
} finally {
  await server.close()
}

async function check(browser, options) {
  const context = await browser.newContext(options)
  context.setDefaultTimeout(5000)
  let revision = 'first'
  let manifestError = null
  let hits = 0
  const requests = new EventEmitter()
  let holdNext = false
  let held
  const snapshot = () => ({
    checked_at, revision, error: manifestError,
    services: manifestError ? [] : [{ name: `${revision} service`, route: '/hello', health: { state: 'up' }, schedule: [] }],
  })
  serveSnapshot = (response) => {
    hits++
    if (holdNext) {
      holdNext = false
      held = response
      requests.emit('held')
    } else json(response, snapshot())
  }
  const open = async () => {
    const page = await context.newPage()
    await page.clock.setFixedTime(now)
    await page.goto(base)
    await row(page, 'first').waitFor()
    await page.waitForFunction(() => navigator.serviceWorker.controller?.scriptURL === `${location.origin}/sw.js`)
    return page
  }
  const row = (page, version) => page.locator('.row-title').getByText(`${version} service`, { exact: true })
  const refresh = (page) => page.getByRole('button', { name: 'refresh', exact: true })
  const retry = (page) => page.getByRole('button', { name: 'retry', exact: true })
  const alert = (page) => page.getByRole('alert').filter({ hasText: 'showing the last check' })
  const refreshPending = async (page) => {
    held = undefined
    holdNext = true
    await Promise.all([once(requests, 'held', { signal: AbortSignal.timeout(5000) }), refresh(page).click()])
    await page.getByRole('button', { name: 'checking…', exact: true }).waitFor()
  }
  const go = async (page, name) => {
    const menu = page.getByRole('button', { name: 'open menu' })
    if (await menu.isVisible()) await menu.click()
    await page.getByRole('navigation', { name: 'pages' }).getByRole('link', { name, exact: true }).click()
  }

  try {
    const a = await open()
    assert.equal(hits, 1, 'home and the shell must share the initial request')
    const shellRevision = (version) => a.locator('.sidebar .revision').getByText(version, { exact: true })
    if (options.viewport.width === 1440) await shellRevision('first').waitFor()
    const b = await open()
    assert.equal(hits, 2, 'each tab starts with its own cache')
    await row(a, 'first').click()
    await a.waitForURL('**/?id=first+service')

    revision = 'second'
    await a.clock.setFixedTime(now + 14_999)
    await a.evaluate(() => window.dispatchEvent(new Event('focus')))
    await refresh(a).waitFor()
    assert.equal(hits, 2, 'URL selection and focus before 15 s must not fetch')
    await a.getByRole('button', { name: 'close preview' }).click()


    await a.clock.setFixedTime(now + 15_001)
    await a.evaluate(() => window.dispatchEvent(new Event('focus')))
    await row(a, 'second').waitFor()
    assert.equal(hits, 3, 'both subscribers must share the focus refresh')
    assert.ok(await row(b, 'first').isVisible(), 'one tab returning must not replace the other tab’s cache')
    await b.clock.setFixedTime(now + 15_001)
    await b.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
    await row(b, 'second').waitFor()
    assert.equal(hits, 4, 'the other tab must converge on visibility return')

    revision = 'third'
    await refreshPending(a)
    assert.ok(await row(a, 'second').isVisible(), 'a delayed refresh keeps stale rows visible')
    json(held, snapshot())
    await row(a, 'third').waitFor()
    if (options.viewport.width === 1440) await shellRevision('third').waitFor()
    await refresh(a).waitFor()
    assert.equal(await alert(a).count(), 0, 'the successful refresh must not report an error')

    await refreshPending(a)
    json(held, {}, 503)
    await alert(a).filter({ hasText: 'request failed (503)' }).waitFor()
    await retry(a).waitFor()
    assert.ok(await row(a, 'third').isVisible(), 'HTTP failure keeps stale rows visible')

    await context.setOffline(true)
    await retry(a).click()
    await a.getByRole('status').filter({ hasText: 'offline. showing the last check' }).waitFor()
    assert.ok(await row(a, 'third').isVisible(), 'offline refresh keeps stale rows visible')
    manifestError = 'fixture manifest error'
    await context.setOffline(false)
    await alert(a).filter({ hasText: manifestError }).waitFor()
    assert.ok(await row(a, 'third').isVisible(), 'HTTP 200 manifest failure must not replace the cached rows')
    revision = 'fourth'
    manifestError = null
    await retry(a).click()
    await row(a, 'fourth').waitFor()
    await refresh(a).waitFor()
    assert.equal(await alert(a).count(), 0, 'retry must clear the previous error')

    await refreshPending(a)
    await Promise.all([once(held, 'close', { signal: AbortSignal.timeout(5000) }), go(a, 'hello')])
    assert.ok(!held.writableEnded, 'navigation must cancel the pending HTTP response')
    await a.getByRole('heading', { name: 'hello' }).waitFor()
    await go(a, 'home')
    await row(a, 'fourth').waitFor()
    await refresh(a).waitFor()
    assert.equal(await alert(a).count(), 0, 'cancellation must not surface as a cache error')
  } finally {
    held?.destroy()
    await context.close()
  }
}
