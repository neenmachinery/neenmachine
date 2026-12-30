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
        else if (request.url === '/artifacts/api/pages') json(response, [])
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
        console.log(`PASS ${engine.name()} ${width} ${colorScheme}: shared cache, delayed success, errors/offline, focus/visibility, navigation abort, service deep link, visible rows and strip`)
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
  let rich = null
  const snapshot = () => rich ?? {
    checked_at, revision, error: manifestError,
    services: manifestError ? [] : [{ name: `${revision} service`, route: '/pages', health: { state: 'up' }, schedule: [] }],
  }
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
  const snapshotStrip = (page) => page.locator('.home .home-snapshot')
  const serviceRow = (page, name) => page.locator('.home .rows > li').filter({ has: page.locator('.row-title').getByText(name, { exact: true }) })
  // Every service fact is on its row, and the platform facts are on one strip: nothing waits behind a toggle.
  const rows = async (page) => {
    const gb = 1_000_000_000
    const long = `archive-maintenance-${'x'.repeat(60)}`
    const job = (name, last_run_at, status, next_run_at = '2026-12-03T12:01:00Z') => ({ name, cron: '* * * * *', last_run_at, status, next_run_at })
    const services = [
      { name: 'media', route: '/media', health: { state: 'up', latency_ms: 3, detail: null }, schedule: [job('reconcile', '2026-12-03T11:59:00Z', 'ok')] },
      { name: 'activity', route: '/activity', health: { state: 'down', latency_ms: null, detail: 'timeout' }, schedule: [job('poll', '2026-12-03T11:58:00Z', 'failed'), job('prune', null, null)] },
      { name: long, route: '/pages', health: { state: 'up', latency_ms: 1, detail: null }, schedule: [job(`${long}-job`, null, 'unreadable', null)] },
      { name: 'relay', route: '/relay', health: { state: 'up', latency_ms: 1, detail: null }, schedule: [] },
      { name: 'documents', route: '/documents', health: { state: 'down', latency_ms: null, detail: 'not reachable' }, schedule: [] },
    ]
    for (const [storage, expected] of [
      [{ shared: true, data: { total: 250 * gb, free: 82 * gb }, artifacts: { total: 250 * gb, free: 82 * gb } }, ['shared volume 82 GB free of 250 GB · 33%']],
      [{ shared: false, data: { total: 250 * gb, free: 82 * gb }, artifacts: { total: 500 * gb, free: 400 * gb } }, ['data 82 GB free of 250 GB · 33%', 'artifacts 400 GB free of 500 GB · 80%']],
      [{ shared: false, data: { total: 250 * gb, free: 82 * gb }, artifacts: null }, ['data 82 GB free of 250 GB · 33%', 'artifacts unavailable']],
      [{ shared: null, data: null, artifacts: null }, ['storage unavailable']],
    ]) {
      rich = { checked_at, revision: 'abcdef0123456789abcdef0123456789abcdef01', error: null, storage, services }
      await refresh(page).click()
      await serviceRow(page, 'media').waitFor()
      for (const item of expected) await snapshotStrip(page).locator('> span').getByText(item, { exact: true }).waitFor()
      await refresh(page).waitFor()
      const strip = await snapshotStrip(page).locator('> span').allTextContents()
      assert.equal(strip[0], 'platform abcdef0', 'the platform revision shows once, short')
      assert.match(strip[1], /^checked /)
      assert.deepEqual(strip.slice(2), expected, 'storage shows each volume once, never per service')
    }
    assert.equal(await page.getByText('abcdef0', { exact: true }).count(), 1, 'one revision on the page')
    assert.equal(await page.locator('main details').count(), 0, 'no disclosure on home')
    const text = async (name) => (await serviceRow(page, name).innerText()).replace(/\s+/g, ' ')
    assert.match(await text('media'), /^media up reconcile · \* \* \* \* \* · ran .+ ok · next .+$/)
    assert.doesNotMatch(await text('media'), /\/media|ms\b/, 'no route string or latency on a row')
    assert.match(await text('activity'), /^activity down · timeout retry poll · .* · ran .+ ?failed · next .+ prune · .* · not run yet · next .+$/)
    assert.match(await text(long), /history unreadable$/)
    assert.equal(await text('relay'), 'relay up', 'a service without jobs has no job line')
    const issue = serviceRow(page, 'activity').getByRole('link', { name: 'poll failed — view operational issues' })
    assert.equal(await issue.getAttribute('href'), '/activity?kind=operational')
    assert.ok(await serviceRow(page, 'activity').getByRole('button', { name: 'retry activity' }).isVisible())
    assert.equal(await serviceRow(page, 'media').getByRole('link').first().getAttribute('href'), '/media', 'the name opens the service')
    assert.deepEqual(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth), 0, 'no horizontal overflow')
    // A down service is the row the page exists for: its state and retry never squeeze the name into a broken word.
    const viewport = page.viewportSize()
    for (const width of [viewport.width, 320]) {
      await page.setViewportSize({ ...viewport, width })
      const lines = await serviceRow(page, 'documents').locator('.row-title').evaluate((title) => {
        const range = document.createRange()
        range.selectNodeContents(title)
        return new Set([...range.getClientRects()].map((rect) => Math.round(rect.top))).size
      })
      assert.equal(lines, 1, `a down service name renders on one line at ${width} px`)
    }
    await page.setViewportSize(viewport)
    rich = null
  }
  const row = (page, version) => page.locator('.row-title').getByText(`${version} service`, { exact: true })
  const refresh = (page) => page.getByRole('button', { name: 'Refresh', exact: true })
  const retry = (page) => page.getByRole('button', { name: 'Retry', exact: true })
  const alert = (page) => page.getByRole('alert').filter({ hasText: 'showing the last check' })
  const refreshPending = async (page) => {
    held = undefined
    holdNext = true
    await Promise.all([once(requests, 'held', { signal: AbortSignal.timeout(5000) }), refresh(page).click()])
    await page.getByRole('button', { name: 'Checking…', exact: true }).waitFor()
  }
  const go = async (page, name) => {
    const menu = page.getByRole('button', { name: 'open menu' })
    if (await menu.isVisible()) await menu.click()
    await page.getByRole('navigation', { name: 'main' }).getByRole('link', { name, exact: true }).click()
  }

  try {
    const a = await open()
    assert.equal(hits, 1, 'home and the shell must share the initial request')
    assert.equal(await a.locator('.sidebar').getByText('deployed').count(), 0, 'the shell shows no revision')
    assert.equal(await row(a, 'first').locator('xpath=ancestor::a').getAttribute('href'), '/pages', 'a row opens its service')
    const b = await open()
    assert.equal(hits, 2, 'each tab starts with its own cache')

    revision = 'second'
    await a.clock.setFixedTime(now + 14_999)
    await a.evaluate(() => window.dispatchEvent(new Event('focus')))
    await refresh(a).waitFor()
    assert.equal(hits, 2, 'focus before 15 s must not fetch')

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
    await snapshotStrip(a).getByText('third', { exact: true }).waitFor()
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
    await Promise.all([once(held, 'close', { signal: AbortSignal.timeout(5000) }), go(a, 'pages')])
    assert.ok(!held.writableEnded, 'navigation must cancel the pending HTTP response')
    await a.getByRole('heading', { name: 'pages' }).waitFor()
    await go(a, 'home')
    await row(a, 'fourth').waitFor()
    await refresh(a).waitFor()
    assert.equal(await alert(a).count(), 0, 'cancellation must not surface as a cache error')

    // `/?id=<service>` focuses and scrolls to that visible row; plain `/` and an unknown id leave focus alone.
    const landed = (page, name) => page.waitForFunction((name) => {
      const row = document.activeElement
      const box = row?.getBoundingClientRect()
      return row?.matches('.home .rows > li') && row.dataset.service === name && box.top >= 0 && box.top < innerHeight
    }, name)
    const onRow = (page) => page.evaluate(() => !!document.activeElement?.matches('.home .rows > li'))
    assert.equal(await onRow(a), false, 'plain / does not focus a row')
    await a.goto(`${base}/?id=${encodeURIComponent('fourth service')}`)
    await landed(a, 'fourth service')
    await row(a, 'fourth').click()
    await a.getByRole('heading', { name: 'pages' }).waitFor()
    await a.goBack()
    await landed(a, 'fourth service')
    await a.goto(`${base}/?id=missing`)
    await row(a, 'fourth').waitFor()
    assert.equal(await onRow(a), false, 'an unknown id behaves like /')

    // A deep link to a row that arrives late still lands once the data is there.
    revision = 'fifth'
    holdNext = true
    const late = await context.newPage()
    await late.clock.setFixedTime(now)
    await Promise.all([once(requests, 'held', { signal: AbortSignal.timeout(5000) }), late.goto(`${base}/?id=${encodeURIComponent('fifth service')}`)])
    json(held, snapshot())
    await landed(late, 'fifth service')
    await late.close()

    await rows(a)
  } finally {
    held?.destroy()
    await context.close()
  }
}
