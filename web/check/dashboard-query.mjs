import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
assert.ok(base, 'usage: node check/dashboard-query.mjs http://127.0.0.1:<production-preview-port>')
const now = Date.parse('2026-12-03T12:00:00Z')
const checked_at = new Date(now).toISOString()
const endpoint = '**/api/services'

for (const engine of [chromium, webkit]) {
  const browser = await engine.launch()
  try {
    const context = await browser.newContext({ serviceWorkers: 'block' })
    context.setDefaultTimeout(5000)
    let revision = 'first'
    let manifestError = null
    const hits = new Map()
    await context.route(endpoint, (route) => {
      const page = route.request().frame().page()
      hits.set(page, (hits.get(page) ?? 0) + 1)
      return route.fulfill({ json: {
        checked_at, revision, error: manifestError,
        services: manifestError ? [] : [{ name: `${revision} service`, route: '/hello', health: { state: 'up' }, schedule: [] }],
      } })
    })
    await context.route('**/hello/api/status', (route) => route.fulfill({ json: { server_time: checked_at, last_run: null } }))
    const open = async () => {
      const page = await context.newPage()
      await page.clock.setFixedTime(now)
      await page.goto(base)
      await row(page, 'first').waitFor()
      return page
    }
    const row = (page, version) => page.locator('.row-title').getByText(`${version} service`, { exact: true })
    const refresh = (page) => page.getByRole('button', { name: 'refresh', exact: true })
    const a = await open()
    const b = await open()
    assert.equal(hits.get(a), 1, 'home and the shell must share the initial request')
    assert.equal(hits.get(b), 1, 'each tab starts with its own cache')
    await a.locator('.sidebar .revision').getByText('first', { exact: true }).waitFor()
    await row(a, 'first').click()
    await a.waitForURL('**/?id=first+service')

    revision = 'second'
    await a.clock.setFixedTime(now + 14_999)
    await a.evaluate(() => window.dispatchEvent(new Event('focus')))
    await refresh(a).waitFor()
    assert.equal(hits.get(a), 1, 'URL selection and focus before 15 s must not fetch')

    await a.clock.setFixedTime(now + 15_001)
    await a.evaluate(() => window.dispatchEvent(new Event('focus')))
    await row(a, 'second').waitFor()
    assert.equal(hits.get(a), 2, 'both subscribers must share the focus refresh')
    assert.equal(hits.get(b), 1, 'one tab returning must not replace the other tab’s cache')
    await b.clock.setFixedTime(now + 15_001)
    await b.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
    await row(b, 'second').waitFor()
    assert.equal(hits.get(b), 2, 'the other tab must converge on visibility return')

    const hold = (route) => {
      // Keep the response pending until the test fails it or observes the client abort.
      held = route
    }
    let held
    await a.route(endpoint, hold)
    const pending = a.waitForRequest(endpoint)
    await refresh(a).click()
    await pending
    await a.getByRole('button', { name: 'checking…' }).waitFor()
    assert.ok(await row(a, 'second').isVisible(), 'refresh keeps stale rows visible')
    await held.fulfill({ status: 503 })
    await a.getByRole('alert').filter({ hasText: 'showing the last check' }).waitFor()
    assert.ok(await row(a, 'second').isVisible(), 'HTTP failure keeps stale rows visible')
    await a.unroute(endpoint, hold)

    await context.setOffline(true)
    await a.getByRole('button', { name: 'retry' }).click()
    await a.getByRole('status').filter({ hasText: 'offline. showing the last check' }).waitFor()
    assert.ok(await row(a, 'second').isVisible(), 'offline refresh keeps stale rows visible')
    manifestError = 'fixture manifest error'
    await context.setOffline(false)
    await a.getByRole('alert').filter({ hasText: manifestError }).waitFor()
    assert.ok(await row(a, 'second').isVisible(), 'HTTP 200 manifest failure must not replace the cached rows')
    manifestError = null
    await a.getByRole('button', { name: 'retry' }).click()
    await refresh(a).waitFor()

    await a.route(endpoint, hold)
    const started = a.waitForRequest(endpoint)
    const aborted = a.waitForEvent('requestfailed', { predicate: (request) => request.url().endsWith('/api/services') })
    await refresh(a).click()
    await started
    await a.getByRole('navigation', { name: 'pages' }).getByRole('link', { name: 'hello' }).click()
    await a.getByRole('heading', { name: 'hello' }).waitFor()
    await aborted
    await a.unroute(endpoint, hold)
    await a.getByRole('navigation', { name: 'pages' }).getByRole('link', { name: 'home' }).click()
    await row(a, 'second').waitFor()
    assert.equal(await a.getByRole('alert').count(), 0, 'cancellation must not surface as a cache error')
    console.log(`PASS ${engine.name()}: one request per tab, 15 s freshness, focus/visibility convergence, stale rows, and navigation abort`)
  } finally {
    await browser.close()
  }
}
